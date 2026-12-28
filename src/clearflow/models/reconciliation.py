from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from clearflow.models.base import Base, utcnow


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"
    __table_args__ = (
        CheckConstraint("total_bank_tx >= 0", name="ck_recon_runs_bank_total_nonnegative"),
        CheckConstraint("matched_count >= 0", name="ck_recon_runs_matched_nonnegative"),
        CheckConstraint("discrepancy_count >= 0", name="ck_recon_runs_discrepancy_nonnegative"),
        Index("ix_reconciliation_runs_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    statement_id: Mapped[str] = mapped_column(String(128), nullable=False)
    account_iban: Mapped[str] = mapped_column(String(34), nullable=False)
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    total_bank_tx: Mapped[int] = mapped_column(Integer, nullable=False)
    total_ledger_tx: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False)
    discrepancy_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    items: Mapped[list[ReconciliationItem]] = relationship(
        back_populates="run",
        order_by="ReconciliationItem.id",
        lazy="selectin",
    )


class ReconciliationItem(Base):
    __tablename__ = "reconciliation_items"
    __table_args__ = (
        CheckConstraint(
            "status IN ('matched', 'amount_mismatch', 'missing_in_ledger', "
            "'missing_in_bank', 'duplicate_external_tx')",
            name="ck_recon_items_status",
        ),
        Index("ix_reconciliation_items_run_status", "run_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("reconciliation_runs.id", ondelete="CASCADE"), nullable=False
    )
    bank_end_to_end_id: Mapped[str] = mapped_column(String(128), nullable=False)
    ledger_entry_id: Mapped[int | None] = mapped_column(
        ForeignKey("journal_entries.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    bank_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    ledger_amount: Mapped[Decimal | None] = mapped_column(Numeric(20, 4), nullable=True)
    bank_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    ledger_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    diff_detail: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    run: Mapped[ReconciliationRun] = relationship(back_populates="items")
