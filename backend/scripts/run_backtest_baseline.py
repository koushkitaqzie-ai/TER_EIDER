"""Baseline backtest of the horizon strategies — with stop-loss variants.

Read-only against the configured database: for every active watchlist
symbol it picks the latest dataset (same selection rule the live report
uses) and replays it through the `HORIZON_PROBES` strategies under a
small matrix of variants:

- ``legacy``          — pre-stop parameters exactly as shipped (no stop)
- ``stop_2pct``       — legacy + hard 2% stop below entry
- ``stop_3pct``       — legacy + hard 3% stop below entry
- ``stop_5pct``       — legacy + hard 5% stop below entry
- ``strict_stop3pct`` — 3% stop + stricter ultra_short entry (z <= -2.0)

The report aggregates every (variant, horizon) pair and includes
per-symbol detail for ``legacy`` and for the best-performing variant.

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

VARIANTS = (
    "legacy",
    "stop_2pct",
    "stop_3pct",
    "stop_5pct",
    "strict_stop3pct",
    "stop_3pct_cd6",
    "stop_3pct_cd12",
    "legacy_free",
    "stop_3pct_cd6_free",
    "entry_z2_cd6",
    "entry_z25_cd6",
)


def variant_setup(
    variant: str,
) -> tuple[dict[str, tuple[str, dict]], Decimal | None, int, tuple[int, int] | None]:
    """Return (horizon -> (code, params), stop_loss_pct, cooldown_bars, costs).

    `costs` overrides the account fee/slippage when set; the `*_free`
    variants (zero fees, zero slippage) are diagnostic ceiling runs and
    are excluded from the best-variant pick.
    """
    probes: dict[str, tuple[str, dict]] = {
        horizon: (code, dict(params)) for horizon, (code, params) in HORIZON_PROBES.items()
    }
    stop: Decimal | None = None
    cooldown = 0
    costs: tuple[int, int] | None = None
    if variant == "legacy":
        pass
    elif variant == "stop_2pct":
        stop = Decimal("2")
    elif variant == "stop_3pct":
        stop = Decimal("3")
    elif variant == "stop_5pct":
        stop = Decimal("5")
    elif variant == "strict_stop3pct":
        stop = Decimal("3")
        code, params = probes["ultra_short"]
        probes["ultra_short"] = (code, {**params, "enter_z": "-2.0"})
    elif variant == "stop_3pct_cd6":
        stop, cooldown = Decimal("3"), 6
    elif variant == "stop_3pct_cd12":
        stop, cooldown = Decimal("3"), 12
    elif variant == "legacy_free":
        costs = (0, 0)
    elif variant == "stop_3pct_cd6_free":
        stop, cooldown, costs = Decimal("3"), 6, (0, 0)
    elif variant in ("entry_z2_cd6", "entry_z25_cd6"):
        stop, cooldown = Decimal("3"), 6
        ultra_z, short_z = ("-2.0", "-2.5") if variant == "entry_z2_cd6" else ("-2.5", "-3.0")
        code, params = probes["ultra_short"]
        probes["ultra_short"] = (code, {**params, "enter_z": ultra_z})
        code, params = probes["short"]
        probes["short"] = (code, {**params, "enter_z": short_z})
    else:  # pragma: no cover - variant list is a module constant
        raise ValueError(f"unknown variant: {variant}")
    return probes, stop, cooldown, costs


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
            .where(MarketDataset.symbol == symbol, MarketDataset.timeframe == "1h")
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

            for variant in VARIANTS:
                probes, stop_pct, cooldown_bars, cost_override = variant_setup(variant)
                variant_fee, variant_slippage = cost_override or (fee_bps, slippage_bps)
                config = BacktestConfig(
                    initial_cash=INITIAL_CASH,
                    fee_bps=Decimal(variant_fee),
                    slippage_bps=Decimal(variant_slippage),
                    stop_loss_pct=stop_pct,
                    stop_cooldown_bars=cooldown_bars,
                )
                for horizon, (code, params) in probes.items():
                    strategy = strategies.build(code, "1.0.0", params)
                    if len(bars) < strategy.warmup():
                        skipped.append(f"{symbol}/{horizon}: {len(bars)} bars < warmup {strategy.warmup()}")
                        continue
                    result: BacktestResult = run(bars, strategy, config)
                    ret = (result.final_equity / INITIAL_CASH - Decimal(1)) * Decimal(100)
                    rows.append(
                        {
                            "variant": variant,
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

    # ---- aggregate per (variant, horizon) ------------------------------------
    aggregates: dict[tuple[str, str], dict] = {}
    for row in rows:
        agg = aggregates.setdefault(
            (row["variant"], row["horizon"]),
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

    # best deployable variant = highest mean return across all its runs
    # (legacy included, so "nothing helps" is reported honestly; the
    # diagnostic *_free runs are excluded — they cannot be traded)
    variant_mean: dict[str, Decimal] = {}
    for variant in VARIANTS:
        if variant.endswith("_free"):
            continue
        variant_rows = [r["return_pct"] for r in rows if r["variant"] == variant]
        if variant_rows:
            variant_mean[variant] = sum(variant_rows) / len(variant_rows)
    best_variant = max(variant_mean, key=lambda name: variant_mean[name]) if variant_mean else "legacy"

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
    lines.append(
        "- Strategies: `HORIZON_PROBES` as used by the live Telegram report; "
        f"variants: `{', '.join(VARIANTS)}`"
    )
    lines.append("")
    lines.append("## Variant comparison (aggregate)")
    lines.append("")
    lines.append("| variant | horizon | symbols | trades | win rate % | avg return % | worst maxDD % |")
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    for variant in VARIANTS:
        for horizon in horizon_order:
            pair = aggregates.get((variant, horizon))
            if not pair or pair["trades"] == 0:
                lines.append(f"| {variant} | {horizon} | 0 | 0 | - | - | - |")
                continue
            win = pair["win_num"] / pair["trades"]
            avg_ret = sum(pair["returns"]) / len(pair["returns"])
            lines.append(
                f"| {variant} | {horizon} | {pair['symbols']} | {pair['trades']} "
                f"| {_fmt(win)} | {_fmt(avg_ret)} | {_fmt(pair['worst_dd'])} |"
            )
    lines.append("")
    lines.append(
        f"**Best variant by mean return: `{best_variant}` "
        f"({_fmt(variant_mean.get(best_variant, Decimal(0)))}%)**"
    )
    lines.append("")
    lines.append(
        "`*_free` variants are diagnostic ceiling runs (zero fee/slippage) "
        "and are excluded from the best-variant pick."
    )
    lines.append("")
    for detail_variant in dict.fromkeys(("legacy", best_variant)):
        lines.append(f"## Per-symbol detail — {detail_variant}")
        lines.append("")
        lines.append(
            "| symbol | horizon | trades | win rate % | return % | maxDD % | final equity | avg bars held |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
        for horizon in horizon_order:
            for row in rows:
                if row["variant"] != detail_variant or row["horizon"] != horizon:
                    continue
                lines.append(
                    f"| {row['symbol']} | {row['horizon']} | {row['trades']} "
                    f"| {_fmt(row['win_rate'])} | {_fmt(row['return_pct'])} "
                    f"| {_fmt(row['max_dd'])} | {_fmt(row['final'])} "
                    f"| {_fmt(row['avg_bars'], 1)} |"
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
    print(f"report written to {out_path} ({len(rows)} runs, {len(skipped)} skipped, best={best_variant})")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Baseline backtest report with variants")
    parser.add_argument("--out", default="backtest_baseline.md")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(Path(args.out))))
