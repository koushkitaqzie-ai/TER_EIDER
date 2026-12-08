"""Owner-confirmed PAPER wallet reset flow (Telegram bot + paper_service).

Covers:
- amount parsing rules for the free-text wallet-reset input,
- router registration of the two-step `wal:*` confirmation flow,
- DB semantics of `paper_service.reset_paper_wallet` (wipe + refund + audit),
- `paper_service.resolve_primary_paper_account` account selection.
"""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.bot import handlers, keyboards
from app.bot.handlers import _parse_wallet_amount
from app.core.constants import Environment, OrderSide, OrderType
from app.models.audit import AuditLog
from app.models.live import AccountEquityMark, PaperPlan
from app.models.portfolio import PortfolioPolicy
from app.models.simulation import (
    DecisionRecord,
    Fill,
    Order,
    SimulationAccount,
    Wallet,
)
from app.services import paper_service
from tests import factories


def test_parse_wallet_amount_accepts_plain_and_decorated_values() -> None:
    assert _parse_wallet_amount("50") == Decimal("50")
    assert _parse_wallet_amount(" 75 USDT ") == Decimal("75")
    assert _parse_wallet_amount("$1,250.5") == Decimal("1250.5")
    assert _parse_wallet_amount("0.0001") == Decimal("0.0001")
    assert _parse_wallet_amount("10000000") == Decimal("10000000")


def test_parse_wallet_amount_rejects_invalid_values() -> None:
    for bad in ("", "   ", "abc", "0", "-5", "NaN", "Infinity", "-Infinity", "10000001", "$"):
        assert _parse_wallet_amount(bad) is None, bad


def test_router_registers_two_step_wallet_reset_flow() -> None:
    router = handlers.build_router(frozenset({900000001}))
    for key in ("wal:ask", "wal:do", "wal:cancel", "input:cancel"):
        assert key in router.callback_exact

    settings_kb = keyboards.settings_menu_kb("always")
    labels = [btn["callback_data"] for row in settings_kb["inline_keyboard"] for btn in row]
    assert "wal:ask" in labels

    confirm_kb = keyboards.wallet_reset_confirm_kb()
    confirm_labels = [btn["callback_data"] for row in confirm_kb["inline_keyboard"] for btn in row]
    assert "wal:do" in confirm_labels
    assert "wal:cancel" in confirm_labels


async def _seed_trading_state(session, account: SimulationAccount) -> None:
    instrument = await factories.instrument(session, account)
    session.add(
        Order(
            account_id=account.id,
            instrument_id=instrument.id,
            environment=Environment.PAPER.value,
            client_order_id="reset-test-1",
            side=OrderSide.BUY.value,
            order_type=OrderType.MARKET.value,
            quantity=Decimal("1"),
            status="filled",
            filled_quantity=Decimal("1"),
            avg_fill_price=Decimal("100"),
            submitted_at=datetime.now(UTC),
            resolved_at=datetime.now(UTC),
        )
    )
    await session.flush()
    order = (await session.execute(select(Order).where(Order.account_id == account.id))).scalar_one()
    session.add(
        Fill(
            order_id=order.id,
            quantity=Decimal("1"),
            price=Decimal("100"),
            fee_asset="USDT",
            fee_quantity=Decimal("0.1"),
            filled_at=datetime.now(UTC),
        )
    )
    session.add(
        DecisionRecord(
            account_id=account.id,
            environment=Environment.PAPER.value,
            kind="entry",
            outcome="accepted",
            payload={},
        )
    )
    session.add(
        AccountEquityMark(
            account_id=account.id,
            day=date(2026, 12, 8),
            open_equity=Decimal("10000"),
            high_equity=Decimal("10100"),
            last_equity=Decimal("9900"),
        )
    )
    session.add(
        Wallet(
            account_id=account.id,
            asset="BTC",
            available=Decimal("0.5"),
            locked=Decimal("0"),
        )
    )
    await session.flush()


async def test_reset_paper_wallet_wipes_history_and_refunds(db) -> None:
    owner = await factories.user(db)
    account = await factories.account(db, owner, environment=Environment.PAPER.value)
    await _seed_trading_state(db, account)

    policy = PortfolioPolicy(user_id=owner.id, name="reset-policy")
    db.add(policy)
    await db.flush()
    db.add(
        PaperPlan(
            user_id=owner.id,
            account_id=account.id,
            policy_id=policy.id,
            name="reset-plan",
            timeframe="1h",
            hypothesis="hypothesis",
            stop_loss_pct=Decimal("3"),
            risk_per_trade_pct=Decimal("1"),
            status="running",
        )
    )
    await db.flush()

    stats = await paper_service.reset_paper_wallet(
        db,
        new_balance=Decimal("50"),
        admin_telegram_id=900000001,
        account=account,
    )
    await db.commit()

    assert stats["created"] is False
    assert stats["old_balance"] == Decimal("10000")
    assert stats["orders_deleted"] == 1
    assert stats["fills_deleted"] == 1
    assert stats["decisions_deleted"] == 1
    assert stats["marks_deleted"] == 1

    refreshed = await db.get(SimulationAccount, account.id)
    assert refreshed is not None
    assert refreshed.initial_balance == Decimal("50")

    wallets = list((await db.execute(select(Wallet).where(Wallet.account_id == account.id))).scalars().all())
    quote = next(w for w in wallets if w.asset == "USDT")
    base = next(w for w in wallets if w.asset == "BTC")
    assert quote.available == Decimal("50")
    assert quote.locked == Decimal("0")
    assert base.available == Decimal("0")
    assert base.locked == Decimal("0")

    assert (
        await db.execute(select(Order).where(Order.account_id == account.id))
    ).scalar_one_or_none() is None
    assert (
        await db.execute(select(DecisionRecord).where(DecisionRecord.account_id == account.id))
    ).scalar_one_or_none() is None
    assert (
        await db.execute(select(AccountEquityMark).where(AccountEquityMark.account_id == account.id))
    ).scalar_one_or_none() is None

    plan = (await db.execute(select(PaperPlan).where(PaperPlan.account_id == account.id))).scalar_one()
    assert plan.status == "running"  # plans survive the reset untouched

    audit = (
        await db.execute(select(AuditLog).where(AuditLog.action == "wallet.reset.telegram"))
    ).scalar_one()
    assert audit.target_id == str(account.id)
    assert audit.detail["new_initial_balance"] == "50"
    assert audit.detail["telegram_admin_id"] == 900000001


async def test_reset_paper_wallet_creates_new_wallet_when_none_exists(db) -> None:
    await factories.user(db)

    stats = await paper_service.reset_paper_wallet(
        db,
        new_balance=Decimal("50"),
        admin_telegram_id=900000001,
        account=None,
    )
    await db.commit()

    assert stats["created"] is True
    assert stats["account"].environment == Environment.PAPER.value
    assert stats["account"].initial_balance == Decimal("50")

    quote = (
        await db.execute(
            select(Wallet).where(
                Wallet.account_id == stats["account"].id,
                Wallet.asset == "USDT",
            )
        )
    ).scalar_one()
    assert quote.available == Decimal("50")

    audit = (
        await db.execute(select(AuditLog).where(AuditLog.action == "wallet.create.telegram"))
    ).scalar_one()
    assert audit.detail["new_balance"] == "50"


async def test_reset_paper_wallet_requires_owner_for_creation(db) -> None:
    with pytest.raises(LookupError):
        await paper_service.reset_paper_wallet(
            db,
            new_balance=Decimal("50"),
            admin_telegram_id=900000001,
            account=None,
        )


async def test_resolve_primary_prefers_plan_linked_account(db) -> None:
    owner = await factories.user(db)
    account_a = await factories.account(db, owner, environment=Environment.PAPER.value)
    account_b = await factories.account(db, owner, environment=Environment.PAPER.value)

    policy = PortfolioPolicy(user_id=owner.id, name="resolve-policy")
    db.add(policy)
    await db.flush()
    db.add(
        PaperPlan(
            user_id=owner.id,
            account_id=account_b.id,
            policy_id=policy.id,
            name="resolve-plan",
            timeframe="1h",
            hypothesis="hypothesis",
            stop_loss_pct=Decimal("3"),
            risk_per_trade_pct=Decimal("1"),
            status="draft",
        )
    )
    await db.flush()

    resolved = await paper_service.resolve_primary_paper_account(db)
    assert resolved is not None
    assert resolved.id == account_b.id
    assert resolved.id != account_a.id
