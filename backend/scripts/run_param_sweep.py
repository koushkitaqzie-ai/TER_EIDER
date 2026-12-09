"""Hyperopt-style parameter sweep over the horizon strategies.

Cherry-picks freqtrade's hyperopt methodology (systematic grid over a
defined space, train/validation split, ranked selection) without any of
its code (GPL). Everything runs on OUR backtest engine so the numbers
stay fee/slippage/stop/cooldown-compatible with the live paper stack.

Method:
- per-family parameter grids (entry params; current live values are
  always inside the grid and flagged in the report);
- every config is evaluated with the regime gate OFF and ON — the data
  picks;
- fixed risk layer everywhere: 3% stop + 6-bar cooldown (current live
  winner, Issue #14);
- one full backtest per (config, symbol); trades are bucketed by exit
  time into train (first 60% of bars) and validation (rest);
- ranking: validation mean trade return (minimum trade count enforced),
  tie-break on train mean — the train/valid gap is printed as the
  overfit read-out.

Usage:
    CTS_DATABASE_URL=... python -m scripts.run_param_sweep [--out PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.bot import WatchlistItem
from app.models.market import MarketDataset
from app.models.simulation import SimulationAccount
from app.services import strategies
from app.services.backtest_engine import BacktestConfig, Bar, run
from app.services.backtest_service import load_bars

INITIAL_CASH = Decimal("1000")
DEFAULT_FEE_BPS = 10
DEFAULT_SLIPPAGE_BPS = 5
STOP_LOSS_PCT = Decimal("3")
STOP_COOLDOWN_BARS = 6
TRAIN_FRACTION = Decimal("0.6")
ZERO_ = Decimal("0")
MIN_VALID_TRADES = 8
TOP_N = 8

# The live z25 configuration (flagged as "live" in the report).
LIVE_PARAMS: dict[str, dict[str, Any]] = {
    "ultra_short": {"period": 12, "enter_z": "-2.5", "exit_z": "-0.2"},
    "short": {"period": 30, "enter_z": "-3.0", "exit_z": "-0.25"},
    "mid": {"fast": 20, "slow": 50},
    "long": {"entry_period": 55, "exit_period": 20},
}

CODE_BY_HORIZON: dict[str, str] = {
    "ultra_short": "mean_reversion_zscore",
    "short": "mean_reversion_zscore",
    "mid": "trend_sma_cross",
    "long": "breakout_donchian",
    "momentum": "rsi_pullback",
}


def spaces() -> dict[str, list[dict[str, Any]]]:
    """The sweep grids. Current live params are always members."""
    ultra = [
        {"period": period, "enter_z": str(ez), "exit_z": str(ex)}
        for period in (10, 12, 16, 20)
        for ez in (-1.5, -1.75, -2.0, -2.25, -2.5, -2.75, -3.0)
        for ex in (-0.15, -0.2, -0.25, -0.3)
    ]
    short = [
        {"period": period, "enter_z": str(ez), "exit_z": str(ex)}
        for period in (20, 25, 30, 40)
        for ez in (-2.0, -2.5, -3.0, -3.5)
        for ex in (-0.15, -0.2, -0.25, -0.3)
    ]
    mid = [
        {"fast": fast, "slow": slow} for fast in (10, 15, 20, 25) for slow in (40, 50, 60, 75) if fast < slow
    ]
    long = [
        {"entry_period": entry, "exit_period": exit_}
        for entry in (40, 55, 70, 85)
        for exit_ in (10, 15, 20, 25)
    ]
    momentum = [
        {
            "rsi_period": rsi_period,
            "adx_period": 14,
            "buy_level": str(buy),
            "sell_level": str(sell),
            "adx_min": str(adx),
        }
        for rsi_period in (5, 7, 10, 14)
        for buy in (25, 30, 35)
        for sell in (65, 70, 75)
        for adx in (20, 25)
    ]
    return {
        "ultra_short": ultra,
        "short": short,
        "mid": mid,
        "long": long,
        "momentum": momentum,
    }


def _fmt(value: Decimal | None, places: int = 2) -> str:
    return "-" if value is None else f"{value:.{places}f}"


def _config_key(cfg: dict[str, Any]) -> str:
    return ",".join(f"{k}={cfg[k]}" for k in sorted(cfg))


def evaluate(
    spaces_map: dict[str, list[dict[str, Any]]],
    bars_by_symbol: dict[str, list[Bar]],
    fee_bps: int,
    slippage_bps: int,
) -> list[dict[str, Any]]:
    """Pure sweep core: run every (horizon, gate, config) and bucket
    trades into train/validation by exit time. Testable without a DB."""
    config = BacktestConfig(
        initial_cash=INITIAL_CASH,
        fee_bps=Decimal(fee_bps),
        slippage_bps=Decimal(slippage_bps),
        stop_loss_pct=STOP_LOSS_PCT,
        stop_cooldown_bars=STOP_COOLDOWN_BARS,
    )
    results: list[dict[str, Any]] = []
    for horizon, cfgs in spaces_map.items():
        code = CODE_BY_HORIZON[horizon]
        for gate in (False, True):
            for cfg in cfgs:
                params: dict[str, Any] = dict(cfg)
                if gate:
                    params["regime_gate"] = True
                strategy = strategies.build(code, "1.0.0", params)
                train_returns: list[Decimal] = []
                valid_returns: list[Decimal] = []
                worst_dd = Decimal("0")
                symbols_traded = 0
                for bars in bars_by_symbol.values():
                    if len(bars) < strategy.warmup() + 2:
                        continue
                    split_index = int(len(bars) * float(TRAIN_FRACTION))
                    split_ts = bars[min(split_index, len(bars) - 1)].ts
                    result = run(bars, strategy, config)
                    if result.trade_count:
                        symbols_traded += 1
                    worst_dd = max(worst_dd, result.max_drawdown_pct)
                    for trade in result.trades:
                        if trade.exited_at < split_ts:
                            train_returns.append(trade.return_pct)
                        else:
                            valid_returns.append(trade.return_pct)
                results.append(
                    {
                        "horizon": horizon,
                        "code": code,
                        "gate": gate,
                        "params": cfg,
                        "param_key": _config_key(cfg),
                        "is_live": (not gate) and cfg == LIVE_PARAMS.get(horizon),
                        "train_trades": len(train_returns),
                        "valid_trades": len(valid_returns),
                        "train_mean": (sum(train_returns) / len(train_returns) if train_returns else None),
                        "valid_mean": (sum(valid_returns) / len(valid_returns) if valid_returns else None),
                        "valid_win": (
                            Decimal(sum(1 for r in valid_returns if r > ZERO_)) * 100 / len(valid_returns)
                            if valid_returns
                            else None
                        ),
                        "worst_dd": worst_dd,
                        "symbols_traded": symbols_traded,
                    }
                )
    return results


def rank(results: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Per-horizon ranking: validation mean desc (min trades), then train."""
    ranked: dict[str, list[dict[str, Any]]] = {}
    for horizon in spaces():
        rows = [r for r in results if r["horizon"] == horizon]
        eligible = [
            r for r in rows if (r["valid_mean"] is not None and r["valid_trades"] >= MIN_VALID_TRADES)
        ]
        ineligible = [r for r in rows if r not in eligible]
        eligible.sort(
            key=lambda r: (
                r["valid_mean"],
                r["train_mean"] if r["train_mean"] is not None else Decimal("-999"),
            ),
            reverse=True,
        )
        ranked[horizon] = eligible + sorted(ineligible, key=lambda r: r["valid_trades"], reverse=True)
    return ranked


def build_report(results: list[dict[str, Any]], coverage: list[str], fee_bps: int, slippage_bps: int) -> str:
    ranked = rank(results)
    now = datetime.now(UTC)
    lines: list[str] = [
        "# Param sweep report",
        "",
        f"- Generated: `{now:%Y-%m-%d %H:%M} UTC`",
        f"- Costs: fee `{fee_bps}` bps, slippage `{slippage_bps}` bps; "
        f"fixed risk layer: stop `{STOP_LOSS_PCT}%` + cooldown `{STOP_COOLDOWN_BARS}` bars",
        f"- Split: train = first `{TRAIN_FRACTION}` of bars per symbol, validation = rest; "
        f"ranking = validation mean trade return (min {MIN_VALID_TRADES} valid trades), tie-break train",
        f"- Total configs x gate variants: **{len(results)}**",
        "",
        "## Best per horizon (validation-ranked, top 8)",
        "",
    ]
    for horizon, rows in ranked.items():
        lines.append(f"### {horizon} (`{CODE_BY_HORIZON[horizon]}`)")
        lines.append("")
        lines.append(
            "| # | params | gate | train mean % | valid mean % | valid win % "
            "| valid trades | worst maxDD % | note |"
        )
        lines.append("|---:|---|---|---:|---:|---:|---:|---:|---|")
        for position, row in enumerate(rows[:TOP_N], start=1):
            note = "**live**" if row["is_live"] else ""
            lines.append(
                f"| {position} | `{row['param_key']}` | {'on' if row['gate'] else 'off'} "
                f"| {_fmt(row['train_mean'])} | {_fmt(row['valid_mean'])} | {_fmt(row['valid_win'])} "
                f"| {row['valid_trades']} | {_fmt(row['worst_dd'])} | {note} |"
            )
        live_position = next((i for i, r in enumerate(rows, start=1) if r["is_live"]), None)
        live_row = next((r for r in rows if r["is_live"]), None)
        if live_row is not None and live_position is not None:
            best = rows[0]
            lines.append("")
            lines.append(
                f"- live params rank **#{live_position}/{len(rows)}** "
                f"(valid {_fmt(live_row['valid_mean'])}%) vs best "
                f"valid {_fmt(best['valid_mean'])}% "
                f"{'**live is best**' if live_row is best else '(gap = overfit/edge headroom read)'}"
            )
        else:
            lines.append("")
            lines.append("- live params not found in this space")
        lines.append("")

    lines.append("## Regime-gate effect (best ungated vs best gated, by validation)")
    lines.append("")
    lines.append("| horizon | best gate=off | best gate=on | better |")
    lines.append("|---|---:|---:|---|")
    for horizon, rows in ranked.items():
        off = [r for r in rows if not r["gate"] and r["valid_mean"] is not None]
        on = [r for r in rows if r["gate"] and r["valid_mean"] is not None]
        best_off = max(off, key=lambda r: r["valid_mean"], default=None)
        best_on = max(on, key=lambda r: r["valid_mean"], default=None)
        if best_off is None or best_on is None:
            lines.append(f"| {horizon} | - | - | - |")
            continue
        winner = "gate=on" if (best_on["valid_mean"] or 0) > (best_off["valid_mean"] or 0) else "gate=off"
        lines.append(
            f"| {horizon} | {_fmt(best_off['valid_mean'])} | {_fmt(best_on['valid_mean'])} | **{winner}** |"
        )
    lines.append("")
    lines.append("## Data coverage")
    lines.append("")
    lines.extend(f"- {note}" for note in coverage)
    lines.append("")
    return "\n".join(lines)


async def _run(out_path: Path) -> int:
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")

    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        account = (
            await session.execute(
                select(SimulationAccount).where(SimulationAccount.is_active.is_(True)).limit(1)
            )
        ).scalar_one_or_none()
        fee_bps = int(account.taker_fee_bps) if account else DEFAULT_FEE_BPS
        slippage_bps = int(account.slippage_bps) if account else DEFAULT_SLIPPAGE_BPS
        symbols = sorted((await session.execute(select(WatchlistItem.symbol).distinct())).scalars().all())
        if not symbols:
            raise RuntimeError("watchlist is empty")

        bars_by_symbol: dict[str, list[Bar]] = {}
        coverage: list[str] = []
        for symbol in symbols:
            dataset = (
                await session.execute(
                    select(MarketDataset)
                    .where(MarketDataset.symbol == symbol, MarketDataset.timeframe == "1h")
                    .order_by(
                        MarketDataset.last_ts.desc().nullslast(),
                        MarketDataset.updated_at.desc(),
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if dataset is None:
                coverage.append(f"{symbol}: skipped (no dataset)")
                continue
            bars = await load_bars(session, dataset.id)
            if not bars:
                coverage.append(f"{symbol}: skipped (empty)")
                continue
            bars_by_symbol[symbol] = bars
            coverage.append(
                f"{symbol}: {len(bars)} bars, {bars[0].ts:%Y-%m-%d %H:%M} "
                f".. {bars[-1].ts:%Y-%m-%d %H:%M} (UTC)"
            )

    await engine.dispose()
    if not bars_by_symbol:
        raise RuntimeError("no bars loaded for any watchlist symbol")

    results = evaluate(spaces(), bars_by_symbol, fee_bps, slippage_bps)
    out_path.write_text(build_report(results, coverage, fee_bps, slippage_bps), encoding="utf-8")
    print(f"sweep written to {out_path} ({len(results)} config evaluations)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Parameter sweep over horizon strategies")
    parser.add_argument("--out", default="/tmp/param_sweep.md")
    args = parser.parse_args()
    out_path = Path(args.out)
    try:
        return asyncio.run(_run(out_path))
    except Exception:
        import traceback

        out_path.write_text(
            "# Param sweep report — FAILED\n\n```\n" + traceback.format_exc() + "\n```\n",
            encoding="utf-8",
        )
        raise


if __name__ == "__main__":
    raise SystemExit(main())
