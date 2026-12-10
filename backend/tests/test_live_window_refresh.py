"""Live-window edits must fall back to a fresh message and heal the pointer.

Two raw editMessageText sites survived PR #42: the monitor's auto-refresh
(refresh_active_live_windows) and the lv:refresh button. When their
target was media (an export document) Telegram answered "there is no
text in the message to edit": the monitor recorded it as last_error and
the button press died silently - the recorded 17:34 and 20:30 errors.
Both sites now fall back to sending a new message and REPOINT
live_message_id so later refreshes edit text again; last_error is only
written when the fallback send also fails, and then it names the
offending target id.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import handlers, monitor, reporter
from app.bot.handlers import UpdateContext
from app.bot.telegram_client import TelegramMessageResult, TelegramTransportError
from app.models.bot import LiveWindowState

ADMIN_ID = 777001
NOW = datetime(2026, 12, 9, 21, 30, tzinfo=UTC)
EDIT_ERROR = "Bad Request: there is no text in the message to edit"


class FakeTg:
    def __init__(self, *, edit_fails: bool = False, send_fails: bool = False) -> None:
        self.edit_fails = edit_fails
        self.send_fails = send_fails
        self.sent: list[tuple[int, str]] = []

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup=None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> TelegramMessageResult:
        if self.edit_fails:
            raise TelegramTransportError(EDIT_ERROR)
        return TelegramMessageResult(message_id=message_id, chat_id=chat_id)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup=None,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> TelegramMessageResult:
        if self.send_fails:
            raise TelegramTransportError("telegram network error: boom")
        self.sent.append((chat_id, text))
        return TelegramMessageResult(message_id=900 + len(self.sent), chat_id=chat_id)


def _patch_render(monkeypatch) -> None:
    async def _fake_render(session, now=None, **_kwargs) -> str:
        # **_kwargs absorbs display-only rendering options (display_tz).
        return "LIVE WINDOW CONTENT"

    monkeypatch.setattr(reporter, "render_live_window", _fake_render)


async def test_lv_refresh_falls_back_and_repoints(test_engine, monkeypatch) -> None:
    _patch_render(monkeypatch)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    handler = router.resolve_callback("lv:refresh")
    assert handler is not None

    tg = FakeTg(edit_fails=True)
    ctx = UpdateContext(
        chat_id=ADMIN_ID,
        user_id=ADMIN_ID,
        message_id=999,  # simulated export-document target
        callback_query_id=None,
        raw_update={},
    )
    async with factory() as session:
        await handler(session, tg, ctx, "lv:refresh")
        state = (
            await session.execute(select(LiveWindowState).where(LiveWindowState.chat_id == ADMIN_ID))
        ).scalar_one()

    assert len(tg.sent) == 1  # fallback delivered a fresh message
    assert state.live_message_id == 901  # pointer healed off the media id
    assert state.last_error_at is None  # recovered -> not an error


async def test_monitor_refresh_heals_pointer(test_engine, monkeypatch) -> None:
    _patch_render(monkeypatch)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)

    async with factory() as session:
        session.add(
            LiveWindowState(
                chat_id=ADMIN_ID,
                live_window_active=True,
                live_message_id=999,
                last_rendered_hash="stale-hash",
                last_refreshed_at=NOW - timedelta(seconds=60),
            )
        )
        await session.commit()

        tg = FakeTg(edit_fails=True)
        updated = await monitor.refresh_active_live_windows(session, tg, min_interval_seconds=0, now=NOW)

        state = (
            await session.execute(select(LiveWindowState).where(LiveWindowState.chat_id == ADMIN_ID))
        ).scalar_one()

    assert updated == 1
    assert len(tg.sent) == 1
    assert state.live_message_id == 901  # repointed to the fresh message
    assert state.last_rendered_hash != "stale-hash"
    assert state.last_error_at is None  # recovered -> not an error


async def test_monitor_records_target_when_send_fails_too(test_engine, monkeypatch) -> None:
    _patch_render(monkeypatch)
    factory = async_sessionmaker(test_engine, expire_on_commit=False)

    async with factory() as session:
        session.add(
            LiveWindowState(
                chat_id=ADMIN_ID,
                live_window_active=True,
                live_message_id=999,
                last_rendered_hash="stale-hash",
                last_refreshed_at=NOW - timedelta(seconds=60),
            )
        )
        await session.commit()

        tg = FakeTg(edit_fails=True, send_fails=True)
        updated = await monitor.refresh_active_live_windows(session, tg, min_interval_seconds=0, now=NOW)

        state = (
            await session.execute(select(LiveWindowState).where(LiveWindowState.chat_id == ADMIN_ID))
        ).scalar_one()

    assert updated == 0
    assert state.last_error_at == NOW
    # the recorded error must name the offending target for diagnosis
    assert "[target=999]" in (state.last_error_summary or "")
