from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from clearflow.models.enums import Currency, EntryType, JournalStatus, LineDirection
from clearflow.schemas.common import Money


class TransferRequest(BaseModel):
    from_account_id: int = Field(gt=0)
    to_account_id: int = Field(gt=0)
    amount: Money
    description: str = Field(default="", max_length=500)
    external_ref: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_distinct_accounts(self) -> TransferRequest:
        if self.from_account_id == self.to_account_id:
            raise ValueError("from_account_id and to_account_id must differ")
        if self.external_ref is not None:
            self.external_ref = self.external_ref.strip() or None
        self.description = self.description.strip()
        return self


class TransferResponse(BaseModel):
    entry_id: int
    reference: str
    external_ref: str | None
    status: JournalStatus
    entry_type: EntryType
    from_account_id: int
    to_account_id: int
    amount: Decimal
    currency: Currency
    target_amount: Decimal
    target_currency: Currency
    fx_rate: Decimal | None
    fx_mid_rate: Decimal | None
    description: str
    case_id: int | None
    case_status: str | None
    created_at: datetime


class ReversalRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class ReversalResponse(BaseModel):
    entry_id: int
    reference: str
    status: JournalStatus
    entry_type: EntryType
    reversal_of_id: int
    description: str
    created_at: datetime


class LedgerLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    account_id: int
    direction: LineDirection
    amount: Decimal
    currency: Currency


class JournalEntryResponse(BaseModel):
    id: int
    reference: str
    external_ref: str | None
    status: JournalStatus
    entry_type: EntryType
    description: str
    created_by: int | None
    source_account_id: int | None
    destination_account_id: int | None
    amount: Decimal | None
    target_amount: Decimal | None
    fx_rate: Decimal | None
    fx_mid_rate: Decimal | None
    reversal_of_id: int | None
    original_entry_id: int | None
    created_at: datetime
    lines: list[LedgerLineResponse]
