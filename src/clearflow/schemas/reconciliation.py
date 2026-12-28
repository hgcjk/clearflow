from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict

from clearflow.models.enums import ReconciliationStatus


class ReconciliationItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    bank_end_to_end_id: str
    ledger_entry_id: int | None
    status: ReconciliationStatus
    bank_amount: Decimal | None
    ledger_amount: Decimal | None
    bank_currency: str | None
    ledger_currency: str | None
    diff_detail: dict[str, Any]
    created_at: datetime


class ReconciliationRunSummary(BaseModel):
    id: int
    filename: str
    statement_id: str
    account_iban: str
    total_bank_tx: int
    total_ledger_tx: int
    matched_count: int
    discrepancy_count: int
    status_counts: dict[str, int]
    created_by: int | None
    created_at: datetime


class ReconciliationRunDetail(ReconciliationRunSummary):
    items: list[ReconciliationItemResponse]
