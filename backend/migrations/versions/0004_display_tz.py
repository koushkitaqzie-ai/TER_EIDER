"""Add per-chat display-only timezone preference to the bot state.

`display_tz` ("utc" | "tehran" | "both") controls ONLY how timestamps are
rendered in that chat's bot messages/reports. Internal engine, database and
candle timestamps remain UTC — no behaviour change for existing rows
(server_default 'utc' reproduces today's format byte-for-byte).

Guarded like 0002: a FRESH database gets this column from the 0001 baseline
(`Base.metadata.create_all` runs against the live model metadata), while an
already-migrated database (stamped 0003) needs the ALTER here.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("live_window_state")}
    if "display_tz" not in columns:
        op.add_column(
            "live_window_state",
            sa.Column("display_tz", sa.String(length=16), nullable=False, server_default="utc"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("live_window_state")}
    if "display_tz" in columns:
        op.drop_column("live_window_state", "display_tz")
