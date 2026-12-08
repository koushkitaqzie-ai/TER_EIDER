"""Telegram alert_worker persistence tables.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())

    if "sent_alerts" not in existing:
        op.create_table(
            "sent_alerts",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("dedupe_key", sa.String(length=160), nullable=False),
            sa.Column("category", sa.String(length=32), nullable=False),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("text_body", sa.Text(), nullable=False),
            sa.Column("reply_markup", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("telegram_message_id", sa.BigInteger(), nullable=True),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("last_error", sa.String(length=512), nullable=True),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_sent_alerts")),
            sa.UniqueConstraint(
                "chat_id",
                "dedupe_key",
                name="uq_sent_alerts_chat_id_dedupe_key",
            ),
        )
        op.create_index(
            op.f("ix_sent_alerts_category"),
            "sent_alerts",
            ["category"],
            unique=False,
        )
        op.create_index(
            op.f("ix_sent_alerts_chat_id"),
            "sent_alerts",
            ["chat_id"],
            unique=False,
        )
        op.create_index(
            op.f("ix_sent_alerts_status"),
            "sent_alerts",
            ["status"],
            unique=False,
        )

    if "watchlist_items" not in existing:
        op.create_table(
            "watchlist_items",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("symbol", sa.String(length=32), nullable=False),
            sa.Column("base_asset", sa.String(length=16), nullable=False),
            sa.Column("quote_asset", sa.String(length=16), nullable=False),
            sa.Column("exchange_code", sa.String(length=16), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("is_default", sa.Boolean(), nullable=False),
            sa.Column("display_order", sa.Integer(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_watchlist_items")),
            sa.UniqueConstraint("symbol", name="uq_watchlist_items_symbol"),
        )

    if "live_window_state" not in existing:
        op.create_table(
            "live_window_state",
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("live_message_id", sa.BigInteger(), nullable=True),
            sa.Column("live_window_active", sa.Boolean(), nullable=False),
            sa.Column("last_rendered_hash", sa.String(length=64), nullable=True),
            sa.Column("last_refreshed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("instant_trade_alerts", sa.Boolean(), nullable=False),
            sa.Column("report_5m_mode", sa.String(length=24), nullable=False),
            sa.Column("export_format", sa.String(length=16), nullable=False),
            sa.Column("awaiting_input", sa.String(length=32), nullable=True),
            sa.Column("pending_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("last_update_id", sa.BigInteger(), nullable=False),
            sa.Column("last_poll_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_5m_slot", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error_summary", sa.String(length=512), nullable=True),
            sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.text("now()"),
                nullable=False,
            ),
            sa.PrimaryKeyConstraint("chat_id", name=op.f("pk_live_window_state")),
        )


def downgrade() -> None:
    op.drop_table("live_window_state")
    op.drop_table("watchlist_items")
    op.drop_table("sent_alerts")
