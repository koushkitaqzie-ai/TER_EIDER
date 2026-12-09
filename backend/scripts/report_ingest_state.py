"""Read-only ingest/backfill state report (2y-history gap diagnostics).

The deep backfill (BACKFILL_BARS = two years of 1h candles) is supposed
to run once per symbol, but a dataset stuck at ~30 days gives no signal
from the outside. This report prints, per dataset: bar depth vs the
two-year target, and the latest state of every ingest job (status,
attempts, cursor, batches, last error) plus a one-line verdict
(NEVER_ENQUEUED / FAILING / STUCK_RUNNING / QUEUED / COMPLETED_SHALLOW /
OK). SELECT-only; it never mutates job state.

Usage:
    CTS_ENV=production CTS_DATABASE_URL=... \\
        python -m scripts.report_ingest_state --out /tmp/ingest_state.md
"""

from __future__ import annotations

import argparse
import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.constants import TIMEFRAME_SECONDS, IngestKind, IngestStatus
from app.models.feed import IngestBatch, IngestJob
from app.models.market import MarketCandle, MarketDataset
from app.services.marketdata_bootstrap import target_backfill_bars

DEEP_SLACK = timedelta(hours=1)  # tolerance when matching "deep" range_start


def _depth_verdict(rows: int, expected: int) -> str:
    if rows <= 0:
        return "EMPTY"
    if rows >= expected * 0.9:
        return "OK"
    if rows >= expected * 0.5:
        return "HALF"
    return "SHALLOW"


def _job_verdict(
    kind: str,
    status: str,
    attempts: int,
    last_error: str | None,
    claimed_at: datetime | None,
    now: datetime,
    is_deep: bool,
    rows: int,
    expected: int,
) -> str:
    if kind == IngestKind.BACKFILL.value and is_deep:
        if status == IngestStatus.FAILED.value:
            return f"FAILING ({(last_error or 'no error text')[:120]})"
        if status == IngestStatus.RUNNING.value and (
            claimed_at is None or now - claimed_at > timedelta(minutes=30)
        ):
            return "STUCK_RUNNING"
        if status == IngestStatus.COMPLETED.value and rows < expected * 0.9:
            return "COMPLETED_SHALLOW"
        if status in (IngestStatus.PENDING.value, IngestStatus.PAUSED.value):
            return "QUEUED_WAITING"
    return ""


async def _collect() -> tuple[list[dict], list[dict], list[dict]]:
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")

    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)

    datasets: list[dict] = []
    jobs: list[dict] = []
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(
                    MarketDataset,
                    func.min(MarketCandle.ts),
                    func.max(MarketCandle.ts),
                    func.count(MarketCandle.ts),
                )
                .outerjoin(MarketCandle, MarketCandle.dataset_id == MarketDataset.id)
                .group_by(MarketDataset.id)
                .order_by(MarketDataset.created_at.asc())
            )
        ).all()
        for dataset, first_ts, last_ts, candle_count in rows:
            expected = target_backfill_bars(dataset.exchange_code, dataset.timeframe)
            datasets.append(
                {
                    "id": str(dataset.id),
                    "symbol": dataset.symbol,
                    "exchange": dataset.exchange_code,
                    "timeframe": dataset.timeframe,
                    "row_count": dataset.row_count,
                    "candle_count": candle_count,
                    "first_ts": first_ts,
                    "last_ts": last_ts,
                    "expected": expected,
                    "verdict": _depth_verdict(candle_count or 0, expected),
                }
            )

        job_rows = (
            await session.execute(select(IngestJob).order_by(IngestJob.created_at.desc()).limit(500))
        ).scalars()
        for job in job_rows:
            is_deep = False
            if job.range_start is not None and job.kind == IngestKind.BACKFILL.value:
                # A deep job reaches back to its dataset's target depth.
                for d in datasets:
                    if d["id"] == str(job.dataset_id):
                        step = TIMEFRAME_SECONDS.get(d["timeframe"])
                        if step and d["expected"]:
                            deep_start = now - timedelta(seconds=step * d["expected"])
                            is_deep = job.range_start <= deep_start + DEEP_SLACK
                        break
            jobs.append(
                {
                    "id": str(job.id),
                    "dataset_id": str(job.dataset_id) if job.dataset_id else "",
                    "kind": job.kind,
                    "status": job.status,
                    "attempts": job.attempts,
                    "priority": job.priority,
                    "range_start": job.range_start,
                    "cursor_ts": job.cursor_ts,
                    "batches_done": job.batches_done,
                    "candles_written": job.candles_written,
                    "last_error": job.last_error,
                    "claimed_at": job.claimed_at,
                    "started_at": job.started_at,
                    "created_at": job.created_at,
                    "is_deep": is_deep,
                }
            )

        deep_ids = [j["id"] for j in jobs if j["is_deep"]]
        batches: list[dict] = []
        if deep_ids:
            batch_rows = (
                await session.execute(
                    select(IngestBatch)
                    .where(IngestBatch.job_id.in_([uuid.UUID(i) for i in deep_ids]))
                    .order_by(IngestBatch.created_at.desc())
                    .limit(60)
                )
            ).scalars()
            for b in batch_rows:
                batches.append(
                    {
                        "dataset_id": str(b.dataset_id),
                        "requested_from": b.requested_from,
                        "requested_to": b.requested_to,
                        "received": b.received,
                        "stored": b.stored,
                        "duplicates": b.duplicates,
                        "conflicts": b.conflicts,
                        "first_ts": b.first_ts,
                        "last_ts": b.last_ts,
                        "created_at": b.created_at,
                    }
                )
    await engine.dispose()
    return datasets, jobs, batches


def render(datasets: list[dict], jobs: list[dict], batches: list[dict] | None = None) -> str:
    now = datetime.now(UTC)
    lines = [
        "# Ingest state report",
        "",
        f"- Generated: `{now:%Y-%m-%d %H:%M} UTC` (read-only diagnostics)",
        "- Deep-backfill target: 2 years of bars, capped at the exchange's "
        "single-window maximum (kraken clamp, Issue #33)",
        "",
        "## Bar depth",
        "",
        "| symbol | exchange | tf | candles | earliest | latest | verdict |",
        "|---|---|---|---:|---|---|---|",
    ]
    for d in datasets:
        lines.append(
            f"| {d['symbol']} | {d['exchange']} | {d['timeframe']} | {d['candle_count']} "
            f"| {d['first_ts'] or '-'} | {d['last_ts'] or '-'} | **{d['verdict']}** |"
        )

    lines += [
        "",
        "## Latest ingest jobs (newest 500 overall)",
        "",
        "| symbol | kind | status | attempts | range_start | cursor | batches | written | last error |",
        "|---|---|---|---:|---|---|---:|---:|---|",
    ]
    symbol_of = {d["id"]: d["symbol"] for d in datasets}
    for j in jobs:
        symbol = symbol_of.get(j["dataset_id"], "?")
        err = (j["last_error"] or "").replace("|", "/")[:100]
        lines.append(
            f"| {symbol} | {j['kind']} | {j['status']} | {j['attempts']} "
            f"| {j['range_start'] or '-'} | {j['cursor_ts'] or '-'} "
            f"| {j['batches_done']} | {j['candles_written']} | {err} |"
        )

    if batches:
        lines += [
            "",
            "## Deep-backfill batches (latest 60)",
            "",
            "| symbol | requested_from | requested_to | recv | stored | dup | confl | first_ts | last_ts |",
            "|---|---|---|---:|---:|---:|---:|---|---|",
        ]
        for b in batches:
            symbol = symbol_of.get(b["dataset_id"], "?")
            lines.append(
                f"| {symbol} | {b['requested_from'] or '-'} | {b['requested_to'] or '-'} "
                f"| {b['received']} | {b['stored']} | {b['duplicates']} | {b['conflicts']} "
                f"| {b['first_ts'] or '-'} | {b['last_ts'] or '-'} |"
            )

    lines += ["", "## Verdicts", ""]
    findings = 0
    for d in datasets:
        if d["expected"] and d["candle_count"] >= d["expected"] * 0.9:
            lines.append(f"- {d['symbol']}: OK ({d['candle_count']} bars).")
            continue
        findings += 1
        matching = [j for j in jobs if j["dataset_id"] == d["id"] and j["kind"] == IngestKind.BACKFILL.value]
        deep = next((j for j in matching if j["is_deep"]), None)
        if deep is None:
            lines.append(
                f"- {d['symbol']}: **NEVER_ENQUEUED** - no deep backfill job exists "
                f"({d['candle_count']}/{d['expected']} bars)."
            )
            continue
        verdict = _job_verdict(
            deep["kind"],
            deep["status"],
            deep["attempts"],
            deep["last_error"],
            deep["claimed_at"],
            now,
            deep["is_deep"],
            d["candle_count"],
            d["expected"],
        )
        detail = (
            f"status={deep['status']} attempts={deep['attempts']} "
            f"batches={deep['batches_done']} written={deep['candles_written']} "
            f"cursor={deep['cursor_ts']}"
        )
        lines.append(f"- {d['symbol']}: **{verdict or deep['status'].upper()}** - {detail}.")
    if findings == 0:
        lines.append("- all datasets at full depth.")
    lines.append("")
    return "\n".join(lines)


async def _run(out_path: Path) -> int:
    datasets, jobs, batches = await _collect()
    out_path.write_text(render(datasets, jobs, batches), encoding="utf-8")
    return 0


async def main(out_path: Path) -> int:
    try:
        return await _run(out_path)
    except Exception:
        import traceback

        out_path.write_text(
            "# Ingest state report - FAILED\n\n```\n" + traceback.format_exc() + "\n```\n",
            encoding="utf-8",
        )
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only ingest/backfill state report")
    parser.add_argument("--out", default="ingest_state.md")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(Path(args.out))))
