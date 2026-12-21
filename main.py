from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import random
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from checker import CheckResult, KolejkaClient, MonitorError
from config import MonitorConfig, QuietHours, load_config
from notifier import (
    NotificationError,
    TelegramNotifier,
    format_error_message,
    format_slots_message,
    format_status_message,
)

logger = logging.getLogger("kolejka_monitor")


@dataclass
class AlertDecision:
    """Action decided by AlertTracker after a check cycle."""

    send_slots: bool = False
    send_error: bool = False
    send_recovery: bool = False


class AlertTracker:
    """Tracks slot availability and error streaks to prevent notification spam."""

    def __init__(
        self,
        repeat_alert_seconds: float,
        consecutive_errors_before_alert: int,
        error_alert_cooldown_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repeat_alert_seconds = repeat_alert_seconds
        self._consecutive_errors_before_alert = consecutive_errors_before_alert
        self._error_alert_cooldown_seconds = error_alert_cooldown_seconds
        self._clock = clock

        self.last_slot_signature: Optional[str] = None
        self.last_slot_alert_at: Optional[float] = None
        self.consecutive_errors: int = 0
        self.last_error_alert_at: Optional[float] = None
        self.error_alert_active: bool = False
        self.last_status_text: str = "Очікування перевірки"

    def on_success(self, result: CheckResult) -> AlertDecision:
        now = self._clock()
        decision = AlertDecision()

        if self.error_alert_active:
            decision.send_recovery = True
            self.error_alert_active = False

        self.consecutive_errors = 0

        if not result.has_slots:
            self.last_slot_signature = None
            self.last_slot_alert_at = None
            return decision

        sig = result.signature
        if sig != self.last_slot_signature:
            decision.send_slots = True
        elif (
            self._repeat_alert_seconds > 0
            and self.last_slot_alert_at is not None
            and (now - self.last_slot_alert_at) >= self._repeat_alert_seconds
        ):
            decision.send_slots = True

        if decision.send_slots:
            self.last_slot_signature = sig
            self.last_slot_alert_at = now

        return decision

    def on_error(self) -> AlertDecision:
        now = self._clock()
        self.consecutive_errors += 1

        if self.consecutive_errors < self._consecutive_errors_before_alert:
            return AlertDecision()

        if self.last_error_alert_at is None or (
            (now - self.last_error_alert_at) >= self._error_alert_cooldown_seconds
        ):
            self.last_error_alert_at = now
            self.error_alert_active = True
            return AlertDecision(send_error=True)

        return AlertDecision()


class StatusReporter:
    """Periodically updates a single Telegram status message in-place."""

    def __init__(
        self,
        notifier: Optional[TelegramNotifier],
        interval_seconds: float,
        state_file: Path,
        timezone_name: str,
        dry_run: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._notifier = notifier
        self._interval_seconds = interval_seconds
        self._state_file = state_file
        self._tz = ZoneInfo(timezone_name)
        self._dry_run = dry_run
        self._clock = clock
        self._message_id: Optional[int] = self._load_message_id()
        self._last_update_at: Optional[float] = None
        self._last_kind: Optional[str] = None

    def _load_message_id(self) -> Optional[int]:
        if not self._state_file.exists():
            return None
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        msg_id = data.get("status_message_id") if isinstance(data, dict) else None
        return msg_id if isinstance(msg_id, int) else None

    def _save_message_id(self, message_id: Optional[int]) -> None:
        if message_id is None:
            return
        try:
            self._state_file.write_text(
                json.dumps({"status_message_id": message_id}),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("Failed to persist status message id: %s", exc)

    def maybe_update(
        self,
        status_text: str,
        next_check_str: Optional[str] = None,
        kind: str = "normal",
        force: bool = False,
    ) -> bool:
        """Update the Telegram status message if due or forced. Returns True if updated."""
        if self._interval_seconds <= 0:
            return False

        now_mono = self._clock()
        kind_changed = self._last_kind is not None and kind != self._last_kind
        is_due = (
            self._last_update_at is None
            or (now_mono - self._last_update_at) >= self._interval_seconds
        )
        if not (force or kind_changed or is_due):
            return False

        timestamp_str = dt.datetime.now(self._tz).strftime("%Y-%m-%d %H:%M:%S")
        html_text = format_status_message(timestamp_str, status_text, next_check_str)

        if self._dry_run or self._notifier is None:
            logger.info("[DRY-RUN] Would upsert status message:\n%s", html_text)
            self._last_update_at = now_mono
            self._last_kind = kind
            return True

        try:
            new_id = self._notifier.upsert_status_message(self._message_id, html_text)
        except NotificationError as exc:
            logger.error("Failed to update Telegram status message: %s", exc)
            return False

        if new_id is not None and new_id != self._message_id:
            self._message_id = new_id
            self._save_message_id(new_id)
        self._last_update_at = now_mono
        self._last_kind = kind
        logger.debug("Telegram status message updated (message_id=%s)", self._message_id)
        return True


def _send_notification(
    notifier: Optional[TelegramNotifier],
    html_text: str,
    dry_run: bool,
) -> None:
    if dry_run or notifier is None:
        logger.info("[DRY-RUN] Would send Telegram message:\n%s", html_text)
        return
    try:
        notifier.send_html(html_text)
    except NotificationError as exc:
        logger.error("Failed to send Telegram notification: %s", exc)


def run_cycle(
    client: KolejkaClient,
    notifier: Optional[TelegramNotifier],
    tracker: AlertTracker,
    config: MonitorConfig,
    dry_run: bool = False,
) -> bool:
    """Execute one check cycle. Returns True if check succeeded, False on error."""
    try:
        result = client.check_dates()
    except MonitorError as exc:
        logger.warning("Check failed: %s", exc)
        decision = tracker.on_error()
        tracker.last_status_text = f"⚠️ Помилка ({tracker.consecutive_errors} поспіль): {exc}"
        if decision.send_error:
            _send_notification(
                notifier,
                format_error_message(
                    str(exc),
                    tracker.consecutive_errors,
                    booking_url=config.booking_url,
                ),
                dry_run=dry_run,
            )
        return False

    if result.has_slots:
        logger.info("SLOTS AVAILABLE: %s", result.available_dates)
        tracker.last_status_text = (
            f"🟢 Знайдено терміни: {', '.join(result.available_dates[:5])}"
        )
    else:
        logger.info(
            "No slots (%s - %s): %s",
            result.period_start or "?",
            result.period_end or "?",
            result.message or "DATES=[]",
        )
        period = (
            f"{result.period_start} — {result.period_end}"
            if result.period_start and result.period_end
            else "період не вказано"
        )
        tracker.last_status_text = f"⏳ Працює, вільних термінів немає ({period})"

    decision = tracker.on_success(result)
    if decision.send_recovery:
        _send_notification(
            notifier,
            "✅ <b>Kolejka Monitor: з'єднання відновлено</b>",
            dry_run=dry_run,
        )
    if decision.send_slots:
        _send_notification(
            notifier,
            format_slots_message(result, config.booking_url),
            dry_run=dry_run,
        )

    return True


def compute_next_delay(
    config: MonitorConfig,
    consecutive_errors: int,
    rng: Callable[[float, float], float] = random.uniform,
) -> float:
    """Compute randomized polling delay with exponential backoff on consecutive errors."""
    base_delay = config.check_interval_seconds + rng(0.0, config.jitter_seconds)
    if consecutive_errors <= 0:
        return base_delay

    exponent = min(consecutive_errors - 1, 5)
    backoff = min(config.error_backoff_max_seconds, base_delay * (2**exponent))
    return backoff + rng(0.0, min(30.0, config.jitter_seconds))


def seconds_until_quiet_ends(now: dt.datetime, quiet_hours: QuietHours) -> Optional[float]:
    """Return remaining seconds in quiet hours if `now` falls inside the window, else None."""
    current_time = now.timetz().replace(tzinfo=None)
    start, end = quiet_hours.start, quiet_hours.end

    if start < end:
        if not (start <= current_time < end):
            return None
        end_dt = now.replace(
            hour=end.hour, minute=end.minute, second=0, microsecond=0
        )
    else:
        if current_time >= start:
            end_dt = (now + dt.timedelta(days=1)).replace(
                hour=end.hour, minute=end.minute, second=0, microsecond=0
            )
        elif current_time < end:
            end_dt = now.replace(
                hour=end.hour, minute=end.minute, second=0, microsecond=0
            )
        else:
            return None

    return max(0.0, (end_dt - now).total_seconds())


def _cookies_mtime(config: MonitorConfig) -> Optional[float]:
    if config.cookies_file and config.cookies_file.exists():
        return config.cookies_file.stat().st_mtime
    return None


def _wait_for_next_check(
    delay_seconds: float,
    stop_check: Callable[[], bool],
    notifier: Optional[TelegramNotifier],
    config: MonitorConfig,
    watch_cookies_mtime: Optional[float] = None,
    client: Optional[KolejkaClient] = None,
) -> str:
    """Wait until delay elapses, returning 'timeout', 'manual', 'cookies', or 'stop'."""
    end_at = time.monotonic() + delay_seconds
    while not stop_check():
        remaining = end_at - time.monotonic()
        if remaining <= 0:
            return "timeout"

        if watch_cookies_mtime is not None and _cookies_mtime(config) != watch_cookies_mtime:
            logger.info("Detected cookies.txt update, retrying immediately.")
            return "cookies"

        if notifier is not None:
            poll_sec = 2 if remaining >= 2.0 else max(0, int(remaining))
            try:
                events = notifier.poll_events(timeout_seconds=poll_sec)
                if events.cookie_text is not None and client is not None:
                    try:
                        count = client.update_cookies(events.cookie_text)
                        notifier.send_html(
                            f"✅ Cookies оновлено ({count} шт.)! Запускаю перевірку...",
                            disable_notification=True,
                        )
                        logger.info("Updated cookies via Telegram message (%d entries).", count)
                        return "cookies"
                    except ValueError as exc:
                        notifier.send_html(
                            f"⚠️ Не вдалося розпізнати cookies: <code>{exc}</code>",
                            disable_notification=True,
                        )
                if events.check_now:
                    logger.info("Manual check requested via Telegram button.")
                    return "manual"
            except NotificationError as exc:
                logger.debug("Telegram update poll failed: %s", exc)
                time.sleep(min(2.0, max(0.0, end_at - time.monotonic())))
            if poll_sec == 0:
                time.sleep(min(0.5, max(0.0, end_at - time.monotonic())))
        else:
            time.sleep(min(0.5, max(0.0, remaining)))

    return "stop"


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Monitor Pomorski Urząd Wojewódzki queue API and notify via Telegram."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single check and exit.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not send Telegram messages; log them instead.",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Send a test message to Telegram and exit.",
    )
    parser.add_argument(
        "--get-chat-id",
        action="store_true",
        help="Wait for /start in Telegram, reply with Chat ID, and print it.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv or sys.argv[1:])
    _setup_logging(args.verbose)

    base_dir = Path(__file__).resolve().parent
    require_telegram = not args.dry_run and not args.get_chat_id

    try:
        config = load_config(base_dir=base_dir, require_telegram=require_telegram)
    except ValueError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    if args.get_chat_id:
        if not config.telegram_bot_token:
            logger.error("TELEGRAM_BOT_TOKEN must be set in .env before running --get-chat-id.")
            return 2
        helper = TelegramNotifier(bot_token=config.telegram_bot_token, chat_id="")
        helper.drain_pending_updates()
        logger.info("Open your bot in Telegram and send /start ...")
        try:
            while True:
                found_id = helper.poll_start_chat_id(timeout_seconds=5)
                if found_id:
                    print(f"TELEGRAM_CHAT_ID={found_id}")
                    return 0
        except KeyboardInterrupt:
            logger.info("Cancelled.")
            return 0
        except NotificationError as exc:
            logger.error("Telegram error: %s", exc)
            return 1

    notifier = (
        None
        if args.dry_run
        else TelegramNotifier(
            bot_token=config.telegram_bot_token,
            chat_id=config.telegram_chat_id,
        )
    )

    if args.test_telegram:
        if notifier is None:
            logger.error("--test-telegram cannot be combined with --dry-run")
            return 2
        try:
            notifier.send_html("✅ <b>Kolejka Monitor</b>: тестове повідомлення працює!")
            logger.info("Test Telegram message sent successfully.")
            return 0
        except NotificationError as exc:
            logger.error("Telegram test failed: %s", exc)
            return 1

    client = KolejkaClient(config)
    tracker = AlertTracker(
        repeat_alert_seconds=config.repeat_alert_seconds,
        consecutive_errors_before_alert=config.consecutive_errors_before_alert,
        error_alert_cooldown_seconds=config.error_alert_cooldown_seconds,
    )

    if args.once:
        ok = run_cycle(client, notifier, tracker, config, dry_run=args.dry_run)
        return 0 if ok else 1

    stop_requested = False

    def _handle_signal(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        logger.info("Received signal %s, shutting down...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    quiet_desc = f"{config.quiet_hours} {config.quiet_timezone}" if config.quiet_hours else "disabled"
    logger.info(
        "Starting Kolejka Monitor (interval=%s..%ss, max error backoff=%ss, quiet hours=%s)",
        config.check_interval_seconds,
        config.check_interval_seconds + config.jitter_seconds,
        config.error_backoff_max_seconds,
        quiet_desc,
    )

    quiet_tz = ZoneInfo(config.quiet_timezone)
    if notifier is not None:
        notifier.drain_pending_updates()
    status_reporter = StatusReporter(
        notifier=notifier,
        interval_seconds=config.status_update_interval_seconds,
        state_file=config.status_state_file,
        timezone_name=config.quiet_timezone,
        dry_run=args.dry_run,
    )

    manual_trigger = False

    while not stop_requested:
        if config.quiet_hours is not None and not manual_trigger:
            now_local = dt.datetime.now(quiet_tz)
            remaining_quiet = seconds_until_quiet_ends(now_local, config.quiet_hours)
            if remaining_quiet is not None:
                wake_jitter = random.uniform(0.0, min(180.0, config.jitter_seconds))
                quiet_sleep = remaining_quiet + wake_jitter
                wake_at_str = (now_local + dt.timedelta(seconds=quiet_sleep)).strftime("%H:%M")
                status_reporter.maybe_update(
                    f"😴 Нічна пауза ({config.quiet_hours} {config.quiet_timezone})",
                    next_check_str=f"~{wake_at_str}",
                    kind="quiet",
                    force=True,
                )
                logger.info(
                    "Quiet hours active (%s %s). Sleeping %.0f min until morning.",
                    config.quiet_hours,
                    config.quiet_timezone,
                    quiet_sleep / 60.0,
                )
                reason = _wait_for_next_check(
                    delay_seconds=quiet_sleep,
                    stop_check=lambda: stop_requested,
                    notifier=notifier,
                    config=config,
                    client=client,
                )
                manual_trigger = reason in ("manual", "cookies")
                continue

        manual_trigger = False

        ok = run_cycle(client, notifier, tracker, config, dry_run=args.dry_run)
        if stop_requested:
            break
        delay = compute_next_delay(config, tracker.consecutive_errors)
        now_local = dt.datetime.now(quiet_tz)
        next_local = now_local + dt.timedelta(seconds=delay)
        if (
            config.quiet_hours is not None
            and seconds_until_quiet_ends(next_local, config.quiet_hours) is not None
        ):
            wake_dt = next_local + dt.timedelta(
                seconds=seconds_until_quiet_ends(next_local, config.quiet_hours) or 0.0
            )
            next_check_str = f"після нічної паузи (~{wake_dt.strftime('%H:%M')})"
        else:
            next_check_str = f"~{next_local.strftime('%H:%M')}"

        status_kind = "slots" if tracker.last_slot_signature is not None else ("ok" if ok else "error")
        status_reporter.maybe_update(
            tracker.last_status_text,
            next_check_str=next_check_str,
            kind=status_kind,
            force=True,
        )

        if tracker.consecutive_errors > 0:
            logger.info(
                "Error backoff active (errors=%d): next check in %.0fs",
                tracker.consecutive_errors,
                delay,
            )
        else:
            logger.info("Next check in %.0fs (%.1f min)", delay, delay / 60.0)

        cookie_mtime_at_sleep = _cookies_mtime(config) if tracker.consecutive_errors > 0 else None
        reason = _wait_for_next_check(
            delay_seconds=delay,
            stop_check=lambda: stop_requested,
            notifier=notifier,
            config=config,
            watch_cookies_mtime=cookie_mtime_at_sleep,
            client=client,
        )
        manual_trigger = reason in ("manual", "cookies")

    logger.info("Monitor stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
