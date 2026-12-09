"""Probe: does Kraken's OHLC endpoint honor an old `since`?

Issue #30 evidence: deep-backfill requests with `since=2024-12-08`
received the most recent 721 one-hour candles instead (first_ts
2026-11-08), so two years of history can never arrive. This probe
replays the exact adapter call (same URL builder as production) for:

1. `since` = now - 730 days at interval 1h  (the backfill request)
2. `since` = now - 700 hours  at interval 1h (control: inside 720 bars)
3. `since` = now - 700 days  at interval 1d (is the limit per-interval?)

Verdict per probe: HONORED (first candle ≈ requested start) or IGNORED
(response clamped to the recent window). Read-only public API calls.

Usage:
    CTS_ENV=production CTS_DATABASE_URL=... \\
        python -m scripts.probe_kraken_history --out /tmp/kraken_probe.md
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.feed import ExchangeInstrument
from app.services.exchange import registry

TOLERANCE = timedelta(hours=2)


async def _symbol_external(session_factory) -> str:
    async with session_factory() as session:
        row = (
            await session.execute(
                select(ExchangeInstrument.symbol_external)
                .where(
                    ExchangeInstrument.exchange_code == "kraken",
                    ExchangeInstrument.symbol_internal == "BTC/USDT",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    if not row:
        raise RuntimeError("kraken BTC/USDT instrument not found")
    return row


async def _probe(adapter, symbol_external: str, timeframe: str, since: datetime) -> dict:
    rows = await adapter.fetch_candles(symbol_external, timeframe, since, None)
    first = rows[0].ts if rows else None
    last = rows[-1].ts if rows else None
    honored = first is not None and abs(first - since) <= TOLERANCE
    return {
        "timeframe": timeframe,
        "since": since,
        "count": len(rows),
        "first_ts": first,
        "last_ts": last,
        "verdict": "HONORED" if honored else "IGNORED",
    }


def render(results: list[dict], symbol_external: str) -> str:
    now = datetime.now(UTC)
    lines = [
        "# Kraken history probe",
        "",
        f"- Generated: `{now:%Y-%m-%d %H:%M} UTC`",
        f"- Pair: `{symbol_external}` (exact production adapter + URL builder)",
        "",
        "| timeframe | since | rows | first_ts | last_ts | verdict |",
        "|---|---|---:|---|---|---|",
    ]
    for r in results:
        lines.append(
            f"| {r['timeframe']} | {r['since']:%Y-%m-%d %H:%M} | {r['count']} "
            f"| {r['first_ts'] or '-'} | {r['last_ts'] or '-'} | **{r['verdict']}** |"
        )
    lines += ["", "## Reading", ""]
    old = results[0]
    if old["verdict"] == "HONORED":
        lines.append(
            "- Old `since` IS honored -> the production backfill bug is elsewhere "
            "(re-run ingest-state and compare batch requested_from vs first_ts)."
        )
    else:
        lines.append(
            "- Old `since` is IGNORED (clamped to the recent window): Kraken REST "
            "cannot serve >720 intervals back, so the 1h/2y backfill must change "
            "strategy (different source, or shorter range per request is useless "
            "if the clamp is time-based)."
        )
    if results[1]["verdict"] == "HONORED":
        lines.append("- Control (recent 1h window): honored - basic plumbing works.")
    else:
        lines.append("- Control (recent 1h window): ALSO ignored - plumbing bug, not a clamp.")
    if len(results) > 2:
        lines.append(
            f"- Daily interval with old `since`: {results[2]['verdict']} "
            f"({results[2]['count']} rows) - tells whether the clamp is per-interval."
        )
    lines.append("")
    return "\n".join(lines)


async def _run(out_path: Path) -> int:
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        symbol_external = await _symbol_external(session_factory)
        adapter, _client = registry.build("kraken")
        now = datetime.now(UTC)
        results = [
            await _probe(adapter, symbol_external, "1h", now - timedelta(days=730)),
            await _probe(adapter, symbol_external, "1h", now - timedelta(hours=700)),
            await _probe(adapter, symbol_external, "1d", now - timedelta(days=700)),
        ]
        out_path.write_text(render(results, symbol_external), encoding="utf-8")
    finally:
        await registry.close_all()
        await engine.dispose()
    return 0


async def main(out_path: Path) -> int:
    try:
        return await _run(out_path)
    except Exception:
        import traceback

        out_path.write_text(
            "# Kraken history probe - FAILED\n\n```\n" + traceback.format_exc() + "\n```\n",
            encoding="utf-8",
        )
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Probe kraken OHLC since-honoring")
    parser.add_argument("--out", default="kraken_probe.md")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(Path(args.out))))
