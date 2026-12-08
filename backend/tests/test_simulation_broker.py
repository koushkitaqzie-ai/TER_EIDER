from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.constants import (
    OrderSide,
    OrderType,
)
from app.models.simulation import Wallet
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
