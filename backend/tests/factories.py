import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.core.security import hash_password
from app.models.account import User
from app.models.market import (
    MarketCandle,
    MarketDataset,
)
from app.models.simulation import (
    Instrument,
    SimulationAccount,
    Wallet,
)


async def user(
    session,
    email: str = "owner@example.test",
) -> User:
    row = User(
        email=email,
        password_hash=hash_password("correct-horse-battery-staple"),
        role="owner",
        is_active=True,
    )
    session.add(row)
    await session.flush()
    return row


async def account(
    session,
    owner: User,
    environment: str = "demo",
) -> SimulationAccount:
    row = SimulationAccount(
        user_id=owner.id,
        name=f"{environment}-{uuid.uuid4().hex[:6]}",
        environment=environment,
        exchange_code="binance",
        quote_asset="USDT",
        initial_balance=Decimal("10000"),
        taker_fee_bps=10,
        slippage_bps=5,
    )
    session.add(row)
    await session.flush()
    session.add(
        Wallet(
            account_id=row.id,
            asset="USDT",
            available=Decimal("10000"),
            locked=Decimal("0"),
        )
    )
    await session.flush()
    return row


async def instrument(
    session,
    account_row: SimulationAccount,
) -> Instrument:
    row = Instrument(
        account_id=account_row.id,
        symbol="BTC/USDT",
        base_asset="BTC",
        quote_asset="USDT",
        tick_size=Decimal("0.01"),
        qty_step=Decimal("0.00001"),
        min_qty=Decimal("0.00001"),
        min_notional=Decimal("5"),
    )
    session.add(row)
    await session.flush()
    return row


async def dataset_with_bars(
    session,
    owner: User,
    count: int = 300,
) -> MarketDataset:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    row = MarketDataset(
        user_id=owner.id,
        name=f"dataset-{uuid.uuid4().hex[:6]}",
        exchange_code="binance",
        symbol="BTC/USDT",
        base_asset="BTC",
        quote_asset="USDT",
        timeframe="1h",
        source="test",
        checksum="test-checksum",
        row_count=count,
        first_ts=start,
        last_ts=start + timedelta(hours=count - 1),
    )
    session.add(row)
    await session.flush()
    price = Decimal("100")
    for index in range(count):
        price += Decimal("0.1")
        session.add(
            MarketCandle(
                dataset_id=row.id,
                ts=start + timedelta(hours=index),
                open=price,
                high=price + Decimal("1"),
                low=price - Decimal("1"),
                close=price,
                volume=Decimal("1000"),
            )
        )
    await session.flush()
    return row
