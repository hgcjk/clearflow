from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from clearflow.models.enums import AccountStatus, Currency

_ACCOUNT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,64}$")
_IBAN_RE = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$")


class AccountCreate(BaseModel):
    account_code: str = Field(min_length=3, max_length=64)
    owner_name: str = Field(min_length=2, max_length=255)
    iban: str = Field(min_length=15, max_length=42)
    currency: Currency

    @field_validator("account_code")
    @classmethod
    def validate_account_code(cls, value: str) -> str:
        if not _ACCOUNT_CODE_RE.fullmatch(value):
            raise ValueError("account_code must contain only letters, digits, '_' and '-'")
        if value.upper().startswith("SYS_"):
            raise ValueError("SYS_ account codes are reserved for system accounts")
        return value

    @field_validator("owner_name")
    @classmethod
    def normalize_owner_name(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if len(normalized) < 2:
            raise ValueError("owner_name must contain at least two characters")
        return normalized

    @field_validator("iban")
    @classmethod
    def normalize_iban(cls, value: str) -> str:
        normalized = "".join(value.split()).upper()
        if not _IBAN_RE.fullmatch(normalized):
            raise ValueError("iban must be a valid-looking international bank account number")
        return normalized


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    account_code: str
    owner_name: str
    iban: str | None
    currency: Currency
    balance: Decimal
    status: AccountStatus
    created_at: datetime


class FXRateUpsert(BaseModel):
    rate: Decimal = Field(gt=0, max_digits=24, decimal_places=8)
    mid_rate: Decimal = Field(gt=0, max_digits=24, decimal_places=8)
    source: str = Field(default="manual", min_length=2, max_length=64)


class FXRateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    base_currency: Currency
    quote_currency: Currency
    rate: Decimal
    mid_rate: Decimal
    source: str
    updated_at: datetime
