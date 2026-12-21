from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import requests

from checker import (
    ApiResponseError,
    CheckResult,
    CookieExpiredOrBlockedError,
    KolejkaClient,
    parse_api_response,
)
from config import (
    MonitorConfig,
    QuietHours,
    extract_cookie_header,
    is_valid_cookie_payload,
    parse_cookie_string,
    parse_quiet_hours,
)
from fetch_session import fetch_phpsessid, save_phpsessid
from main import (
    AlertTracker,
    StatusReporter,
    _wait_for_next_check,
    compute_next_delay,
    run_cycle,
    seconds_until_quiet_ends,
)
from notifier import (
    CHECK_NOW_CALLBACK,
    STATUS_REPLY_MARKUP,
    NotificationError,
    TelegramEvents,
    TelegramNotifier,
    format_error_message,
    format_slots_message,
    format_status_message,
)


def make_config(cookies_file: Path | None = None, inline_cookies: str = "") -> MonitorConfig:
    return MonitorConfig(
        telegram_bot_token="123:ABC",
        telegram_chat_id="999",
        kolejka_url="https://kolejka.gdansk.uw.gov.pl/admin/API/date/5/469/pl",
        kolejka_referer="https://kolejka.gdansk.uw.gov.pl/branch/5",
        booking_url="https://kolejka.gdansk.uw.gov.pl/branch/5",
        cookies_file=cookies_file,
        inline_cookies=inline_cookies,
        check_interval_seconds=30.0,
        jitter_seconds=5.0,
        request_timeout_seconds=15.0,
        repeat_alert_seconds=600.0,
        consecutive_errors_before_alert=3,
        error_alert_cooldown_seconds=3600.0,
        error_backoff_max_seconds=900.0,
        quiet_hours=QuietHours(dt.time(1, 0), dt.time(6, 0)),
        quiet_timezone="Europe/Warsaw",
        status_update_interval_seconds=1800.0,
        status_state_file=Path("/tmp/kolejka-test-status.json"),
    )


class TestCookieParsing(unittest.TestCase):
    def test_plain_cookie_string_preserves_equals_in_values(self) -> None:
        raw = "# comment\nPHPSESSID=abc123; language=0; ak_bmsc=foo==bar~1"
        parsed = parse_cookie_string(raw)
        self.assertEqual(
            parsed,
            {
                "PHPSESSID": "abc123",
                "language": "0",
                "ak_bmsc": "foo==bar~1",
            },
        )

    def test_extracts_cookies_from_multiline_curl(self) -> None:
        curl_text = (
            "curl --url 'https://kolejka.gdansk.uw.gov.pl/admin/API/date/5/469/pl' \\\n"
            "  -H 'accept: application/json' \\\n"
            "  -b 'PHPSESSID=xyz; language=0; bm_sv=val==' \\\n"
            "  -H 'pragma: no-cache'"
        )
        self.assertEqual(extract_cookie_header(curl_text), "PHPSESSID=xyz; language=0; bm_sv=val==")
        self.assertEqual(
            parse_cookie_string(curl_text),
            {"PHPSESSID": "xyz", "language": "0", "bm_sv": "val=="},
        )

    def test_extracts_cookie_header_flag(self) -> None:
        curl_text = "curl 'https://example.com' -H 'Cookie: a=1; b=2'"
        self.assertEqual(parse_cookie_string(curl_text), {"a": "1", "b": "2"})


class TestApiParsing(unittest.TestCase):
    def test_empty_dates_payload(self) -> None:
        payload = {
            "PERIOD": {
                "START": {"DAY": "2026-12-18"},
                "END": {"DAY": "2026-12-31"},
            },
            "MSG": "Brak dostępnych terminów.",
            "MSG_FULL": "",
            "DATES": [],
        }
        result = parse_api_response(payload)
        self.assertFalse(result.has_slots)
        self.assertEqual(result.available_dates, [])
        self.assertEqual(result.period_start, "2026-12-18")
        self.assertEqual(result.period_end, "2026-12-31")
        self.assertEqual(result.message, "Brak dostępnych terminów.")

    def test_list_of_date_strings_and_dicts(self) -> None:
        payload = {
            "MSG": "",
            "DATES": ["2026-12-20", {"DAY": "2026-12-21"}, {"date": "2026-12-22"}],
        }
        result = parse_api_response(payload)
        self.assertTrue(result.has_slots)
        self.assertEqual(result.available_dates, ["2026-12-20", "2026-12-21", "2026-12-22"])

    def test_dict_dates(self) -> None:
        payload = {"DATES": {"2026-12-20": "10:00"}}
        result = parse_api_response(payload)
        self.assertTrue(result.has_slots)
        self.assertEqual(result.available_dates, ["2026-12-20: 10:00"])

    def test_missing_dates_raises(self) -> None:
        with self.assertRaises(ApiResponseError):
            parse_api_response({"MSG": "oops"})


class TestAlertTracker(unittest.TestCase):
    def test_slot_deduplication_and_repeat_cooldown(self) -> None:
        now = 100.0
        tracker = AlertTracker(
            repeat_alert_seconds=300.0,
            consecutive_errors_before_alert=3,
            error_alert_cooldown_seconds=1800.0,
            clock=lambda: now,
        )

        empty = CheckResult([], [], "Brak", None, None)
        slots = CheckResult(["2026-12-20"], ["2026-12-20"], "", None, None)
        more_slots = CheckResult(
            ["2026-12-20", "2026-12-21"], ["2026-12-20", "2026-12-21"], "", None, None
        )

        self.assertFalse(tracker.on_success(empty).send_slots)
        self.assertTrue(tracker.on_success(slots).send_slots)

        now = 200.0
        self.assertFalse(tracker.on_success(slots).send_slots)

        now = 400.0  # 300s after first alert at t=100
        self.assertTrue(tracker.on_success(slots).send_slots)

        now = 410.0  # signature changed
        self.assertTrue(tracker.on_success(more_slots).send_slots)

        # Disappeared then reappeared -> immediate alert
        now = 420.0
        self.assertFalse(tracker.on_success(empty).send_slots)
        now = 430.0
        self.assertTrue(tracker.on_success(more_slots).send_slots)

    def test_error_streak_and_recovery(self) -> None:
        now = 10.0
        tracker = AlertTracker(
            repeat_alert_seconds=300.0,
            consecutive_errors_before_alert=3,
            error_alert_cooldown_seconds=1000.0,
            clock=lambda: now,
        )

        self.assertFalse(tracker.on_error().send_error)
        self.assertFalse(tracker.on_error().send_error)
        self.assertTrue(tracker.on_error().send_error)

        now = 500.0
        self.assertFalse(tracker.on_error().send_error)

        now = 1020.0
        self.assertTrue(tracker.on_error().send_error)

        empty = CheckResult([], [], "Brak", None, None)
        decision = tracker.on_success(empty)
        self.assertTrue(decision.send_recovery)
        self.assertFalse(decision.send_slots)
        self.assertEqual(tracker.consecutive_errors, 0)


class TestKolejkaClient(unittest.TestCase):
    def test_reloads_cookies_file_and_detects_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.txt"
            cookie_path.write_text("PHPSESSID=first", encoding="utf-8")

            session = requests.Session()
            resp_ok = MagicMock()
            resp_ok.status_code = 200
            resp_ok.json.return_value = {"DATES": ["2026-12-22"], "MSG": ""}

            resp_403 = MagicMock()
            resp_403.status_code = 403

            session.get = MagicMock(side_effect=[resp_ok, resp_403])

            client = KolejkaClient(make_config(cookies_file=cookie_path), session=session)
            res = client.check_dates()
            self.assertEqual(res.available_dates, ["2026-12-22"])
            self.assertEqual(session.cookies.get("PHPSESSID"), "first")

            # Update cookies file with a newer mtime
            cookie_path.write_text("PHPSESSID=second", encoding="utf-8")
            stat = cookie_path.stat()
            os.utime(cookie_path, (stat.st_atime + 5, stat.st_mtime + 5))

            with self.assertRaises(CookieExpiredOrBlockedError):
                client.check_dates()
            self.assertEqual(session.cookies.get("PHPSESSID"), "second")

    def test_non_json_raises_cookie_expired(self) -> None:
        session = requests.Session()
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "<html>Access Denied</html>"
        resp.json.side_effect = ValueError("No JSON")
        session.get = MagicMock(return_value=resp)

        client = KolejkaClient(make_config(inline_cookies="PHPSESSID=abc"), session=session)
        with self.assertRaises(CookieExpiredOrBlockedError):
            client.check_dates()


class TestNotifierAndRunCycle(unittest.TestCase):
    def test_formatting_escapes_html(self) -> None:
        res = CheckResult(["2026-12-20 <AM>"], ["2026-12-20 <AM>"], "Ok & ready", "2026-12-18", "2026-12-31")
        msg = format_slots_message(res, "https://kolejka.gdansk.uw.gov.pl/branch/5")
        self.assertIn("2026-12-20 &lt;AM&gt;", msg)
        self.assertIn("Ok &amp; ready", msg)

        err = format_error_message("bad <tag>", 3)
        self.assertIn("bad &lt;tag&gt;", err)

    def test_telegram_notifier_checks_ok_flag(self) -> None:
        session = requests.Session()
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {"ok": False, "description": "Bad Request"}
        session.post = MagicMock(return_value=resp)

        notifier = TelegramNotifier("tok", "123", session=session)
        with self.assertRaises(NotificationError):
            notifier.send_html("hi")

    def test_run_cycle_sends_alert_when_slots_found(self) -> None:
        client = MagicMock()
        client.check_dates.return_value = CheckResult(["2026-12-20"], ["2026-12-20"], "", None, None)
        notifier = MagicMock()
        tracker = AlertTracker(300.0, 3, 1800.0)

        ok = run_cycle(client, notifier, tracker, make_config(), dry_run=False)
        self.assertTrue(ok)
        notifier.send_html.assert_called_once()

    def test_compute_next_delay_with_jitter_and_backoff(self) -> None:
        cfg = make_config()
        # With rng returning midpoint (0.5 * high)
        mid_rng = lambda low, high: (low + high) / 2.0
        self.assertEqual(compute_next_delay(cfg, 0, rng=mid_rng), 30.0 + 2.5)
        self.assertEqual(compute_next_delay(cfg, 1, rng=mid_rng), 32.5 + 2.5)
        self.assertEqual(compute_next_delay(cfg, 2, rng=mid_rng), 65.0 + 2.5)
        # Capped at error_backoff_max_seconds (900) + backoff jitter
        self.assertEqual(compute_next_delay(cfg, 10, rng=mid_rng), 900.0 + 2.5)

    def test_quiet_hours_parsing_and_sleep_calculation(self) -> None:
        self.assertIsNone(parse_quiet_hours(""))
        qh = parse_quiet_hours("01:00-06:00")
        self.assertEqual(qh, QuietHours(dt.time(1, 0), dt.time(6, 0)))

        tz = ZoneInfo("Europe/Warsaw")
        inside = dt.datetime(2026, 12, 18, 2, 30, 0, tzinfo=tz)
        outside = dt.datetime(2026, 12, 18, 12, 0, 0, tzinfo=tz)
        self.assertEqual(seconds_until_quiet_ends(inside, qh), 3.5 * 3600)
        self.assertIsNone(seconds_until_quiet_ends(outside, qh))

        # Overnight window e.g. 23:00-06:00
        overnight = parse_quiet_hours("23:00-06:00")
        assert overnight is not None
        late = dt.datetime(2026, 12, 18, 23, 30, 0, tzinfo=tz)
        self.assertEqual(seconds_until_quiet_ends(late, overnight), 6.5 * 3600)

    def test_upsert_status_message_edits_and_falls_back_when_deleted(self) -> None:
        session = requests.Session()

        resp_send = MagicMock()
        resp_send.status_code = 200
        resp_send.json.return_value = {"ok": True, "result": {"message_id": 42}}

        resp_edit_ok = MagicMock()
        resp_edit_ok.status_code = 200
        resp_edit_ok.json.return_value = {"ok": True, "result": {"message_id": 42}}

        resp_not_modified = MagicMock()
        resp_not_modified.status_code = 400
        resp_not_modified.json.return_value = {
            "ok": False,
            "description": "Bad Request: message is not modified",
        }

        resp_deleted = MagicMock()
        resp_deleted.status_code = 400
        resp_deleted.json.return_value = {
            "ok": False,
            "description": "Bad Request: message to edit not found",
        }

        resp_resend = MagicMock()
        resp_resend.status_code = 200
        resp_resend.json.return_value = {"ok": True, "result": {"message_id": 99}}

        session.post = MagicMock(
            side_effect=[resp_send, resp_edit_ok, resp_not_modified, resp_deleted, resp_resend]
        )

        notifier = TelegramNotifier("tok", "123", session=session)
        msg_id = notifier.upsert_status_message(None, "first")
        self.assertEqual(msg_id, 42)
        self.assertEqual(notifier.upsert_status_message(msg_id, "second"), 42)
        self.assertEqual(notifier.upsert_status_message(msg_id, "second"), 42)
        self.assertEqual(notifier.upsert_status_message(msg_id, "third"), 99)

    def test_status_reporter_persists_id_and_respects_interval(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / ".status_state.json"
            notifier = MagicMock()
            notifier.upsert_status_message.side_effect = [101, 101, 101]

            now = 100.0
            reporter = StatusReporter(
                notifier=notifier,
                interval_seconds=1800.0,
                state_file=state_file,
                timezone_name="Europe/Warsaw",
                clock=lambda: now,
            )

            self.assertTrue(reporter.maybe_update("Працює", "~20:00", kind="ok"))
            self.assertTrue(state_file.exists())

            now = 500.0  # Before 1800s interval
            self.assertFalse(reporter.maybe_update("Працює", "~20:15", kind="ok"))

            # Kind changed -> updates immediately
            self.assertTrue(reporter.maybe_update("Нічна пауза", "~06:00", kind="quiet"))

            # Re-instantiate from persisted state_file
            reporter2 = StatusReporter(
                notifier=notifier,
                interval_seconds=1800.0,
                state_file=state_file,
                timezone_name="Europe/Warsaw",
                clock=lambda: now,
            )
            self.assertTrue(reporter2.maybe_update("Працює знову", "~06:15", kind="ok"))
            # Last call should pass persisted message_id=101
            self.assertEqual(notifier.upsert_status_message.call_args_list[-1].args[0], 101)

    def test_format_status_message(self) -> None:
        text = format_status_message("2026-12-17 19:45:00", "Немає <термінів>", "~20:00")
        self.assertIn("Статус на <code>2026-12-17 19:45:00</code>: Немає &lt;термінів&gt;", text)
        self.assertIn("Наступна перевірка: <code>~20:00</code>", text)

    def test_poll_check_now_trigger_filters_chat_and_answers_callback(self) -> None:
        session = requests.Session()

        resp_updates = MagicMock()
        resp_updates.status_code = 200
        resp_updates.json.return_value = {
            "ok": True,
            "result": [
                {
                    "update_id": 10,
                    "callback_query": {
                        "id": "cq_other",
                        "data": CHECK_NOW_CALLBACK,
                        "message": {"chat": {"id": 888}},
                    },
                },
                {
                    "update_id": 11,
                    "callback_query": {
                        "id": "cq_mine",
                        "data": CHECK_NOW_CALLBACK,
                        "message": {"chat": {"id": 999}},
                    },
                },
            ],
        }

        resp_answer = MagicMock()
        resp_answer.status_code = 200
        resp_answer.json.return_value = {"ok": True, "result": True}

        session.post = MagicMock(side_effect=[resp_updates, resp_answer])

        notifier = TelegramNotifier("tok", "999", session=session)
        self.assertTrue(notifier.poll_check_now_trigger(timeout_seconds=1))
        self.assertEqual(notifier._update_offset, 12)
        self.assertEqual(session.post.call_count, 2)
        self.assertIn("answerCallbackQuery", session.post.call_args_list[1].args[0])

    def test_wait_for_next_check_wakes_on_manual_button(self) -> None:
        notifier = MagicMock()
        notifier.poll_events.return_value = TelegramEvents(check_now=True)

        reason = _wait_for_next_check(
            delay_seconds=600.0,
            stop_check=lambda: False,
            notifier=notifier,
            config=make_config(),
        )
        self.assertEqual(reason, "manual")
        notifier.poll_events.assert_called_once()

    def test_wait_for_next_check_updates_cookies_from_telegram(self) -> None:
        notifier = MagicMock()
        notifier.poll_events.return_value = TelegramEvents(cookie_text="PHPSESSID=new1; bm_sv=v2")
        client = MagicMock()
        client.update_cookies.return_value = 2

        reason = _wait_for_next_check(
            delay_seconds=600.0,
            stop_check=lambda: False,
            notifier=notifier,
            config=make_config(),
            client=client,
        )
        self.assertEqual(reason, "cookies")
        client.update_cookies.assert_called_once_with("PHPSESSID=new1; bm_sv=v2")
        notifier.send_html.assert_called_once()

    def test_cookie_payload_validation_and_client_update(self) -> None:
        self.assertTrue(is_valid_cookie_payload("PHPSESSID=abc; bm_sv=xyz"))
        self.assertTrue(is_valid_cookie_payload("curl 'https://x' -b 'PHPSESSID=abc'"))
        self.assertTrue(is_valid_cookie_payload("PHPSESSID=abc"))
        self.assertFalse(is_valid_cookie_payload("/start"))
        self.assertFalse(is_valid_cookie_payload("hello world"))
        self.assertFalse(is_valid_cookie_payload("https://example.com/?a=1"))

        with tempfile.TemporaryDirectory() as tmpdir:
            cookie_path = Path(tmpdir) / "cookies.txt"
            client = KolejkaClient(make_config(cookies_file=cookie_path))
            count = client.update_cookies("curl 'https://x' -b 'PHPSESSID=fresh; language=0'")
            self.assertEqual(count, 2)
            self.assertEqual(cookie_path.read_text(encoding="utf-8"), "PHPSESSID=fresh; language=0\n")

    def test_poll_events_handles_start_and_cookies_and_ignores_strangers(self) -> None:
        session = requests.Session()
        resp_updates = MagicMock()
        resp_updates.status_code = 200
        resp_updates.json.return_value = {
            "ok": True,
            "result": [
                {
                    "update_id": 20,
                    "message": {"chat": {"id": 555}, "text": "/start"},
                },
                {
                    "update_id": 21,
                    "message": {"chat": {"id": 555}, "text": "PHPSESSID=evil"},
                },
                {
                    "update_id": 22,
                    "message": {
                        "chat": {"id": 999},
                        "text": "curl 'https://kolejka.gdansk.uw.gov.pl' -b 'PHPSESSID=good; bm_sv=ok'",
                    },
                },
            ],
        }
        resp_send = MagicMock()
        resp_send.status_code = 200
        resp_send.json.return_value = {"ok": True, "result": {"message_id": 1}}

        session.post = MagicMock(side_effect=[resp_updates, resp_send])

        notifier = TelegramNotifier("tok", "999", session=session)
        events = notifier.poll_events(timeout_seconds=1)
        self.assertFalse(events.check_now)
        self.assertEqual(events.cookie_text, "PHPSESSID=good; bm_sv=ok")
        # /start reply went only to 555 with their Chat ID; stranger cookies at id 21 ignored.
        reply_payload = session.post.call_args_list[1].kwargs["json"]
        self.assertEqual(reply_payload["chat_id"], "555")
        self.assertIn("555", reply_payload["text"])

    def test_poll_start_chat_id_helper(self) -> None:
        session = requests.Session()
        resp_updates = MagicMock()
        resp_updates.status_code = 200
        resp_updates.json.return_value = {
            "ok": True,
            "result": [
                {"update_id": 1, "message": {"chat": {"id": 777}, "text": "/start"}},
            ],
        }
        resp_send = MagicMock()
        resp_send.status_code = 200
        resp_send.json.return_value = {"ok": True, "result": {"message_id": 2}}
        session.post = MagicMock(side_effect=[resp_updates, resp_send])

        notifier = TelegramNotifier("tok", "", session=session)
        self.assertEqual(notifier.poll_start_chat_id(timeout_seconds=1), "777")

    def test_upsert_status_attaches_inline_keyboard(self) -> None:
        session = requests.Session()
        resp_send = MagicMock()
        resp_send.status_code = 200
        resp_send.json.return_value = {"ok": True, "result": {"message_id": 77}}
        session.post = MagicMock(return_value=resp_send)

        notifier = TelegramNotifier("tok", "999", session=session)
        msg_id = notifier.upsert_status_message(None, "status")
        self.assertEqual(msg_id, 77)
        sent_payload = session.post.call_args.kwargs["json"]
        self.assertEqual(sent_payload["reply_markup"], STATUS_REPLY_MARKUP)

    def test_fetch_phpsessid_reads_cookie_and_saves_file(self) -> None:
        session = requests.Session()
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.cookies = requests.cookies.RequestsCookieJar()
        session.cookies.set("PHPSESSID", "sess123")
        session.get = MagicMock(return_value=resp)

        token = fetch_phpsessid("https://example.com/", session=session)
        self.assertEqual(token, "sess123")

        with tempfile.TemporaryDirectory() as tmpdir:
            cookies_path = Path(tmpdir) / "cookies.txt"
            save_phpsessid(cookies_path, token)
            self.assertEqual(cookies_path.read_text(encoding="utf-8"), "PHPSESSID=sess123\n")

    def test_fetch_phpsessid_raises_when_missing(self) -> None:
        session = requests.Session()
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.cookies = requests.cookies.RequestsCookieJar()
        session.get = MagicMock(return_value=resp)

        with self.assertRaises(ValueError):
            fetch_phpsessid("https://example.com/", session=session)


if __name__ == "__main__":
    unittest.main()
