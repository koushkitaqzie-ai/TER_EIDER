"""Periodic-report scheduling/content preferences on the bot state.

REPORT-ONLY columns (interval, loop start HH:MM, message content, pause):
they schedule and shape Telegram reports and never affect the trading
cycle, candle ingestion, guards or PAPER execution. Internal time stays
UTC (`report_start_time` is a UTC anchor; the menu renders a Tehran
conversion per the chat's display preference).

Guarded like 0002/0004/0005: a FRESH database gets these columns from the
0001 baseline (create_all runs against the live model metadata); an
already-migrated database stamped 0005 needs the ALTERs here.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_COLUMNS = (
    sa.Column("report_interval_minutes", sa.Integer(), nullable=False, server_default="5"),
    sa.Column("report_start_time", sa.String(length=5), nullable=False, server_default="00:00"),
    sa.Column("report_content", sa.String(length=24), nullable=False, server_default="all_signals"),
    sa.Column("report_paused", sa.Boolean(), nullable=False, server_default=sa.text("false")),
)


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {col["name"] for col in inspector.get_columns("live_window_state")}
    for column in _COLUMNS:
        if column.name not in existing:
            op.add_column("live_window_state", column.copy())


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {col["name"] for col in inspector.get_columns("live_window_state")}
    for column in _COLUMNS:
        if column.name in existing:
            op.drop_column("live_window_state", column.name)
