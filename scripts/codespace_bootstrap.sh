#!/usr/bin/env bash
# One-shot bootstrap for a GitHub Codespace (or any Docker host) running CTS.
#
#   export TG_TOKEN='123456:ABC...'   # optional, but the bot needs it
#   export TG_ADMIN='123456789'       # your numeric Telegram user id
#   bash scripts/codespace_bootstrap.sh
#
# It writes `.env` (if missing) with freshly generated secrets, starts the stack,
# migrates, seeds the owner + the 50 USDT PAPER pilot account, and queues the deep
# candle history. It never prints or commits a secret.
set -euo pipefail

cd "$(dirname "$0")/.."

log() { printf '\033[1;36m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m!! %s\033[0m\n' "$*" >&2; }

need() {
  command -v "$1" >/dev/null 2>&1 || {
    warn "missing dependency: $1"
    exit 1
  }
}

need docker
if ! docker compose version >/dev/null 2>&1; then
  warn "docker compose v2 plugin is required (docker compose version)"
  exit 1
fi

# --- .env ------------------------------------------------------------------
if [[ ! -f .env ]]; then
  log "creating .env from .env.example"
  cp .env.example .env
  PG_PASSWORD="$(openssl rand -hex 24)"
  SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  OWNER_EMAIL="${OWNER_EMAIL:-owner@example.invalid}"
  OWNER_PASSWORD="${OWNER_PASSWORD:-$(openssl rand -hex 12)}"
  python3 - "$PG_PASSWORD" "$SECRET_KEY" "$OWNER_EMAIL" "$OWNER_PASSWORD" <<'PY'
import pathlib, sys
pg, secret, email, password = sys.argv[1:5]
path = pathlib.Path(".env")
text = path.read_text()
repl = {
    "POSTGRES_PASSWORD": pg,
    "CTS_SECRET_KEY": secret,
    "CTS_DATABASE_URL": f"postgresql+psycopg://cts:{pg}@db:5432/cts",
    "CTS_TEST_DATABASE_URL": f"postgresql+psycopg://cts:{pg}@localhost:5432/cts_test",
    "CTS_SEED_EMAIL": email,
    "CTS_SEED_PASSWORD": password,
}
for key, value in repl.items():
    out = []
    for line in text.splitlines():
        out.append(f"{key}={value}" if line.startswith(f"{key}=") else line)
    text = "\n".join(out) + "\n"
path.write_text(text)
print(f"owner credentials: {email} / {password}")
PY
else
  log ".env already exists, leaving it untouched"
fi

# --- Telegram credentials (only patched in when provided) ------------------
if [[ -n "${TG_TOKEN:-}" && -n "${TG_ADMIN:-}" ]]; then
  log "writing TELEGRAM_BOT_TOKEN / TELEGRAM_ADMIN_IDS into .env"
  python3 - "$TG_TOKEN" "$TG_ADMIN" <<'PY'
import pathlib, sys
token, admin = sys.argv[1:3]
path = pathlib.Path(".env")
lines = path.read_text().splitlines()
done = {"TELEGRAM_BOT_TOKEN": False, "TELEGRAM_ADMIN_IDS": False}
out = []
for line in lines:
    if line.startswith("TELEGRAM_BOT_TOKEN="):
        line, done["TELEGRAM_BOT_TOKEN"] = f"TELEGRAM_BOT_TOKEN={token}", True
    elif line.startswith("TELEGRAM_ADMIN_IDS="):
        line, done["TELEGRAM_ADMIN_IDS"] = f"TELEGRAM_ADMIN_IDS={admin}", True
    out.append(line)
for key, ok in done.items():
    if not ok:
        out.append(f"{key}={(token if key.endswith('TOKEN') else admin)}")
path.write_text("\n".join(out) + "\n")
PY
else
  warn "TG_TOKEN/TG_ADMIN not set: the bot service will refuse to start until they are in .env"
fi

# --- stack -----------------------------------------------------------------
log "building and starting the stack"
docker compose up -d --build db api feed engine alert_worker frontend >/dev/null

log "waiting for the api health check"
for _ in $(seq 1 60); do
  if curl -fsS -m 2 http://127.0.0.1:8000/api/health/live >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS http://127.0.0.1:8000/api/health/live && echo

log "migrations"
docker compose run --rm -e CTS_ROLE=api api alembic upgrade head

log "owner seed"
docker compose run --rm -e CTS_ROLE=api api python -m app.cli seed-owner

log "50 USDT PAPER pilot account"
docker compose run --rm -e CTS_ROLE=api api python -m app.cli seed-paper

log "instrument sync (needed before history can be queued)"
docker compose run --rm -e CTS_ROLE=api api python -m app.cli egress-check >/dev/null
docker compose run --rm -e CTS_ROLE=api api python - <<'PY'
import asyncio

from sqlalchemy import select

from app.core.constants import IngestKind, IngestStatus
from app.db.session import SessionFactory
from app.models.account import User
from app.models.feed import IngestJob


async def main() -> None:
    async with SessionFactory() as session:
        async with session.begin():
            user = (await session.execute(select(User).limit(1))).scalar_one_or_none()
            if user is None:
                raise SystemExit("no owner user yet")
            session.add(
                IngestJob(
                    user_id=user.id,
                    kind=IngestKind.INSTRUMENT_SYNC.value,
                    exchange_code="binance",
                    status=IngestStatus.PENDING.value,
                    priority=1,
                )
            )


asyncio.run(main())
print("instrument_sync job queued")
PY

log "waiting for the exchange symbol list (the feed worker fetches it now)"
for _ in $(seq 1 60); do
  COUNT="$(docker compose exec -T db psql -U cts -d cts -tAc \
    "select count(*) from exchange_instruments" 2>/dev/null | tr -d '[:space:]' || true)"
  if [[ "${COUNT:-0}" -gt 0 ]]; then
    log "instruments synced: ${COUNT}"
    break
  fi
  sleep 2
done

log "queueing 1500 x 5m candle history for the watchlist"
docker compose run --rm -e CTS_ROLE=api api python -m app.cli seed-history || \
  warn "history queue skipped (open the bot once with /start first, then re-run: make seed-history)"

log "status"
docker compose ps

cat <<'EOF'

Done. Next steps:
  * open the dashboard:  http://localhost:5173
  * tail the logs:       docker compose logs -f alert_worker feed
  * in Telegram (private chat, from an id listed in TELEGRAM_ADMIN_IDS): send /start
  * after a few minutes send /watchlist: horizons should report signals instead of
    insufficient_history.
EOF
