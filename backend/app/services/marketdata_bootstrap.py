"""Idempotent market-data bootstrap for the bot's watchlist inside the feed role.

The PAPER live workflow runs only the three workers — no API, no frontend — so
`MarketDataset` rows and `IngestJob`s cannot be created by a human through the
UI. Without them every 5-minute watchlist scan reports `insufficient_history`.

This module self-heals that gap using public market data only:

1. missing `ExchangeInstrument` -> enqueue one `instrument_sync` job per exchange;
2. missing `MarketDataset` for an active watchlist symbol -> create a 1h dataset;
3. history shallower than the two-year target -> enqueue a one-shot `backfill`
   (~2 years anchored before now, one-shot). Datasets already linked to active
   `PaperPlanLeg`s get the same treatment so the engine is not starved either;
4. no live `tail` job -> enqueue one. The feed worker re-queues a completed
   `tail` at the next bar close, so the series keeps growing on its own.

Only public GET endpoints are ever involved; no credentials are touched.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.constants import TIMEFRAME_SECONDS, IngestKind, IngestStatus
from app.core.security import hash_password
from app.models.account import User
from app.models.bot import WatchlistItem
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.live import PaperPlan, PaperPlanLeg
from app.models.market import MarketDataset

ACTIVE_JOB_STATUSES = (
    IngestStatus.PENDING.value,
    IngestStatus.RUNNING.value,
    IngestStatus.PAUSED.value,
    IngestStatus.BACKING_OFF.value,
)

# The scanner reads the newest 120 candles and the hungriest probe warms up on
# 56 bars; anything at or above REQUIRED_BARS satisfies every horizon.
REQUIRED_BARS = 120
# Initial depth: two years of 1h candles (365 * 2 * 24), downloaded once per
# dataset and then kept growing by the self-requeueing tail job.
BACKFILL_BARS = 365 * 2 * 24
TARGET_TIMEFRAME = "1h"

_SYNC_PRIORITY = 1
_BACKFILL_PRIORITY = 10
_TAIL_PRIORITY = 100

# A worker-only deployment never runs `make seed`, so on a fresh database the
# feed role creates the missing owner itself: datasets, wallets and the
# Telegram reset flow all hang off the first active user. The password is a
# thrown-away random string — nobody can web-login as this placeholder; a real
# owner seeded later via `app.cli seed-owner` simply becomes a second user.
_OWNER_EMAIL = "bot-owner@ter-eider.local"


async def _ensure_owner(session: AsyncSession, stats: dict[str, int]) -> User:
    owner = (
        await session.execute(
            select(User).where(User.is_active.is_(True)).order_by(User.created_at.asc()).limit(1)
        )
    ).scalar_one_or_none()
    if owner is not None:
        return owner
    owner = User(
        email=_OWNER_EMAIL,
        password_hash=hash_password(secrets.token_urlsafe(32)),
        role="owner",
        is_active=True,
    )
    session.add(owner)
    await session.flush()
    stats["owner_created"] = 1
    return owner


async def _has_active_job(
    session: AsyncSession,
    kind: str,
    *,
    dataset_id=None,
    exchange_code: str | None = None,
) -> bool:
    stmt = select(IngestJob.id).where(
        IngestJob.kind == kind,
        IngestJob.status.in_(ACTIVE_JOB_STATUSES),
    )
    if dataset_id is not None:
        stmt = stmt.where(IngestJob.dataset_id == dataset_id)
    if exchange_code is not None:
        stmt = stmt.where(IngestJob.exchange_code == exchange_code)
    return (await session.execute(stmt.limit(1))).first() is not None


async def _has_deep_backfill(session: AsyncSession, dataset_id, deep_start) -> bool:
    """True when a backfill already reaches back to `deep_start` (or deeper).

    A shallower historical attempt (e.g. the early 300-bar bootstrap) does not
    count, so deploying a bigger depth upgrades existing datasets exactly once;
    the fixed `range_start` only gets deeper relative to "now - 2 years", so
    this can never re-trigger in a loop.
    """
    stmt = select(IngestJob.id).where(
        IngestJob.kind == IngestKind.BACKFILL.value,
        IngestJob.dataset_id == dataset_id,
        IngestJob.range_start <= deep_start,
    )
    return (await session.execute(stmt.limit(1))).first() is not None


async def _ensure_series_jobs(
    session: AsyncSession,
    *,
    user_id,
    dataset: MarketDataset,
    instrument: ExchangeInstrument,
    now: datetime,
    stats: dict[str, int],
) -> None:
    step = TIMEFRAME_SECONDS.get(dataset.timeframe)
    if step is None:
        return

    deep_start = now - timedelta(seconds=step * BACKFILL_BARS)
    if (dataset.row_count or 0) < BACKFILL_BARS and not await _has_deep_backfill(
        session, dataset.id, deep_start
    ):
        session.add(
            IngestJob(
                user_id=user_id,
                kind=IngestKind.BACKFILL.value,
                exchange_code=dataset.exchange_code,
                instrument_id=instrument.id,
                dataset_id=dataset.id,
                status=IngestStatus.PENDING.value,
                priority=_BACKFILL_PRIORITY,
                range_start=deep_start,
                range_end=None,
                cursor_ts=deep_start,
                # Two years at 500-1000 bars/request is ~18-36 batches; 60 lets
                # a single claim finish the whole history in one pass.
                max_batches_per_run=60,
                not_before=now,
            )
        )
        stats["backfills"] += 1

    if not await _has_active_job(session, IngestKind.TAIL.value, dataset_id=dataset.id):
        session.add(
            IngestJob(
                user_id=user_id,
                kind=IngestKind.TAIL.value,
                exchange_code=dataset.exchange_code,
                instrument_id=instrument.id,
                dataset_id=dataset.id,
                status=IngestStatus.PENDING.value,
                priority=_TAIL_PRIORITY,
                max_batches_per_run=5,
                not_before=now,
            )
        )
        stats["tails"] += 1


async def ensure_watchlist_market_data(
    session_factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    """Enqueue whatever is missing so watchlist scans have fresh, deep candles.

    Safe to call as often as desired: every step checks before it writes.
    """
    stats = {
        "owner_created": 0,
        "items": 0,
        "sync_jobs": 0,
        "datasets": 0,
        "backfills": 0,
        "tails": 0,
    }
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            owner = await _ensure_owner(session, stats)

            items = list(
                (
                    await session.execute(
                        select(WatchlistItem)
                        .where(WatchlistItem.status == "active")
                        .order_by(WatchlistItem.display_order, WatchlistItem.symbol)
                    )
                )
                .scalars()
                .all()
            )
            if not items:
                return stats

            for item in items:
                stats["items"] += 1
                instrument = (
                    await session.execute(
                        select(ExchangeInstrument)
                        .where(
                            ExchangeInstrument.exchange_code == item.exchange_code,
                            ExchangeInstrument.symbol_internal == item.symbol,
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if instrument is None:
                    if not await _has_active_job(
                        session,
                        IngestKind.INSTRUMENT_SYNC.value,
                        exchange_code=item.exchange_code,
                    ):
                        session.add(
                            IngestJob(
                                user_id=owner.id,
                                kind=IngestKind.INSTRUMENT_SYNC.value,
                                exchange_code=item.exchange_code,
                                status=IngestStatus.PENDING.value,
                                priority=_SYNC_PRIORITY,
                                not_before=now,
                            )
                        )
                        stats["sync_jobs"] += 1
                    continue

                dataset = (
                    await session.execute(
                        select(MarketDataset)
                        .where(
                            MarketDataset.exchange_code == item.exchange_code,
                            MarketDataset.symbol == item.symbol,
                        )
                        .order_by(
                            MarketDataset.last_ts.desc().nullslast(),
                            MarketDataset.updated_at.desc(),
                        )
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if dataset is None:
                    dataset = MarketDataset(
                        user_id=owner.id,
                        name=f"wl-{item.symbol.replace('/', '-').lower()}-{TARGET_TIMEFRAME}"[:64],
                        exchange_code=item.exchange_code,
                        symbol=item.symbol,
                        base_asset=item.base_asset,
                        quote_asset=item.quote_asset,
                        timeframe=TARGET_TIMEFRAME,
                        source=f"{item.exchange_code}:public",
                        instrument_id=instrument.id,
                        checksum=hashlib.sha256(b"").hexdigest(),
                    )
                    session.add(dataset)
                    await session.flush()
                    stats["datasets"] += 1

                await _ensure_series_jobs(
                    session,
                    user_id=owner.id,
                    dataset=dataset,
                    instrument=instrument,
                    now=now,
                    stats=stats,
                )

            # Datasets already wired into PaperPlan legs need history as well;
            # the engine cannot cycle without enough bars regardless of watchlist.
            plan_datasets = list(
                (
                    await session.execute(
                        select(MarketDataset)
                        .join(PaperPlanLeg, PaperPlanLeg.dataset_id == MarketDataset.id)
                        .join(PaperPlan, PaperPlan.id == PaperPlanLeg.plan_id)
                        .where(PaperPlan.status != "stopped")
                        .distinct()
                    )
                )
                .scalars()
                .all()
            )
            for dataset in plan_datasets:
                if dataset.instrument_id is None:
                    continue
                instrument = await session.get(ExchangeInstrument, dataset.instrument_id)
                if instrument is None:
                    continue
                await _ensure_series_jobs(
                    session,
                    user_id=dataset.user_id,
                    dataset=dataset,
                    instrument=instrument,
                    now=now,
                    stats=stats,
                )
    return stats
