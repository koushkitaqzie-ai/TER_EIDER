import argparse
import asyncio
import hashlib
import json
import os
import socket
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from app.core.constants import (
    DEFAULT_PAPER_ACCOUNT_NAME,
    DEFAULT_PAPER_INITIAL_BALANCE,
    TIMEFRAME_SECONDS,
    Environment,
    IngestKind,
    IngestStatus,
)
from app.core.net_policy import (
    ALLOWED_HOSTS,
    assert_public_request,
)
from app.core.security import hash_password
from app.db.session import SessionFactory
from app.models.account import User
from app.models.bot import WatchlistItem
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.market import MarketDataset
from app.models.simulation import SimulationAccount, Wallet


async def seed_owner() -> None:
    email = (
        os.environ.get(
            "CTS_SEED_EMAIL",
            "",
        )
        .strip()
        .lower()
    )
    password = os.environ.get(
        "CTS_SEED_PASSWORD",
        "",
    )
    if not email:
        raise SystemExit("CTS_SEED_EMAIL is required")
    if len(password) < 12:
        raise SystemExit("CTS_SEED_PASSWORD must contain at least 12 characters")

    async with SessionFactory() as session:
        async with session.begin():
            existing = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
            if existing is not None:
                print(f"owner already exists: {email}")
                return
            session.add(
                User(
                    email=email,
                    password_hash=hash_password(password),
                    role="owner",
                    is_active=True,
                )
            )
    print(f"owner created: {email}")


async def seed_paper_account() -> None:
    """Idempotently create the first PAPER account with its base capital.

    Paper money only: this account is what makes the trial desk able to size and
    place simulated orders (the bot cannot trade with a zero balance).
    """
    email = os.environ.get("CTS_SEED_EMAIL", "").strip().lower()
    if not email:
        raise SystemExit("CTS_SEED_EMAIL is required")
    name = os.environ.get("CTS_SEED_PAPER_NAME", DEFAULT_PAPER_ACCOUNT_NAME).strip()
    raw_balance = os.environ.get("CTS_SEED_PAPER_BALANCE", str(DEFAULT_PAPER_INITIAL_BALANCE)).strip()
    try:
        balance = Decimal(raw_balance)
    except InvalidOperation as exc:
        raise SystemExit(f"CTS_SEED_PAPER_BALANCE is not a decimal: {raw_balance!r}") from exc
    if balance <= 0:
        raise SystemExit("CTS_SEED_PAPER_BALANCE must be positive")

    async with SessionFactory() as session:
        async with session.begin():
            user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
            if user is None:
                raise SystemExit(f"owner does not exist yet: {email} (run seed-owner first)")
            existing = (
                (
                    await session.execute(
                        select(SimulationAccount).where(
                            SimulationAccount.user_id == user.id,
                            SimulationAccount.environment == Environment.PAPER.value,
                        )
                    )
                )
                .scalars()
                .first()
            )
            if existing is not None:
                print(f"paper account already exists: {existing.name} ({existing.initial_balance})")
                return
            account = SimulationAccount(
                user_id=user.id,
                name=name,
                environment=Environment.PAPER.value,
                exchange_code="binance",
                quote_asset="USDT",
                initial_balance=balance,
                taker_fee_bps=10,
                slippage_bps=5,
            )
            session.add(account)
            await session.flush()
            session.add(
                Wallet(
                    account_id=account.id,
                    asset=account.quote_asset,
                    available=balance,
                    locked=Decimal("0"),
                )
            )
    print(f"paper account created: {name} with {balance} USDT")


async def seed_history() -> None:
    """Queue a deep backfill for every watchlist symbol that has no warm dataset.

    A cold deployment only ever runs 1-minute TAIL jobs, so every strategy sees
    `insufficient_history` forever. This creates one dataset per watchlist symbol
    (when the instrument is synced) and queues BACKFILL + TAIL jobs covering
    `CTS_SEED_HISTORY_BARS` bars. Work is done by the `feed` worker, never here.
    """
    email = os.environ.get("CTS_SEED_EMAIL", "").strip().lower()
    if not email:
        raise SystemExit("CTS_SEED_EMAIL is required")
    timeframe = os.environ.get("CTS_SEED_HISTORY_TIMEFRAME", "5m").strip()
    if timeframe not in TIMEFRAME_SECONDS:
        raise SystemExit(f"unsupported CTS_SEED_HISTORY_TIMEFRAME: {timeframe!r}")
    raw_bars = os.environ.get("CTS_SEED_HISTORY_BARS", "1500").strip()
    if not raw_bars.isdigit() or not 120 <= int(raw_bars) <= 20000:
        raise SystemExit("CTS_SEED_HISTORY_BARS must be an integer between 120 and 20000")
    history_bars = int(raw_bars)

    created = 0
    reused = 0
    skipped: list[str] = []
    async with SessionFactory() as session:
        async with session.begin():
            user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
            if user is None:
                raise SystemExit(f"owner does not exist yet: {email} (run seed-owner first)")
            items = list(
                (await session.execute(select(WatchlistItem).where(WatchlistItem.status == "active")))
                .scalars()
                .all()
            )
            if not items:
                await session.flush()
                print("watchlist is empty; open the bot once (/start) or add symbols first")
                return
            instruments = {
                row.symbol_internal: row
                for row in (
                    await session.execute(
                        select(ExchangeInstrument).where(ExchangeInstrument.is_tradable.is_(True))
                    )
                )
                .scalars()
                .all()
            }
            now = _now()
            step = TIMEFRAME_SECONDS[timeframe]
            for item in items:
                name = f"{item.symbol} {timeframe}"
                instrument = instruments.get(item.symbol)
                if instrument is None:
                    skipped.append(f"{item.symbol} (instrument not synced yet)")
                    continue
                dataset = (
                    await session.execute(
                        select(MarketDataset).where(
                            MarketDataset.user_id == user.id,
                            MarketDataset.name == name,
                        )
                    )
                ).scalar_one_or_none()
                if dataset is None:
                    dataset = MarketDataset(
                        user_id=user.id,
                        name=name,
                        exchange_code=instrument.exchange_code,
                        symbol=instrument.symbol_internal,
                        base_asset=instrument.base_asset,
                        quote_asset=instrument.quote_asset,
                        timeframe=timeframe,
                        source=f"{instrument.exchange_code}:public",
                        instrument_id=instrument.id,
                        checksum=hashlib.sha256(b"").hexdigest(),
                    )
                    session.add(dataset)
                    await session.flush()
                    created += 1
                else:
                    reused += 1
                    if (dataset.row_count or 0) >= history_bars:
                        continue
                anchor = now
                start = anchor - timedelta(seconds=step * history_bars)
                session.add_all(
                    [
                        IngestJob(
                            user_id=user.id,
                            kind=IngestKind.BACKFILL.value,
                            exchange_code=instrument.exchange_code,
                            instrument_id=instrument.id,
                            dataset_id=dataset.id,
                            status=IngestStatus.PENDING.value,
                            priority=10,
                            range_start=start,
                            range_end=anchor,
                            cursor_ts=start,
                            max_batches_per_run=100,
                            not_before=now,
                        ),
                        IngestJob(
                            user_id=user.id,
                            kind=IngestKind.TAIL.value,
                            exchange_code=instrument.exchange_code,
                            instrument_id=instrument.id,
                            dataset_id=dataset.id,
                            status=IngestStatus.PENDING.value,
                            priority=11,
                            max_batches_per_run=100,
                            not_before=now + timedelta(seconds=60),
                        ),
                    ]
                )
    print(
        f"history queued: datasets_created={created} reused={reused} "
        f"bars={history_bars} timeframe={timeframe} skipped={len(skipped)}"
    )
    for entry in skipped[:10]:
        print(f"  skipped: {entry}")


def _now() -> datetime:
    return datetime.now(UTC)


def egress_check() -> None:
    role = os.environ.get("CTS_ROLE", "unknown")
    results: list[dict] = []

    for hostname in sorted(ALLOWED_HOSTS):
        try:
            addresses = sorted(
                {
                    item[4][0]
                    for item in socket.getaddrinfo(
                        hostname,
                        443,
                        type=socket.SOCK_STREAM,
                    )
                }
            )
            results.append(
                {
                    "host": hostname,
                    "resolved": True,
                    "addresses": addresses,
                }
            )
        except OSError as exc:
            results.append(
                {
                    "host": hostname,
                    "resolved": False,
                    "error": str(exc),
                }
            )

    denied = False
    try:
        assert_public_request(
            "GET",
            "https://example.com/",
            {},
        )
    except Exception:
        denied = True

    output = {
        "role": role,
        "allowed_hosts": results,
        "arbitrary_host_denied_by_code": denied,
        "network_expected": role == "feed",
    }
    print(json.dumps(output, indent=2))

    if not denied:
        raise SystemExit("network policy failed to deny arbitrary host")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
    )
    subparsers.add_parser("seed-owner")
    subparsers.add_parser("seed-paper")
    subparsers.add_parser("seed-history")
    subparsers.add_parser("egress-check")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "seed-owner":
        asyncio.run(seed_owner())
    elif args.command == "seed-paper":
        asyncio.run(seed_paper_account())
    elif args.command == "seed-history":
        asyncio.run(seed_history())
    elif args.command == "egress-check":
        egress_check()
    else:
        raise SystemExit(f"unknown command: {args.command}")


if __name__ == "__main__":
    main()
