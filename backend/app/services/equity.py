from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.constants import Environment
from app.core.decimals import ZERO
from app.core.errors import StaleQuote
from app.models.live import AccountEquityMark
from app.models.market import MarketCandle, MarketDataset
from app.models.simulation import SimulationAccount, Wallet
from app.services import quotes
from app.services.risk import PortfolioState


async def _last_close(session, account: SimulationAccount, symbol: str):
    return (
        await session.execute(
            select(MarketCandle.close, MarketCandle.ts)
            .join(MarketDataset, MarketDataset.id == MarketCandle.dataset_id)
            .where(
                MarketDataset.exchange_code == account.exchange_code,
                MarketDataset.symbol == symbol,
            )
            .order_by(MarketCandle.ts.desc())
            .limit(1)
        )
    ).first()


async def account_equity_view(session, account: SimulationAccount) -> dict:
    wallets = (
        (await session.execute(select(Wallet).where(Wallet.account_id == account.id).order_by(Wallet.asset)))
        .scalars()
        .all()
    )
    total_equity = ZERO
    rendered: list[dict] = []
    for wallet in wallets:
        total = wallet.available + wallet.locked
        source = "quote_asset"
        as_of = None
        if wallet.asset == account.quote_asset:
            value = total
        else:
            symbol = f"{wallet.asset}/{account.quote_asset}"
            if account.environment == Environment.PAPER.value:
                try:
                    quote = await quotes.fresh_quote(session, account.exchange_code, symbol)
                    value, source, as_of = total * quote.mid, "live_mid", quote.as_of
                except StaleQuote:
                    last = await _last_close(session, account, symbol)
                    value = total * last[0] if last else ZERO
                    source, as_of = ("last_close", last[1]) if last else ("unpriced", None)
            else:
                last = await _last_close(session, account, symbol)
                value = total * last[0] if last else ZERO
                source, as_of = ("last_close", last[1]) if last else ("unpriced", None)
        total_equity += value
        rendered.append(
            {
                "asset": wallet.asset,
                "available": str(wallet.available),
                "locked": str(wallet.locked),
                "total": str(total),
                "value_in_quote": str(value),
                "valuation": source,
                "as_of": as_of.isoformat() if as_of else None,
            }
        )
    return {"equity": str(total_equity), "quote_asset": account.quote_asset, "wallets": rendered}


async def portfolio_state(session, account: SimulationAccount, view: dict | None = None) -> PortfolioState:
    view = view or await account_equity_view(session, account)
    equity = Decimal(view["equity"])
    today = datetime.now(UTC).date()
    peak = (
        await session.execute(
            select(func.max(AccountEquityMark.high_equity)).where(AccountEquityMark.account_id == account.id)
        )
    ).scalar_one_or_none()
    day_open = (
        await session.execute(
            select(AccountEquityMark.open_equity).where(
                AccountEquityMark.account_id == account.id,
                AccountEquityMark.day == today,
            )
        )
    ).scalar_one_or_none()
    cash = next(
        (Decimal(row["available"]) for row in view["wallets"] if row["asset"] == account.quote_asset), ZERO
    )
    exposure = {
        row["asset"]: Decimal(row["value_in_quote"])
        for row in view["wallets"]
        if row["asset"] != account.quote_asset and Decimal(row["total"]) > ZERO
    }
    return PortfolioState(
        equity=equity,
        cash=cash,
        peak_equity=max(peak or account.initial_balance, equity),
        day_start_equity=day_open if day_open is not None else equity,
        exposure_by_asset=exposure,
        exposure_by_cluster={},
        open_positions=len(exposure),
    )


async def mark_equity(session, account: SimulationAccount) -> None:
    view = await account_equity_view(session, account)
    equity = Decimal(view["equity"])
    today = datetime.now(UTC).date()
    await session.execute(
        pg_insert(AccountEquityMark)
        .values(
            account_id=account.id,
            day=today,
            open_equity=equity,
            high_equity=equity,
            last_equity=equity,
        )
        .on_conflict_do_update(
            index_elements=[AccountEquityMark.account_id, AccountEquityMark.day],
            set_={
                "high_equity": func.greatest(AccountEquityMark.high_equity, equity),
                "last_equity": equity,
            },
        )
    )


def with_clusters(state: PortfolioState, cluster_of: dict[str, str], quote_asset: str) -> PortfolioState:
    clusters: dict[str, Decimal] = {}
    for asset, value in state.exposure_by_asset.items():
        cluster = cluster_of.get(f"{asset}/{quote_asset}", asset)
        clusters[cluster] = clusters.get(cluster, ZERO) + value
    return replace(state, exposure_by_cluster=clusters)
