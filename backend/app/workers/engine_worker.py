import asyncio
import logging
import os
import signal
from datetime import UTC, datetime

from sqlalchemy import select, text

from app.core.constants import PlanStatus
from app.core.errors import CycleBusy, DomainError
from app.db.session import SessionFactory, engine
from app.models.live import PaperPlan
from app.services import live_loop

log = logging.getLogger("cts.engine")
ADVISORY_LOCK_KEY = 7_340_001
GRACE_SECONDS = 20
IDLE_SECONDS = 5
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
