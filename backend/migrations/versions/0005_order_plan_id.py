"""Stamp orders with the plan that submitted them (attribution).

Positions live on a shared per-owner PAPER account, so without attribution
any plan's cycle can see another plan's fresh position and strategy-exit it
seconds after the entry (the 2026-12-10 ATOM/USDT 14-second incident).
`orders.plan_id` lets run_cycle ask "whose position is this?".

Guarded like 0002/0004: a FRESH database already gets the column from the
0001 baseline (create_all runs against the live model metadata); an
already-migrated database stamped 0004 needs the ALTER here.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("orders")}
    if "plan_id" not in columns:
        op.add_column(
            "orders",
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("orders")}
    if "plan_id" in columns:
        op.drop_column("orders", "plan_id")
