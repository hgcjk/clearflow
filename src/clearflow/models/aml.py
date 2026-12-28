from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from clearflow.models.base import Base, utcnow


class AmlCase(Base):
    __tablename__ = "aml_cases"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'under_review', 'approved', 'rejected')",
            name="ck_aml_cases_status",
        ),
        CheckConstraint("risk_score >= 0 AND risk_score <= 100", name="ck_aml_cases_risk_score"),
        CheckConstraint(
            "reviewed_by IS NULL OR reviewed_by <> created_by",
            name="ck_aml_cases_four_eyes",
        ),
        CheckConstraint("decision IS NULL OR decision IN ('approve', 'reject')", name="ck_aml_cases_decision"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    entry_id: Mapped[int] = mapped_column(
        ForeignKey("journal_entries.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    rule_triggered: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    risk_score: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open", server_default="open")
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reviewed_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    decision: Mapped[str | None] = mapped_column(String(16), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    entry: Mapped[Any] = relationship("JournalEntry", lazy="selectin")
    notes: Mapped[list[AmlCaseNote]] = relationship(
        back_populates="case",
        order_by="AmlCaseNote.id",
        lazy="selectin",
    )


class AmlCaseNote(Base):
    __tablename__ = "aml_case_notes"
    __table_args__ = (Index("ix_aml_case_notes_case_id", "case_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[int] = mapped_column(
        ForeignKey("aml_cases.id", ondelete="CASCADE"), nullable=False
    )
    author_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    case: Mapped[AmlCase] = relationship(back_populates="notes")
