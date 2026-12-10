"""Periodic-report settings submenu: menu, typed inputs, content/mode/pause
controls, schedule-slot math and the REPORT-ONLY collect loop.

Guards under test (user contract):
* settings affect ONLY report scheduling/content — never trading/candle/
  signal/PAPER state (Order/PlanCycle/DecisionRecord counts stay untouched);
* typed inputs: minutes 1..10080 with clear errors that STAY in the same
  awaiting state, and 24h HH:MM loop start with bare-hour normalisation
  (16 -> 16:00, 4 -> 04:00) plus explicit chosen-hour confirmation;
* schedule-affecting changes re-anchor the digest (`last_5m_slot=None`) so
  no report burst is ever sent, and a paused chat is frozen until resume;
* silence never duplicates: gated slots advance, events content sends only
  when something actually changed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import handlers, keyboards, monitor, reporter
from app.bot.formatting import (
    REPORT_INTERVAL_MAX,
    REPORT_INTERVAL_MIN,
    fmt_interval_fa,
    parse_report_interval,
    parse_report_start,
)
from app.models.bot import LiveWindowState, SentAlert
from app.models.live import PlanCycle
from app.models.simulation import DecisionRecord, Order
from tests import factories

ADMIN_ID = 900000077


class _Result:
    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class ReportTg:
    """Telegram surface for dispatch tests: records edits/sends/acks."""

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


def _buttons(markup: dict[str, Any] | None) -> list[tuple[str, str]]:
    if not markup:
        return []
    return [(btn["text"], btn["callback_data"]) for row in markup["inline_keyboard"] for btn in row]


def _cb(data: str, *, message_id: int = 500) -> dict[str, Any]:
    return {
        "update_id": 10,
        "callback_query": {
            "id": f"cq-{data.replace(':', '-')}-{message_id}",
            "from": {"id": ADMIN_ID},
            "message": {
                "message_id": message_id,
                "chat": {"id": ADMIN_ID, "type": "private"},
            },
            "data": data,
        },
    }


def _text(text: str) -> dict[str, Any]:
    return {
        "update_id": 11,
        "message": {
            "message_id": 610,
            "chat": {"id": ADMIN_ID, "type": "private"},
            "from": {"id": ADMIN_ID},
            "text": text,
        },
    }


async def _press(router, tg: ReportTg, session, data: str, *, message_id: int = 500) -> None:
    await router.dispatch(session, tg, _cb(data, message_id=message_id))


async def _type(router, tg: ReportTg, session, text: str) -> None:
    await router.dispatch(session, tg, _text(text))


async def _get_state(session) -> LiveWindowState:
    return await monitor.ensure_chat_state(session, ADMIN_ID)


# ---------------------------------------------------------------------------
# A. Typed-input parsers (pure)
# ---------------------------------------------------------------------------


def test_parse_report_interval_valid_and_boundaries() -> None:
    assert REPORT_INTERVAL_MIN == 1
    assert REPORT_INTERVAL_MAX == 10080
    for raw in ("1", "5", "60", "720", "1440", "3600", "10080", " 30 "):
        assert parse_report_interval(raw) == int(raw.strip()), raw
    for raw in ("0", "10081", "-1", "abc", "5.5", "", "3600x", "1e3"):
        assert parse_report_interval(raw) is None, raw


def test_parse_report_start_24h_and_bare_hour() -> None:
    valid = {
        "16:55": "16:55",
        "09:00": "09:00",
        "9:05": "09:05",
        "00:00": "00:00",
        "23:59": "23:59",
        # bare hour normalisation with explicit zero-padded display
        "16": "16:00",
        "4": "04:00",
        "0": "00:00",
        "23": "23:00",
    }
    for raw, expected in valid.items():
        assert parse_report_start(raw) == expected, raw
    for raw in ("24", "24:00", "16:60", "25", "-1", "abc", "16:5", "24:59", "", "16:00x"):
        assert parse_report_start(raw) is None, raw


def test_fmt_interval_fa_readable_conversions() -> None:
    assert fmt_interval_fa(5) == "هر ۵ دقیقه"
    assert fmt_interval_fa(60) == "هر ۱ ساعت"
    assert fmt_interval_fa(720) == "هر ۱۲ ساعت"
    assert fmt_interval_fa(1440) == "هر ۱ روز"
    assert fmt_interval_fa(3600) == "هر ۲ روز و ۱۲ ساعت"
    assert fmt_interval_fa(10080) == "هر ۷ روز"


# ---------------------------------------------------------------------------
# B. Schedule-slot math (pure)
# ---------------------------------------------------------------------------


def _legacy_slot(now: datetime) -> datetime:
    """The pre-settings 5-minute grid (epoch floor), for compatibility."""
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - (epoch % 300), tz=UTC)


def test_default_slot_matches_legacy_five_minute_grid() -> None:
    samples = [
        datetime(2026, 3, 5, 0, 0, tzinfo=UTC),
        datetime(2026, 3, 5, 0, 4, 59, tzinfo=UTC),
        datetime(2026, 3, 5, 0, 5, 0, tzinfo=UTC),
        datetime(2026, 3, 5, 12, 34, 56, tzinfo=UTC),
        datetime(2026, 3, 5, 23, 59, 59, tzinfo=UTC),
        datetime(2026, 12, 10, 17, 47, 42, tzinfo=UTC),
    ]
    for now in samples:
        assert monitor.report_slot(now, 5, "00:00") == _legacy_slot(now), now


def test_custom_interval_and_anchor_math() -> None:
    # 15-minute loop anchored at 16:55 UTC
    assert monitor.report_slot(datetime(2026, 3, 5, 17, 20, tzinfo=UTC), 15, "16:55") == datetime(
        2026, 3, 5, 17, 10, tzinfo=UTC
    )
    # boundary == now: the slot IS the anchor
    assert monitor.report_slot(datetime(2026, 3, 5, 16, 55, tzinfo=UTC), 15, "16:55") == datetime(
        2026, 3, 5, 16, 55, tzinfo=UTC
    )
    # before today's anchor: rolls back to yesterday's anchor + k*interval
    assert monitor.report_slot(datetime(2026, 3, 5, 16, 40, tzinfo=UTC), 15, "16:55") == datetime(
        2026, 3, 5, 16, 40, tzinfo=UTC
    )
    # hourly loop anchored at 09:30
    assert monitor.report_slot(datetime(2026, 3, 5, 14, 10, tzinfo=UTC), 60, "09:30") == datetime(
        2026, 3, 5, 13, 30, tzinfo=UTC
    )


def test_slot_invariant_never_in_future_and_gap_below_interval() -> None:
    nows = [
        datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
        datetime(2026, 6, 15, 8, 3, 44, tzinfo=UTC),
        datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC),
    ]
    for now in nows:
        for interval, start in (
            (1, "00:00"),
            (5, "00:00"),
            (15, "16:55"),
            (60, "09:30"),
            (1440, "00:00"),
            (3600, "23:59"),
            (10080, "12:00"),
        ):
            slot = monitor.report_slot(now, interval, start)
            assert slot <= now, (now, interval, start, slot)
            assert now - slot < timedelta(minutes=interval), (now, interval, start, slot)


# ---------------------------------------------------------------------------
# C. Menu, toggles and typed-input flows (router dispatch)
# ---------------------------------------------------------------------------


def test_settings_menu_and_report_kb_navigation() -> None:
    router = handlers.build_router(frozenset({ADMIN_ID}))
    settings_buttons = _buttons(keyboards.settings_menu_kb("always"))
    assert ("⏱️ تنظیمات گزارش دوره‌ای / ۵ دقیقه‌ای", "st:report") in settings_buttons
    assert router.resolve_callback("st:report") is not None

    state = LiveWindowState(chat_id=ADMIN_ID)
    report_buttons = _buttons(keyboards.settings_report_kb(state))
    back = [(label, cb) for label, cb in report_buttons if cb == "nav:settings"]
    assert back and "بازگشت" in back[0][0]
    assert router.resolve_callback("nav:settings") is not None
    # four content options + mode/pause/interval/start/reset are all routed
    for cb in (
        "st:report:mode",
        "st:report:pause",
        "st:report:interval",
        "st:report:start",
        "st:report:content:all_signals",
        "st:report:content:new_signals",
        "st:report:content:trades",
        "st:report:content:events",
        "st:report:reset",
    ):
        assert router.resolve_callback(cb) is not None, cb


@pytest.mark.asyncio
async def test_report_submenu_renders_live_status_and_active_content(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            await _press(router, tg, session, "st:report")
    kind, payload = tg.calls[-1]
    assert kind == "edit", "st:report must render through _reply_or_edit"
    text = payload["text"]
    for needle in ("بازه", "ساعت شروع حلقه", "محتوای هر پیام", "وضعیت", "فعال ✅"):
        assert needle in text, needle
    buttons = _buttons(payload["reply_markup"])
    assert any(cb == "st:report:content:all_signals" and label.startswith("✅") for label, cb in buttons), (
        buttons
    )
    assert any(cb == "nav:settings" for _, cb in buttons)


@pytest.mark.asyncio
async def test_mode_toggle_and_pause_resume_reanchors(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            assert state.report_5m_mode == "always"
            await _press(router, tg, session, "st:report:mode")
            state = await _get_state(session)
            assert state.report_5m_mode == "signals_only"
            await _press(router, tg, session, "st:report:mode")
            state = await _get_state(session)
            assert state.report_5m_mode == "always"

            # pause freezes; resume re-anchors the digest (no backlog replay)
            await _press(router, tg, session, "st:report:pause")
            state = await _get_state(session)
            assert state.report_paused is True
            assert "متوقف" in tg.calls[-1][1]["text"]
            state.last_5m_slot = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
            await session.flush()
            await _press(router, tg, session, "st:report:pause")
            state = await _get_state(session)
            assert state.report_paused is False
            assert state.last_5m_slot is None


@pytest.mark.asyncio
async def test_content_switch_sets_each_option_with_checkmark(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    modes = ("new_signals", "trades", "events", "all_signals")
    sentinel = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            state.last_5m_slot = sentinel
            await session.flush()
            for mode in modes:
                await _press(router, tg, session, f"st:report:content:{mode}")
                state = await _get_state(session)
                assert state.report_content == mode
                buttons = _buttons(tg.calls[-1][1]["reply_markup"])
                active = [label for label, cb in buttons if cb == f"st:report:content:{mode}"]
                assert active and active[0].startswith("✅"), (mode, buttons)
                # a content switch does NOT disturb the schedule grid
                assert state.last_5m_slot == sentinel


@pytest.mark.asyncio
async def test_reset_restores_defaults_and_reanchors(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            state.report_5m_mode = "signals_only"
            state.report_interval_minutes = 90
            state.report_start_time = "07:30"
            state.report_content = "events"
            state.report_paused = True
            state.last_5m_slot = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
            await session.flush()
            await _press(router, tg, session, "st:report:reset")
            state = await _get_state(session)
            assert state.report_5m_mode == "always"
            assert state.report_interval_minutes == 5
            assert state.report_start_time == "00:00"
            assert state.report_content == "all_signals"
            assert state.report_paused is False
            assert state.last_5m_slot is None
            assert "بازنشانی" in tg.calls[-1][1]["text"]


@pytest.mark.asyncio
async def test_interval_input_valid_invalid_stay_in_state(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            # open the prompt
            await _press(router, tg, session, "st:report:interval")
            state = await _get_state(session)
            assert state.awaiting_input == "report_interval"
            assert "۱۰۰۸۰" in tg.calls[-1][1]["text"]

            # invalid values: clear error, STAY in the same awaiting state
            for bad in ("abc", "0", "10081", "5.5"):
                await _type(router, tg, session, bad)
                state = await _get_state(session)
                assert state.awaiting_input == "report_interval", bad
                assert state.report_interval_minutes == 5
                kind, payload = tg.calls[-1]
                assert kind == "send" and "نامعتبر" in payload["text"], bad

            # valid value: readable confirmation + digest re-anchored
            state.last_5m_slot = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
            await session.flush()
            await _type(router, tg, session, "30")
            state = await _get_state(session)
            assert state.report_interval_minutes == 30
            assert state.awaiting_input is None
            assert state.last_5m_slot is None
            kind, payload = tg.calls[-1]
            assert kind == "send"
            assert "هر ۳۰ دقیقه" in payload["text"]
            assert "30" in payload["text"]


@pytest.mark.asyncio
async def test_start_time_input_24h_bare_hour_and_errors(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            await _press(router, tg, session, "st:report:start")
            state = await _get_state(session)
            assert state.awaiting_input == "report_start_time"
            assert "HH:MM" in tg.calls[-1][1]["text"]

            for bad in ("24", "16:60", "abc", "-1"):
                await _type(router, tg, session, bad)
                state = await _get_state(session)
                assert state.awaiting_input == "report_start_time", bad
                assert state.report_start_time == "00:00"
                kind, payload = tg.calls[-1]
                assert kind == "send" and "نامعتبر" in payload["text"], bad

            # bare hour 16 -> 16:00 with EXPLICIT chosen-hour confirmation
            await _type(router, tg, session, "16")
            state = await _get_state(session)
            assert state.report_start_time == "16:00"
            assert state.awaiting_input is None
            assert state.last_5m_slot is None  # re-anchor on schedule change
            kind, payload = tg.calls[-1]
            assert "ساعت انتخاب‌شده" in payload["text"]
            assert "<b>16:00</b>" in payload["text"]

            # full HH:MM form
            await _press(router, tg, session, "st:report:start", message_id=501)
            await _type(router, tg, session, "04:30")
            state = await _get_state(session)
            assert state.report_start_time == "04:30"
            assert "<b>04:30</b>" in tg.calls[-1][1]["text"]

            # back from a pending prompt clears the awaiting state
            await _press(router, tg, session, "st:report:start", message_id=502)
            state = await _get_state(session)
            assert state.awaiting_input == "report_start_time"
            await _press(router, tg, session, "st:report", message_id=503)
            state = await _get_state(session)
            assert state.awaiting_input is None


@pytest.mark.asyncio
async def test_settings_never_touch_trading_state(test_engine) -> None:
    """Full menu + input + collect pass: zero trading-side rows are written."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            for data in (
                "st:report",
                "st:report:mode",
                "st:report:pause",
                "st:report:pause",
                "st:report:content:events",
                "st:report:reset",
                "st:report",
                "st:report:interval",
            ):
                await _press(router, tg, session, data)
            await _type(router, tg, session, "60")
            now = datetime.now(UTC)
            await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=now)
            await monitor.collect_5m_watchlist_report(
                session, frozenset({ADMIN_ID}), now=now + timedelta(minutes=61)
            )
            orders = (await session.execute(select(func.count()).select_from(Order))).scalar_one()
            cycles = (await session.execute(select(func.count()).select_from(PlanCycle))).scalar_one()
            decisions = (await session.execute(select(func.count()).select_from(DecisionRecord))).scalar_one()
            assert (orders, cycles, decisions) == (0, 0, 0)


# ---------------------------------------------------------------------------
# D. Collect loop: schedule, content gating, silence, digest
# ---------------------------------------------------------------------------


def _fake_scan(has_signal: bool):
    rows = [
        reporter.WatchlistScanRow(
            symbol="BTC/USDT",
            status="active",
            last_price=Decimal("100"),
            tick_size=Decimal("0.01"),
            horizons=[reporter.HorizonEvaluation("mid", "BUY" if has_signal else "HOLD", None, "trend")],
        )
    ]
    return rows, has_signal


def _trade(filled_at: datetime) -> reporter.TradeEntry:
    return reporter.TradeEntry(
        fill_id="f1",
        order_id="o1",
        client_order_id="c1",
        account_name="paper-1",
        symbol="BTC/USDT",
        side="BUY",
        horizon="mid",
        strategy_code="trend_sma_cross",
        price=Decimal("100"),
        quantity=Decimal("1"),
        notional=Decimal("100"),
        fee_quantity=Decimal("0.1"),
        fee_asset="USDT",
        realized_pnl=Decimal("5"),
        filled_at=filled_at,
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.001"),
    )


async def _queued_reports(session) -> list[SentAlert]:
    return list(
        (await session.execute(select(SentAlert).where(SentAlert.category == "watchlist_5m"))).scalars().all()
    )


@pytest.mark.asyncio
async def test_default_schedule_anchors_then_fires_on_legacy_grid(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    now = datetime(2026, 3, 5, 12, 2, 10, tzinfo=UTC)
    async with factory() as session:
        async with session.begin():
            # first ever run: clean anchor, no send (Rule 10)
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=now)) == 0
            state = await _get_state(session)
            assert state.last_5m_slot == _legacy_slot(now)
            assert await _queued_reports(session) == []

            # crossing the next 5-minute boundary: exactly one report
            later = now + timedelta(minutes=4, seconds=55)  # 12:07:05 -> slot 12:05
            assert later > state.last_5m_slot
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=later)) == 1
            alerts = await _queued_reports(session)
            assert len(alerts) == 1
            assert alerts[0].dedupe_key.startswith("scan5m:")

            # same slot again: deduped / not due
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=later)) == 0
            assert len(await _queued_reports(session)) == 1


@pytest.mark.asyncio
async def test_paused_chat_is_frozen(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    now = datetime(2026, 3, 5, 12, 2, 10, tzinfo=UTC)
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            state.report_paused = True
            await session.flush()
            later = now + timedelta(minutes=30)
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=later)) == 0
            state = await _get_state(session)
            assert state.last_5m_slot is None  # frozen: no anchor, no send
            assert await _queued_reports(session) == []


@pytest.mark.asyncio
async def test_new_signals_content_gates_on_actionable(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    base = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            state.report_content = "new_signals"
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()

            # no actionable signal: slot advances, silence kept
            async def fake_quiet(session_, *, now=None):
                return _fake_scan(False)

            monkeypatch.setattr(reporter, "scan_watchlist", fake_quiet)
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 0
            state = await _get_state(session)
            assert state.last_5m_slot == base
            assert await _queued_reports(session) == []

            # actionable BUY: one report, new-signals rendering
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()

            async def fake_buy(session_, *, now=None):
                return _fake_scan(True)

            monkeypatch.setattr(reporter, "scan_watchlist", fake_buy)
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 1
            alerts = await _queued_reports(session)
            assert len(alerts) == 1
            assert "سیگنال‌های جدید" in alerts[0].text_body
            assert "BUY" in alerts[0].text_body


@pytest.mark.asyncio
async def test_trades_content_silence_and_new_trade_filter(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    base = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            state.report_content = "trades"

            # no trades at all: silence
            async def fake_none(session_, *, since=None, until=None, limit=200):
                return []

            monkeypatch.setattr(reporter, "fetch_trades", fake_none)
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 0
            assert state.last_5m_slot == base

            # old trade + signals_only mode: still silence (nothing NEW)
            async def fake_old(session_, *, since=None, until=None, limit=200):
                return [_trade(base - timedelta(hours=3))]

            monkeypatch.setattr(reporter, "fetch_trades", fake_old)
            state = await _get_state(session)
            state.report_5m_mode = "signals_only"
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 0

            # a trade filled after the previous boundary: report goes out
            async def fake_new(session_, *, since=None, until=None, limit=200):
                return [_trade(base - timedelta(minutes=1))]

            monkeypatch.setattr(reporter, "fetch_trades", fake_new)
            state = await _get_state(session)
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 1
            alerts = await _queued_reports(session)
            assert len(alerts) == 1
            assert "خلاصهٔ معاملات" in alerts[0].text_body

            # "always" mode reports whenever trades exist — on the NEXT slot
            # (the current one already fired above, dedupe scan5m:<slot>)
            state = await _get_state(session)
            state.report_5m_mode = "always"
            state.last_5m_slot = base
            await session.flush()
            assert (
                await monitor.collect_5m_watchlist_report(
                    session, frozenset({ADMIN_ID}), now=base + timedelta(minutes=5)
                )
            ) == 1


@pytest.mark.asyncio
async def test_events_content_sends_only_on_change_no_duplicate(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    # A deterministic clock inside the 12:00-12:05 UTC window; the seeded
    # event's created_at is pinned into the NEXT window (12:00, 12:05].
    now = datetime(2026, 12, 8, 12, 2, 30, tzinfo=UTC)
    slot1 = monitor.report_slot(now, 5, "00:00")  # 12:00
    async with factory() as session:
        async with session.begin():
            owner = await factories.user(session)
            account = await factories.account(session, owner, environment="paper")
            state = await _get_state(session)
            state.report_content = "events"

            # due but nothing changed: silence, slot still advances
            state.last_5m_slot = slot1 - timedelta(minutes=5)
            await session.flush()
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=now)) == 0
            state = await _get_state(session)
            assert state.last_5m_slot == slot1
            assert await _queued_reports(session) == []

            # a rejected decision appears inside window (12:00, 12:05]:
            # exactly one report on the next boundary — no duplicate ever.
            decision = DecisionRecord(
                account_id=account.id,
                environment="paper",
                kind="entry",
                outcome="rejected",
                payload={"symbol": "BTC/USDT", "reason": "policy_wall"},
            )
            decision.created_at = now + timedelta(seconds=1)  # 12:02:31
            session.add(decision)
            await session.flush()

            assert (
                await monitor.collect_5m_watchlist_report(
                    session, frozenset({ADMIN_ID}), now=now + timedelta(minutes=3)
                )
            ) == 1
            alerts = await _queued_reports(session)
            assert len(alerts) == 1
            assert "تصمیم" in alerts[0].text_body
            assert "BTC/USDT" in alerts[0].text_body

            # the window after that: the same event is out of range -> silence
            assert (
                await monitor.collect_5m_watchlist_report(
                    session, frozenset({ADMIN_ID}), now=now + timedelta(minutes=8)
                )
            ) == 0
            assert len(await _queued_reports(session)) == 1


@pytest.mark.asyncio
async def test_signal_only_mode_filters_all_signals_content(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    base = datetime(2026, 3, 5, 12, 0, tzinfo=UTC)
    async with factory() as session:
        async with session.begin():
            state = await _get_state(session)
            state.report_5m_mode = "signals_only"
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()

            async def fake_quiet(session_, *, now=None):
                return _fake_scan(False)

            monkeypatch.setattr(reporter, "scan_watchlist", fake_quiet)
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 0
            assert await _queued_reports(session) == []

            state = await _get_state(session)
            state.last_5m_slot = base - timedelta(minutes=5)
            await session.flush()

            async def fake_buy(session_, *, now=None):
                return _fake_scan(True)

            monkeypatch.setattr(reporter, "scan_watchlist", fake_buy)
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=base)) == 1
            assert len(await _queued_reports(session)) == 1


@pytest.mark.asyncio
async def test_interval_change_reanchors_to_new_grid(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = ReportTg()
    async with factory() as session:
        async with session.begin():
            # anchor on the default grid
            now = datetime(2026, 3, 5, 12, 2, 10, tzinfo=UTC)
            await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=now)
            state = await _get_state(session)
            assert state.last_5m_slot == _legacy_slot(now)

            # owner switches to a 60-minute loop: digest re-anchors cleanly
            await _press(router, tg, session, "st:report:interval")
            await _type(router, tg, session, "60")
            state = await _get_state(session)
            assert state.report_interval_minutes == 60
            assert state.last_5m_slot is None

            # fresh anchor on the NEW grid without any report bursting out
            assert (await monitor.collect_5m_watchlist_report(session, frozenset({ADMIN_ID}), now=now)) == 0
            state = await _get_state(session)
            assert state.last_5m_slot == monitor.report_slot(now, 60, "00:00")
            assert await _queued_reports(session) == []

            # and it only fires after a full hour
            assert (
                await monitor.collect_5m_watchlist_report(
                    session, frozenset({ADMIN_ID}), now=now + timedelta(minutes=30)
                )
            ) == 0
            assert (
                await monitor.collect_5m_watchlist_report(
                    session, frozenset({ADMIN_ID}), now=now + timedelta(minutes=61)
                )
            ) == 1
