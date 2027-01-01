from __future__ import annotations

import argparse
import asyncio
import configparser
import getpass
import hashlib
import json
import os
import re
import sys
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from curl_cffi.requests.exceptions import RequestException

from errors import CrawlerError
from git_operations import (
    GitOperationError,
    git_commit,
    git_push,
    open_submission_repository,
)


class CredentialError(CrawlerError):
    """LeetCode rejected the configured account credentials."""


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.ini"
DEFAULT_SUBMISSIONS_PATH = BASE_DIR / "submissions"
DEFAULT_BROWSER_PROFILE_PATH = BASE_DIR / ".browser-profile"

LEETCODE_URL = "https://leetcode.com"
LOGIN_URL = f"{LEETCODE_URL}/accounts/login/"
GRAPHQL_URL = f"{LEETCODE_URL}/graphql/"

DATETIME_FORMAT = "%Y%m%d_%H%M%S"

SECTION_RECORD = "Record"
SECTION_USER = "User"
SECTION_GIT = "Git"
SECTION_BROWSER = "Browser"

RECORD_LAST_UPDATE = "LastUpdate"
RECORD_LAST_SUBMISSION_TIMESTAMP = "LastSubmissionTimestamp"
USER_USERNAME = "Username"
USER_PASSWORD = "Password"

ACCEPTED_STATUS = 10
GRAPHQL_PAGE_SIZE = 100
GRAPHQL_RETRIES = 5
LEETCODE_SESSION_COOKIE = "LEETCODE_SESSION"
DEFAULT_CONCURRENT_DOWNLOADS = 8
MAX_CONCURRENT_DOWNLOADS = 32
PROXY_LOGIN_ROUNDS = 2
# Names the profile of the proxy that signed in last. It exists only while that
# login is known to be good, so CI also uses it to decide what to cache.
LAST_LOGIN_PROFILE_FILE = "last-login-profile"
CLOUDFLARE_CHALLENGE_HOST = "challenges.cloudflare.com"
CLOUDFLARE_CLICK_COOLDOWN_SECONDS = 2.0
LOGIN_POLL_INTERVAL_MS = 500
CONSENT_DECLINE_SELECTOR = "button.fc-cta-do-not-consent"
WEBGL_RENDERER_SCRIPT = """() => {
    const gl = document.createElement("canvas").getContext("webgl");
    if (!gl) return "unavailable";
    const info = gl.getExtension("WEBGL_debug_renderer_info");
    return gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER);
}"""

LOGIN_ERROR_PHRASES = (
    "incorrect username",
    "incorrect password",
    "invalid username",
    "invalid password",
    "username or password",
    "too many login",
    "account is locked",
    "account has been locked",
)

USER_PROGRESS_QUERY = """
query userProgressQuestionList($filters: UserProgressQuestionListInput) {
  userProgressQuestionList(filters: $filters) {
    questions {
      frontendId
      title
      titleSlug
      lastSubmittedAt
      questionStatus
      lastResult
    }
  }
}
"""

SUBMISSION_LIST_QUERY = """
query submissionList(
  $offset: Int!
  $limit: Int!
  $lastKey: String
  $questionSlug: String!
  $status: Int
) {
  questionSubmissionList(
    offset: $offset
    limit: $limit
    lastKey: $lastKey
    questionSlug: $questionSlug
    status: $status
  ) {
    lastKey
    hasNext
    submissions {
      id
      title
      titleSlug
      statusDisplay
      lang
      timestamp
      url
      frontendId
    }
  }
}
"""

SUBMISSION_DETAILS_QUERY = """
query submissionDetails($submissionId: Int!) {
  submissionDetails(submissionId: $submissionId) {
    code
    timestamp
    statusCode
    lang {
      name
      verboseName
    }
    question {
      questionId
      titleSlug
    }
  }
}
"""


LANGUAGE_EXTENSIONS = {
    "bash": "sh",
    "c": "c",
    "csharp": "cs",
    "cpp": "cpp",
    "dart": "dart",
    "elixir": "ex",
    "erlang": "erl",
    "golang": "go",
    "java": "java",
    "javascript": "js",
    "kotlin": "kt",
    "mysql": "sql",
    "mssql": "sql",
    "oraclesql": "sql",
    "php": "php",
    "python": "py",
    "python3": "py",
    "racket": "rkt",
    "ruby": "rb",
    "rust": "rs",
    "scala": "scala",
    "swift": "swift",
    "typescript": "ts",
}


@dataclass(frozen=True)
class SolvedQuestion:
    frontend_id: str
    title: str
    title_slug: str
    last_submitted_at: int | None


@dataclass(frozen=True)
class Submission:
    submission_id: int
    language: str
    timestamp: int


@dataclass(frozen=True)
class ProxySettings:
    server: str
    username: str = ""
    password: str = ""


@dataclass(frozen=True)
class Settings:
    config_path: Path
    submissions_path: Path
    browser_profile_path: Path
    username: str
    password: str
    headless: bool
    push: bool
    browser_channel: str | None
    login_timeout_seconds: int
    request_delay_seconds: float
    manual_login: bool
    concurrent_downloads: int = DEFAULT_CONCURRENT_DOWNLOADS
    proxy: ProxySettings | None = None
    proxy_candidates: tuple[ProxySettings, ...] = ()
    force_session_refresh: bool = False


def load_config(path: Path) -> configparser.ConfigParser:
    config = configparser.ConfigParser()
    config.optionxform = str
    if path.is_file():
        config.read(path, encoding="utf-8")

    for section in (SECTION_RECORD, SECTION_USER, SECTION_GIT, SECTION_BROWSER):
        if not config.has_section(section):
            config.add_section(section)
    return config


def parse_timestamp(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"Invalid timestamp: {value!r}")
    if isinstance(value, (int, float)):
        return int(value)

    text = str(value).strip()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return int(float(text))

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def get_last_update(config: configparser.ConfigParser) -> int:
    raw_timestamp = config.get(
        SECTION_RECORD, RECORD_LAST_SUBMISSION_TIMESTAMP, fallback=""
    ).strip()
    if raw_timestamp:
        try:
            return parse_timestamp(raw_timestamp)
        except ValueError as exc:
            raise CrawlerError(
                f"Invalid [{SECTION_RECORD}] {RECORD_LAST_SUBMISSION_TIMESTAMP}: "
                f"{raw_timestamp!r}"
            ) from exc

    legacy_value = config.get(
        SECTION_RECORD, RECORD_LAST_UPDATE, fallback=""
    ).strip()
    if not legacy_value:
        return 0
    try:
        legacy_datetime = datetime.strptime(legacy_value, DATETIME_FORMAT)
    except ValueError as exc:
        raise CrawlerError(
            f"Invalid [{SECTION_RECORD}] {RECORD_LAST_UPDATE}: {legacy_value!r}"
        ) from exc
    # Preserve the original crawler's local-time interpretation for compatibility.
    local_epoch = datetime.fromtimestamp(0)
    if legacy_datetime <= local_epoch:
        return 0
    try:
        return int(time.mktime(legacy_datetime.timetuple()))
    except (OverflowError, OSError):
        # Some Windows C runtimes reject otherwise valid dates near the epoch.
        return int((legacy_datetime - local_epoch).total_seconds())


def save_checkpoint(
    config: configparser.ConfigParser, path: Path, timestamp: int
) -> None:
    config.set(
        SECTION_RECORD, RECORD_LAST_SUBMISSION_TIMESTAMP, str(int(timestamp))
    )
    config.set(
        SECTION_RECORD,
        RECORD_LAST_UPDATE,
        datetime.fromtimestamp(timestamp).strftime(DATETIME_FORMAT),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.tmp")
    try:
        with temporary_path.open("w", encoding="utf-8", newline="\n") as stream:
            config.write(stream)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _config_bool(
    config: configparser.ConfigParser, section: str, option: str, default: bool
) -> bool:
    try:
        return config.getboolean(section, option, fallback=default)
    except ValueError as exc:
        raise CrawlerError(f"[{section}] {option} must be true or false") from exc


def resolve_proxy_settings() -> tuple[ProxySettings, ...]:
    raw_proxy_list = os.environ.get("LEETCODE_PROXY_LIST", "")
    proxies: list[ProxySettings] = []

    for line_number, raw_line in enumerate(raw_proxy_list.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            host, port_text, username, password = line.split(":", 3)
        except ValueError as exc:
            raise CrawlerError(
                "LEETCODE_PROXY_LIST entry "
                f"{line_number} must use domain:port:username:password"
            ) from exc

        host = host.strip()
        port_text = port_text.strip()
        username = username.strip()
        if (
            not host
            or "://" in host
            or not port_text.isdigit()
            or not username
            or not password
        ):
            raise CrawlerError(
                f"LEETCODE_PROXY_LIST entry {line_number} is invalid"
            )

        port = int(port_text)
        server = f"http://{host}:{port}"
        try:
            parsed = urlsplit(server)
            valid_server = (
                parsed.scheme == "http"
                and parsed.hostname is not None
                and parsed.username is None
                and parsed.password is None
                and parsed.port == port
                and 1 <= port <= 65_535
            )
        except ValueError:
            valid_server = False
        if not valid_server:
            raise CrawlerError(
                f"LEETCODE_PROXY_LIST entry {line_number} is invalid"
            )

        proxies.append(
            ProxySettings(server=server, username=username, password=password)
        )

    return tuple(proxies)


def resolve_settings(
    args: argparse.Namespace, config: configparser.ConfigParser
) -> Settings:
    if args.manual_login:
        username = ""
        password = ""
    else:
        username = (
            os.environ.get("LEETCODE_USERNAME")
            or config.get(SECTION_USER, USER_USERNAME, fallback="")
        ).strip()
        password = os.environ.get("LEETCODE_PASSWORD") or config.get(
            SECTION_USER, USER_PASSWORD, fallback=""
        )

        if not username:
            if args.non_interactive:
                raise CrawlerError(
                    "LEETCODE_USERNAME or [User] Username is required in "
                    "non-interactive mode"
                )
            username = input("LeetCode username or email: ").strip()
        if not password:
            if args.non_interactive:
                raise CrawlerError(
                    "LEETCODE_PASSWORD is required in non-interactive mode"
                )
            password = getpass.getpass("LeetCode password: ")
        if not username or not password:
            raise CrawlerError(
                "Both a LeetCode username/email and password are required"
            )

    configured_headless = _config_bool(
        config, SECTION_BROWSER, "Headless", default=False
    )
    configured_push = _config_bool(config, SECTION_GIT, "Push", default=True)
    headless = configured_headless if args.headless is None else args.headless
    push = configured_push if args.push is None else args.push

    channel = args.browser_channel
    if channel is None:
        channel = config.get(
            SECTION_BROWSER, "Channel", fallback="chrome"
        ).strip()
    channel = channel or None

    try:
        configured_login_timeout = config.getint(
            SECTION_BROWSER, "LoginTimeoutSeconds", fallback=300
        )
        request_delay = config.getfloat(
            SECTION_BROWSER, "RequestDelaySeconds", fallback=0.25
        )
        configured_concurrency = config.getint(
            SECTION_BROWSER,
            "ConcurrentDownloads",
            fallback=DEFAULT_CONCURRENT_DOWNLOADS,
        )
    except ValueError as exc:
        raise CrawlerError(
            "Browser timeout, request delay, and concurrency settings must be numeric"
        ) from exc
    concurrency_argument = getattr(args, "concurrency", None)
    login_timeout_argument = getattr(args, "login_timeout_seconds", None)
    login_timeout = (
        configured_login_timeout
        if login_timeout_argument is None
        else login_timeout_argument
    )
    concurrency = (
        configured_concurrency
        if concurrency_argument is None
        else concurrency_argument
    )
    if login_timeout < 10:
        raise CrawlerError("LoginTimeoutSeconds must be at least 10")
    if request_delay < 0:
        raise CrawlerError("RequestDelaySeconds cannot be negative")
    if not 1 <= concurrency <= MAX_CONCURRENT_DOWNLOADS:
        raise CrawlerError(
            f"ConcurrentDownloads must be between 1 and {MAX_CONCURRENT_DOWNLOADS}"
        )

    return Settings(
        config_path=args.config.resolve(),
        submissions_path=args.submissions.resolve(),
        browser_profile_path=args.browser_profile.resolve(),
        username=username,
        password=password,
        headless=headless,
        push=push,
        browser_channel=channel,
        login_timeout_seconds=login_timeout,
        request_delay_seconds=request_delay,
        concurrent_downloads=concurrency,
        manual_login=args.manual_login,
        proxy_candidates=resolve_proxy_settings(),
    )


def question_from_graphql(raw: Mapping[str, Any]) -> SolvedQuestion:
    slug = str(raw.get("titleSlug") or "").strip()
    if not slug:
        raise CrawlerError("LeetCode returned a solved question without a title slug")

    raw_timestamp = raw.get("lastSubmittedAt")
    timestamp = None if raw_timestamp in (None, "") else parse_timestamp(raw_timestamp)
    return SolvedQuestion(
        frontend_id=str(raw.get("frontendId") or "unknown").strip(),
        title=str(raw.get("title") or slug).strip(),
        title_slug=slug,
        last_submitted_at=timestamp,
    )


def questions_since(
    questions: Iterable[SolvedQuestion], checkpoint: int
) -> tuple[list[SolvedQuestion], int]:
    all_questions = list(questions)
    timestamped = [
        question.last_submitted_at
        for question in all_questions
        if question.last_submitted_at is not None
    ]
    watermark = max(timestamped, default=checkpoint)
    changed = [
        question
        for question in all_questions
        if question.last_submitted_at is None
        or question.last_submitted_at > checkpoint
    ]
    changed.sort(key=lambda question: question.last_submitted_at or 0)
    return changed, watermark


def extension_for_language(language: str) -> str:
    normalized = language.strip().lower()
    if normalized in LANGUAGE_EXTENSIONS:
        return LANGUAGE_EXTENSIONS[normalized]
    fallback = re.sub(r"[^a-z0-9]+", "", normalized)
    return fallback or "txt"


def safe_problem_id(frontend_id: str) -> str:
    value = frontend_id.strip()
    if value.isdigit():
        return f"{int(value):04d}"
    safe_value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-_")
    return safe_value or "unknown"


def submission_filename(
    frontend_id: str, timestamp: int, language: str
) -> str:
    time_string = datetime.fromtimestamp(timestamp).strftime(DATETIME_FORMAT)
    return (
        f"{safe_problem_id(frontend_id)}_{time_string}."
        f"{extension_for_language(language)}"
    )


def write_submission(path: Path, code: str) -> bool:
    encoded_code = code.encode("utf-8")
    if path.is_file() and path.read_bytes() == encoded_code:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_name(f"{path.name}.tmp")
    try:
        with temporary_path.open("wb") as stream:
            stream.write(encoded_code)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()
    return True


def _graphql_error_message(payload: Mapping[str, Any]) -> str:
    errors = payload.get("errors")
    if not isinstance(errors, list):
        return "LeetCode returned an invalid GraphQL response"
    messages = [
        str(error.get("message"))
        for error in errors
        if isinstance(error, Mapping) and error.get("message")
    ]
    return "; ".join(messages) or "LeetCode returned a GraphQL error"


class LeetCodeClient:
    def __init__(
        self,
        session: Any,
        session_cookie: str,
        request_delay_seconds: float,
    ) -> None:
        self._session = session
        self._cookies = {LEETCODE_SESSION_COOKIE: session_cookie}
        self._request_delay_seconds = request_delay_seconds
        self._pace_lock = asyncio.Lock()
        self._next_request_at = 0.0

    async def _pace_request(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            async with self._pace_lock:
                now = loop.time()
                wait_seconds = self._next_request_at - now
                if wait_seconds <= 0:
                    self._next_request_at = now + self._request_delay_seconds
                    return
            await asyncio.sleep(wait_seconds)

    async def _defer_requests(self, delay_seconds: float) -> None:
        loop = asyncio.get_running_loop()
        async with self._pace_lock:
            self._next_request_at = max(
                self._next_request_at,
                loop.time() + delay_seconds,
            )

    async def graphql_request(
        self,
        operation_name: str,
        query: str,
        variables: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        payload = {
            "operationName": operation_name,
            "query": query,
            "variables": dict(variables),
        }

        for attempt in range(GRAPHQL_RETRIES):
            await self._pace_request()
            try:
                response = await self._session.post(
                    GRAPHQL_URL,
                    json=payload,
                    cookies=self._cookies,
                    discard_cookies=True,
                )
            except RequestException as exc:
                if attempt == GRAPHQL_RETRIES - 1:
                    raise CrawlerError(
                        f"LeetCode request {operation_name!r} failed after "
                        f"{GRAPHQL_RETRIES} attempts"
                    ) from exc
                await asyncio.sleep(min(2**attempt, 30))
                continue

            status = response.status_code
            if status == 429 or 500 <= status < 600:
                if attempt == GRAPHQL_RETRIES - 1:
                    raise CrawlerError(
                        f"LeetCode API returned HTTP {status} after "
                        f"{GRAPHQL_RETRIES} attempts"
                    )
                retry_after = response.headers.get("retry-after", "")
                try:
                    delay = min(float(retry_after), 60.0)
                except ValueError:
                    delay = min(2**attempt, 30)
                delay = max(delay, 0.5)
                if status == 429 or retry_after:
                    await self._defer_requests(delay)
                else:
                    await asyncio.sleep(delay)
                continue
            if status in (401, 403):
                raise CrawlerError(
                    "LeetCode rejected the authenticated API request. "
                    "Sign in again and complete any browser verification."
                )
            if not response.ok:
                raise CrawlerError(f"LeetCode API returned HTTP {status}")

            try:
                result = response.json()
            except (json.JSONDecodeError, ValueError) as exc:
                raise CrawlerError(
                    "LeetCode returned a non-JSON API response; browser verification "
                    "may still be pending"
                ) from exc
            if not isinstance(result, Mapping):
                raise CrawlerError("LeetCode returned an invalid GraphQL response")
            if result.get("errors"):
                raise CrawlerError(_graphql_error_message(result))
            data = result.get("data")
            if not isinstance(data, Mapping):
                raise CrawlerError("LeetCode GraphQL response did not contain data")
            return data

        raise AssertionError("unreachable")


async def fetch_solved_questions(client: LeetCodeClient) -> list[SolvedQuestion]:
    questions: list[SolvedQuestion] = []
    skip = 0
    while True:
        data = await client.graphql_request(
            "userProgressQuestionList",
            USER_PROGRESS_QUERY,
            {
                "filters": {
                    "questionStatus": "SOLVED",
                    "skip": skip,
                    "limit": GRAPHQL_PAGE_SIZE,
                }
            },
        )
        container = data.get("userProgressQuestionList")
        if not isinstance(container, Mapping):
            raise CrawlerError(
                "LeetCode did not return the signed-in user's solved questions"
            )
        raw_questions = container.get("questions")
        if not isinstance(raw_questions, list):
            raise CrawlerError("LeetCode returned an invalid solved-question list")
        page_questions = [
            question_from_graphql(raw)
            for raw in raw_questions
            if isinstance(raw, Mapping)
        ]
        questions.extend(page_questions)
        if len(raw_questions) < GRAPHQL_PAGE_SIZE:
            break
        skip += len(raw_questions)
    return questions


async def fetch_latest_accepted_submission(
    client: LeetCodeClient, title_slug: str
) -> Submission:
    data = await client.graphql_request(
        "submissionList",
        SUBMISSION_LIST_QUERY,
        {
            "questionSlug": title_slug,
            "offset": 0,
            "limit": 1,
            "lastKey": None,
            "status": ACCEPTED_STATUS,
        },
    )
    container = data.get("questionSubmissionList")
    if not isinstance(container, Mapping):
        raise CrawlerError(
            f"LeetCode did not return submissions for {title_slug!r}"
        )
    submissions = container.get("submissions")
    if not isinstance(submissions, list) or not submissions:
        raise CrawlerError(
            f"No accepted submission was returned for {title_slug!r}"
        )
    raw = submissions[0]
    if not isinstance(raw, Mapping):
        raise CrawlerError(f"Invalid submission returned for {title_slug!r}")
    try:
        return Submission(
            submission_id=int(raw["id"]),
            language=str(raw["lang"]),
            timestamp=parse_timestamp(raw["timestamp"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CrawlerError(
            f"Incomplete submission metadata returned for {title_slug!r}"
        ) from exc


async def fetch_submission_code(
    client: LeetCodeClient, submission_id: int
) -> tuple[str, int | None]:
    data = await client.graphql_request(
        "submissionDetails",
        SUBMISSION_DETAILS_QUERY,
        {"submissionId": submission_id},
    )
    details = data.get("submissionDetails")
    if not isinstance(details, Mapping):
        raise CrawlerError(
            f"LeetCode did not return code for submission {submission_id}"
        )
    code = details.get("code")
    if not isinstance(code, str):
        raise CrawlerError(
            f"LeetCode returned invalid code for submission {submission_id}"
        )
    raw_timestamp = details.get("timestamp")
    timestamp = (
        None if raw_timestamp in (None, "") else parse_timestamp(raw_timestamp)
    )
    return code, timestamp


def has_leetcode_session(cookies: Iterable[Mapping[str, Any]]) -> bool:
    return any(
        cookie.get("name") == LEETCODE_SESSION_COOKIE and cookie.get("value")
        for cookie in cookies
    )


def extract_leetcode_session(cookies: Iterable[Mapping[str, Any]]) -> str:
    session_cookie = next(
        (
            str(cookie.get("value"))
            for cookie in cookies
            if cookie.get("name") == LEETCODE_SESSION_COOKIE
            and cookie.get("value")
        ),
        "",
    )
    if not session_cookie:
        raise CrawlerError(
            "LeetCode login completed without an authenticated session cookie"
        )
    return session_cookie


def credential_error(messages: Iterable[str]) -> str | None:
    for message in messages:
        normalized = message.strip().lower()
        if any(phrase in normalized for phrase in LOGIN_ERROR_PHRASES):
            return message.strip()
    return None


def _visible_login_messages(page: Any) -> list[str]:
    return [
        text.strip()
        for text in page.locator("[role='alert']").all_text_contents()
        if text.strip()
    ]


def _turnstile_response(page: Any) -> str:
    response = page.locator("input[name='cf-turnstile-response']")
    if response.count() == 0:
        return ""
    try:
        return response.first.input_value().strip()
    except Exception:
        # The hidden input can be replaced while Cloudflare navigates.
        return ""


def _node_attributes(node: Mapping[str, Any]) -> dict[str, str]:
    raw_attributes = list(node.get("attributes") or [])
    return {
        str(raw_attributes[index]): str(raw_attributes[index + 1])
        for index in range(0, len(raw_attributes) - 1, 2)
    }


def _find_cloudflare_checkbox(
    node: Mapping[str, Any], in_cloudflare_frame: bool = False
) -> Mapping[str, Any] | None:
    attributes = _node_attributes(node)
    node_name = str(node.get("nodeName") or "").upper()
    if node_name == "IFRAME":
        in_cloudflare_frame = in_cloudflare_frame or (
            CLOUDFLARE_CHALLENGE_HOST in attributes.get("src", "")
        )

    if (
        in_cloudflare_frame
        and node_name == "INPUT"
        and attributes.get("type", "").lower() == "checkbox"
    ):
        return node

    children = list(node.get("children") or [])
    children.extend(node.get("shadowRoots") or [])
    content_document = node.get("contentDocument")
    if content_document:
        children.append(content_document)

    for child in children:
        if not isinstance(child, Mapping):
            continue
        checkbox = _find_cloudflare_checkbox(child, in_cloudflare_frame)
        if checkbox is not None:
            return checkbox
    return None


def _click_cloudflare_challenge_frame(page: Any) -> bool:
    for frame in tuple(page.frames):
        try:
            if urlsplit(frame.url).hostname != CLOUDFLARE_CHALLENGE_HOST:
                continue
            owner = frame.frame_element()
            box = owner.bounding_box()
            if not box:
                continue
            width = float(box["width"])
            height = float(box["height"])
            if width < 100 or not 40 <= height <= 180:
                continue
            x = float(box["x"]) + min(30.0, max(15.0, width * 0.10))
            y = float(box["y"]) + min(32.0, height * 0.50)
            page.mouse.move(x, y, steps=8)
            page.wait_for_timeout(120)
            page.mouse.click(x, y)
            return True
        except Exception:
            # Challenge frames are transient and can be replaced mid-poll.
            continue
    return False


def _click_cloudflare_checkbox_via_cdp(page: Any) -> bool:
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        document = cdp.send(
            "DOM.getDocument", {"depth": -1, "pierce": True}
        )
        root = document.get("root")
        if not isinstance(root, Mapping):
            return False
        checkbox = _find_cloudflare_checkbox(root)
        if checkbox is None or checkbox.get("backendNodeId") is None:
            return False

        response = cdp.send(
            "DOM.getBoxModel",
            {"backendNodeId": checkbox["backendNodeId"]},
        )
        model = response.get("model") or {}
        border = list(model.get("border") or [])
        if len(border) < 8:
            return False
        x = sum(float(value) for value in border[0:8:2]) / 4
        y = sum(float(value) for value in border[1:8:2]) / 4
        page.mouse.move(x, y, steps=12)
        page.wait_for_timeout(120)
        page.mouse.click(x, y)
        return True
    except Exception:
        # Shadow roots and challenge nodes can be replaced while traversing.
        return False
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass


def maybe_click_cloudflare(page: Any) -> bool:
    # Do not disturb a challenge that has already produced a valid token.
    if _turnstile_response(page):
        return False
    if _click_cloudflare_challenge_frame(page):
        return True
    return _click_cloudflare_checkbox_via_cdp(page)


def dismiss_consent_dialog(page: Any) -> bool:
    """Decline the regional data-sharing dialog that covers the login form."""
    try:
        decline_button = page.locator(CONSENT_DECLINE_SELECTOR)
        if not decline_button.is_visible():
            return False
        decline_button.click(timeout=2_000)
    except Exception:
        return False
    print("Declined the data-sharing consent dialog.")
    return True


def login(page: Any, settings: Settings) -> None:
    if not settings.force_session_refresh and has_leetcode_session(
        page.context.cookies([LEETCODE_URL])
    ):
        page.goto(LEETCODE_URL, wait_until="domcontentloaded")
        return

    # An automated login starts without cookies from an expired or rejected
    # session. A manual login keeps the others, such as a Google sign-in.
    if settings.force_session_refresh or not settings.manual_login:
        cookie_filter = (
            {"name": LEETCODE_SESSION_COOKIE} if settings.manual_login else {}
        )
        try:
            page.context.clear_cookies(**cookie_filter)
        except Exception as exc:
            raise CrawlerError(
                "Could not clear old LeetCode cookies before signing in."
            ) from exc

    page.goto(LOGIN_URL, wait_until="domcontentloaded")
    deadline = time.monotonic() + settings.login_timeout_seconds

    def remaining_timeout_ms(cap: int | None = None) -> int:
        remaining = max(1, int((deadline - time.monotonic()) * 1_000))
        return remaining if cap is None else min(remaining, cap)

    if settings.manual_login:
        print(
            "Sign in manually in the browser and complete Cloudflare verification."
        )
        while time.monotonic() < deadline:
            cookies = page.context.cookies([LEETCODE_URL])
            if has_leetcode_session(cookies):
                page.goto(LEETCODE_URL, wait_until="domcontentloaded")
                return
            page.wait_for_timeout(500)
        raise CrawlerError(
            "Manual LeetCode login timed out before a session was created."
        )

    username_field = page.locator("#id_login")
    password_field = page.locator("#id_password")
    sign_in_button = page.locator("#signin_btn")
    last_challenge_attempt_at = float("-inf")

    def attempt_cloudflare_click() -> bool:
        nonlocal last_challenge_attempt_at
        now = time.monotonic()
        if (
            now - last_challenge_attempt_at
            < CLOUDFLARE_CLICK_COOLDOWN_SECONDS
        ):
            return False
        last_challenge_attempt_at = now
        return maybe_click_cloudflare(page)

    print("Waiting for LeetCode. Complete any Cloudflare verification shown.")
    form_is_visible = False
    form_deadline_refreshed = False
    while time.monotonic() < deadline:
        try:
            form_is_visible = username_field.is_visible()
        except Exception:
            form_is_visible = False
        if form_is_visible:
            break
        dismiss_consent_dialog(page)
        challenge_was_clicked = attempt_cloudflare_click()
        if challenge_was_clicked and not form_deadline_refreshed:
            # Give the page one complete loading window after interacting with
            # a pre-form challenge, without allowing repeated clicks to wait
            # forever.
            deadline = time.monotonic() + settings.login_timeout_seconds
            form_deadline_refreshed = True
        page.wait_for_timeout(
            min(LOGIN_POLL_INTERVAL_MS, remaining_timeout_ms())
        )
    if not form_is_visible:
        # The form can appear during the last poll sleep exactly as the
        # deadline expires. Check once more before reporting a timeout.
        try:
            form_is_visible = username_field.is_visible()
        except Exception:
            form_is_visible = False
    if not form_is_visible:
        raise CrawlerError(
            "The LeetCode login form did not load after Cloudflare verification."
        )

    # Each automated-login phase receives its own timeout budget. A slow proxy
    # that used most of the form-loading budget still gets the full button wait.
    deadline = time.monotonic() + settings.login_timeout_seconds
    username_field.fill(settings.username)
    password_field.fill(settings.password)

    print(
        "Complete Cloudflare verification; sign-in will continue when the "
        "button is enabled."
    )
    last_messages: list[str] = []
    initial_click_completed = False
    while time.monotonic() < deadline:
        cookies = page.context.cookies([LEETCODE_URL])
        if has_leetcode_session(cookies):
            page.goto(LEETCODE_URL, wait_until="domcontentloaded")
            return

        dismiss_consent_dialog(page)
        last_messages = _visible_login_messages(page)
        explicit_error = credential_error(last_messages)
        if explicit_error:
            raise CredentialError(f"LeetCode login failed: {explicit_error}")

        try:
            button_is_ready = (
                sign_in_button.is_visible()
                and sign_in_button.is_enabled(timeout=remaining_timeout_ms(1_000))
            )
        except Exception:
            button_is_ready = False
        if button_is_ready:
            try:
                sign_in_button.click(timeout=remaining_timeout_ms(5_000))
                initial_click_completed = True
                break
            except Exception:
                # The user may have clicked at the same moment and started navigation.
                pass
        attempt_cloudflare_click()
        page.wait_for_timeout(LOGIN_POLL_INTERVAL_MS)

    if not initial_click_completed:
        cookies = page.context.cookies([LEETCODE_URL])
        if has_leetcode_session(cookies):
            page.goto(LEETCODE_URL, wait_until="domcontentloaded")
            return
        page_path = page.url.split("?", 1)[0]
        message_hint = (
            f" Last page message: {last_messages[0]}" if last_messages else ""
        )
        raise CrawlerError(
            "LeetCode kept the Sign In button disabled or did not complete "
            f"sign-in before the timeout (page={page_path}).{message_hint}"
        )

    print("Signing in. The crawler will resume after verification completes.")
    deadline = time.monotonic() + settings.login_timeout_seconds
    initial_turnstile_response = _turnstile_response(page)
    submission_count = 1
    last_submission_at = time.monotonic()
    form_was_hidden = False
    verification_ready_at: float | None = None

    while time.monotonic() < deadline:
        cookies = page.context.cookies([LEETCODE_URL])
        if has_leetcode_session(cookies):
            page.goto(LEETCODE_URL, wait_until="domcontentloaded")
            return

        dismiss_consent_dialog(page)
        attempt_cloudflare_click()
        try:
            form_is_visible = username_field.is_visible()
        except Exception:
            form_is_visible = False
        if not form_is_visible:
            form_was_hidden = True
            page.wait_for_timeout(LOGIN_POLL_INTERVAL_MS)
            continue

        last_messages = _visible_login_messages(page)
        explicit_error = credential_error(last_messages)
        if explicit_error:
            raise CredentialError(f"LeetCode login failed: {explicit_error}")

        now = time.monotonic()
        turnstile_response = _turnstile_response(page)
        if (
            turnstile_response
            and turnstile_response != initial_turnstile_response
            and verification_ready_at is None
        ):
            verification_ready_at = now

        try:
            fields_were_cleared = (
                not username_field.input_value() or not password_field.input_value()
            )
        except Exception:
            fields_were_cleared = False

        verification_is_ready = (
            verification_ready_at is not None and now - verification_ready_at >= 1
        )
        should_resubmit = (
            submission_count < 2
            and now - last_submission_at >= 1.5
            and (form_was_hidden or fields_were_cleared or verification_is_ready)
        )
        if should_resubmit:
            username_field.fill(settings.username)
            password_field.fill(settings.password)
            if sign_in_button.is_enabled():
                print("Cloudflare verification completed; resubmitting sign-in once.")
                try:
                    sign_in_button.click(timeout=remaining_timeout_ms(5_000))
                except Exception:
                    pass
                else:
                    submission_count += 1
                    last_submission_at = time.monotonic()
                    form_was_hidden = False

        page.wait_for_timeout(LOGIN_POLL_INTERVAL_MS)

    mode_hint = (
        "Rerun without --headless so you can complete browser verification."
        if settings.headless
        else "Complete any verification shown in the browser and try again."
    )
    page_path = page.url.split("?", 1)[0]
    message_hint = f" Last page message: {last_messages[0]}" if last_messages else ""
    raise CrawlerError(
        "LeetCode login timed out "
        f"(page={page_path}, sign-in submissions={submission_count}). "
        f"{mode_hint}{message_hint}"
    )


async def download_questions(
    client: LeetCodeClient,
    settings: Settings,
    questions: Sequence[SolvedQuestion],
) -> tuple[list[Path], int, int]:
    semaphore = asyncio.Semaphore(settings.concurrent_downloads)
    progress_lock = asyncio.Lock()
    completed_count = 0

    async def download(
        question: SolvedQuestion,
    ) -> tuple[Path, bool, int]:
        nonlocal completed_count
        async with semaphore:
            submission = await fetch_latest_accepted_submission(
                client, question.title_slug
            )
            code, detail_timestamp = await fetch_submission_code(
                client, submission.submission_id
            )
            timestamp = detail_timestamp or submission.timestamp
            filename = submission_filename(
                question.frontend_id, timestamp, submission.language
            )
            path = settings.submissions_path / filename
            updated = write_submission(path, code)

        async with progress_lock:
            completed_count += 1
            print(
                f"[{completed_count}/{len(questions)}] Downloaded "
                f"{question.frontend_id}. {question.title}"
            )
        return path, updated, timestamp

    results = await asyncio.gather(*(download(question) for question in questions))
    submission_files = [path for path, _, _ in results]
    updated_count = sum(updated for _, updated, _ in results)
    watermark = max((timestamp for _, _, timestamp in results), default=0)
    return submission_files, updated_count, watermark


async def crawl(
    client: LeetCodeClient, settings: Settings, checkpoint: int
) -> tuple[list[Path], int, int]:
    solved_questions = await fetch_solved_questions(client)
    changed_questions, watermark = questions_since(solved_questions, checkpoint)
    print(
        f"Found {len(solved_questions)} solved problems; "
        f"{len(changed_questions)} changed since the last successful run."
    )

    submission_files, updated_count, download_watermark = await download_questions(
        client, settings, changed_questions
    )
    return submission_files, updated_count, max(watermark, download_watermark)


async def run_check(
    client: LeetCodeClient, limit: int, concurrent_downloads: int
) -> None:
    solved_questions = await fetch_solved_questions(client)
    if not solved_questions:
        print("Authenticated API check succeeded; this account has no solved problems.")
        return

    check_questions = sorted(
        solved_questions,
        key=lambda question: question.last_submitted_at or 0,
        reverse=True,
    )[:limit]
    semaphore = asyncio.Semaphore(concurrent_downloads)
    progress_lock = asyncio.Lock()
    completed_count = 0

    async def validate(question: SolvedQuestion) -> None:
        nonlocal completed_count
        async with semaphore:
            submission = await fetch_latest_accepted_submission(
                client, question.title_slug
            )
            code, _ = await fetch_submission_code(client, submission.submission_id)
            if not code:
                raise CrawlerError(
                    f"LeetCode returned an empty solution for {question.title_slug!r} "
                    "during the API check"
                )

        async with progress_lock:
            completed_count += 1
            print(
                f"[{completed_count}/{len(check_questions)}] Verified "
                f"{question.frontend_id}. {question.title}"
            )

    await asyncio.gather(*(validate(question) for question in check_questions))
    noun = "submission" if len(check_questions) == 1 else "submissions"
    print(
        "Authenticated API check succeeded: "
        f"{len(solved_questions)} solved problems found and "
        f"{len(check_questions)} {noun} downloaded."
    )


def authenticated_session_options(settings: Settings) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": LEETCODE_URL,
        "Referer": f"{LEETCODE_URL}/",
    }
    proxy = settings.proxy
    return dict(
        headers=headers,
        impersonate="chrome",
        max_clients=settings.concurrent_downloads,
        timeout=30,
        proxy=proxy.server if proxy else None,
        proxy_auth=(proxy.username, proxy.password)
        if proxy and proxy.username
        else None,
    )


async def validate_authenticated_api(
    session_cookie: str, settings: Settings
) -> None:
    from curl_cffi.requests import AsyncSession

    async with AsyncSession(**authenticated_session_options(settings)) as session:
        client = LeetCodeClient(
            session,
            session_cookie,
            settings.request_delay_seconds,
        )
        data = await client.graphql_request(
            "userProgressQuestionList",
            USER_PROGRESS_QUERY,
            {
                "filters": {
                    "questionStatus": "SOLVED",
                    "skip": 0,
                    "limit": 1,
                }
            },
        )
        container = data.get("userProgressQuestionList")
        if not isinstance(container, Mapping) or not isinstance(
            container.get("questions"), list
        ):
            raise CrawlerError(
                "LeetCode did not return the signed-in user's solved questions"
            )


def validate_authenticated_api_sync(
    session_cookie: str, settings: Settings
) -> None:
    failures: list[BaseException] = []

    def run_validation() -> None:
        try:
            asyncio.run(validate_authenticated_api(session_cookie, settings))
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=run_validation)
    thread.start()
    thread.join()
    if failures:
        raise failures[0]


async def run_authenticated(
    session_cookie: str,
    settings: Settings,
    checkpoint: int,
    check_limit: int | None,
) -> tuple[list[Path], int, int] | None:
    from curl_cffi.requests import AsyncSession

    async with AsyncSession(**authenticated_session_options(settings)) as session:
        client = LeetCodeClient(
            session,
            session_cookie,
            settings.request_delay_seconds,
        )
        if check_limit is not None:
            await run_check(client, check_limit, settings.concurrent_downloads)
            return None
        return await crawl(client, settings, checkpoint)


def launch_browser_context(playwright: Any, settings: Settings) -> Any:
    options: dict[str, Any] = {
        "user_data_dir": str(settings.browser_profile_path),
        "headless": settings.headless,
        "no_viewport": True,
        "args": ["--start-maximized"],
    }
    if settings.browser_channel:
        options["channel"] = settings.browser_channel
    if settings.proxy:
        proxy: dict[str, str] = {"server": settings.proxy.server}
        if settings.proxy.username:
            proxy.update(
                username=settings.proxy.username,
                password=settings.proxy.password,
            )
        options["proxy"] = proxy
    try:
        return playwright.chromium.launch_persistent_context(**options)
    except Exception as first_error:
        if not settings.browser_channel:
            raise CrawlerError(
                f"Could not launch Chromium: {first_error}"
            ) from first_error
        print(
            f"Browser channel {settings.browser_channel!r} is unavailable; "
            "trying Patchright Chromium."
        )
        options.pop("channel", None)
        try:
            return playwright.chromium.launch_persistent_context(**options)
        except Exception as second_error:
            raise CrawlerError(
                f"Could not launch Patchright Chromium: {second_error}"
            ) from second_error


def settings_for_proxy(
    settings: Settings, proxy: ProxySettings | None
) -> Settings:
    if proxy is None:
        return replace(settings, proxy=None)

    profile_key = hashlib.sha256(
        f"{settings.username}\0{proxy.server}\0{proxy.username}".encode("utf-8")
    ).hexdigest()[:16]
    return replace(
        settings,
        proxy=proxy,
        browser_profile_path=settings.browser_profile_path / f"proxy-{profile_key}",
    )


def network_error_code(message: str) -> str | None:
    match = re.search(r"net::ERR_[A-Z0-9_]+", message)
    return match.group() if match else None


def safe_login_failure(exc: Exception) -> str:
    message = str(exc).strip()
    lowered = message.lower()
    safe_prefixes = (
        "the leetcode login form did not load",
        "leetcode kept the sign in button disabled",
        "leetcode login timed out",
        "manual leetcode login timed out",
    )
    if lowered.startswith(safe_prefixes):
        return message
    error_code = network_error_code(message)
    if error_code:
        return f"the proxy or browser connection failed ({error_code})"
    if any(
        token in lowered
        for token in (
            "proxy",
            "tunnel",
            "err_socks",
            "err_connection",
            "response_code",
        )
    ):
        return "the proxy or browser connection failed"
    return "the browser login attempt failed"


def _describe_response(response: Any) -> str:
    mitigation = response.headers.get("cf-mitigated")
    suffix = f" (Cloudflare {mitigation})" if mitigation else ""
    return f"HTTP {response.status}{suffix}"


def _safe_excerpt(body: str, secrets: Sequence[str]) -> str:
    """Reduce a response body to short visible text that is safe in public logs."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>|<[^>]*>", " ", body)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    text = re.sub(
        r"\S+@\S+"  # email addresses
        r"|\b\d{1,3}(?:\.\d{1,3}){3}\b"  # IPv4 addresses
        r"|(?<![\w:])(?:[0-9a-fA-F]{0,4}:){3,7}[0-9a-fA-F]{0,4}"  # IPv6 addresses
        r"|[\w-]{24,}",  # tokens
        "[redacted]",
        text,
    )
    return " ".join(text.split())[:200]


class LoginDiagnostics:
    """Summarize a failed login without credentials, cookies, or proxy details."""

    def __init__(self, page: Any, secrets: Sequence[str] = ()) -> None:
        self._page = page
        self._secrets = secrets
        self._rejected_sign_in: Any = None
        self._document = "no response"
        self._sign_in_requests: list[str] = []
        page.on("response", self._record_response)
        page.on("requestfailed", self._record_failure)

    @staticmethod
    def _is_sign_in(request: Any) -> bool:
        url = urlsplit(request.url)
        return (
            request.method == "POST"
            and url.hostname == urlsplit(LEETCODE_URL).hostname
            and url.path.startswith("/accounts/")
        )

    def _record_response(self, response: Any) -> None:
        request = response.request
        if self._is_sign_in(request):
            self._sign_in_requests.append(_describe_response(response))
            if response.status >= 400:
                self._rejected_sign_in = response
        elif (
            request.is_navigation_request()
            and request.frame == self._page.main_frame
        ):
            self._document = _describe_response(response)

    def _record_failure(self, request: Any) -> None:
        if self._is_sign_in(request):
            code = network_error_code(str(request.failure))
            self._sign_in_requests.append(code or "request failed")

    def _challenge_is_present(self) -> bool:
        return any(
            urlsplit(frame.url).hostname == CLOUDFLARE_CHALLENGE_HOST
            for frame in self._page.frames
        )

    def _webgl_renderer(self) -> str:
        return str(self._page.evaluate(WEBGL_RENDERER_SCRIPT))

    def _rejection(self) -> str:
        if self._rejected_sign_in is None:
            return "none"
        return repr(_safe_excerpt(self._rejected_sign_in.text(), self._secrets))

    def summary(self) -> str:
        def inspect(check: Callable[[], Any]) -> Any:
            try:
                return check()
            except Exception:
                return "unknown"

        title = " ".join(str(inspect(self._page.title)).split())[:80]
        return (
            f"Login diagnostics: title={title!r}, page={self._document}, "
            f"Cloudflare widget={inspect(self._challenge_is_present)}, "
            "Cloudflare token="
            f"{inspect(lambda: bool(_turnstile_response(self._page)))}, "
            f"sign-in requests={', '.join(self._sign_in_requests) or 'none'}, "
            f"rejection={inspect(self._rejection)}, "
            f"WebGL={inspect(self._webgl_renderer)}"
        )


def authenticate_candidate(playwright: Any, settings: Settings) -> str:
    from patchright.sync_api import Error as BrowserError

    context = launch_browser_context(playwright, settings)
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.set_default_timeout(30_000)
        diagnostics = LoginDiagnostics(
            page, secrets=(settings.username, settings.password)
        )
        try:
            try:
                login(page, settings)
                return extract_leetcode_session(context.cookies([LEETCODE_URL]))
            except Exception:
                print(diagnostics.summary(), file=sys.stderr)
                raise
        except BrowserError as exc:
            detail = str(exc).strip().lower()
            if "target page, context or browser has been closed" in detail:
                message = "The Chrome window was closed before the crawler finished."
            else:
                # The raw browser error can contain proxy details, so only the
                # Chromium error code is safe to report.
                error_code = network_error_code(str(exc))
                suffix = f" ({error_code})" if error_code else ""
                message = f"Browser operation failed during LeetCode login{suffix}."
            raise CrawlerError(message) from exc
    finally:
        try:
            context.close()
        except Exception:
            pass


def take_last_login_profile(settings: Settings) -> str:
    """Read and remove the marker, so that it never outlives a failed login."""
    marker = settings.browser_profile_path / LAST_LOGIN_PROFILE_FILE
    try:
        name = marker.read_text(encoding="utf-8").strip()
        marker.unlink()
    except (OSError, UnicodeError):
        return ""
    return name


def save_last_login_profile(settings: Settings, selected: Settings) -> None:
    marker = settings.browser_profile_path / LAST_LOGIN_PROFILE_FILE
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(selected.browser_profile_path.name, encoding="utf-8")
    except OSError as exc:
        print(
            f"Could not remember the signed-in proxy: {exc.strerror}",
            file=sys.stderr,
        )


def authenticate_with_proxies(
    playwright: Any,
    settings: Settings,
    validate_candidate: Callable[[str, Settings], None] | None = None,
) -> tuple[str, Settings]:
    candidates: tuple[ProxySettings | None, ...] = (
        settings.proxy_candidates if settings.proxy_candidates else (None,)
    )
    rounds = (
        PROXY_LOGIN_ROUNDS
        if settings.proxy_candidates and not settings.manual_login
        else 1
    )
    rejected_profiles: set[Path] = set()
    numbered_candidates = list(enumerate(candidates, start=1))
    if settings.proxy_candidates:
        # Reuse a saved session before other proxies attempt a new login.
        last_profile = take_last_login_profile(settings)
        numbered_candidates.sort(
            key=lambda candidate: settings_for_proxy(
                settings, candidate[1]
            ).browser_profile_path.name
            != last_profile
        )

    for round_number in range(1, rounds + 1):
        for candidate_number, proxy in numbered_candidates:
            candidate_settings = settings_for_proxy(settings, proxy)
            if candidate_settings.browser_profile_path in rejected_profiles:
                candidate_settings = replace(
                    candidate_settings, force_session_refresh=True
                )
            if settings.proxy_candidates:
                print(
                    f"Login round {round_number}/{rounds}, "
                    f"proxy {candidate_number}/{len(candidates)}."
                )
            try:
                session_cookie = authenticate_candidate(
                    playwright, candidate_settings
                )
            except CredentialError:
                raise
            except CrawlerError as exc:
                if not settings.proxy_candidates:
                    raise
                print(
                    f"Login round {round_number}/{rounds}, proxy "
                    f"{candidate_number}/{len(candidates)} failed: "
                    f"{safe_login_failure(exc)}",
                    file=sys.stderr,
                )
                continue

            if validate_candidate is not None:
                try:
                    validate_candidate(session_cookie, candidate_settings)
                except CrawlerError:
                    if not settings.proxy_candidates:
                        raise
                    rejected_profiles.add(
                        candidate_settings.browser_profile_path
                    )
                    print(
                        f"Login round {round_number}/{rounds}, proxy "
                        f"{candidate_number}/{len(candidates)} failed: "
                        "the authenticated API check failed",
                        file=sys.stderr,
                    )
                    continue

            if settings.proxy_candidates:
                save_last_login_profile(settings, candidate_settings)
                print(
                    f"Authenticated with proxy {candidate_number}/"
                    f"{len(candidates)} in round {round_number}/{rounds}."
                )
            return session_cookie, candidate_settings

    raise CrawlerError(
        "LeetCode login failed after "
        f"{rounds} rounds across {len(candidates)} proxy candidates"
    )


def finalize_download(
    config: configparser.ConfigParser,
    settings: Settings,
    checkpoint: int,
    submission_files: Sequence[Path],
    watermark: int,
) -> bool:
    """Commit, optionally push, and advance the checkpoint when it is safe."""
    repository_path = open_submission_repository(
        settings.submissions_path, push_requested=settings.push
    )
    if repository_path is None:
        committed = False
        push_succeeded = not settings.push
    else:
        committed = git_commit(repository_path, submission_files)
        push_succeeded = not settings.push or git_push(
            repository_path, settings.submissions_path
        )

    if watermark > checkpoint:
        if push_succeeded:
            save_checkpoint(config, settings.config_path, watermark)
        else:
            print(
                "The checkpoint was not advanced because the requested Git push "
                "did not succeed.",
                file=sys.stderr,
            )
    return committed


def execute(args: argparse.Namespace) -> None:
    config = load_config(args.config.resolve())
    settings = resolve_settings(args, config)
    checkpoint = get_last_update(config)

    from patchright.sync_api import sync_playwright

    # Patchright removes Playwright's CDP and command-line fingerprint leaks.
    # The persistent Chrome profile is used only to create or refresh the human
    # session. Bulk requests receive only its LEETCODE_SESSION cookie.
    with sync_playwright() as playwright:
        session_cookie, settings = authenticate_with_proxies(
            playwright,
            settings,
            validate_authenticated_api_sync,
        )

    result = asyncio.run(
        run_authenticated(session_cookie, settings, checkpoint, args.check)
    )
    if result is None:
        return

    submission_files, updated_count, watermark = result
    committed = finalize_download(
        config, settings, checkpoint, submission_files, watermark
    )

    noun = "submission" if updated_count == 1 else "submissions"
    print(f"{updated_count} {noun} updated.")
    if committed:
        print("Created a Git commit for the updated submissions.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download the latest accepted LeetCode solution per solved problem."
    )
    parser.add_argument(
        "--config", type=Path, default=DEFAULT_CONFIG_PATH, help="INI config path"
    )
    parser.add_argument(
        "--submissions",
        type=Path,
        default=DEFAULT_SUBMISSIONS_PATH,
        help="directory where solution files are stored",
    )
    parser.add_argument(
        "--browser-profile",
        type=Path,
        default=DEFAULT_BROWSER_PROFILE_PATH,
        help="persistent Chrome profile used only by this crawler",
    )
    browser_mode = parser.add_mutually_exclusive_group()
    browser_mode.add_argument(
        "--headless", action="store_true", dest="headless", default=None
    )
    browser_mode.add_argument(
        "--headed", action="store_false", dest="headless"
    )
    push_mode = parser.add_mutually_exclusive_group()
    push_mode.add_argument("--push", action="store_true", dest="push", default=None)
    push_mode.add_argument("--no-push", action="store_false", dest="push")
    parser.add_argument(
        "--browser-channel",
        default=None,
        help=(
            "Playwright browser channel (for example chrome); use an empty "
            "value for Chromium"
        ),
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=None,
        help=(
            "maximum concurrent solution downloads "
            f"(1-{MAX_CONCURRENT_DOWNLOADS})"
        ),
    )
    parser.add_argument(
        "--login-timeout-seconds",
        type=int,
        default=None,
        help="override the maximum time to wait for LeetCode login (minimum: 10)",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="fail instead of prompting for missing credentials",
    )
    parser.add_argument(
        "--manual-login",
        action="store_true",
        help=(
            "open LeetCode and wait for you to sign in manually; configured "
            "credentials are not read or filled"
        ),
    )
    parser.add_argument(
        "--check",
        nargs="?",
        type=int,
        const=1,
        metavar="COUNT",
        help=(
            "verify login and API access for up to COUNT latest accepted "
            "submissions without writing files, Git commits, or checkpoints "
            "(default: 1)"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.check is not None and args.check < 1:
        parser.error("--check COUNT must be at least 1")
    try:
        execute(args)
    except (CrawlerError, GitOperationError, KeyboardInterrupt) as exc:
        message = "Interrupted" if isinstance(exc, KeyboardInterrupt) else str(exc)
        print(f"Error: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
