"""SQLAlchemy ORM models for CollectFlow."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, PaiseDecimal, RateDecimal, TZDateTime
from app.time_utils import now_ist

INVOICE_STATUSES = (
    "draft",
    "sent",
    "partially_paid",
    "paid",
    "overdue",
    "cancelled",
)
REMINDER_STATUSES = ("scheduled", "sent", "skipped", "failed")
PAYMENT_ACTORS = ("claude", "owner", "payer_claim")


class Workspace(Base):
    """Tenant workspace representing a freelancer or agency business."""

    __tablename__ = "workspaces"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    owner_username: Mapped[str] = mapped_column(
        String(80), unique=True, index=True, nullable=False
    )
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    mcp_token: Mapped[str] = mapped_column(
        String(128), unique=True, index=True, nullable=False
    )
    business_name: Mapped[str] = mapped_column(String(160), nullable=False)
    gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    upi_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    sender_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sandbox_mode: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    demo_day_offset: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, nullable=False
    )

    invoices: Mapped[list[Invoice]] = relationship(
        back_populates="workspace",
        cascade="all, delete-orphan",
    )
    outbox_emails: Mapped[list[OutboxEmail]] = relationship(
        back_populates="workspace",
        cascade="all, delete-orphan",
    )


class Invoice(Base):
    """Client receivable invoice with server-computed GST, TDS, and balances."""

    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("workspace_id", "number", name="uq_invoice_workspace_number"),
        Index("ix_invoices_workspace_status", "workspace_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[int] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), index=True, nullable=False
    )
    number: Mapped[str] = mapped_column(String(32), nullable=False)
    client_name: Mapped[str] = mapped_column(String(160), nullable=False)
    client_email: Mapped[str] = mapped_column(String(255), nullable=False)
    client_gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    description: Mapped[str] = mapped_column(Text, nullable=False)

    base_amount: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)
    gst_rate: Mapped[Decimal] = mapped_column(
        RateDecimal, default=Decimal("18.00"), nullable=False
    )
    gst_amount: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)
    tds_rate: Mapped[Decimal] = mapped_column(
        RateDecimal, default=Decimal("0.00"), nullable=False
    )
    tds_amount: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)
    expected_receivable: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)
    amount_paid: Mapped[Decimal] = mapped_column(
        PaiseDecimal, default=Decimal("0.00"), nullable=False
    )
    balance_due: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)

    issue_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="sent", nullable=False)
    reminders_paused: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    public_token: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    payer_marked_paid: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    flags: Mapped[list[dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    created_via: Mapped[str] = mapped_column(String(16), default="web", nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, onupdate=now_ist, nullable=False
    )

    workspace: Mapped[Workspace] = relationship(back_populates="invoices")
    reminders: Mapped[list[Reminder]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        order_by="Reminder.offset_days",
    )
    payments: Mapped[list[Payment]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        order_by="Payment.paid_on, Payment.id",
    )
    audit_logs: Mapped[list[AuditLog]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        order_by="AuditLog.at, AuditLog.id",
    )


class Reminder(Base):
    """Scheduled or sent collection email reminder attached to an invoice."""

    __tablename__ = "reminders"
    __table_args__ = (
        Index("ix_reminders_invoice_status", "invoice_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), index=True, nullable=False
    )
    offset_days: Mapped[int] = mapped_column(Integer, nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    channel: Mapped[str] = mapped_column(String(16), default="email", nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="scheduled", nullable=False
    )
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, nullable=False
    )

    invoice: Mapped[Invoice] = relationship(back_populates="reminders")


class Payment(Base):
    """Payment entry (or payer claim) recorded against an invoice."""

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), index=True, nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(PaiseDecimal, nullable=False)
    paid_on: Mapped[date] = mapped_column(Date, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(24), nullable=False)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, nullable=False
    )

    invoice: Mapped[Invoice] = relationship(back_populates="payments")


class AuditLog(Base):
    """Immutable audit trail for invoice, payment, and reminder events."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_invoice_at", "invoice_id", "at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), index=True, nullable=False
    )
    actor: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, index=True, nullable=False
    )

    invoice: Mapped[Invoice] = relationship(back_populates="audit_logs")


class OutboxEmail(Base):
    """Captured email preview for sandbox mode and demo inspection."""

    __tablename__ = "outbox_emails"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[int] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), index=True, nullable=False
    )
    invoice_id: Mapped[int | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="SET NULL"), index=True, nullable=True
    )
    reminder_id: Mapped[int | None] = mapped_column(
        ForeignKey("reminders.id", ondelete="SET NULL"), nullable=True
    )
    to_email: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), default="reminder", nullable=False)
    delivery_mode: Mapped[str] = mapped_column(
        String(24), default="sandbox", nullable=False
    )
    reminder_offset_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    redirected_to: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=now_ist, index=True, nullable=False
    )

    workspace: Mapped[Workspace] = relationship(back_populates="outbox_emails")
