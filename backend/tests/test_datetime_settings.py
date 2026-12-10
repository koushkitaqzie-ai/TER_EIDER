"""Date/timezone display submenu: menu wiring, three-mode switching, and
display-only timestamp formatting.

Contract under test: `display_tz` changes ONLY how timestamps are rendered in
bot messages/reports. Engine, database and candle time stay UTC — fmt_ts
converts at render time and never mutates its input.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import handlers, keyboards, reporter
from app.bot.formatting import DISPLAY_TZ_MODES, display_tz_label, fmt_ts
from app.models.bot import LiveWindowState

ADMIN_ID = 900000042
FIXED = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)  # 15:30 in Tehran (+03:30)


class _Result:
    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class SettingsTg:
    """Minimal Telegram surface for dispatch tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        self.calls.append(("ack", {"id": callback_query_id, "text": text}))

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup=None):
        self.calls.append(("edit", {"text": text, "reply_markup": reply_markup}))
        return _Result(message_id)

    async def send_message(self, chat_id: int, text: str, reply_markup=None):
        self.calls.append(("send", {"text": text, "reply_markup": reply_markup}))
        return _Result(9001)


def _buttons(markup: dict[str, Any]) -> list[tuple[str, str]]:
    return [(btn["text"], btn["callback_data"]) for row in markup["inline_keyboard"] for btn in row]


# --- Pure formatting (no DB) -------------------------------------------------


def test_fmt_ts_default_stays_utc_byte_identical() -> None:
    assert fmt_ts(FIXED) == "2026-01-01 12:00:00 UTC"
    assert fmt_ts(FIXED, tz_mode="utc") == "2026-01-01 12:00:00 UTC"
    assert fmt_ts(None) == "—"


def test_fmt_ts_tehran_and_both_modes() -> None:
    assert fmt_ts(FIXED, tz_mode="tehran") == "2026-01-01 15:30:00 Tehran"
    both = fmt_ts(FIXED, tz_mode="both")
    assert both == "2026-01-01 12:00:00 UTC | 2026-01-01 15:30:00 Tehran"
    # Unknown/legacy values fall back to UTC (defensive, never crashes).
    assert fmt_ts(FIXED, tz_mode="bogus") == "2026-01-01 12:00:00 UTC"


def test_fmt_ts_treats_naive_as_utc_and_never_mutates_input() -> None:
    naive = datetime(2026, 1, 1, 12, 0, 0)  # noqa: DTZ001 — naive input is the case under test
    assert fmt_ts(naive, tz_mode="tehran") == "2026-01-01 15:30:00 Tehran"
    # Render-time conversion only: the input (DB/engine value) is untouched.
    assert naive.tzinfo is None
    aware = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
    fmt_ts(aware, tz_mode="both")
    assert aware == datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def test_display_tz_labels_cover_all_modes() -> None:
    assert display_tz_label("utc") == "فقط UTC"
    assert display_tz_label("tehran") == "فقط تهران (Asia/Tehran)"
    assert display_tz_label("both") == "هر دو (UTC و تهران کنار هم)"
    assert display_tz_label("unknown") == "فقط UTC"
    assert set(DISPLAY_TZ_MODES) == {"utc", "tehran", "both"}


def test_report_renderers_honour_display_tz() -> None:
    """The5-minute report renders its stamp under the requested mode."""
    utc_only = reporter.render_5m_scan_report([], False, compact_when_idle=True, now=FIXED)
    assert "2026-01-01 12:00:00 UTC" in utc_only
    assert "Tehran" not in utc_only

    both = reporter.render_5m_scan_report([], False, compact_when_idle=True, now=FIXED, display_tz="both")
    assert "2026-01-01 12:00:00 UTC" in both
    assert "2026-01-01 15:30:00 Tehran" in both


# --- Menu structure ----------------------------------------------------------


def test_settings_menu_opens_datetime_submenu_and_all_callbacks_route() -> None:
    router = handlers.build_router(frozenset({ADMIN_ID}))
    settings_buttons = _buttons(keyboards.settings_menu_kb("always"))
    assert ("🕐 تاریخ / منطقه زمانی نمایش", "tz:menu") in settings_buttons
    assert router.resolve_callback("tz:menu") is not None

    for mode in DISPLAY_TZ_MODES:
        assert router.resolve_callback(f"tz:set:{mode}") is not None


def test_datetime_submenu_has_three_options_with_back() -> None:
    router = handlers.build_router(frozenset({ADMIN_ID}))
    buttons = _buttons(keyboards.settings_datetime_kb("utc"))

    def norm(pair: tuple[str, str]) -> tuple[str, str]:
        return (pair[0].removeprefix("✅ "), pair[1])

    plain = [norm(pair) for pair in buttons]
    # Three options exactly as specified + explicit back to settings.
    assert ("فقط UTC", "tz:set:utc") in plain
    assert ("فقط تهران (Asia/Tehran)", "tz:set:tehran") in plain
    assert ("هر دو (UTC و تهران کنار هم)", "tz:set:both") in plain
    back = [(label, cb) for label, cb in buttons if cb == "nav:settings"]
    assert back and "بازگشت" in back[0][0]
    assert router.resolve_callback("nav:settings") is not None
    # Active mode is marked; others are not.
    assert any(label.startswith("✅ ") for label, cb in buttons if cb == "tz:set:utc")
    assert sum(1 for label, _ in buttons if label.startswith("✅ ")) == 1

    tehran_buttons = _buttons(keyboards.settings_datetime_kb("tehran"))
    assert any(label.startswith("✅ ") for label, cb in tehran_buttons if cb == "tz:set:tehran")


# --- Dispatch: submenu + switching all three states --------------------------


@pytest.mark.asyncio
async def test_tz_submenu_shows_current_mode(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = SettingsTg()
    async with factory() as session:
        async with session.begin():
            await router.dispatch(
                session,
                tg,
                {
                    "update_id": 700,
                    "callback_query": {
                        "id": "cq-tz-menu",
                        "from": {"id": ADMIN_ID},
                        "message": {
                            "message_id": 80,
                            "chat": {"id": ADMIN_ID, "type": "private"},
                        },
                        "data": "tz:menu",
                    },
                },
            )
    kind, payload = tg.calls[-1]
    assert kind == "edit"
    assert "حالت فعلی" in payload["text"]
    assert "UTC" in payload["text"]  # default mode stated explicitly
    buttons = _buttons(payload["reply_markup"])
    assert len([cb for _, cb in buttons if cb.startswith("tz:set:")]) == 3
    assert any(cb == "nav:settings" for _, cb in buttons)


@pytest.mark.asyncio
async def test_switching_all_three_modes_persists_and_confirms(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))

    async def press(update_id: int, data: str) -> tuple[dict[str, Any], LiveWindowState]:
        tg = SettingsTg()
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": update_id,
                        "callback_query": {
                            "id": f"cq-{update_id}",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 81,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": data,
                        },
                    },
                )
                state = await session.get(LiveWindowState, ADMIN_ID)
                assert state is not None
                return tg.calls[-1][1], state

    # Seed a content hash to prove tz:set invalidates the live-window digest.
    async with factory() as session:
        async with session.begin():
            state = await session.get(LiveWindowState, ADMIN_ID)
            if state is None:
                state = LiveWindowState(
                    chat_id=ADMIN_ID,
                    live_window_active=False,
                    instant_trade_alerts=True,
                    report_5m_mode="always",
                    export_format="csv",
                    display_tz="utc",
                    pending_payload={},
                    last_update_id=0,
                )
                session.add(state)
            state.last_rendered_hash = "deadbeef"
            await session.flush()

    for update_id, mode, label in (
        (701, "tehran", "فقط تهران (Asia/Tehran)"),
        (702, "both", "هر دو (UTC و تهران کنار هم)"),
        (703, "utc", "فقط UTC"),
    ):
        payload, state = await press(update_id, f"tz:set:{mode}")
        assert state.display_tz == mode
        assert label in payload["text"]
        assert state.last_rendered_hash is None  # window re-renders next refresh
        buttons = _buttons(payload["reply_markup"])
        assert any(cb == f"tz:set:{mode}" and lbl.startswith("✅ ") for lbl, cb in buttons)


@pytest.mark.asyncio
async def test_invalid_tz_mode_is_rejected(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = SettingsTg()
    async with factory() as session:
        async with session.begin():
            await router.dispatch(
                session,
                tg,
                {
                    "update_id": 710,
                    "callback_query": {
                        "id": "cq-tz-bogus",
                        "from": {"id": ADMIN_ID},
                        "message": {
                            "message_id": 82,
                            "chat": {"id": ADMIN_ID, "type": "private"},
                        },
                        "data": "tz:set:bogus",
                    },
                },
            )
            state = await session.get(LiveWindowState, ADMIN_ID)
            if state is not None:
                assert state.display_tz == "utc"  # unchanged


@pytest.mark.asyncio
async def test_live_window_renders_in_selected_tz(test_engine) -> None:
    """End-to-end: switch to Tehran, then the live window stamp follows."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = SettingsTg()

    async def dispatch(update_id: int, data: str) -> None:
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": update_id,
                        "callback_query": {
                            "id": f"cq-e2e-{update_id}",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 83,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": data,
                        },
                    },
                )

    await dispatch(720, "tz:set:tehran")
    await dispatch(721, "lv:open")
    kind, payload = tg.calls[-1]
    assert kind == "edit"
    # The only timestamp line of the window now renders Tehran-labelled;
    # no UTC-labelled stamp remains (display-only conversion).
    assert "Tehran" in payload["text"]
    assert " UTC" not in payload["text"]
