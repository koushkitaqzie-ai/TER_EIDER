"""Baseline backtest of the four horizon strategies over stored candles.

Read-only against the configured database: for every active watchlist
symbol it picks the latest dataset (same selection rule the live report
uses), replays it through the exact `HORIZON_PROBES` strategies that
power the Telegram report, and writes a markdown report.

Usage:
    CTS_DATABASE_URL=... CTS_SECRET_KEY=... \\
        python -m scripts.run_backtest_baseline [--out PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.reporter import HORIZON_PROBES
from app.models.bot import WatchlistItem
from app.models.market import MarketDataset
from app.models.simulation import SimulationAccount
from app.services import strategies
from app.services.backtest_engine import BacktestConfig, BacktestResult, run
from app.services.backtest_service import load_bars

INITIAL_CASH = Decimal("1000")
DEFAULT_FEE_BPS = 10
DEFAULT_SLIPPAGE_BPS = 5


def _fmt(value: Decimal, places: int = 2) -> str:
    return f"{value:.{places}f}"


async def _costs(session) -> tuple[int, int]:
    account = (
        await session.execute(select(SimulationAccount).where(SimulationAccount.is_active.is_(True)).limit(1))
    ).scalar_one_or_none()
    if account is None:
        return DEFAULT_FEE_BPS, DEFAULT_SLIPPAGE_BPS
    return int(account.taker_fee_bps), int(account.slippage_bps)


async def _symbols(session) -> list[str]:
    rows = (await session.execute(select(WatchlistItem.symbol).distinct())).scalars().all()
    return sorted(rows)


async def _latest_dataset(session, symbol: str) -> MarketDataset | None:
    # Same selection rule as the live report (app/bot/reporter.py).
    return (
        await session.execute(
            select(MarketDataset)
            .where(MarketDataset.symbol == symbol)
            .order_by(MarketDataset.last_ts.desc().nullslast(), MarketDataset.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def main(out_path: Path) -> int:
    try:
        return await _run(out_path)
    except Exception:
        import traceback

        out_path.write_text(
            "# Backtest baseline report — FAILED\n\n```\n" + traceback.format_exc() + "\n```\n",
            encoding="utf-8",
        )
        raise


async def _run(out_path: Path) -> int:
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")

    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    rows: list[dict] = []
    skipped: list[str] = []
    data_notes: list[str] = []

    async with session_factory() as session:
        fee_bps, slippage_bps = await _costs(session)
        symbols = await _symbols(session)
        if not symbols:
            raise RuntimeError("watchlist is empty")

        config = BacktestConfig(
            initial_cash=INITIAL_CASH,
            fee_bps=Decimal(fee_bps),
            slippage_bps=Decimal(slippage_bps),
        )

        for symbol in symbols:
            dataset = await _latest_dataset(session, symbol)
            if dataset is None:
                skipped.append(f"{symbol}: no dataset")
                continue
            try:
                bars = await load_bars(session, dataset.id)
            except Exception as exc:  # quarantined / empty dataset
                skipped.append(f"{symbol}: {exc}")
                continue
            data_notes.append(
                f"{symbol}: {len(bars)} bars, "
                f"{bars[0].ts:%Y-%m-%d %H:%M} .. {bars[-1].ts:%Y-%m-%d %H:%M} (UTC)"
            )

            for horizon, (code, params) in HORIZON_PROBES.items():
                strategy = strategies.build(code, "1.0.0", params)
                if len(bars) < strategy.warmup():
                    skipped.append(f"{symbol}/{horizon}: {len(bars)} bars < warmup {strategy.warmup()}")
                    continue
                result: BacktestResult = run(bars, strategy, config)
                ret = (result.final_equity / INITIAL_CASH - Decimal(1)) * Decimal(100)
                rows.append(
                    {
                        "symbol": symbol,
                        "horizon": horizon,
                        "strategy": code,
                        "trades": result.trade_count,
                        "win_rate": result.win_rate_pct,
                        "return_pct": ret,
                        "max_dd": result.max_drawdown_pct,
                        "final": result.final_equity,
                        "avg_bars": result.avg_bars_held,
                    }
                )

    await engine.dispose()

    # ---- aggregate per horizon -------------------------------------------------
    aggregates: dict[str, dict] = {}
    for row in rows:
        agg = aggregates.setdefault(
            row["horizon"],
            {
                "strategy": row["strategy"],
                "symbols": 0,
                "trades": 0,
                "win_num": Decimal(0),
                "returns": [],
                "worst_dd": Decimal(0),
            },
        )
        agg["symbols"] += 1
        agg["trades"] += row["trades"]
        agg["win_num"] += row["win_rate"] * row["trades"]
        agg["returns"].append(row["return_pct"])
        agg["worst_dd"] = max(agg["worst_dd"], row["max_dd"])

    horizon_order = list(HORIZON_PROBES)
    now = datetime.now(UTC)

    lines: list[str] = []
    lines.append("# Backtest baseline report")
    lines.append("")
    lines.append(f"- Generated: `{now:%Y-%m-%d %H:%M} UTC`")
    lines.append(
        f"- Costs: fee `{fee_bps}` bps, slippage `{slippage_bps}` bps, "
        f"initial cash `{INITIAL_CASH}` per symbol, allocation `80%`"
    )
    lines.append("- Strategies: exact `HORIZON_PROBES` configs used by the live Telegram report")
    lines.append("")
    lines.append("## Aggregate by horizon")
    lines.append("")
    lines.append("| horizon | strategy | symbols | trades | win rate % | avg return % | worst maxDD % |")
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    for horizon in horizon_order:
        agg_row = aggregates.get(horizon)
        if not agg_row or agg_row["trades"] == 0:
            lines.append(f"| {horizon} | {HORIZON_PROBES[horizon][0]} | 0 | 0 | - | - | - |")
            continue
        win = agg_row["win_num"] / agg_row["trades"]
        avg_ret = sum(agg_row["returns"]) / len(agg_row["returns"])
        lines.append(
            f"| {horizon} | {agg_row['strategy']} | {agg_row['symbols']} | {agg_row['trades']} "
            f"| {_fmt(win)} | {_fmt(avg_ret)} | {_fmt(agg_row['worst_dd'])} |"
        )
    lines.append("")
    lines.append("## Per-symbol detail")
    lines.append("")
    lines.append(
        "| symbol | horizon | trades | win rate % | return % | maxDD % | final equity | avg bars held |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    for horizon in horizon_order:
        for row in rows:
            if row["horizon"] != horizon:
                continue
            lines.append(
                f"| {row['symbol']} | {row['horizon']} | {row['trades']} "
                f"| {_fmt(row['win_rate'])} | {_fmt(row['return_pct'])} "
                f"| {_fmt(row['max_dd'])} | {_fmt(row['final'])} | {_fmt(row['avg_bars'], 1)} |"
            )
    lines.append("")
    lines.append("## Data coverage")
    lines.append("")
    lines.extend(f"- {note}" for note in data_notes)
    if skipped:
        lines.append("")
        lines.append("## Skipped")
        lines.append("")
        lines.extend(f"- {note}" for note in skipped)
    lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"report written to {out_path} ({len(rows)} runs, {len(skipped)} skipped)")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Baseline backtest report")
    parser.add_argument("--out", default="backtest_baseline.md")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(Path(args.out))))
