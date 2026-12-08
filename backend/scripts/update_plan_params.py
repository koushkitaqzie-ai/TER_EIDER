"""Merge per-horizon strategy params into paper plan legs (operator tool).

Dispatched by `.github/workflows/update-plan-params.yml` with the
per-horizon parameters the comparative backtest picked (Issue #14).
Only the given keys of each matching leg's `params` dict are replaced —
stop_loss_pct, cooldowns, other keys and other legs stay untouched.

Usage:
    PARAMS_JSON='{"ultra_short": {"enter_z": "-2.5"}}' \\
        CTS_DATABASE_URL=... python -m scripts.update_plan_params
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import traceback
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.live import PaperPlanLeg


def merge_params(existing: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Overlay `patch` onto `existing`; patch keys win."""
    if not isinstance(patch, dict):
        raise ValueError(f"param patch must be an object, got {type(patch).__name__}")
    return {**existing, **patch}


def update_leg_params(legs: list[PaperPlanLeg], params_by_horizon: dict[str, dict[str, Any]]) -> list[str]:
    """Apply horizon patches to `legs` in place; return change descriptions.

    Raises ValueError when the input is empty/malformed or targets a
    horizon that no leg carries (catches typos before touching the DB).
    """
    if not legs:
        raise ValueError("no legs provided")
    if not params_by_horizon:
        raise ValueError("params_by_horizon is empty")
    for horizon, patch in params_by_horizon.items():
        if not isinstance(patch, dict) or not patch:
            raise ValueError(f"patch for {horizon!r} must be a non-empty object")
    known = {leg.horizon for leg in legs}
    unknown = sorted(set(params_by_horizon) - known)
    if unknown:
        raise ValueError(f"unknown horizon(s) {unknown}; plan legs have {sorted(known)}")

    changes: list[str] = []
    for leg in legs:
        leg_patch = params_by_horizon.get(leg.horizon)
        if leg_patch is None:
            continue
        before = dict(leg.params or {})
        after = merge_params(before, leg_patch)
        if after != before:
            leg.params = after
            changes.append(f"[{leg.horizon}] {leg.symbol} {leg.strategy_code}: {before} -> {after}")
    return changes


def parse_params(raw: str) -> dict[str, dict[str, Any]]:
    """Parse and shape-check the `--params` JSON input."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"params input is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError(
            'params input must be a non-empty JSON object like \'{"ultra_short": {"enter_z": "-2.5"}}\''
        )
    return parsed


async def _run(raw_params: str) -> str:
    params_by_horizon = parse_params(raw_params)

    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if not database_url:
        raise RuntimeError("CTS_DATABASE_URL is required")

    engine = create_async_engine(database_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        legs = list((await session.execute(select(PaperPlanLeg))).scalars())
        if not legs:
            raise RuntimeError("no paper plan legs found")
        changes = update_leg_params(legs, params_by_horizon)
        await session.commit()
    await engine.dispose()

    lines = [
        "# Plan params update",
        "",
        f"Input: `{json.dumps(params_by_horizon, sort_keys=True)}`",
        "",
    ]
    if changes:
        lines.append(f"**{len(changes)} leg(s) updated:**")
        lines.extend(f"- {change}" for change in changes)
    else:
        lines.append("No changes needed - legs already carry these params.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Merge per-horizon params into plan legs")
    parser.add_argument(
        "--params",
        default=os.environ.get("PARAMS_JSON", ""),
        help='JSON object, e.g. \'{"ultra_short": {"enter_z": "-2.5"}}\' (defaults to $PARAMS_JSON)',
    )
    args = parser.parse_args()
    try:
        report = asyncio.run(_run(args.params))
    except Exception:
        # Logs are not always readable after a failed run: mirror the
        # traceback into the step summary and a file the workflow
        # uploads as an artifact on failure.
        text = traceback.format_exc()
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write("```\n" + text + "\n```\n")
        with open("/tmp/plan_params_failure.txt", "w", encoding="utf-8") as handle:
            handle.write(text)
        raise
    print(report)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(report + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
