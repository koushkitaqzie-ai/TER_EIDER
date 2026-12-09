import asyncio
import logging
import os
import signal
import uuid
from datetime import UTC, datetime

from sqlalchemy import select, text

from app.core.constants import PlanStatus
from app.core.errors import CycleBusy, DomainError
from app.db.session import SessionFactory, engine
from app.models.live import PaperPlan, PaperPlanLeg, PlanCycle
from app.models.market import MarketDataset
from app.services import live_loop

log = logging.getLogger("cts.engine")
ADVISORY_LOCK_KEY = 7_340_001
GRACE_SECONDS = 20
IDLE_SECONDS = 5
# The feed re-queues tails on a 60 s bootstrap tick and Kraken publishes a
# closed candle a few seconds after the hour, so the just-closed bar lands
# roughly 60-90 s after HH:00. Wait for it instead of racing it: in the
# 48 h before this wait, 746 of 747 cycles observed `bar_not_ingested` and
# the robot never placed a single order.
FRESH_BAR_TIMEOUT_SECONDS = 240.0
FRESH_BAR_POLL_SECONDS = 10.0
_stop = asyncio.Event()


def _require_role() -> None:
    if os.environ.get("CTS_ROLE") != "engine":
        raise SystemExit("engine_worker requires CTS_ROLE=engine")


def seconds_to_next_check(now: datetime) -> float:
    epoch = int(now.timestamp())
    target = epoch - epoch % 60 + 60 + GRACE_SECONDS
    return max(target - now.timestamp(), 1.0)


async def _try_advisory_lock(connection) -> bool:
    result = await connection.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": ADVISORY_LOCK_KEY},
    )
    return bool(result.scalar_one())


async def _release_advisory_lock(connection) -> None:
    await connection.execute(
        text("SELECT pg_advisory_unlock(:key)"),
        {"key": ADVISORY_LOCK_KEY},
    )


async def _wait_for_fresh_bars(
    plan_id: uuid.UUID,
    now: datetime,
    *,
    max_wait_seconds: float = FRESH_BAR_TIMEOUT_SECONDS,
    poll: float = FRESH_BAR_POLL_SECONDS,
) -> None:
    """Hold the hourly cycle until every leg dataset carries the bar it
    will process (or until `timeout` forces an honest skip).

    Runs OUTSIDE any transaction: it must not hold the plan row lock while
    it sleeps. A cycle already completed for this bar returns immediately,
    so the ~80 s engine tick stays cheap once the hour has been served.
    """
    async with SessionFactory() as session:
        plan = await session.get(PaperPlan, plan_id)
        if plan is None:
            return
        bar_ts = live_loop.last_closed_bar_ts(plan.timeframe, now)
        dataset_ids = list(
            (
                await session.execute(
                    select(PaperPlanLeg.dataset_id).where(PaperPlanLeg.plan_id == plan_id).distinct()
                )
            ).scalars()
        )
    if not dataset_ids:
        return

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait_seconds
    while True:
        async with SessionFactory() as session:
            completed = (
                await session.execute(
                    select(PlanCycle.id)
                    .where(
                        PlanCycle.plan_id == plan_id,
                        PlanCycle.bar_ts == bar_ts,
                        PlanCycle.status == "completed",
                    )
                    .limit(1)
                )
            ).first()
            if completed is not None:
                return
            last_values = list(
                (
                    await session.execute(
                        select(MarketDataset.last_ts).where(MarketDataset.id.in_(dataset_ids))
                    )
                ).scalars()
            )
        if last_values and all(ts is not None and ts >= bar_ts for ts in last_values):
            return
        if loop.time() >= deadline:
            log.warning(
                "plan %s: bar %s not ingested after %.0fs; running the cycle anyway",
                plan_id,
                bar_ts,
                max_wait_seconds,
            )
            return
        await asyncio.sleep(poll)


async def _run_due_plans() -> int:
    processed = 0
    async with SessionFactory() as session:
        plan_ids = list(
            (
                await session.execute(
                    select(PaperPlan.id)
                    .where(PaperPlan.status == PlanStatus.RUNNING.value)
                    .order_by(PaperPlan.id)
                )
            ).scalars()
        )

    for plan_id in plan_ids:
        if _stop.is_set():
            break
        try:
            await _wait_for_fresh_bars(plan_id, datetime.now(UTC))
            async with SessionFactory() as session:
                async with session.begin():
                    plan = await session.get(
                        PaperPlan,
                        plan_id,
                        with_for_update=True,
                    )
                    if plan is None or plan.status != PlanStatus.RUNNING.value:
                        continue
                    await live_loop.run_cycle(
                        session,
                        plan,
                        now=datetime.now(UTC),
                    )
            processed += 1
        except CycleBusy:
            log.info("paper plan %s is already being processed", plan_id)
        except DomainError as exc:
            log.error(
                "paper plan %s failed with %s: %s",
                plan_id,
                exc.code,
                exc.message,
            )
        except Exception:
            log.exception("unexpected failure in paper plan %s", plan_id)

    return processed


async def _sleep_until_next_check() -> None:
    timeout = min(
        seconds_to_next_check(datetime.now(UTC)),
        60.0,
    )
    try:
        await asyncio.wait_for(_stop.wait(), timeout=timeout)
    except TimeoutError:
        pass


async def main() -> None:
    _require_role()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _stop.set)

    async with engine.connect() as lock_connection:
        locked = await _try_advisory_lock(lock_connection)
        if not locked:
            raise SystemExit("another CTS engine worker owns the advisory lock")

        log.info("CTS engine worker started")
        try:
            while not _stop.is_set():
                try:
                    processed = await _run_due_plans()
                    if processed == 0:
                        try:
                            await asyncio.wait_for(
                                _stop.wait(),
                                timeout=IDLE_SECONDS,
                            )
                        except TimeoutError:
                            pass
                    else:
                        await _sleep_until_next_check()
                except Exception:
                    log.exception("engine iteration failed")
                    try:
                        await asyncio.wait_for(
                            _stop.wait(),
                            timeout=IDLE_SECONDS,
                        )
                    except TimeoutError:
                        pass
        finally:
            await _release_advisory_lock(lock_connection)
            log.info("CTS engine worker stopped")


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("CTS_LOG_LEVEL", "INFO"),
        format=("%(asctime)s %(levelname)s %(name)s %(message)s"),
    )
    asyncio.run(main())
