"""Read-only bot-state report: why is the menu quiet / are trades flowing?

Answers three questions from production data without touching state:

1. Engine heartbeat - when did each plan last complete a cycle, and with
   what note (skipped legs, errors).
2. Decision flow - counts of DecisionRecord by kind/outcome/reason for
   the last 48h (entries blocked, stops, take-profits, rejections).
3. Menu path probes - every reporter entrypoint a submenu calls is
   executed in try/except so a broken menu shows its traceback here.

Usage:
    CTS_ENV=production CTS_DATABASE_URL=... \\
        python -m scripts.report_bot_state --out /tmp/bot_state.md
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import os
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bot import reporter
from app.models.feed import ExchangeInstrument
from app.models.live import PaperPlan, PaperPlanLeg, PlanCycle
from app.models.simulation import DecisionRecord, Fill, Order

WINDOW = timedelta(hours=48)


async def _collect() -> dict:
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")
    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    since = now - WINDOW
    out: dict = {"now": now}

    async with session_factory() as session:
        plans = list((await session.execute(select(PaperPlan).order_by(PaperPlan.name))).scalars())
        out["plans"] = []
        for plan in plans:
            legs = list(
                (await session.execute(select(PaperPlanLeg).where(PaperPlanLeg.plan_id == plan.id))).scalars()
            )
            out["plans"].append(
                {
                    "name": plan.name,
                    "status": plan.status,
                    "timeframe": plan.timeframe,
                    "stop": str(plan.stop_loss_pct),
                    "legs": len(legs),
                    "params": str(legs[0].params) if legs else "-",
                }
            )

        # Engine heartbeat: latest cycle + 24h cycle count per plan.
        out["cycles"] = []
        for plan in plans:
            latest = (
                await session.execute(
                    select(PlanCycle)
                    .where(PlanCycle.plan_id == plan.id)
                    .order_by(PlanCycle.bar_ts.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            day_ago = now - timedelta(hours=24)
            count_24h = (
                await session.execute(
                    select(func.count(PlanCycle.id)).where(
                        PlanCycle.plan_id == plan.id, PlanCycle.started_at >= day_ago
                    )
                )
            ).scalar_one()
            out["cycles"].append(
                {
                    "plan": plan.name,
                    "count_24h": count_24h,
                    "last_bar": latest.bar_ts if latest else None,
                    "last_status": latest.status if latest else "-",
                    "last_note": (latest.note or "") if latest else "",
                    "last_finished": latest.finished_at if latest else None,
                }
            )

        # Decision flow (all accounts) over the window.
        out["decisions"] = list(
            (
                await session.execute(
                    select(
                        DecisionRecord.kind,
                        DecisionRecord.outcome,
                        DecisionRecord.reason,
                        func.count(DecisionRecord.id),
                        func.max(DecisionRecord.created_at),
                    )
                    .where(DecisionRecord.created_at >= since)
                    .group_by(DecisionRecord.kind, DecisionRecord.outcome, DecisionRecord.reason)
                    .order_by(func.count(DecisionRecord.id).desc())
                )
            ).all()
        )
        out["recent_decisions"] = list(
            (
                await session.execute(
                    select(DecisionRecord)
                    .where(DecisionRecord.created_at >= since)
                    .order_by(DecisionRecord.created_at.desc())
                    .limit(12)
                )
            ).scalars()
        )

        # Orders + fills over the window.
        out["orders"] = list(
            (
                await session.execute(
                    select(Order.status, Order.side, func.count(Order.id))
                    .where(Order.created_at >= since)
                    .group_by(Order.status, Order.side)
                )
            ).all()
        )
        out["recent_orders"] = list(
            (
                await session.execute(
                    select(Order, ExchangeInstrument.symbol_internal)
                    .join(ExchangeInstrument, ExchangeInstrument.id == Order.instrument_id)
                    .where(Order.created_at >= since)
                    .order_by(Order.created_at.desc())
                    .limit(8)
                )
            ).all()
        )
        out["fills"] = list(
            (
                await session.execute(
                    select(Order.side, func.count(Fill.id))
                    .join(Fill, Fill.order_id == Order.id)
                    .where(Fill.filled_at >= since)
                    .group_by(Order.side)
                )
            ).all()
        )

        # Menu path probes: execute each reporter entrypoint a submenu uses.
        probes: list[tuple[str, str]] = []

        async def _probe(name: str, fn) -> None:
            try:
                result = fn()
                if inspect.isawaitable(result):
                    await result
                probes.append((name, "OK"))
            except Exception:
                head = traceback.format_exc().strip().splitlines()
                probes.append((name, "EXCEPTION: " + " | ".join(head[-3:])))

        await _probe("compute_performance", lambda: reporter.compute_performance(session))
        snap = None
        try:
            snap = await reporter.compute_performance(session)
        except Exception:
            pass
        await _probe("render_live_window", lambda: reporter.render_live_window(session, now=now))
        await _probe("fetch_trades(limit=15)", lambda: reporter.fetch_trades(session, limit=15))
        await _probe("render_plans_status", lambda: reporter.render_plans_status(session))
        await _probe("scan_watchlist", lambda: reporter.scan_watchlist(session))
        await _probe("render_rejections_report", lambda: reporter.render_rejections_report(session))
        if snap is not None:
            await _probe(
                "render_performance_summary",
                lambda: reporter.render_performance_summary(snap),
            )
            await _probe(
                "render_performance_breakdown",
                lambda: reporter.render_performance_breakdown(snap),
            )
        out["probes"] = probes

    await engine.dispose()
    return out


def render(data: dict) -> str:
    now: datetime = data["now"]
    lines = [
        "# Bot state report",
        "",
        f"- Generated: `{now:%Y-%m-%d %H:%M} UTC` (read-only)",
        f"- Window: last {int(WINDOW.total_seconds() // 3600)}h",
        "",
        "## Plans",
        "",
        "| plan | status | tf | stop% | legs | first leg params |",
        "|---|---|---|---:|---:|---|",
    ]
    for p in data["plans"]:
        params = p["params"].replace("|", "/")[:90]
        lines.append(
            f"| {p['name']} | {p['status']} | {p['timeframe']} | {p['stop']} | {p['legs']} | {params} |"
        )

    lines += [
        "",
        "## Engine heartbeat (plan cycles)",
        "",
        "| plan | cycles 24h | last bar | last status | last note | last finished |",
        "|---|---:|---|---|---|---|",
    ]
    for c in data["cycles"]:
        lines.append(
            f"| {c['plan']} | {c['count_24h']} | {c['last_bar'] or '-'} "
            f"| {c['last_status']} | {(c['last_note'] or '')[:40]} | {c['last_finished'] or '-'} |"
        )

    lines += [
        "",
        "## Decisions (48h)",
        "",
        "| kind | outcome | reason | count | latest |",
        "|---|---|---|---:|---|",
    ]
    for kind, outcome, reason, count, latest in data["decisions"]:
        lines.append(f"| {kind} | {outcome} | {reason or '-'} | {count} | {latest} |")
    if not data["decisions"]:
        lines.append("| - | - | - | 0 | no decision records in window |")

    lines += ["", "### Latest decision payloads", ""]
    for rec in data["recent_decisions"]:
        payload = str(rec.payload).replace("|", "/")[:140]
        lines.append(
            f"- `{rec.created_at:%m-%d %H:%M}` **{rec.kind}**/{rec.outcome}"
            f"{f' ({rec.reason})' if rec.reason else ''}: {payload}"
        )
    if not data["recent_decisions"]:
        lines.append("- none")

    lines += [
        "",
        "## Orders (48h)",
        "",
        "| status | side | count |",
        "|---|---|---:|",
    ]
    for status, side, count in data["orders"]:
        lines.append(f"| {status} | {side} | {count} |")
    if not data["orders"]:
        lines.append("| - | - | 0 |")
    lines += ["", "### Latest orders", ""]
    for order, symbol in data["recent_orders"]:
        lines.append(f"- `{order.created_at:%m-%d %H:%M}` {symbol} {order.side} -> **{order.status}**")
    if not data["recent_orders"]:
        lines.append("- none")

    lines += ["", "### Fills (48h)", ""]
    for side, count in data["fills"]:
        lines.append(f"- {side}: {count}")
    if not data["fills"]:
        lines.append("- none")

    lines += [
        "",
        "## Menu path probes",
        "",
        "| reporter entrypoint | result |",
        "|---|---|",
    ]
    for name, result in data["probes"]:
        clean = result.replace("|", "/")[:200]
        lines.append(f"| {name} | {clean} |")
    lines.append("")
    return "\n".join(lines)


async def _run(out_path: Path) -> int:
    data = await _collect()
    out_path.write_text(render(data), encoding="utf-8")
    return 0


async def main(out_path: Path) -> int:
    try:
        return await _run(out_path)
    except Exception:
        out_path.write_text(
            "# Bot state report - FAILED\n\n```\n" + traceback.format_exc() + "\n```\n",
            encoding="utf-8",
        )
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read-only bot state report")
    parser.add_argument("--out", default="bot_state.md")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(Path(args.out))))
