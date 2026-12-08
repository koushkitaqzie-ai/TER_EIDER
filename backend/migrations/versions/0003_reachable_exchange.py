"""Point existing watchlist rows at a GitHub-runner-reachable exchange.

api.binance.com answers HTTP 451 to the US IPs of GitHub-hosted runners, so
every instrument-sync/backfill/quote request starved and the 5-minute scan
stayed on `insufficient_history` forever. Kraken serves the same `BASE/QUOTE`
internal symbols the bot uses (including BNB/USDT) from US IPs.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE watchlist_items SET exchange_code = 'kraken' WHERE exchange_code = 'binance'")


def downgrade() -> None:
    op.execute("UPDATE watchlist_items SET exchange_code = 'binance' WHERE exchange_code = 'kraken'")
