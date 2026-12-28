from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from clearflow.models.enums import AmlCaseStatus, AmlDecision, Currency


class AmlCaseNoteResponse(BaseModel):
    id: int
    author_id: int
    note: str
    created_at: datetime


class AmlCaseResponse(BaseModel):
    id: int
    entry_id: int
    entry_reference: str
    entry_status: str
    amount: Decimal | None
    currency: Currency | None
    status: AmlCaseStatus
    risk_score: int
    rules: list[dict[str, Any]]
    created_by: int
    reviewed_by: int | None
    decision: AmlDecision | None
    decision_note: str | None
    settlement_entry_id: int | None
    created_at: datetime
    reviewed_at: datetime | None
    notes: list[AmlCaseNoteResponse] = Field(default_factory=list)


class AmlOpinionRequest(BaseModel):
    note: str = Field(min_length=5, max_length=2000)


class AmlDecisionRequest(BaseModel):
    decision: AmlDecision
    note: str = Field(min_length=5, max_length=2000)


class AmlCaseCounts(BaseModel):
    open: int = 0
    under_review: int = 0
    approved: int = 0
    rejected: int = 0
