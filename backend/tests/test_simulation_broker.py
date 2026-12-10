from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.constants import (
    OrderSide,
    OrderStatus,
    OrderType,
)
from app.models.simulation import Fill, Instrument, Wallet
from app.services.simulation_broker import (
    OrderRequest,
    Quote,
    execute,
)
from tests.factories import (
    account,
    instrument,
    user,
)


@pytest.mark.asyncio
async def test_client_order_id_is_idempotent(db) -> None:
    owner = await user(db)
    account_row = await account(db, owner)
    instrument_row = await instrument(
        db,
        account_row,
    )
    request = OrderRequest(
        client_order_id="test-order-0001",
        side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("0.1"),
    )
    quote = Quote(
        symbol="BTC/USDT",
        bid=Decimal("99"),
        ask=Decimal("100"),
        mid=Decimal("99.5"),
        ts=datetime.now(UTC),
    )
    first = await execute(
        db,
        account_row,
        instrument_row,
        request,
        quote,
    )
    second = await execute(
        db,
        account_row,
        instrument_row,
        request,
        quote,
    )
    assert first.id == second.id


@pytest.mark.asyncio
async def test_buy_updates_wallets(db) -> None:
    owner = await user(
        db,
        "wallet@example.test",
    )
    account_row = await account(db, owner)
    instrument_row = await instrument(
        db,
        account_row,
    )
    await execute(
        db,
        account_row,
        instrument_row,
        OrderRequest(
            client_order_id="test-order-0002",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("0.1"),
        ),
        Quote(
            symbol="BTC/USDT",
            bid=Decimal("99"),
            ask=Decimal("100"),
            mid=Decimal("99.5"),
            ts=datetime.now(UTC),
        ),
    )
    btc = (
        await db.execute(
            select(Wallet).where(
                Wallet.account_id == account_row.id,
                Wallet.asset == "BTC",
            )
        )
    ).scalar_one()
    assert btc.available == Decimal("0.1")


async def _wallet_row(db, account_id, asset: str):
    return (
        (await db.execute(select(Wallet).where(Wallet.account_id == account_id, Wallet.asset == asset)))
        .scalars()
        .first()
    )


async def _wallet_total(db, account_id, asset: str) -> Decimal:
    row = await _wallet_row(db, account_id, asset)
    return (row.available + row.locked) if row is not None else Decimal("0")


async def _usd_instrument(db, account_row):
    row = Instrument(
        account_id=account_row.id,
        symbol="AVA/USD",
        base_asset="AVA",
        quote_asset="USD",
        tick_size=Decimal("0.0001"),
        qty_step=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        min_notional=Decimal("5"),
    )
    db.add(row)
    await db.flush()
    return row


@pytest.mark.asyncio
async def test_usd_pair_settles_in_single_quote_pool(db) -> None:
    """AVA/USD trades settle cash in the USDT wallet (1:1 PAPER FX).

    The USD wallet must never hold value, so total capital is conserved:
    buy + sell round-trip only ever pays fees out of the single pool.
    """
    owner = await user(db, "usd-pair@example.test")
    account_row = await account(db, owner)
    instrument_row = await _usd_instrument(db, account_row)
    initial = Decimal("10000")

    buy = await execute(
        db,
        account_row,
        instrument_row,
        OrderRequest(
            client_order_id="usd-pair-buy-0001",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("20"),
        ),
        Quote(
            symbol="AVA/USD",
            bid=Decimal("0.4999"),
            ask=Decimal("0.50"),
            mid=Decimal("0.49995"),
            ts=datetime.now(UTC),
        ),
    )
    assert buy.status == OrderStatus.FILLED.value
    # notional 10 >= min_notional 5; fee 10 * 10bps = 0.01
    cost = Decimal("10.01")
    assert await _wallet_total(db, account_row.id, "USDT") == initial - cost
    assert await _wallet_total(db, account_row.id, "AVA") == Decimal("20")
    # The foreign-quote wallet is never funded (row absent or zero) — this
    # is what keeps account_equity_view from ever double-counting capital.
    usd_row = await _wallet_row(db, account_row.id, "USD")
    assert usd_row is None or (usd_row.available + usd_row.locked) == Decimal("0")
    # Conservation at trade price: pool + foreign(0) + base value = initial - fee
    assert await _wallet_total(db, account_row.id, "USDT") + await _wallet_total(
        db, account_row.id, "USD"
    ) + await _wallet_total(db, account_row.id, "AVA") * Decimal("0.50") == initial - Decimal("0.01")
    buy_fill = (await db.execute(select(Fill).where(Fill.order_id == buy.id))).scalar_one()
    assert buy_fill.fee_asset == "USDT"

    sell = await execute(
        db,
        account_row,
        instrument_row,
        OrderRequest(
            client_order_id="usd-pair-sell-0001",
            side=OrderSide.SELL,
            order_type=OrderType.MARKET,
            quantity=Decimal("20"),
        ),
        Quote(
            symbol="AVA/USD",
            bid=Decimal("0.50"),
            ask=Decimal("0.5001"),
            mid=Decimal("0.50005"),
            ts=datetime.now(UTC),
        ),
    )
    assert sell.status == OrderStatus.FILLED.value
    # proceeds 10 - fee 0.01 credit the USDT pool; AVA flat; USD still zero
    assert await _wallet_total(db, account_row.id, "USDT") == initial - Decimal("0.02")
    assert await _wallet_total(db, account_row.id, "AVA") == Decimal("0")
    assert await _wallet_total(db, account_row.id, "USD") == Decimal("0")
    sell_fill = (await db.execute(select(Fill).where(Fill.order_id == sell.id))).scalar_one()
    assert sell_fill.fee_asset == "USDT"


@pytest.mark.asyncio
async def test_usd_pair_still_rejects_when_quote_pool_truly_insufficient(db) -> None:
    """The 1:1 equivalence must not bypass the cash guard."""
    owner = await user(db, "usd-poor@example.test")
    account_row = await account(db, owner)
    instrument_row = await _usd_instrument(db, account_row)
    usdt = await _wallet_row(db, account_row.id, "USDT")
    usdt.available = Decimal("5")
    await db.flush()

    order = await execute(
        db,
        account_row,
        instrument_row,
        OrderRequest(
            client_order_id="usd-pair-buy-0002",
            side=OrderSide.BUY,
            order_type=OrderType.MARKET,
            quantity=Decimal("20"),
        ),
        Quote(
            symbol="AVA/USD",
            bid=Decimal("0.4999"),
            ask=Decimal("0.50"),
            mid=Decimal("0.49995"),
            ts=datetime.now(UTC),
        ),
    )
    assert order.status == OrderStatus.REJECTED.value
    assert order.reject_reason == "insufficient_cash"
    assert await _wallet_total(db, account_row.id, "USDT") == Decimal("5")
    assert await _wallet_total(db, account_row.id, "AVA") == Decimal("0")
