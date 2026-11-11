"""Add workspace demo_day_offset and outbox delivery_mode/reminder_offset_days.

Revision ID: 0002_demo_clock_and_outbox_fields
Revises: 0001_initial_schema
Create Date: 2026-11-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_demo_clock_and_outbox_fields"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column("demo_day_offset", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "outbox_emails",
        sa.Column(
            "delivery_mode",
            sa.String(length=24),
            nullable=False,
            server_default="sandbox",
        ),
    )
    op.add_column(
        "outbox_emails",
        sa.Column("reminder_offset_days", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("outbox_emails", "reminder_offset_days")
    op.drop_column("outbox_emails", "delivery_mode")
    op.drop_column("workspaces", "demo_day_offset")
