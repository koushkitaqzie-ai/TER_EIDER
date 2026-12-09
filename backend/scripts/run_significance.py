"""Bootstrap significance test for one backtest configuration.

Runs a horizon probe once against the latest 1h dataset for a symbol,
then resamples the resulting per-trade returns with replacement
(``--resamples`` draws, seeded) to answer: how often does a re-drawn
trade sequence end at or below zero? Reports the observed compounded
return, the bootstrap 90% interval, and P(total <= 0).

This is the natively ported idea behind jesse's significance-test mode
(concept only, MIT repo — no code copied): a cheap "is this edge luck?"
gate before a configuration is trusted. The interval is conditional on
the trades the strategy actually took (i.i.d. resampling of those
returns) — it does not re-run the market, and serial dependence between
trades is not modelled.

Usage:
    CTS_DATABASE_URL=... python -m scripts.run_significance \
        [--symbol BTC/USDT] [--horizon mid] [--params-json '{"fast":20}'] \
        [--stop-loss-pct 3] [--cooldown-bars 6] \
        [--resamples 1000] [--seed 42] [--out significance.md]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot.reporter import HORIZON_PROBES
from app.models.market import MarketDataset
from app.models.simulation import SimulationAccount
from app.services import strategies
from app.services.backtest_engine import BacktestConfig, run
from app.services.backtest_service import load_bars
from app.services.protections import DEFAULT_STOPLOSS_GUARD

INITIAL_CASH = Decimal("1000")
DEFAULT_FEE_BPS = 10
DEFAULT_SLIPPAGE_BPS = 5
DEFAULT_SYMBOL = "BTC/USDT"
DEFAULT_HORIZON = "mid"


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Nearest-rank percentile on an already-sorted list (pct in 0..100)."""
    if not sorted_values:
        raise ValueError("percentile of empty list")
    index = min(len(sorted_values) - 1, round(pct / 100 * (len(sorted_values) - 1)))
    return sorted_values[index]


def bootstrap_test(
    returns: list[float],
    *,
    resamples: int,
    seed: int,
) -> dict[str, float]:
    """Resample per-trade returns with replacement; return summary stats.

    Each resample draws ``len(returns)`` trades with replacement and
    compounds them (the backtest is all-in per trade, so compounding
    matches its equity curve convention closely enough for a gate).
    """
    if not returns:
        raise ValueError("bootstrap_test requires at least one trade")
    if resamples < 1:
        raise ValueError("resamples must be >= 1")
    rng = random.Random(seed)
    n = len(returns)
    totals: list[float] = []
    win_rates: list[float] = []
    for _ in range(resamples):
        equity = 1.0
        wins = 0
        for _ in range(n):
            picked = returns[rng.randrange(n)]
            equity *= 1.0 + picked / 100.0
            if picked > 0:
                wins += 1
        totals.append((equity - 1.0) * 100.0)
        win_rates.append(wins / n * 100.0)
    totals.sort()
    win_rates.sort()
    at_or_below_zero = sum(1 for total in totals if total <= 0.0)
    return {
        "p_zero": at_or_below_zero / resamples,
        "median_total_pct": _percentile(totals, 50),
        "ci_low_pct": _percentile(totals, 5),
        "ci_high_pct": _percentile(totals, 95),
        "win_rate_median": _percentile(win_rates, 50),
    }


def _verdict(p_zero: float) -> str:
    if p_zero <= 0.05:
        return "STRONG — the observed edge survives resampling (p_zero <= 5%)."
    if p_zero <= 0.10:
        return "SUGGESTIVE — mostly survives, but treat as provisional (p_zero <= 10%)."
    return "WEAK — not distinguishable from luck under resampling (p_zero > 10%)."


async def _costs(session) -> tuple[int, int]:
    account = (
        await session.execute(select(SimulationAccount).where(SimulationAccount.is_active.is_(True)).limit(1))
    ).scalar_one_or_none()
    if account is None:
        return DEFAULT_FEE_BPS, DEFAULT_SLIPPAGE_BPS
    return int(account.taker_fee_bps), int(account.slippage_bps)


async def _latest_dataset(session, symbol: str) -> MarketDataset | None:
    return (
        await session.execute(
            select(MarketDataset)
            .where(MarketDataset.symbol == symbol, MarketDataset.timeframe == "1h")
            .order_by(MarketDataset.last_ts.desc().nullslast(), MarketDataset.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _observed(returns: list[float]) -> dict[str, float]:
    equity = 1.0
    for value in returns:
        equity *= 1.0 + value / 100.0
    wins = sum(1 for value in returns if value > 0)
    return {
        "total_pct": (equity - 1.0) * 100.0,
        "win_rate": wins / len(returns) * 100.0,
        "avg_return": sum(returns) / len(returns),
    }


async def _run(args: argparse.Namespace, out_path: Path) -> int:
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")

    if args.horizon not in HORIZON_PROBES:
        available = ", ".join(sorted(HORIZON_PROBES))
        raise RuntimeError(f"unknown horizon {args.horizon!r} — available: {available}")
    code, probe_params = HORIZON_PROBES[args.horizon]
    params: dict[str, Any] = dict(probe_params)
    if args.params_json:
        params.update(json.loads(args.params_json))

    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        fee_bps, slippage_bps = await _costs(session)
        dataset = await _latest_dataset(session, args.symbol)
        if dataset is None:
            symbols_with_data = (
                (
                    await session.execute(
                        select(MarketDataset.symbol)
                        .where(MarketDataset.timeframe == "1h")
                        .distinct()
                        .order_by(MarketDataset.symbol)
                    )
                )
                .scalars()
                .all()
            )
            raise RuntimeError(
                f"no 1h dataset for {args.symbol!r} — available: "
                f"{', '.join(symbols_with_data) or 'none'}"
            )
        bars = await load_bars(session, dataset.id)

    strategy = strategies.build(code, "1.0.0", params)
    config = BacktestConfig(
        initial_cash=INITIAL_CASH,
        fee_bps=Decimal(fee_bps),
        slippage_bps=Decimal(slippage_bps),
        stop_loss_pct=Decimal(str(args.stop_loss_pct)) if args.stop_loss_pct is not None else None,
        stop_cooldown_bars=args.cooldown_bars,
        # Live parity: entries on a symbol run under the always-on guard.
        stoploss_guard=DEFAULT_STOPLOSS_GUARD,
    )
    result = run(bars, strategy, config)
    returns = [float(t.return_pct) for t in result.trades]

    lines: list[str] = []
    lines.append(f"# Significance report — {args.symbol} / {args.horizon} (`{code}`)")
    lines.append("")
    lines.append("## Configuration")
    lines.append("")
    lines.append(f"- params: `{json.dumps(params, sort_keys=True)}`")
    lines.append(f"- stop_loss_pct: {args.stop_loss_pct} | cooldown_bars: {args.cooldown_bars}")
    lines.append(
        f"- stoploss_guard: on (lookback {DEFAULT_STOPLOSS_GUARD.lookback_bars} bars, "
        f"limit {DEFAULT_STOPLOSS_GUARD.stop_limit} stops) — live parity"
    )
    lines.append(f"- fee/slippage: {fee_bps}/{slippage_bps} bps | bars: {len(bars)}")
    lines.append(f"- initial cash: {INITIAL_CASH}")
    lines.append("")
    lines.append("## Observed run")
    lines.append("")
    if not returns:
        lines.append("**No trades — nothing to test.** Change symbol/horizon/params.")
        lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"report written to {out_path} (0 trades)")
        return 0
    observed = _observed(returns)
    lines.append(f"- trades: {len(returns)} | win rate: {observed['win_rate']:.1f}%")
    lines.append(f"- compounded total return: {observed['total_pct']:.3f}%")
    lines.append(f"- avg per-trade return: {observed['avg_return']:.3f}%")
    lines.append("")
    lines.append("| # | entered | exited | return % | bars | exit reason |")
    lines.append("|---:|---|---|---:|---:|---|")
    for index, trade in enumerate(result.trades, start=1):
        lines.append(
            f"| {index} | {trade.entered_at:%Y-%m-%d %H:%M} | {trade.exited_at:%Y-%m-%d %H:%M} "
            f"| {float(trade.return_pct):.3f} | {trade.bars_held} | {trade.exit_reason} |"
        )
    lines.append("")
    lines.append("## Bootstrap")
    lines.append("")
    stats = bootstrap_test(returns, resamples=args.resamples, seed=args.seed)
    lines.append(f"- resamples: {args.resamples} | seed: {args.seed}")
    lines.append(f"- **P(total <= 0) = {stats['p_zero'] * 100:.1f}%**")
    lines.append(
        f"- 90% interval of compounded total: "
        f"[{stats['ci_low_pct']:.3f}%, {stats['ci_high_pct']:.3f}%] "
        f"(median {stats['median_total_pct']:.3f}%)"
    )
    lines.append(f"- median win rate across resamples: {stats['win_rate_median']:.1f}%")
    lines.append("")
    lines.append(f"**Verdict: {_verdict(stats['p_zero'])}**")
    lines.append("")
    lines.append("## Method & caveats")
    lines.append("")
    lines.append(
        "- Resamples draw the observed trades with replacement and compound them; "
        "the market path is NOT re-simulated."
    )
    lines.append(
        "- Serial dependence between trades (regime clustering) is not modelled — "
        "treat this as a cheap gate, not a proof."
    )
    lines.append("- Conditional on this dataset/symbol/params: re-run after any parameter change.")
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"report written to {out_path} ({len(returns)} trades, p_zero={stats['p_zero']:.3f})")
    return 0


async def _cli(out_path: Path, args: argparse.Namespace) -> int:
    try:
        return await _run(args, out_path)
    except Exception:
        import traceback

        out_path.write_text(
            "# Significance report — FAILED\n\n```\n" + traceback.format_exc() + "\n```\n",
            encoding="utf-8",
        )
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bootstrap significance test for one config")
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL)
    parser.add_argument("--horizon", default=DEFAULT_HORIZON)
    parser.add_argument("--params-json", default="")
    parser.add_argument("--stop-loss-pct", type=float, default=3.0)
    parser.add_argument("--cooldown-bars", type=int, default=6)
    parser.add_argument("--resamples", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", default="significance.md")
    parsed = parser.parse_args()
    raise SystemExit(asyncio.run(_cli(Path(parsed.out), parsed)))
