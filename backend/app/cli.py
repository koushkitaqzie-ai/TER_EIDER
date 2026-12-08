import argparse
import asyncio
import json
import os
import socket

from sqlalchemy import select

from app.core.net_policy import (
    ALLOWED_HOSTS,
    assert_public_request,
)
from app.core.security import hash_password
from app.db.session import SessionFactory
from app.models.account import User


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
    subparsers.add_parser("egress-check")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "seed-owner":
        asyncio.run(seed_owner())
    elif args.command == "egress-check":
        egress_check()
    else:
        raise SystemExit(f"unknown command: {args.command}")


if __name__ == "__main__":
    main()
