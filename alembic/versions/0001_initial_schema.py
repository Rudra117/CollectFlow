"""Initial CollectFlow schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-11-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workspaces",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("owner_username", sa.String(length=80), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("mcp_token", sa.String(length=128), nullable=False),
        sa.Column("business_name", sa.String(length=160), nullable=False),
        sa.Column("gstin", sa.String(length=15), nullable=True),
        sa.Column("upi_id", sa.String(length=120), nullable=True),
        sa.Column("sender_email", sa.String(length=255), nullable=True),
        sa.Column("sandbox_mode", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_demo", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_workspaces_owner_username", "workspaces", ["owner_username"], unique=True)
    op.create_index("ix_workspaces_mcp_token", "workspaces", ["mcp_token"], unique=True)

    op.create_table(
        "invoices",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("number", sa.String(length=32), nullable=False),
        sa.Column("client_name", sa.String(length=160), nullable=False),
        sa.Column("client_email", sa.String(length=255), nullable=False),
        sa.Column("client_gstin", sa.String(length=15), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("base_amount", sa.BigInteger(), nullable=False),
        sa.Column("gst_rate", sa.Integer(), nullable=False),
        sa.Column("gst_amount", sa.BigInteger(), nullable=False),
        sa.Column("total_amount", sa.BigInteger(), nullable=False),
        sa.Column("tds_rate", sa.Integer(), nullable=False),
        sa.Column("tds_amount", sa.BigInteger(), nullable=False),
        sa.Column("expected_receivable", sa.BigInteger(), nullable=False),
        sa.Column("amount_paid", sa.BigInteger(), nullable=False),
        sa.Column("balance_due", sa.BigInteger(), nullable=False),
        sa.Column("issue_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("reminders_paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("public_token", sa.String(length=64), nullable=False),
        sa.Column("payer_marked_paid", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("flags", sa.JSON(), nullable=False),
        sa.Column("created_via", sa.String(length=16), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "number", name="uq_invoice_workspace_number"),
    )
    op.create_index("ix_invoices_workspace_id", "invoices", ["workspace_id"], unique=False)
    op.create_index("ix_invoices_workspace_status", "invoices", ["workspace_id", "status"], unique=False)
    op.create_index("ix_invoices_public_token", "invoices", ["public_token"], unique=True)

    op.create_table(
        "reminders",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("invoice_id", sa.Integer(), nullable=False),
        sa.Column("offset_days", sa.Integer(), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_reminders_invoice_id", "reminders", ["invoice_id"], unique=False)
    op.create_index("ix_reminders_invoice_status", "reminders", ["invoice_id", "status"], unique=False)

    op.create_table(
        "payments",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("invoice_id", sa.Integer(), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("paid_on", sa.Date(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("recorded_by", sa.String(length=24), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_payments_invoice_id", "payments", ["invoice_id"], unique=False)

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("invoice_id", sa.Integer(), nullable=False),
        sa.Column("actor", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_logs_invoice_id", "audit_logs", ["invoice_id"], unique=False)
    op.create_index("ix_audit_logs_at", "audit_logs", ["at"], unique=False)
    op.create_index("ix_audit_logs_invoice_at", "audit_logs", ["invoice_id", "at"], unique=False)

    op.create_table(
        "outbox_emails",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("workspace_id", sa.Integer(), nullable=False),
        sa.Column("invoice_id", sa.Integer(), nullable=True),
        sa.Column("reminder_id", sa.Integer(), nullable=True),
        sa.Column("to_email", sa.String(length=255), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("redirected_to", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["invoice_id"], ["invoices.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reminder_id"], ["reminders.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_outbox_emails_workspace_id", "outbox_emails", ["workspace_id"], unique=False)
    op.create_index("ix_outbox_emails_invoice_id", "outbox_emails", ["invoice_id"], unique=False)
    op.create_index("ix_outbox_emails_created_at", "outbox_emails", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_outbox_emails_created_at", table_name="outbox_emails")
    op.drop_index("ix_outbox_emails_invoice_id", table_name="outbox_emails")
    op.drop_index("ix_outbox_emails_workspace_id", table_name="outbox_emails")
    op.drop_table("outbox_emails")

    op.drop_index("ix_audit_logs_invoice_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_at", table_name="audit_logs")
    op.drop_index("ix_audit_logs_invoice_id", table_name="audit_logs")
    op.drop_table("audit_logs")

    op.drop_index("ix_payments_invoice_id", table_name="payments")
    op.drop_table("payments")

    op.drop_index("ix_reminders_invoice_status", table_name="reminders")
    op.drop_index("ix_reminders_invoice_id", table_name="reminders")
    op.drop_table("reminders")

    op.drop_index("ix_invoices_public_token", table_name="invoices")
    op.drop_index("ix_invoices_workspace_status", table_name="invoices")
    op.drop_index("ix_invoices_workspace_id", table_name="invoices")
    op.drop_table("invoices")

    op.drop_index("ix_workspaces_mcp_token", table_name="workspaces")
    op.drop_index("ix_workspaces_owner_username", table_name="workspaces")
    op.drop_table("workspaces")
