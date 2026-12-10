"""Comprehensive behavioral tests for CTS v4.2 Telegram `alert_worker`.

Mocking boundary (Rule 25):
- ONLY outbound HTTP transport to `https://api.telegram.org` is mocked via
  `httpx.MockTransport`.
- Real PostgreSQL (`cts_test`) and real CTS ORM models (`SimulationAccount`,
  `PaperPlan`, `PaperPlanLeg`, `Order`, `Fill`, `DecisionRecord`, `MarketDataset`,
  `MarketCandle`, `LiveQuote`, `SentAlert`, `WatchlistItem`, `LiveWindowState`,
  `AuditLog`) are used throughout.
"""

import csv
import io
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import handlers, keyboards, monitor, reporter, watchlist
from app.bot.config import BotConfig, assert_telegram_api_url, redact_secrets
from app.bot.formatting import fmt_decimal
from app.bot.telegram_client import TelegramClient
from app.core.constants import DatasetStatus, Environment, OrderSide, OrderType, PlanStatus
from app.models.audit import AuditLog
from app.models.bot import LiveWindowState, SentAlert, WatchlistItem
from app.models.feed import ExchangeInstrument, LiveQuote
from app.models.live import AccountEquityMark, PaperPlan, PaperPlanLeg
from app.models.market import MarketDataset
from app.models.portfolio import PortfolioPolicy
from app.models.simulation import DecisionRecord, Fill
from app.services.simulation_broker import OrderRequest, Quote, execute
from app.workers import alert_worker
from tests import factories

FAKE_TOKEN = "123456789:ABCDEFghijklmnopQRSTUVwxyz0123456789"
ADMIN_ID = 900000001
STRANGER_ID = 999999999


class FakeTelegramAPI:
    """In-memory mock transport standing exclusively at https://api.telegram.org."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.queued_updates: list[dict[str, Any]] = []
        self.fail_network: bool = False
        self._next_msg_id = 1000

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.telegram.org"
        if self.fail_network:
            raise httpx.ConnectError("simulated telegram network outage", request=request)

        method = request.url.path.rsplit("/", 1)[-1]
        content_type = request.headers.get("content-type", "")
        payload: dict[str, Any] = {}
        raw_body = request.content
        if "application/json" in content_type:
            payload = json.loads(raw_body.decode("utf-8"))
        else:
            payload = {"raw_multipart_len": len(raw_body), "raw_bytes": raw_body}

        self.calls.append({"method": method, "payload": payload})

        if method == "getUpdates":
            offset = payload.get("offset", 0)
            out = [u for u in self.queued_updates if u["update_id"] >= offset]
            return httpx.Response(200, json={"ok": True, "result": out})

        if method in {"sendMessage", "editMessageText", "sendDocument"}:
            self._next_msg_id += 1
            msg_id = payload.get("message_id") or self._next_msg_id
            chat_id = int(payload.get("chat_id", ADMIN_ID))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "message_id": msg_id,
                        "chat": {"id": chat_id, "type": "private"},
                    },
                },
            )

        if method == "answerCallbackQuery":
            return httpx.Response(200, json={"ok": True, "result": True})

        return httpx.Response(400, json={"ok": False, "description": f"unknown method {method}"})

    def client(self) -> TelegramClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return TelegramClient(FAKE_TOKEN, http_client=http)


async def _seed_paper_plan_bundle(db):
    owner = await factories.user(db, f"owner-{uuid.uuid4().hex[:6]}@example.test")
    acc = await factories.account(db, owner, environment=Environment.PAPER.value)
    inst = await factories.instrument(db, acc)
    ex_inst = ExchangeInstrument(
        exchange_code="binance",
        symbol_internal="BTC/USDT",
        symbol_external="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.00001"),
        min_qty=Decimal("0.00001"),
        min_notional=Decimal("5"),
        is_tradable=True,
    )
    db.add(ex_inst)
    await db.flush()

    ds = await factories.dataset_with_bars(db, owner, count=80)
    ds.instrument_id = ex_inst.id
    policy = PortfolioPolicy(user_id=owner.id, name="default-policy")
    db.add(policy)
    await db.flush()

    plan = PaperPlan(
        user_id=owner.id,
        account_id=acc.id,
        policy_id=policy.id,
        name="Alpha-Paper",
        timeframe="1h",
        hypothesis="Validate net positive trend edge after simulated fees.",
        stop_loss_pct=Decimal("3"),
        risk_per_trade_pct=Decimal("1"),
        status=PlanStatus.RUNNING.value,
    )
    db.add(plan)
    await db.flush()
    db.add(
        PaperPlanLeg(
            plan_id=plan.id,
            dataset_id=ds.id,
            instrument_id=inst.id,
            symbol="BTC/USDT",
            strategy_code="trend_sma_cross",
            strategy_version="1.0.0",
            params={"fast": 20, "slow": 50},
            horizon="mid",
            spread_bps=Decimal("5"),
        )
    )
    db.add(
        LiveQuote(
            exchange_code="binance",
            symbol_internal="BTC/USDT",
            bid=Decimal("50000.00"),
            ask=Decimal("50010.00"),
            mid=Decimal("50005.00"),
            as_of=datetime.now(UTC),
        )
    )
    await db.commit()
    return owner, acc, inst, ds, plan


# ---------------------------------------------------------------------------
# 1. Architecture, Role Guard, Secret Redaction & Outbound Host Policy
# ---------------------------------------------------------------------------


def test_role_guard_and_forbidden_credentials(monkeypatch) -> None:
    monkeypatch.setenv("CTS_ROLE", "api")
    with pytest.raises(SystemExit):
        alert_worker._require_role()

    monkeypatch.setenv("CTS_ROLE", "alert")
    alert_worker._require_role()

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("TELEGRAM_ADMIN_IDS", str(ADMIN_ID))
    monkeypatch.setenv("CTS_EXCHANGE_KEY_BINANCE", "secret")
    with pytest.raises(SystemExit):
        BotConfig.from_env()


def test_secret_redaction_and_outbound_host_lock() -> None:
    leaked = f"error calling https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage"
    cleaned = redact_secrets(leaked, (FAKE_TOKEN,))
    assert FAKE_TOKEN not in cleaned
    assert "[REDACTED_BOT_TOKEN]" in cleaned

    assert_telegram_api_url(f"https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates")
    with pytest.raises(ValueError):
        assert_telegram_api_url("https://api.binance.com/api/v3/order")
    with pytest.raises(ValueError):
        assert_telegram_api_url("http://api.telegram.org/botX/getMe")


def test_decimal_only_formatting_refuses_float() -> None:
    assert fmt_decimal(Decimal("50123.4567"), Decimal("0.01")) == "50123.45"
    with pytest.raises(TypeError):
        fmt_decimal(12.34)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Handler Registration Proof, Callback Uniqueness & Private Admin Gate
# ---------------------------------------------------------------------------


def test_all_keyboard_callbacks_are_uniquely_wired() -> None:
    router = handlers.build_router(frozenset({ADMIN_ID}))
    assert router.HANDLER_ORDER == ("document", "callback_query", "command", "free_text")
    assert len(router.document_handlers) == 1
    assert len(router.text_handlers) == 1
    assert {"start", "menu", "summary", "live", "watchlist", "health"} <= set(router.command_handlers)

    dummy_plan = PaperPlan(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        policy_id=uuid.uuid4(),
        name="PlanA",
        timeframe="1h",
        hypothesis="test hypothesis",
        stop_loss_pct=Decimal("2"),
        risk_per_trade_pct=Decimal("1"),
        status="running",
    )
    dummy_wl = WatchlistItem(
        id=uuid.uuid4(),
        symbol="BTC/USDT",
        base_asset="BTC",
        quote_asset="USDT",
        exchange_code="binance",
        status="active",
        is_default=True,
        display_order=1,
    )
    sample_markups = [
        keyboards.main_menu_kb(),
        keyboards.watch_menu_kb(),
        keyboards.base20_kb({"BTC/USDT": "active"}, 0),
        keyboards.base20_kb({"BTC/USDT": "active"}, 1),
        keyboards.watchlist_manage_kb([dummy_wl]),
        keyboards.suggestions_kb(["SOL/USDT"]),
        keyboards.live_menu_kb(True),
        keyboards.live_menu_kb(False),
        keyboards.live_window_inline_kb(),
        keyboards.export_menu_kb("csv"),
        keyboards.export_range_kb(),
        keyboards.export_format_kb("json"),
        keyboards.perf_menu_kb(),
        keyboards.plans_control_kb([dummy_plan]),
        keyboards.confirm_plan_action_kb("pause", str(dummy_plan.id)),
        keyboards.alert_quick_actions_kb(str(uuid.uuid4()), str(dummy_plan.id)),
        keyboards.settings_menu_kb("always"),
        keyboards.settings_datetime_kb("utc"),
        keyboards.settings_datetime_kb("tehran"),
        keyboards.wallet_reset_confirm_kb(),
    ]

    for markup in sample_markups:
        seen_in_keyboard: set[str] = set()
        for row in markup["inline_keyboard"]:
            for btn in row:
                cb_data = btn["callback_data"]
                assert len(cb_data.encode("utf-8")) <= 64
                assert cb_data not in seen_in_keyboard, f"duplicate button callback: {cb_data}"
                seen_in_keyboard.add(cb_data)
                assert router.resolve_callback(cb_data) is not None, f"unwired callback_data: {cb_data}"


@pytest.mark.asyncio
async def test_non_admin_and_group_chats_are_silently_dropped(db) -> None:
    fake_api = FakeTelegramAPI()
    tg = fake_api.client()
    try:
        router = handlers.build_router(frozenset({ADMIN_ID}))

        # Stranger in private chat -> silently ignored
        dropped_1 = await router.dispatch(
            db,
            tg,
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "from": {"id": STRANGER_ID},
                    "chat": {"id": STRANGER_ID, "type": "private"},
                    "text": "/start",
                },
            },
        )
        # Admin accidentally in group chat -> silently ignored (Rule 7)
        dropped_2 = await router.dispatch(
            db,
            tg,
            {
                "update_id": 2,
                "message": {
                    "message_id": 11,
                    "from": {"id": ADMIN_ID},
                    "chat": {"id": -100123456, "type": "supergroup"},
                    "text": "/summary",
                },
            },
        )
        assert dropped_1 is False
        assert dropped_2 is False
        assert fake_api.calls == []

        # Authorized admin in private chat -> handled
        accepted = await router.dispatch(
            db,
            tg,
            {
                "update_id": 3,
                "message": {
                    "message_id": 12,
                    "from": {"id": ADMIN_ID},
                    "chat": {"id": ADMIN_ID, "type": "private"},
                    "text": "/start",
                },
            },
        )
        assert accepted is True
        assert len(fake_api.calls) == 1
        assert fake_api.calls[0]["method"] == "sendMessage"
    finally:
        await tg.aclose()


# ---------------------------------------------------------------------------
# 3. Fill Alert Idempotency + Network Outage Queueing & Recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fill_alert_exact_numbers_deduplication_and_outage_recovery(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        _, acc, inst, _, _ = await _seed_paper_plan_bundle(session)
        await execute(
            session,
            acc,
            inst,
            OrderRequest(
                client_order_id="pp-fill-dedupe-001",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                quantity=Decimal("0.02"),
            ),
            Quote(
                symbol="BTC/USDT",
                bid=Decimal("50000.00"),
                ask=Decimal("50000.00"),
                mid=Decimal("50000.00"),
                ts=datetime.now(UTC),
            ),
        )
        await session.commit()

    fake_api = FakeTelegramAPI()
    tg = fake_api.client()
    cfg = BotConfig(bot_token=FAKE_TOKEN, admin_ids=frozenset({ADMIN_ID}))
    try:
        # Simulate Telegram network outage on tick 1: worker must NOT crash and must keep pending
        fake_api.fail_network = True
        stats_outage = await alert_worker.run_monitor_tick(factory, tg, cfg)
        assert stats_outage["fills_queued"] == 1
        assert stats_outage["sent"] == 0

        async with factory() as session:
            pending = (
                await session.execute(select(SentAlert).where(SentAlert.category == "fill"))
            ).scalar_one()
            assert pending.status == "pending"
            assert pending.attempts == 1
            st = await session.get(LiveWindowState, ADMIN_ID)
            assert st is not None and st.last_error_summary is not None

        # Restore network on tick 2: queued alert is delivered exactly once with accurate Decimal figures
        fake_api.fail_network = False
        stats_recovered = await alert_worker.run_monitor_tick(factory, tg, cfg)
        assert stats_recovered["fills_queued"] == 0
        assert stats_recovered["sent"] == 1

        send_calls = [c for c in fake_api.calls if c["method"] == "sendMessage"]
        assert len(send_calls) == 1
        text_sent = send_calls[0]["payload"]["text"]
        assert "BTC/USDT" in text_sent
        assert "50000.00" in text_sent
        assert "0.02000" in text_sent
        assert "1000.00" in text_sent  # notional = 0.02 * 50000
        assert "1.0000" in text_sent  # fee = 10 bps of 1000 = 1 USDT
        assert "8999.00" in text_sent  # remaining cash = 10000 - 1001

        # Tick 3 (simulating restart / subsequent poll): zero duplicate messages sent
        stats_repeat = await alert_worker.run_monitor_tick(factory, tg, cfg)
        assert stats_repeat["fills_queued"] == 0
        assert stats_repeat["sent"] == 0
        assert len([c for c in fake_api.calls if c["method"] == "sendMessage"]) == 1
    finally:
        await tg.aclose()


# ---------------------------------------------------------------------------
# 4. Smart 20-Coin Watchlist, Fuzzy Add by Name, and 5-Minute Horizon Cycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchlist_default5_add_by_name_and_5m_cycle(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    fake_api = FakeTelegramAPI()
    tg = fake_api.client()
    router = handlers.build_router(frozenset({ADMIN_ID}))
    cfg = BotConfig(bot_token=FAKE_TOKEN, admin_ids=frozenset({ADMIN_ID}))
    try:
        async with factory() as session:
            async with session.begin():
                items = await watchlist.ensure_default_watchlist(session)
                assert [i.symbol for i in items] == [
                    "BTC/USDT",
                    "ETH/USDT",
                    "SOL/USDT",
                    "BNB/USDT",
                    "XRP/USDT",
                ]

        # User clicks "Add coin by name" then types "cardano"
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 10,
                        "callback_query": {
                            "id": "cq-1",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 50,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": "wl:add_prompt",
                        },
                    },
                )
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 11,
                        "message": {
                            "message_id": 51,
                            "from": {"id": ADMIN_ID},
                            "chat": {"id": ADMIN_ID, "type": "private"},
                            "text": "cardano",
                        },
                    },
                )

        async with factory() as session:
            ada = (
                await session.execute(select(WatchlistItem).where(WatchlistItem.symbol == "ADA/USDT"))
            ).scalar_one_or_none()
            assert ada is not None and ada.status == "active"

        # Ambiguous input ("ava") suggests AVAX/USDT
        async with factory() as session:
            async with session.begin():
                st = await monitor.ensure_chat_state(session, ADMIN_ID)
                st.awaiting_input = "watchlist_add"
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 12,
                        "message": {
                            "message_id": 52,
                            "from": {"id": ADMIN_ID},
                            "chat": {"id": ADMIN_ID, "type": "private"},
                            "text": "avalanch",
                        },
                    },
                )
        last_msg = fake_api.calls[-1]["payload"]
        cb_values = [b["callback_data"] for r in last_msg["reply_markup"]["inline_keyboard"] for b in r]
        assert any("AVAX" in v for v in cb_values)

        # 5-minute cycle: initial tick anchors slot cleanly without spam (Rule 10),
        # next 5m boundary emits compact report once and deduplicates within slot.
        t0 = datetime(2026, 12, 8, 12, 0, 10, tzinfo=UTC)
        t1 = datetime(2026, 12, 8, 12, 5, 10, tzinfo=UTC)
        await alert_worker.run_monitor_tick(factory, tg, cfg, now=t0)
        res_slot = await alert_worker.run_monitor_tick(factory, tg, cfg, now=t1)
        assert res_slot["scan5m_queued"] == 1
        assert res_slot["sent"] == 1

        res_dup = await alert_worker.run_monitor_tick(factory, tg, cfg, now=t1 + timedelta(seconds=20))
        assert res_dup["scan5m_queued"] == 0
    finally:
        await tg.aclose()


# ---------------------------------------------------------------------------
# 5. Live Trades Window (editMessageText in-place) + Two-Step Plan Confirmation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_live_window_edits_in_place_and_two_step_plan_control(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        _, acc, inst, ds, plan = await _seed_paper_plan_bundle(session)
        plan_id = plan.id
        ds_id = ds.id

    fake_api = FakeTelegramAPI()
    tg = fake_api.client()
    router = handlers.build_router(frozenset({ADMIN_ID}))
    cfg = BotConfig(
        bot_token=FAKE_TOKEN,
        admin_ids=frozenset({ADMIN_ID}),
        live_window_min_refresh_seconds=5,
    )
    try:
        # Open Live Window via /live
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 20,
                        "message": {
                            "message_id": 60,
                            "from": {"id": ADMIN_ID},
                            "chat": {"id": ADMIN_ID, "type": "private"},
                            "text": "/live",
                        },
                    },
                )

        # Execute a trade so live window content changes -> monitor edits same message_id
        async with factory() as session:
            acc_row = await session.get(type(acc), acc.id)
            inst_row = await session.get(type(inst), inst.id)
            await execute(
                session,
                acc_row,
                inst_row,
                OrderRequest(
                    client_order_id="pp-live-win-001",
                    side=OrderSide.BUY,
                    order_type=OrderType.MARKET,
                    quantity=Decimal("0.01"),
                ),
                Quote(
                    symbol="BTC/USDT",
                    bid=Decimal("50000"),
                    ask=Decimal("50010"),
                    mid=Decimal("50005"),
                    ts=datetime.now(UTC),
                ),
            )
            await session.commit()

        future_now = datetime.now(UTC) + timedelta(seconds=30)
        tick = await alert_worker.run_monitor_tick(factory, tg, cfg, now=future_now)
        assert tick["windows_updated"] == 1
        assert any(c["method"] == "editMessageText" for c in fake_api.calls)

        # Two-step confirmation: `pl:ask:pause:{plan_id}` MUST NOT change status yet
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 21,
                        "callback_query": {
                            "id": "cq-ask",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 70,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": f"pl:ask:pause:{plan_id}",
                        },
                    },
                )
        async with factory() as session:
            still_running = await session.get(PaperPlan, plan_id)
            assert still_running is not None
            assert still_running.status == PlanStatus.RUNNING.value

        # Confirming `pl:do:pause:{plan_id}` atomically pauses plan + writes AuditLog
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 22,
                        "callback_query": {
                            "id": "cq-do",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 70,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": f"pl:do:pause:{plan_id}",
                        },
                    },
                )
        async with factory() as session:
            paused = await session.get(PaperPlan, plan_id)
            assert paused is not None
            assert paused.status == PlanStatus.PAUSED.value
            audit = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "paper_plan.status.telegram",
                        AuditLog.target_id == str(plan_id),
                    )
                )
            ).scalar_one_or_none()
            assert audit is not None and audit.outcome == PlanStatus.PAUSED.value

        # Critical alerts: quarantining dataset + drawdown_halt DecisionRecord triggers red alert
        async with factory() as session:
            ds_row = await session.get(MarketDataset, ds_id)
            assert ds_row is not None
            ds_row.status = DatasetStatus.QUARANTINED.value
            session.add(
                DecisionRecord(
                    account_id=acc.id,
                    environment=Environment.PAPER.value,
                    kind="allocation",
                    outcome="rejected",
                    reason="drawdown_halt",
                    payload={"symbol": "BTC/USDT"},
                )
            )
            session.add(
                AccountEquityMark(
                    account_id=acc.id,
                    day=date(2026, 12, 8),
                    open_equity=Decimal("10000"),
                    high_equity=Decimal("10100"),
                    last_equity=Decimal("9990"),
                )
            )
            await session.commit()

        crit_tick = await alert_worker.run_monitor_tick(factory, tg, cfg, now=future_now)
        assert crit_tick["critical_queued"] >= 2
        assert crit_tick["equity_queued"] == 1
    finally:
        await tg.aclose()


# ---------------------------------------------------------------------------
# 6. CSV / JSON / Custom Date-Range Exports & Net PnL Win-Rate Accuracy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exports_csv_json_and_realized_pnl_win_rate(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        _, acc, inst, _, _ = await _seed_paper_plan_bundle(session)
        # Buy 0.1 BTC @ 50,000 (notional=5,000, fee=5 USDT)
        await execute(
            session,
            acc,
            inst,
            OrderRequest(
                client_order_id="pp-exp-buy-1",
                side=OrderSide.BUY,
                order_type=OrderType.MARKET,
                quantity=Decimal("0.1"),
            ),
            Quote(
                symbol="BTC/USDT",
                bid=Decimal("50000"),
                ask=Decimal("50000"),
                mid=Decimal("50000"),
                ts=datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
            ),
        )
        # Sell 0.1 BTC @ 52,000 (notional=5,200, fee=5.2 USDT -> net PnL = +189.80 USDT)
        await execute(
            session,
            acc,
            inst,
            OrderRequest(
                client_order_id="pp-exp-sell-1",
                side=OrderSide.SELL,
                order_type=OrderType.MARKET,
                quantity=Decimal("0.1"),
            ),
            Quote(
                symbol="BTC/USDT",
                bid=Decimal("52000"),
                ask=Decimal("52000"),
                mid=Decimal("52000"),
                ts=datetime(2026, 12, 6, 10, 0, tzinfo=UTC),
            ),
        )
        # Normalize filled_at timestamps for deterministic custom range filtering
        fills = list((await session.execute(select(Fill).order_by(Fill.created_at.asc()))).scalars().all())
        fills[0].filled_at = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
        fills[1].filled_at = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
        await session.commit()

    async with factory() as session:
        snap = await reporter.compute_performance(session)
        assert snap.initial_balance == Decimal("10000")
        assert snap.current_equity == Decimal("10189.80")
        assert snap.net_pnl == Decimal("189.80")
        assert snap.closed_round_trips == 1
        assert snap.winning_round_trips == 1
        assert snap.win_rate_pct == Decimal("100")

        trades = await reporter.fetch_trades(
            session,
            since=datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
            until=datetime(2026, 12, 7, 0, 0, tzinfo=UTC),
        )
        assert len(trades) == 2

        _, csv_bytes, csv_name = reporter.build_export_payload(trades, snap, "csv", label="custom")
        assert csv_bytes is not None and csv_name.endswith(".csv")
        parsed_csv = list(csv.DictReader(io.StringIO(csv_bytes.decode("utf-8"))))
        assert len(parsed_csv) == 2
        assert parsed_csv[0]["realized_pnl"] == "189.80"

        _, json_bytes, json_name = reporter.build_export_payload(trades, snap, "json", label="custom")
        assert json_bytes is not None and json_name.endswith(".json")
        parsed_json = json.loads(json_bytes.decode("utf-8"))
        assert parsed_json["live_trading_supported"] is False
        assert parsed_json["summary"]["net_pnl"] == "189.80"

    # End-to-end custom date range via Telegram free-text handler
    fake_api = FakeTelegramAPI()
    tg = fake_api.client()
    router = handlers.build_router(frozenset({ADMIN_ID}))
    try:
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 30,
                        "callback_query": {
                            "id": "cq-custom",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 80,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": "ex:custom_prompt",
                        },
                    },
                )
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 31,
                        "message": {
                            "message_id": 81,
                            "from": {"id": ADMIN_ID},
                            "chat": {"id": ADMIN_ID, "type": "private"},
                            "text": "2026-12-05 00:00 .. 2026-12-07 00:00",
                        },
                    },
                )
        assert any(c["method"] == "sendDocument" for c in fake_api.calls)
    finally:
        await tg.aclose()


@pytest.mark.asyncio
async def test_callback_press_is_acked_before_handler_runs(db) -> None:
    """Telegram expires callback queries in ~30s: ack first, handler second."""
    fake_api = FakeTelegramAPI()
    tg = fake_api.client()
    try:
        router = handlers.build_router(frozenset({ADMIN_ID}))
        seen: list[str] = []

        async def probe(session, client, ctx, data):
            seen.append("handler")
            await client.send_message(ctx.chat_id, "handler-ran")

        router.callback_exact["diag:probe"] = probe

        handled = await router.dispatch(
            db,
            tg,
            {
                "update_id": 77,
                "callback_query": {
                    "id": "cbq-77",
                    "from": {"id": ADMIN_ID},
                    "data": "diag:probe",
                    "message": {
                        "message_id": 5,
                        "chat": {"id": ADMIN_ID, "type": "private"},
                        "date": int(datetime.now(UTC).timestamp()),
                    },
                },
            },
        )
        assert handled is True
        methods = [c["method"] for c in fake_api.calls]
        assert methods[0] == "answerCallbackQuery"
        assert "sendMessage" in methods
        assert seen == ["handler"]
    finally:
        await tg.aclose()


def test_update_age_seconds_reads_message_and_callback_dates() -> None:
    now_ts = 1_800_000_000
    fresh_msg = {"message": {"date": now_ts - 5}}
    stale_cb = {
        "callback_query": {
            "message": {"date": now_ts - 4000},
        }
    }
    no_date = {"message": {"text": "/start"}}

    assert alert_worker.update_age_seconds(fresh_msg, now_ts) == 5
    assert alert_worker.update_age_seconds(stale_cb, now_ts) == 4000
    assert alert_worker.update_age_seconds(no_date, now_ts) is None
    # Anything beyond the window threshold is droppable backlog.
    assert alert_worker.update_age_seconds(stale_cb, now_ts) > alert_worker.STALE_UPDATE_SECONDS


async def test_worker_error_push_dedupes_per_day_and_updates_state(session_factory) -> None:
    """_record_worker_error persists last_error AND queues one deduped push."""
    from sqlalchemy import delete

    from app.workers.alert_worker import _record_worker_error

    admin_ids = frozenset({99887766})
    async with session_factory() as session:
        async with session.begin():
            await session.execute(delete(SentAlert).where(SentAlert.chat_id == 99887766))

    summary = "unit-test worker failure (synthetic)"
    await _record_worker_error(session_factory, admin_ids, summary)
    # Second identical failure the same day must NOT double-notify.
    await _record_worker_error(session_factory, admin_ids, summary)

    async with session_factory() as session:
        rows = list((await session.execute(select(SentAlert).where(SentAlert.chat_id == 99887766))).scalars())
        state = await session.get(LiveWindowState, 99887766)
    assert len(rows) == 1
    assert rows[0].category == "error"
    assert rows[0].status == "pending"
    assert rows[0].dedupe_key.startswith("worker_error:")
    assert summary[:50] in rows[0].text_body
    assert state is not None
    assert summary[:50] in (state.last_error_summary or "")
    assert state.last_error_at is not None

    # A different error text the same day is a new notification.
    await _record_worker_error(session_factory, admin_ids, "another synthetic failure")
    async with session_factory() as session:
        rows = list((await session.execute(select(SentAlert).where(SentAlert.chat_id == 99887766))).scalars())
    assert len(rows) == 2
