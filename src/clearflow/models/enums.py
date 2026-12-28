from __future__ import annotations

from enum import StrEnum


class UserRole(StrEnum):
    OPERATOR = "operator"
    ANALYST = "analyst"
    COMPLIANCE_OFFICER = "compliance_officer"
    AUDITOR = "auditor"


class AccountStatus(StrEnum):
    ACTIVE = "active"
    FROZEN = "frozen"
    CLOSED = "closed"


class Currency(StrEnum):
    EUR = "EUR"
    USD = "USD"
    CNY = "CNY"


class LineDirection(StrEnum):
    DEBIT = "debit"
    CREDIT = "credit"


class JournalStatus(StrEnum):
    POSTED = "posted"
    PENDING_COMPLIANCE = "pending_compliance"
    RELEASED = "released"
    REJECTED = "rejected"
    REVERSED = "reversed"


class EntryType(StrEnum):
    TRANSFER = "transfer"
    FX_TRANSFER = "fx_transfer"
    SETTLEMENT = "settlement"
    REVERSAL = "reversal"
    OPENING = "opening"


class ReconciliationStatus(StrEnum):
    MATCHED = "matched"
    AMOUNT_MISMATCH = "amount_mismatch"
    MISSING_IN_LEDGER = "missing_in_ledger"
    MISSING_IN_BANK = "missing_in_bank"
    DUPLICATE_EXTERNAL_TX = "duplicate_external_tx"


class AmlCaseStatus(StrEnum):
    OPEN = "open"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"


class AmlDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class OutboxStatus(StrEnum):
    PENDING = "pending"
    PUBLISHED = "published"
    FAILED = "failed"


class CopilotReportType(StrEnum):
    AML_CASE = "aml_case"
    RECONCILIATION_RUN = "reconciliation_run"
