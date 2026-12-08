# CTS — Crypto Trading System

A multi-asset, multi-strategy, multi-horizon decision system for Spot crypto
markets. It ranks opportunities by net risk-adjusted return and allocates
capital at portfolio level.

## What this build does and does not do

Implemented environments: `demo`, `backtest`, `paper`.

* **demo** — synthetic prices, simulated money. No network.
* **backtest** — stored candles, deterministic replay. No network.
* **paper** — real public prices from an exchange, simulated money. Network is
  limited to public market-data GET endpoints.

`LIVE_TRADING_SUPPORTED = False`. There is no code path that signs a request,
reads an API key, or sends an order to an exchange. No request body in this API
accepts an `environment` field; the environment is a property of the account.

## Quick start

    cp .env.example .env
    make up          # postgres + api + feed + engine + alert_worker + frontend
    make migrate
    make seed        # creates the first owner account
    open http://localhost:5173

## Running on a GitHub Codespace

If you already have a Codespace on this repository, one script does everything
(`.env` with generated secrets, stack, migrations, owner, 50 USDT PAPER pilot,
exchange symbol sync, deep candle history):

```bash
export TG_TOKEN='<botfather token>' TG_ADMIN='<numeric telegram id>'
bash scripts/codespace_bootstrap.sh
```

See [`docs/CODESPACE_QUICKSTART_FA.md`](docs/CODESPACE_QUICKSTART_FA.md).

## Make targets

| target | what it does |
|---|---|
| `make up` / `make down` | start / stop the stack |
| `make migrate` | `alembic upgrade head` |
| `make seed` | create the first owner user from `.env` |
| `make seed-paper` | create the 50 USDT PAPER pilot account (idempotent) |
| `make seed-history` | queue a deep candle backfill for the watched symbols |
| `make test` | full pytest suite against `CTS_TEST_DATABASE_URL` |
| `make lint` | `ruff check` + `ruff format --check` |
| `make typecheck` | `mypy app` |
| `make egress-check` | the four network-boundary probes |

## Remote PAPER runner (GitHub Actions)

A bounded, PAPER-only GitHub Actions workflow is provided in
`.github/workflows/paper-live.yml`. It requires the `paper-live` environment,
a persistent PostgreSQL database, the `CTS_PAPER_LIVE_ENABLED=true` environment
variable to enable scheduled runs, and the secrets described in
[`docs/PAPER_LIVE_RUNBOOK_FA.md`](docs/PAPER_LIVE_RUNBOOK_FA.md). GitHub-hosted
runners are ephemeral and scheduled runs are best-effort, not a real-time service.
The workflow never receives exchange API keys; it keeps
`LIVE_TRADING_SUPPORTED = False` and redacts worker output before Actions logs.

## Processes

Four roles, four backend containers, one image:

* `CTS_ROLE=api` — FastAPI. No outbound internet route.
* `CTS_ROLE=feed` — public market-data ingester, restricted strictly to the
  allow-list. Refuses to start if any secret-store variable is present.
* `CTS_ROLE=engine` — decision cycles. No outbound route, no adapters.
* `CTS_ROLE=alert` (`alert_worker`) — private owner-only Telegram monitoring,
  5-minute watchlist scanner, live trades window, CSV/JSON exporter, and
  two-step confirmed `PaperPlan` status control. Outbound restricted solely to
  `https://api.telegram.org`. See `docs/BOT_RULES.md`.

## The 44 rules

See `docs/RULES.md` in your own copy; the short version that the code enforces:
money and prices are `Decimal` only, `client_order_id` is unique per account, a
timeout is `UNKNOWN` and never `REJECTED`, reconciliation is mandatory after any
disconnect, a settled candle is never overwritten, and the backtest and the
paper loop must reach the same decision on the same bar.
