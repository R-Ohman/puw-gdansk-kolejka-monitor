from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests

from config import MonitorConfig, extract_cookie_header, parse_cookie_string

logger = logging.getLogger(__name__)


class MonitorError(Exception):
    """Base error for queue checking failures."""


class CookieExpiredOrBlockedError(MonitorError):
    """Raised when the server rejects or times out, likely due to expired cookies."""


class ApiResponseError(MonitorError):
    """Raised when the API returns an unexpected payload or status."""


@dataclass(frozen=True)
class CheckResult:
    """Parsed result from a single queue API check."""

    available_dates: List[str]
    raw_dates: Any
    message: str
    period_start: Optional[str]
    period_end: Optional[str]

    @property
    def has_slots(self) -> bool:
        return len(self.available_dates) > 0

    @property
    def signature(self) -> str:
        return json.dumps(self.raw_dates, sort_keys=True, ensure_ascii=False)


def _format_date_entry(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("DAY", "day", "DATE", "date", "DATETIME", "datetime", "name", "label"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict) and isinstance(val.get("date"), str):
                return val["date"].strip()
        return json.dumps(entry, ensure_ascii=False)
    return str(entry)


def _extract_period_day(period: Any, bound: str) -> Optional[str]:
    if not isinstance(period, dict):
        return None
    node = period.get(bound)
    if isinstance(node, dict):
        day = node.get("DAY")
        if isinstance(day, str) and day.strip():
            return day.strip()
    return None


def parse_api_response(payload: Any) -> CheckResult:
    """Parse and validate the JSON returned by the kolejka API."""
    if not isinstance(payload, dict):
        raise ApiResponseError(f"Expected JSON object, got {type(payload).__name__}")

    if "DATES" not in payload:
        raise ApiResponseError(f"Response JSON is missing 'DATES' key: {list(payload.keys())}")

    raw_dates = payload["DATES"]
    available_dates: List[str] = []

    if isinstance(raw_dates, list):
        available_dates = [_format_date_entry(item) for item in raw_dates if item is not None]
    elif isinstance(raw_dates, dict):
        for key, value in raw_dates.items():
            if isinstance(value, (list, dict)) and value:
                available_dates.append(f"{key}: {_format_date_entry(value)}")
            elif value:
                available_dates.append(f"{key}: {value}")
            else:
                available_dates.append(str(key))
    elif raw_dates:
        available_dates = [str(raw_dates)]

    msg = payload.get("MSG")
    message = msg.strip() if isinstance(msg, str) else ""

    period = payload.get("PERIOD")
    return CheckResult(
        available_dates=available_dates,
        raw_dates=raw_dates,
        message=message,
        period_start=_extract_period_day(period, "START"),
        period_end=_extract_period_day(period, "END"),
    )


class KolejkaClient:
    """HTTP client that keeps session cookies updated and queries the queue API."""

    def __init__(self, config: MonitorConfig, session: Optional[requests.Session] = None) -> None:
        self._config = config
        self._session = session or requests.Session()
        self._last_cookie_mtime: Optional[float] = None
        self._configure_headers()
        self._load_cookies(force=True)

    def _configure_headers(self) -> None:
        self._session.headers.update(
            {
                "accept": "application/json, text/plain, */*",
                "accept-language": "en-US,en;q=0.9,uk-UA;q=0.8,uk;q=0.7,ru-RU;q=0.6,ru;q=0.5,pl;q=0.4",
                "cache-control": "no-cache",
                "pragma": "no-cache",
                "priority": "u=1, i",
                "referer": self._config.kolejka_referer,
                "sec-ch-ua": '"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Linux"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
                "user-agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
                ),
            }
        )

    def _load_cookies(self, force: bool = False) -> None:
        """Load cookies from cookies_file (reloading on mtime change) or inline_cookies."""
        cookie_text = ""
        cookies_file = self._config.cookies_file

        if cookies_file and cookies_file.exists():
            mtime = cookies_file.stat().st_mtime
            if not force and self._last_cookie_mtime == mtime:
                return
            cookie_text = cookies_file.read_text(encoding="utf-8")
            self._last_cookie_mtime = mtime
            logger.info("Loaded cookies from %s", cookies_file)
        elif force and self._config.inline_cookies:
            cookie_text = self._config.inline_cookies
            logger.info("Loaded cookies from KOLEJKA_COOKIES environment variable")
        else:
            return

        parsed = parse_cookie_string(cookie_text)
        if not parsed:
            logger.warning("Cookie source was present but no valid key=value pairs were parsed.")
            return

        self._apply_parsed_cookies(parsed)

    def _apply_parsed_cookies(self, parsed: Dict[str, str]) -> None:
        self._session.cookies.clear()
        for name, value in parsed.items():
            self._session.cookies.set(name, value, domain=".gdansk.uw.gov.pl", path="/")

    def update_cookies(self, raw_cookie_text: str) -> int:
        """Apply new cookies from text and persist them to cookies_file when configured."""
        cookie_header = extract_cookie_header(raw_cookie_text)
        parsed = parse_cookie_string(cookie_header)
        if not parsed:
            raise ValueError("No valid cookies found in the provided text.")

        self._apply_parsed_cookies(parsed)

        cookies_file = self._config.cookies_file
        if cookies_file is not None:
            cookies_file.write_text(f"{cookie_header}\n", encoding="utf-8")
            self._last_cookie_mtime = cookies_file.stat().st_mtime
            logger.info("Updated cookies in %s (%d entries)", cookies_file, len(parsed))
        else:
            logger.info("Updated in-memory cookies (%d entries)", len(parsed))
        return len(parsed)

    def check_dates(self) -> CheckResult:
        """Query the queue API once and return the parsed CheckResult."""
        self._load_cookies(force=False)

        if not self._session.cookies:
            raise CookieExpiredOrBlockedError(
                "No cookies configured. Add cookies to cookies.txt or KOLEJKA_COOKIES."
            )

        try:
            response = self._session.get(
                self._config.kolejka_url,
                timeout=self._config.request_timeout_seconds,
            )
        except requests.Timeout as exc:
            raise CookieExpiredOrBlockedError(
                "Request timed out (cookies may have expired or server is dropping the connection)."
            ) from exc
        except requests.RequestException as exc:
            raise ApiResponseError(f"Network error while querying queue API: {exc}") from exc

        if response.status_code in (401, 403):
            raise CookieExpiredOrBlockedError(
                f"Server returned HTTP {response.status_code} (cookies expired or access blocked)."
            )

        if response.status_code != 200:
            raise ApiResponseError(f"Unexpected HTTP status {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            snippet = response.text.strip()[:120]
            raise CookieExpiredOrBlockedError(
                f"Expected JSON but received non-JSON response (cookies may have expired): {snippet!r}"
            ) from exc

        return parse_api_response(payload)
