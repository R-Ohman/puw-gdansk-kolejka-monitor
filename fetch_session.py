from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv


def fetch_phpsessid(
    site_url: str,
    timeout_seconds: float = 15.0,
    session: Optional[requests.Session] = None,
) -> str:
    """Send a standard HTTP GET request to site_url and return the PHPSESSID cookie."""
    client = session or requests.Session()
    response = client.get(site_url, timeout=timeout_seconds)
    response.raise_for_status()

    phpsessid = client.cookies.get("PHPSESSID") or response.cookies.get("PHPSESSID")
    if not phpsessid:
        raise ValueError(f"PHPSESSID cookie was not returned by {site_url}")
    return phpsessid


def save_phpsessid(cookies_path: Path, phpsessid: str) -> None:
    """Write PHPSESSID=<value> to cookies_path."""
    cookies_path.write_text(f"PHPSESSID={phpsessid}\n", encoding="utf-8")


def main(base_dir: Optional[Path] = None) -> int:
    root = base_dir or Path(__file__).resolve().parent
    env_path = root / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)

    site_url = os.getenv("SITE_URL", "").strip()
    if not site_url:
        print("Error: SITE_URL is not set in .env or environment.", file=sys.stderr)
        return 2

    cookies_file_raw = os.getenv("COOKIES_FILE", "cookies.txt").strip() or "cookies.txt"
    candidate = Path(cookies_file_raw)
    cookies_path = candidate if candidate.is_absolute() else (root / candidate)

    try:
        timeout = float(os.getenv("REQUEST_TIMEOUT_SECONDS", "15").strip() or "15")
    except ValueError:
        timeout = 15.0

    try:
        phpsessid = fetch_phpsessid(site_url, timeout_seconds=timeout)
    except (requests.RequestException, ValueError) as exc:
        print(f"Error fetching PHPSESSID: {exc}", file=sys.stderr)
        return 1

    save_phpsessid(cookies_path, phpsessid)
    print(f"Saved PHPSESSID to {cookies_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
