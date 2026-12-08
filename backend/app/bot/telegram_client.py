"""Minimal, strict async Telegram Bot API client restricted to api.telegram.org.

Every network failure is caught and wrapped into `TelegramTransportError` with
tokens redacted so callers can persist queued messages safely without crashing.
"""

import json
from dataclasses import dataclass
from typing import Any

import httpx

from app.bot.config import TELEGRAM_API_HOST, assert_telegram_api_url, redact_secrets


class TelegramTransportError(Exception):
    """Raised when api.telegram.org is unreachable or returns an API error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class TelegramMessageResult:
    message_id: int
    chat_id: int


class TelegramClient:
    def __init__(
        self,
        bot_token: str,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._token = bot_token
        self._base_url = f"https://{TELEGRAM_API_HOST}/bot{bot_token}"
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=35.0, write=10.0, pool=5.0),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _endpoint(self, method: str) -> str:
        url = f"{self._base_url}/{method}"
        assert_telegram_api_url(url)
        return url

    async def _post_json(self, method: str, payload: dict[str, Any]) -> Any:
        url = self._endpoint(method)
        try:
            response = await self._client.post(url, json=payload)
        except httpx.HTTPError as exc:
            safe = redact_secrets(str(exc), (self._token,))
            raise TelegramTransportError(f"telegram network error: {safe}") from exc

        try:
            body = response.json()
        except ValueError as exc:
            raise TelegramTransportError(
                f"invalid JSON from Telegram (HTTP {response.status_code})",
                status_code=response.status_code,
            ) from exc

        if not isinstance(body, dict) or not body.get("ok"):
            desc = redact_secrets(str(body.get("description", "unknown error")), (self._token,))
            raise TelegramTransportError(
                f"telegram API error: {desc}",
                status_code=response.status_code,
            )
        return body.get("result")

    async def get_updates(
        self,
        *,
        offset: int | None = None,
        long_poll_seconds: int = 10,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": long_poll_seconds,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None and offset > 0:
            payload["offset"] = offset
        result = await self._post_json("getUpdates", payload)
        return list(result) if isinstance(result, list) else []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
    ) -> TelegramMessageResult:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        result = await self._post_json("sendMessage", payload)
        return TelegramMessageResult(
            message_id=int(result["message_id"]),
            chat_id=int(result["chat"]["id"]),
        )

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
    ) -> TelegramMessageResult:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            result = await self._post_json("editMessageText", payload)
        except TelegramTransportError as exc:
            if "message is not modified" in exc.message.lower():
                return TelegramMessageResult(message_id=message_id, chat_id=chat_id)
            raise
        if isinstance(result, dict) and "message_id" in result:
            return TelegramMessageResult(
                message_id=int(result["message_id"]),
                chat_id=int(result["chat"]["id"]),
            )
        return TelegramMessageResult(message_id=message_id, chat_id=chat_id)

    async def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        *,
        show_alert: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "callback_query_id": callback_query_id,
            "show_alert": show_alert,
        }
        if text:
            payload["text"] = text[:200]
        await self._post_json("answerCallbackQuery", payload)

    async def send_document(
        self,
        chat_id: int,
        filename: str,
        content_bytes: bytes,
        *,
        caption: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> TelegramMessageResult:
        url = self._endpoint("sendDocument")
        data: dict[str, str] = {
            "chat_id": str(chat_id),
            "parse_mode": "HTML",
        }
        if caption:
            data["caption"] = caption
        if reply_markup is not None:
            data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
        files = {"document": (filename, content_bytes, "application/octet-stream")}
        try:
            response = await self._client.post(url, data=data, files=files)
        except httpx.HTTPError as exc:
            safe = redact_secrets(str(exc), (self._token,))
            raise TelegramTransportError(f"telegram network error: {safe}") from exc

        try:
            body = response.json()
        except ValueError as exc:
            raise TelegramTransportError(
                f"invalid JSON from Telegram (HTTP {response.status_code})",
                status_code=response.status_code,
            ) from exc

        if not isinstance(body, dict) or not body.get("ok"):
            desc = redact_secrets(str(body.get("description", "unknown error")), (self._token,))
            raise TelegramTransportError(
                f"telegram API error: {desc}",
                status_code=response.status_code,
            )
        result = body["result"]
        return TelegramMessageResult(
            message_id=int(result["message_id"]),
            chat_id=int(result["chat"]["id"]),
        )
