# PUW Gdańsk Kolejka Monitor

A Python script that periodically checks the Pomorski Urząd Wojewódzki w Gdańsku appointment queue API and sends Telegram notifications when available dates (`DATES`) appear.

Official reservation website: https://kolejka.gdansk.uw.gov.pl/branch/5

## Features

- Telegram alerts when appointment slots become available, including a direct link to the reservation page
- Single in-place Telegram status message edited after each check (no chat spam), with a **Check now** inline button to trigger an immediate check and reset the timer
- Randomized polling interval (10–15 min by default), overnight quiet hours (`01:00–06:00` `Europe/Warsaw`), and exponential backoff on consecutive errors
- Automatic reload of `cookies.txt` on file change without restarting the process

## Setup

```bash
git clone https://github.com/R-Ohman/puw-gdansk-kolejka-monitor.git
cd puw-gdansk-kolejka-monitor
cp .env.example .env
cp cookies.txt.example cookies.txt
```

Create a virtual environment and install dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

On Windows, activate with `.venv\Scripts\activate`.

## Telegram Bot Configuration

1. Open [@BotFather](https://t.me/BotFather) in Telegram, run `/newbot`, and copy the **Bot Token**.
2. Add `TELEGRAM_BOT_TOKEN` to `.env`, then get your **Chat ID**:
   - Run `python3 main.py --get-chat-id`, open your bot in Telegram, and send `/start` — the bot will reply with your Chat ID and print it in the terminal.
   - *(While the monitor is running, sending `/start` to the bot also replies with your Chat ID.)*
3. Add `TELEGRAM_CHAT_ID` to `.env`:
   ```env
   TELEGRAM_BOT_TOKEN=123456789:ABCdef...
   TELEGRAM_CHAT_ID=123456789
   ```
4. Verify delivery:
   ```bash
   python3 main.py --test-telegram
   ```

## Cookies Setup & Refresh

The API requires active browser session cookies (`PHPSESSID`, `ak_bmsc`, `bm_sv`).

1. Open https://kolejka.gdansk.uw.gov.pl/branch/5 in your browser.
2. Open DevTools (`F12`) → **Network** → filter by **Fetch/XHR**.
3. Select the service/category on the page (or reload) until a request to `/admin/API/date/...` appears (e.g. `https://kolejka.gdansk.uw.gov.pl/admin/API/date/5/469/pl`).
4. Right-click that request → **Copy → Copy as cURL (bash)** (or copy the `Cookie` header value).
5. Either paste it into `cookies.txt` (before starting) or send it directly to the bot in Telegram once running. Both raw `Cookie` strings and full `curl` commands are supported.

To monitor a different branch or service, replace `KOLEJKA_URL`, `KOLEJKA_REFERER`, and `BOOKING_URL` in `.env` with the matching URLs from DevTools.

Because the session/Akamai cookies expire roughly every **1.5–2 hours**, the server will eventually respond with timeouts or HTTP 403. After `CONSECUTIVE_ERRORS_BEFORE_ALERT` failures in a row (3 by default), the bot alerts you in Telegram with a link to https://kolejka.gdansk.uw.gov.pl/branch/5. Refresh the page in your browser, copy fresh cookies (`Copy as cURL` or `Cookie` header), and **send them straight to the bot in Telegram** — it will update `cookies.txt` and run a check immediately. Updating `cookies.txt` directly on disk also remains supported as a fallback.

## Usage

Single dry-run check (no Telegram messages):

```bash
python3 main.py --once --dry-run
```

Single check with Telegram alerts:

```bash
python3 main.py --once
```

Continuous monitoring:

```bash
python3 main.py
```

## Configuration (`.env`)

| Variable | Default | Description |
|---|---|---|
| `CHECK_INTERVAL_SECONDS` | `600` | Base delay between checks (seconds) |
| `JITTER_SECONDS` | `300` | Random extra delay `0..N` seconds |
| `QUIET_HOURS` | `01:00-06:00` | Daily pause window (`HH:MM-HH:MM`, empty to disable) |
| `QUIET_TIMEZONE` | `Europe/Warsaw` | Timezone for quiet hours and status timestamps |
| `ERROR_BACKOFF_MAX_SECONDS` | `1800` | Maximum retry delay during error streaks (seconds) |
| `REPEAT_ALERT_SECONDS` | `900` | Repeat reminder interval while the same dates remain open |
| `CONSECUTIVE_ERRORS_BEFORE_ALERT` | `3` | Consecutive errors before sending a Telegram warning |
| `ERROR_ALERT_COOLDOWN_SECONDS` | `3600` | Minimum interval between error warnings (seconds) |
| `STATUS_UPDATE_INTERVAL_SECONDS` | `60` | Set to `0` to disable the in-place Telegram status message |

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Disclaimer

This project is not intended to bypass the website's reservation system, access controls, or anti-bot protections. It does not perform automated booking and only checks slot availability using your own browser session cookies. You must complete any reservation manually on the official website (https://kolejka.gdansk.uw.gov.pl/branch/5). Use this software entirely at your own risk.
