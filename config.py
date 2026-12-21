from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


DEFAULT_URL = "https://kolejka.gdansk.uw.gov.pl/admin/API/date/5/469/pl"
DEFAULT_REFERER = "https://kolejka.gdansk.uw.gov.pl/branch/5"

_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_KNOWN_COOKIE_NAMES = frozenset({"PHPSESSID", "ak_bmsc", "bm_sv", "language"})
_CURL_COOKIE_FLAG_RE = re.compile(
    r"(?:^|\s)(?:-b|--cookie)\s+(['\"])(.*?)\1",
    re.DOTALL,
)
_CURL_COOKIE_HEADER_RE = re.compile(
    r"(?:^|\s)(?:-H|--header)\s+(['\"])cookie\s*:\s*(.*?)\1",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class QuietHours:
    """Daily time window during which no polling requests are sent."""

    start: dt.time
    end: dt.time

    def __str__(self) -> str:
        return f"{self.start.strftime('%H:%M')}-{self.end.strftime('%H:%M')}"


@dataclass(frozen=True)
class MonitorConfig:
    """Runtime configuration for the queue monitor."""

    telegram_bot_token: str
    telegram_chat_id: str
    kolejka_url: str
    kolejka_referer: str
    booking_url: str
    cookies_file: Path | None
    inline_cookies: str
    check_interval_seconds: float
    jitter_seconds: float
    request_timeout_seconds: float
    repeat_alert_seconds: float
    consecutive_errors_before_alert: int
    error_alert_cooldown_seconds: float
    error_backoff_max_seconds: float
    quiet_hours: Optional[QuietHours]
    quiet_timezone: str
    status_update_interval_seconds: float
    status_state_file: Path


def extract_cookie_header(raw_text: str) -> str:
    """Extract a raw Cookie header string from plain cookies or a pasted curl command."""
    lines = [
        line.strip()
        for line in raw_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    cleaned = " ".join(lines).strip()
    if not cleaned:
        return ""

    # Handle backslash or caret line-continuations pasted directly from DevTools.
    normalized = re.sub(r"(?:\\|\^)\s+", " ", cleaned)

    match = _CURL_COOKIE_FLAG_RE.search(normalized)
    if match:
        return match.group(2).strip()

    header_match = _CURL_COOKIE_HEADER_RE.search(normalized)
    if header_match:
        return header_match.group(2).strip()

    if cleaned.lower().startswith("cookie:"):
        return cleaned.split(":", 1)[1].strip()

    return cleaned


def parse_cookie_string(raw_text: str) -> Dict[str, str]:
    """Parse a Cookie header string (or curl command) into a name->value dict."""
    cookie_header = extract_cookie_header(raw_text)
    cookies: Dict[str, str] = {}
    if not cookie_header:
        return cookies

    for part in cookie_header.split(";"):
        item = part.strip()
        if not item or "=" not in item:
            continue
        name, value = item.split("=", 1)
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def is_valid_cookie_payload(raw_text: str) -> bool:
    """Return True if raw_text looks like a Cookie header or curl snippet with cookies."""
    stripped = raw_text.strip()
    if not stripped or stripped.startswith("/"):
        return False

    parsed = parse_cookie_string(stripped)
    if not parsed:
        return False

    for name, value in parsed.items():
        if not _COOKIE_NAME_RE.match(name) or not value or any(ch.isspace() for ch in value):
            return False

    lowered = stripped.lower()
    has_explicit_marker = (
        lowered.startswith("curl ")
        or "cookie:" in lowered
        or "-b " in lowered
        or "--cookie " in lowered
        or ";" in stripped
    )
    if has_explicit_marker:
        return True

    return any(name in _KNOWN_COOKIE_NAMES for name in parsed)


def parse_quiet_hours(raw: str) -> Optional[QuietHours]:
    """Parse a HH:MM-HH:MM window string; empty string disables quiet hours."""
    value = raw.strip()
    if not value:
        return None
    match = re.fullmatch(r"(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})", value)
    if not match:
        raise ValueError(f"Invalid QUIET_HOURS format {raw!r}; expected HH:MM-HH:MM")
    sh, sm, eh, em = (int(part) for part in match.groups())
    try:
        start = dt.time(sh, sm)
        end = dt.time(eh, em)
    except ValueError as exc:
        raise ValueError(f"Invalid QUIET_HOURS time in {raw!r}: {exc}") from exc
    if start == end:
        raise ValueError("QUIET_HOURS start and end times cannot be identical")
    return QuietHours(start=start, end=end)


def _get_float_env(name: str, default: float, minimum: float = 0.0) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid float for {name}: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _get_int_env(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def load_config(base_dir: Path | None = None, require_telegram: bool = True) -> MonitorConfig:
    """Load configuration from .env and environment variables."""
    root = base_dir or Path.cwd()
    env_path = root / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if require_telegram and (not token or not chat_id):
        raise ValueError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env or environment "
            "(run 'python3 main.py --get-chat-id' after setting TELEGRAM_BOT_TOKEN to get your Chat ID)."
        )

    cookies_file_raw = os.getenv("COOKIES_FILE", "cookies.txt").strip()
    cookies_file: Path | None = None
    if cookies_file_raw:
        candidate = Path(cookies_file_raw)
        cookies_file = candidate if candidate.is_absolute() else (root / candidate)

    quiet_hours_raw = os.getenv("QUIET_HOURS", "01:00-06:00")
    quiet_tz = os.getenv("QUIET_TIMEZONE", "Europe/Warsaw").strip() or "Europe/Warsaw"
    try:
        ZoneInfo(quiet_tz)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Invalid QUIET_TIMEZONE: {quiet_tz!r}") from exc

    status_state_raw = os.getenv("STATUS_STATE_FILE", ".status_state.json").strip() or ".status_state.json"
    status_state_candidate = Path(status_state_raw)
    status_state_file = (
        status_state_candidate
        if status_state_candidate.is_absolute()
        else (root / status_state_candidate)
    )

    return MonitorConfig(
        telegram_bot_token=token,
        telegram_chat_id=chat_id,
        kolejka_url=os.getenv("KOLEJKA_URL", DEFAULT_URL).strip() or DEFAULT_URL,
        kolejka_referer=os.getenv("KOLEJKA_REFERER", DEFAULT_REFERER).strip() or DEFAULT_REFERER,
        booking_url=os.getenv("BOOKING_URL", DEFAULT_REFERER).strip() or DEFAULT_REFERER,
        cookies_file=cookies_file,
        inline_cookies=os.getenv("KOLEJKA_COOKIES", "").strip(),
        check_interval_seconds=_get_float_env("CHECK_INTERVAL_SECONDS", 600.0, minimum=5.0),
        jitter_seconds=_get_float_env("JITTER_SECONDS", 300.0, minimum=0.0),
        request_timeout_seconds=_get_float_env("REQUEST_TIMEOUT_SECONDS", 15.0, minimum=1.0),
        repeat_alert_seconds=_get_float_env("REPEAT_ALERT_SECONDS", 900.0, minimum=0.0),
        consecutive_errors_before_alert=_get_int_env(
            "CONSECUTIVE_ERRORS_BEFORE_ALERT", 3, minimum=1
        ),
        error_alert_cooldown_seconds=_get_float_env(
            "ERROR_ALERT_COOLDOWN_SECONDS", 3600.0, minimum=0.0
        ),
        error_backoff_max_seconds=_get_float_env(
            "ERROR_BACKOFF_MAX_SECONDS", 1800.0, minimum=10.0
        ),
        quiet_hours=parse_quiet_hours(quiet_hours_raw),
        quiet_timezone=quiet_tz,
        status_update_interval_seconds=_get_float_env(
            "STATUS_UPDATE_INTERVAL_SECONDS", 60.0, minimum=0.0
        ),
        status_state_file=status_state_file,
    )
