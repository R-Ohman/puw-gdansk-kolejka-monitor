from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from typing import Optional

import requests

from checker import CheckResult
from config import DEFAULT_REFERER, extract_cookie_header, is_valid_cookie_payload

logger = logging.getLogger(__name__)

CHECK_NOW_CALLBACK = "check_now"
STATUS_REPLY_MARKUP = {
    "inline_keyboard": [[{"text": "🔄 Перевірити зараз", "callback_data": CHECK_NOW_CALLBACK}]]
}


class NotificationError(Exception):
    """Raised when sending a Telegram notification fails."""


def format_slots_message(result: CheckResult, booking_url: str) -> str:
    """Format an HTML Telegram alert for available appointment dates."""
    lines = ["🟢 <b>З'явились вільні терміни в PUW Gdańsk!</b>"]

    if result.period_start and result.period_end:
        lines.append(
            f"Період: <code>{html.escape(result.period_start)}</code> — "
            f"<code>{html.escape(result.period_end)}</code>"
        )

    lines.append("")
    lines.append("<b>Доступні дати:</b>")
    for item in result.available_dates[:20]:
        lines.append(f"• <code>{html.escape(item)}</code>")

    if len(result.available_dates) > 20:
        lines.append(f"… та ще {len(result.available_dates) - 20}")

    if result.message:
        lines.append("")
        lines.append(f"Повідомлення: {html.escape(result.message)}")

    lines.append("")
    lines.append(f"Запис: {html.escape(booking_url)}")
    return "\n".join(lines)


def format_error_message(
    error_text: str,
    consecutive_errors: int,
    booking_url: str = DEFAULT_REFERER,
) -> str:
    """Format an HTML Telegram warning for repeated polling failures."""
    return "\n".join(
        [
            "⚠️ <b>Kolejka Monitor: проблема з перевіркою</b>",
            f"Помилок поспіль: <code>{consecutive_errors}</code>",
            f"Причина: <code>{html.escape(error_text)}</code>",
            "",
            "Щоб оновити cookies:",
            f"1. Відкрийте {html.escape(booking_url)} у браузері",
            "2. Скопіюйте запит <code>/admin/API/date/...</code> як <b>Copy as cURL</b> (або заголовок <code>Cookie</code>)",
            "3. <b>Надішліть скопійований текст прямо сюди в чат</b> (або вставте у <code>cookies.txt</code>).",
        ]
    )


def format_status_message(
    timestamp_str: str,
    status_text: str,
    next_check_str: Optional[str] = None,
) -> str:
    """Format an HTML Telegram heartbeat status message."""
    lines = [
        "🤖 <b>Kolejka Monitor</b>",
        f"Статус на <code>{html.escape(timestamp_str)}</code>: {html.escape(status_text)}",
    ]
    if next_check_str:
        lines.append(f"Наступна перевірка: <code>{html.escape(next_check_str)}</code>")
    return "\n".join(lines)


@dataclass
class TelegramEvents:
    """User events received from Telegram polling."""

    check_now: bool = False
    cookie_text: Optional[str] = None


class TelegramNotifier:
    """Sends and edits messages via the Telegram Bot API."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_seconds: float = 10.0,
        session: Optional[requests.Session] = None,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._timeout_seconds = timeout_seconds
        self._session = session or requests.Session()
        self._update_offset: Optional[int] = None

    def _post_telegram(
        self,
        method: str,
        payload: dict,
        timeout_seconds: Optional[float] = None,
    ) -> dict:
        url = f"https://api.telegram.org/bot{self._bot_token}/{method}"
        try:
            response = self._session.post(
                url,
                json=payload,
                timeout=timeout_seconds or self._timeout_seconds,
            )
        except requests.RequestException as exc:
            raise NotificationError(f"Telegram request failed: {exc}") from exc

        try:
            data = response.json()
        except ValueError as exc:
            if response.status_code != 200:
                raise NotificationError(
                    f"Telegram API error HTTP {response.status_code}: {response.text[:200]}"
                ) from exc
            raise NotificationError("Telegram API returned non-JSON response") from exc

        if response.status_code != 200 or not data.get("ok"):
            description = data.get("description") if isinstance(data, dict) else None
            raise NotificationError(
                f"Telegram API error HTTP {response.status_code}: {description or data}"
            )

        return data

    def send_html(
        self,
        text: str,
        disable_notification: bool = False,
        reply_markup: Optional[dict] = None,
        chat_id: Optional[str] = None,
    ) -> Optional[int]:
        """Send an HTML-formatted message and return its Telegram message_id."""
        payload: dict = {
            "chat_id": self._chat_id if chat_id is None else str(chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": disable_notification,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        data = self._post_telegram("sendMessage", payload)
        result = data.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return result["message_id"]
        return None

    def edit_html(
        self,
        message_id: int,
        text: str,
        reply_markup: Optional[dict] = None,
    ) -> bool:
        """Edit an existing message. Returns False if the message can no longer be edited."""
        payload: dict = {
            "chat_id": self._chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            self._post_telegram("editMessageText", payload)
            return True
        except NotificationError as exc:
            msg = str(exc).lower()
            if "message is not modified" in msg:
                return True
            if (
                "message to edit not found" in msg
                or "message can't be edited" in msg
                or "message_id_invalid" in msg
            ):
                return False
            raise

    def upsert_status_message(
        self,
        message_id: Optional[int],
        text: str,
        reply_markup: Optional[dict] = None,
    ) -> Optional[int]:
        """Edit the existing status message or send a new silent one if missing/uneditable."""
        markup = STATUS_REPLY_MARKUP if reply_markup is None else reply_markup
        if message_id is not None and self.edit_html(message_id, text, reply_markup=markup):
            return message_id
        return self.send_html(text, disable_notification=True, reply_markup=markup)

    def answer_callback_query(self, callback_query_id: str, text: Optional[str] = None) -> None:
        """Acknowledge an inline button click in Telegram."""
        payload: dict = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        try:
            self._post_telegram("answerCallbackQuery", payload)
        except NotificationError as exc:
            logger.debug("Failed to answer callback query: %s", exc)

    def _fetch_updates(
        self,
        timeout_seconds: int,
        allowed_updates: Optional[list[str]] = None,
    ) -> list:
        payload: dict = {
            "timeout": timeout_seconds,
            "allowed_updates": allowed_updates or ["callback_query", "message"],
        }
        if self._update_offset is not None:
            payload["offset"] = self._update_offset
        data = self._post_telegram(
            "getUpdates",
            payload,
            timeout_seconds=max(self._timeout_seconds, float(timeout_seconds) + 5.0),
        )
        updates = data.get("result")
        return updates if isinstance(updates, list) else []

    def drain_pending_updates(self) -> None:
        """Advance update offset past stale updates from before startup."""
        try:
            updates = self._fetch_updates(timeout_seconds=0)
        except NotificationError as exc:
            logger.debug("Failed to drain Telegram updates on startup: %s", exc)
            return
        if updates:
            last_id = max(
                u["update_id"] for u in updates if isinstance(u, dict) and isinstance(u.get("update_id"), int)
            )
            self._update_offset = last_id + 1

    def _reply_start(self, target_chat_id: str, is_owner: bool) -> None:
        lines = [f"👋 Ваш Chat ID: <code>{html.escape(target_chat_id)}</code>"]
        if is_owner:
            lines.append("")
            lines.append(
                "Моніторинг активний. Щоб оновити cookies, просто надішліть у цей чат "
                "рядок <code>Cookie</code> або <code>Copy as cURL</code>."
            )
        else:
            lines.append("")
            lines.append("Додайте це значення у <code>TELEGRAM_CHAT_ID</code> у файлі <code>.env</code>.")
        try:
            self.send_html("\n".join(lines), chat_id=target_chat_id)
        except NotificationError as exc:
            logger.debug("Failed to reply to /start: %s", exc)

    def poll_events(self, timeout_seconds: int = 2) -> TelegramEvents:
        """Long-poll Telegram for button clicks, /start commands, and cookie updates."""
        updates = self._fetch_updates(timeout_seconds=timeout_seconds)
        events = TelegramEvents()

        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._update_offset = update_id + 1

            cq = update.get("callback_query")
            if isinstance(cq, dict):
                msg = cq.get("message")
                chat = msg.get("chat") if isinstance(msg, dict) else None
                chat_id = chat.get("id") if isinstance(chat, dict) else None
                from_user = cq.get("from")
                from_id = from_user.get("id") if isinstance(from_user, dict) else None
                effective_id = chat_id if chat_id is not None else from_id

                if str(effective_id) == str(self._chat_id) and cq.get("data") == CHECK_NOW_CALLBACK:
                    cq_id = cq.get("id")
                    if isinstance(cq_id, str):
                        self.answer_callback_query(cq_id, text="🔄 Запускаю перевірку...")
                    events.check_now = True
                continue

            message = update.get("message")
            if not isinstance(message, dict):
                continue
            chat = message.get("chat")
            chat_id = chat.get("id") if isinstance(chat, dict) else None
            text = message.get("text")
            if chat_id is None or not isinstance(text, str):
                continue

            stripped = text.strip()
            if not stripped:
                continue

            target_chat = str(chat_id)
            is_owner = target_chat == str(self._chat_id)

            if stripped == "/start" or stripped.startswith("/start ") or stripped.startswith("/start@"):
                self._reply_start(target_chat, is_owner=is_owner)
                continue

            if not is_owner:
                continue

            if is_valid_cookie_payload(stripped):
                events.cookie_text = extract_cookie_header(stripped)
            else:
                try:
                    self.send_html(
                        "ℹ️ Щоб оновити cookies, надішліть рядок <code>Cookie</code> або "
                        "<code>Copy as cURL</code> із сайту черги. Команда /start покаже Chat ID.",
                        disable_notification=True,
                    )
                except NotificationError as exc:
                    logger.debug("Failed to send cookie hint: %s", exc)

        return events

    def poll_check_now_trigger(self, timeout_seconds: int = 2) -> bool:
        """Long-poll Telegram once for a 'check_now' button click from the configured chat."""
        return self.poll_events(timeout_seconds=timeout_seconds).check_now

    def poll_start_chat_id(self, timeout_seconds: int = 5) -> Optional[str]:
        """Wait once for a /start message (used by --get-chat-id setup helper)."""
        updates = self._fetch_updates(timeout_seconds=timeout_seconds, allowed_updates=["message"])
        for update in updates:
            if not isinstance(update, dict):
                continue
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._update_offset = update_id + 1

            message = update.get("message")
            if not isinstance(message, dict):
                continue
            chat = message.get("chat")
            chat_id = chat.get("id") if isinstance(chat, dict) else None
            text = message.get("text")
            if chat_id is None or not isinstance(text, str):
                continue

            stripped = text.strip()
            if stripped == "/start" or stripped.startswith("/start ") or stripped.startswith("/start@"):
                target_chat = str(chat_id)
                self._reply_start(target_chat, is_owner=False)
                return target_chat
        return None
