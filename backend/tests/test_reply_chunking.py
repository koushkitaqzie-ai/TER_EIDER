"""_reply_or_edit must never let a press die silently.

Before: an over-limit report ("message is too long") or an uneditable
message raised TelegramTransportError, the update loop only logged it,
and the user saw nothing - which is how the export/rejections submenus
were reported as dead. Now: long text is chunked (keyboard on the last
chunk) and a failed edit falls back to a fresh send.
"""

from __future__ import annotations

from typing import Any

from app.bot.handlers import TELEGRAM_TEXT_LIMIT, UpdateContext, _reply_or_edit
from app.bot.telegram_client import TelegramMessageResult, TelegramTransportError


class FakeTg:
    def __init__(self, *, edit_fails: bool = False) -> None:
        self.edit_fails = edit_fails
        self.edited: list[tuple[str, int | None]] = []
        self.sent: list[tuple[str, dict[str, Any] | None]] = []

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> TelegramMessageResult:
        if self.edit_fails:
            raise TelegramTransportError("message can't be edited")
        self.edited.append((text, reply_markup))
        return TelegramMessageResult(message_id=message_id, chat_id=chat_id)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> TelegramMessageResult:
        self.sent.append((text, reply_markup))
        return TelegramMessageResult(message_id=900 + len(self.sent), chat_id=chat_id)


def _ctx(message_id: int | None = 42) -> UpdateContext:
    return UpdateContext(
        chat_id=1,
        user_id=1,
        message_id=message_id,
        callback_query_id=None,
        raw_update={},
    )


async def test_short_text_edits_in_place() -> None:
    tg = FakeTg()
    markup = {"inline_keyboard": []}
    message_id = await _reply_or_edit(tg, _ctx(), "<b>hello</b>", markup)
    assert message_id == 42
    assert len(tg.edited) == 1
    assert tg.sent == []


async def test_long_text_is_chunked_with_keyboard_on_last_chunk() -> None:
    tg = FakeTg()
    markup = {"inline_keyboard": []}
    long_text = "\n".join(f"line {i} " + "x" * 60 for i in range(400))
    assert len(long_text) > TELEGRAM_TEXT_LIMIT * 2

    await _reply_or_edit(tg, _ctx(), long_text, markup)

    assert tg.edited == []  # too long to edit
    assert len(tg.sent) >= 3
    assert all(len(text) <= TELEGRAM_TEXT_LIMIT for text, _ in tg.sent)
    # keyboard only on the final chunk
    assert all(mk is None for _, mk in tg.sent[:-1])
    assert tg.sent[-1][1] == markup
    # nothing lost: joined content matches (modulo dropped newlines at cuts)
    rejoined = "\n".join(text for text, _ in tg.sent)
    assert rejoined.replace("\n", "") == long_text.replace("\n", "")


async def test_failed_edit_falls_back_to_send() -> None:
    tg = FakeTg(edit_fails=True)
    markup = {"inline_keyboard": []}
    message_id = await _reply_or_edit(tg, _ctx(), "short report", markup)
    assert message_id == 901
    assert tg.edited == []
    assert len(tg.sent) == 1
    assert tg.sent[0][1] == markup
