from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from clearflow.core.config import get_settings
from clearflow.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    UnbalancedEntryError,
    UnprocessableError,
)
from clearflow.core.redis import RedisCache
from clearflow.models.aml import AmlCase
from clearflow.models.base import utcnow
from clearflow.models.enums import (
    AccountStatus,
    Currency,
    EntryType,
    JournalStatus,
    LineDirection,
)
from clearflow.models.ledger import Account, FXRate, IdempotencyKey, JournalEntry, LedgerLine
from clearflow.models.user import User
from clearflow.schemas.account import AccountCreate, FXRateUpsert
from clearflow.schemas.transfer import (
    JournalEntryResponse,
    LedgerLineResponse,
    ReversalRequest,
    ReversalResponse,
    TransferRequest,
    TransferResponse,
)
from clearflow.services import aml as aml_service
from clearflow.services.audit import append_audit, canonical_json
from clearflow.services.outbox import enqueue_event

MONEY_QUANT = Decimal("0.0001")
RATE_QUANT = Decimal("0.00000001")
SUPPORTED_CURRENCIES = frozenset(currency.value for currency in Currency)
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,255}$")
_SYSTEM_PREFIXES = ("SYS_AML_SUSPENSE", "SYS_FX_CLEARING", "SYS_FX_PNL", "SYS_OPENING_EQUITY")
_SYSTEM_OWNERS = {
    "SYS_AML_SUSPENSE": "ClearFlow AML Suspense",
    "SYS_FX_CLEARING": "ClearFlow FX Clearing",
    "SYS_FX_PNL": "ClearFlow Realised FX P&L",
    "SYS_OPENING_EQUITY": "ClearFlow Opening Equity",
}


@dataclass(frozen=True)
class LineDraft:
    account: Account
    direction: LineDirection
    amount: Decimal
    currency: Currency


@dataclass(frozen=True)
class IdempotentOutcome:
    request_status: int
    body: dict[str, Any]
    replayed: bool


def quantize_money(value: Decimal) -> Decimal:
    try:
        if not value.is_finite():
            raise InvalidOperation
        return value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise UnprocessableError("Monetary amount must be a finite decimal") from exc


def quantize_rate(value: Decimal) -> Decimal:
    try:
        if not value.is_finite():
            raise InvalidOperation
        return value.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise UnprocessableError("FX rate must be a finite decimal") from exc


def validate_double_entry_lines(lines: list[LineDraft]) -> dict[str, dict[str, str]]:
    """Enforce the double-entry invariant independently for every currency.

    Returns a canonical balance summary suitable for audit payloads and APIs.
    """

    if len(lines) < 2:
        raise UnbalancedEntryError("A journal entry requires at least two ledger lines")
    debit_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    credit_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    currencies: set[str] = set()
    for line in lines:
        amount = quantize_money(line.amount)
        if amount <= 0:
            raise UnbalancedEntryError("Ledger line amounts must be strictly positive")
        if line.currency.value != line.account.currency:
            raise UnprocessableError(
                f"Line currency {line.currency.value} does not match account "
                f"{line.account.account_code} currency {line.account.currency}"
            )
        currency = line.currency.value
        currencies.add(currency)
        if line.direction is LineDirection.DEBIT:
            debit_totals[currency] += amount
        elif line.direction is LineDirection.CREDIT:
            credit_totals[currency] += amount
        else:  # pragma: no cover - enum-constrained, defensive guard
            raise UnbalancedEntryError(f"Unsupported ledger direction: {line.direction}")
    summary: dict[str, dict[str, str]] = {}
    for currency_code in sorted(currencies):
        debits = quantize_money(debit_totals[currency_code])
        credits = quantize_money(credit_totals[currency_code])
        if debits != credits:
            raise UnbalancedEntryError(
                f"Unbalanced journal entry for {currency_code}: debit={debits}, credit={credits}"
            )
        summary[currency_code] = {"debit": format(debits, "f"), "credit": format(credits, "f")}
    return summary


def generate_reference(prefix: str = "JE") -> str:
    stamp = utcnow().strftime("%Y%m%d")
    return f"{prefix}-{stamp}-{uuid4().hex[:16].upper()}"


def _system_spec(account_code: str) -> dict[str, Any]:
    prefix = next((candidate for candidate in _SYSTEM_PREFIXES if account_code.startswith(candidate + "_")), None)
    currency = account_code[-3:]
    if prefix is None or currency not in SUPPORTED_CURRENCIES or account_code != f"{prefix}_{currency}":
        raise UnprocessableError(f"Unknown system account code: {account_code}")
    now = utcnow()
    return {
        "account_code": account_code,
        "owner_name": _SYSTEM_OWNERS[prefix],
        "iban": None,
        "currency": currency,
        "balance": Decimal("0.0000"),
        "status": AccountStatus.ACTIVE.value,
        "created_at": now,
        "updated_at": now,
    }


def all_system_account_codes() -> list[str]:
    return sorted(
        f"{prefix}_{currency}" for prefix in _SYSTEM_PREFIXES for currency in sorted(SUPPORTED_CURRENCIES)
    )


def ensure_system_accounts(session: Session, required_codes: Iterable[str]) -> dict[str, Account]:
    """Idempotently create required system accounts without racing on unique codes."""

    codes = sorted(set(required_codes))
    if not codes:
        return {}
    rows = [_system_spec(code) for code in codes]
    statement = (
        pg_insert(Account)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["account_code"])
    )
    session.execute(statement)
    session.flush()
    accounts = list(
        session.execute(select(Account).where(Account.account_code.in_(codes)).order_by(Account.id.asc())).scalars()
    )
    result = {account.account_code: account for account in accounts}
    missing = sorted(set(codes) - set(result))
    if missing:
        raise UnprocessableError(f"Could not create system accounts: {', '.join(missing)}")
    return result


def lock_accounts(session: Session, account_ids: Iterable[int]) -> dict[int, Account]:
    """Lock all involved accounts in ascending primary-key order to prevent deadlocks."""

    ordered_ids = sorted(set(account_ids))
    if not ordered_ids:
        return {}
    accounts = list(
        session.execute(
            select(Account)
            .where(Account.id.in_(ordered_ids))
            .order_by(Account.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalars()
    )
    if len(accounts) != len(ordered_ids):
        found = {account.id for account in accounts}
        raise NotFoundError(f"Accounts not found: {sorted(set(ordered_ids) - found)}")
    return {account.id: account for account in accounts}


def _require_customer_account(account: Account, label: str) -> None:
    if account.is_system:
        raise UnprocessableError(f"{label} account must be a customer account, not a system account")
    if account.status != AccountStatus.ACTIVE.value:
        raise ConflictError(f"{label} account {account.account_code} is not active (status '{account.status}')")


def _add_entry_lines(session: Session, entry: JournalEntry, drafts: list[LineDraft]) -> dict[str, dict[str, str]]:
    normalized = [
        LineDraft(
            account=draft.account,
            direction=draft.direction,
            amount=quantize_money(draft.amount),
            currency=draft.currency,
        )
        for draft in drafts
    ]
    balance_summary = validate_double_entry_lines(normalized)
    for draft in normalized:
        delta = -draft.amount if draft.direction is LineDirection.DEBIT else draft.amount
        updated_balance = quantize_money(draft.account.balance + delta)
        if not draft.account.is_system and updated_balance < 0:
            raise ConflictError(
                f"Insufficient funds in account {draft.account.account_code}: "
                f"balance={draft.account.balance}, attempted debit={draft.amount}"
            )
        draft.account.balance = updated_balance
        draft.account.updated_at = utcnow()
        session.add(
            LedgerLine(
                entry_id=entry.id,
                account_id=draft.account.id,
                direction=draft.direction.value,
                amount=draft.amount,
                currency=draft.currency.value,
                created_at=entry.created_at,
            )
        )
    session.flush()
    return balance_summary


def _resolve_fx_rate(session: Session, base: str, quote: str) -> tuple[Decimal, Decimal]:
    if base == quote:
        return Decimal("1.00000000"), Decimal("1.00000000")
    if base not in SUPPORTED_CURRENCIES or quote not in SUPPORTED_CURRENCIES:
        raise UnprocessableError(f"Unsupported FX currency pair {base}/{quote}")
    direct = session.execute(
        select(FXRate).where(FXRate.base_currency == base, FXRate.quote_currency == quote)
    ).scalar_one_or_none()
    if direct is not None:
        return quantize_rate(direct.rate), quantize_rate(direct.mid_rate)
    inverse = session.execute(
        select(FXRate).where(FXRate.base_currency == quote, FXRate.quote_currency == base)
    ).scalar_one_or_none()
    if inverse is None:
        raise UnprocessableError(f"No FX rate is configured for {base}/{quote}")
    return quantize_rate(Decimal("1") / inverse.rate), quantize_rate(Decimal("1") / inverse.mid_rate)


def _to_eur(session: Session, amount: Decimal, currency: str) -> Decimal:
    if currency == Currency.EUR.value:
        return quantize_money(amount)
    rate, _ = _resolve_fx_rate(session, currency, Currency.EUR.value)
    return quantize_money(amount * rate)


def _validate_idempotency_key(idem_key: str) -> str:
    normalized = idem_key.strip()
    if not _IDEMPOTENCY_KEY_RE.fullmatch(normalized):
        raise BadRequestError(
            "Idempotency-Key must contain 1-255 characters from letters, digits, '.', '_', ':', and '-'"
        )
    return normalized


def _request_hash(operation: str, actor_id: int, payload: dict[str, Any]) -> str:
    material = canonical_json({"operation": operation, "actor_id": actor_id, "payload": payload})
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _idempotency_cache_key(actor_id: int, idem_key: str) -> str:
    digest = hashlib.sha256(f"{actor_id}:{idem_key}".encode()).hexdigest()
    return f"clearflow:idempotency:{digest}"


def _read_cached_outcome(
    cache: RedisCache | None,
    *,
    actor_id: int,
    idem_key: str,
    request_hash: str,
) -> IdempotentOutcome | None:
    if cache is None:
        return None
    cached = cache.get_json(_idempotency_cache_key(actor_id, idem_key))
    if not cached:
        return None
    if cached.get("request_hash") != request_hash:
        raise ConflictError("Idempotency-Key has already been used with a different request")
    response_status = cached.get("response_status")
    response_body = cached.get("response_body")
    if isinstance(response_status, int) and isinstance(response_body, dict):
        return IdempotentOutcome(int(response_status), response_body, True)
    return None


def _store_cached_outcome(
    cache: RedisCache | None,
    *,
    actor_id: int,
    idem_key: str,
    request_hash: str,
    response_status: int,
    response_body: dict[str, Any],
    ttl_seconds: int,
) -> None:
    if cache is None:
        return
    cache.set_json(
        _idempotency_cache_key(actor_id, idem_key),
        {
            "request_hash": request_hash,
            "response_status": response_status,
            "response_body": response_body,
        },
        ttl_seconds,
    )


def _claim_idempotency(
    session: Session,
    *,
    idem_key: str,
    request_hash: str,
) -> tuple[IdempotencyKey | None, IdempotentOutcome | None]:
    """Atomically reserve an idempotency key or return the stored first result.

    ``INSERT ... ON CONFLICT DO NOTHING`` waits for a concurrent transaction
    holding the same unique key. Once that transaction commits, this statement
    inserts nothing and the subsequent SELECT returns the winner's response.
    """

    now = utcnow()
    statement = (
        pg_insert(IdempotencyKey)
        .values(idem_key=idem_key, request_hash=request_hash, created_at=now, updated_at=now)
        .on_conflict_do_nothing(index_elements=["idem_key"])
        .returning(IdempotencyKey.id)
    )
    inserted_id = session.execute(statement).scalar_one_or_none()
    if inserted_id is not None:
        key_row = session.get(IdempotencyKey, inserted_id)
        if key_row is None:  # pragma: no cover - defensive guard
            raise RuntimeError("Inserted idempotency key could not be reloaded")
        return key_row, None

    existing = session.execute(
        select(IdempotencyKey).where(IdempotencyKey.idem_key == idem_key)
    ).scalar_one()
    if existing.request_hash != request_hash:
        raise ConflictError("Idempotency-Key has already been used with a different request")
    if existing.response_status is None or existing.response_body is None:
        raise ConflictError("A request with this Idempotency-Key is still being processed")
    return None, IdempotentOutcome(
        request_status=existing.response_status,
        body=dict(existing.response_body),
        replayed=True,
    )


def _build_transfer_response(
    entry: JournalEntry,
    *,
    source: Account,
    destination: Account,
    case: AmlCase | None,
) -> TransferResponse:
    if entry.amount is None or entry.target_amount is None or entry.source_account_id is None:
        raise RuntimeError(f"Journal entry {entry.id} is missing transfer metadata")
    return TransferResponse(
        entry_id=entry.id,
        reference=entry.reference,
        external_ref=entry.external_ref,
        status=JournalStatus(entry.status),
        entry_type=EntryType(entry.entry_type),
        from_account_id=entry.source_account_id,
        to_account_id=entry.destination_account_id or destination.id,
        amount=entry.amount,
        currency=Currency(source.currency),
        target_amount=entry.target_amount,
        target_currency=Currency(destination.currency),
        fx_rate=entry.fx_rate,
        fx_mid_rate=entry.fx_mid_rate,
        description=entry.description,
        case_id=case.id if case is not None else None,
        case_status=case.status if case is not None else None,
        created_at=entry.created_at,
    )


def _build_reversal_response(entry: JournalEntry) -> ReversalResponse:
    if entry.reversal_of_id is None:
        raise RuntimeError(f"Journal entry {entry.id} is not a reversal")
    return ReversalResponse(
        entry_id=entry.id,
        reference=entry.reference,
        status=JournalStatus(entry.status),
        entry_type=EntryType(entry.entry_type),
        reversal_of_id=entry.reversal_of_id,
        description=entry.description,
        created_at=entry.created_at,
    )


def execute_transfer(
    session: Session,
    *,
    actor: User,
    request: TransferRequest,
    idem_key: str,
    cache: RedisCache | None = None,
) -> IdempotentOutcome:
    """Execute an idempotent, deadlock-free, double-entry customer transfer.

    Lock order is globally consistent: idempotency row -> involved account IDs
    in ascending order -> audit chain advisory lock. AML hits debit the source
    and credit a currency-specific suspense account; the destination is only
    credited after a four-eyes approval.
    """

    settings = get_settings()
    clean_idem_key = _validate_idempotency_key(idem_key)
    amount = quantize_money(request.amount)
    request_hash = _request_hash(
        "transfer",
        actor.id,
        {
            "from_account_id": request.from_account_id,
            "to_account_id": request.to_account_id,
            "amount": format(amount, "f"),
            "description": request.description.strip(),
            "external_ref": request.external_ref,
        },
    )
    cache_key_ttl = settings.idempotency_cache_ttl_seconds
    response_body: dict[str, Any] = {}
    try:
        cached = _read_cached_outcome(
            cache,
            actor_id=actor.id,
            idem_key=clean_idem_key,
            request_hash=request_hash,
        )
        if cached is not None:
            return cached

        key_row, replay = _claim_idempotency(session, idem_key=clean_idem_key, request_hash=request_hash)
        if replay is not None:
            return replay
        if key_row is None:  # pragma: no cover - defensive guard
            raise RuntimeError("Idempotency claim returned neither a key nor a replay")

        source = session.get(Account, request.from_account_id)
        destination = session.get(Account, request.to_account_id)
        if source is None:
            raise NotFoundError(f"Source account {request.from_account_id} was not found")
        if destination is None:
            raise NotFoundError(f"Destination account {request.to_account_id} was not found")
        _require_customer_account(source, "Source")
        _require_customer_account(destination, "Destination")
        if source.currency not in SUPPORTED_CURRENCIES or destination.currency not in SUPPORTED_CURRENCIES:
            raise UnprocessableError("Only EUR, USD, and CNY accounts are supported")
        if amount <= 0:
            raise UnprocessableError("Transfer amount must be strictly positive")

        same_currency = source.currency == destination.currency
        source_currency = Currency(source.currency)
        destination_currency = Currency(destination.currency)
        target_amount = amount
        mid_amount = amount
        fx_rate: Decimal | None = None
        fx_mid_rate: Decimal | None = None
        pnl = Decimal("0.0000")
        required_codes = [f"SYS_AML_SUSPENSE_{source.currency}"]
        if not same_currency:
            fx_rate, fx_mid_rate = _resolve_fx_rate(session, source.currency, destination.currency)
            target_amount = quantize_money(amount * fx_rate)
            mid_amount = quantize_money(amount * fx_mid_rate)
            if target_amount <= 0 or mid_amount <= 0:
                raise UnprocessableError("Converted FX amount must be strictly positive")
            pnl = quantize_money(mid_amount - target_amount)
            required_codes.extend(
                [
                    f"SYS_FX_CLEARING_{source.currency}",
                    f"SYS_FX_CLEARING_{destination.currency}",
                    f"SYS_FX_PNL_{destination.currency}",
                ]
            )

        systems = ensure_system_accounts(session, required_codes)
        suspense = systems[f"SYS_AML_SUSPENSE_{source.currency}"]
        involved_ids = {source.id, destination.id, suspense.id}
        clearing_source = clearing_destination = pnl_account = None
        if not same_currency:
            clearing_source = systems[f"SYS_FX_CLEARING_{source.currency}"]
            clearing_destination = systems[f"SYS_FX_CLEARING_{destination.currency}"]
            pnl_account = systems[f"SYS_FX_PNL_{destination.currency}"]
            involved_ids.update({clearing_source.id, clearing_destination.id, pnl_account.id})

        locked = lock_accounts(session, involved_ids)
        source = locked[source.id]
        destination = locked[destination.id]
        suspense = locked[suspense.id]
        _require_customer_account(source, "Source")
        _require_customer_account(destination, "Destination")
        if source.balance < amount:
            raise ConflictError(
                f"Insufficient funds in account {source.account_code}: "
                f"balance={source.balance}, requested={amount}"
            )

        now = utcnow()
        window_start = now - timedelta(hours=settings.aml_structuring_window_hours)
        prior_rows = session.execute(
            select(JournalEntry.amount).where(
                JournalEntry.source_account_id == source.id,
                JournalEntry.created_at >= window_start,
                JournalEntry.entry_type.in_([EntryType.TRANSFER.value, EntryType.FX_TRANSFER.value]),
                JournalEntry.status.in_(
                    [
                        JournalStatus.PENDING_COMPLIANCE.value,
                        JournalStatus.POSTED.value,
                        JournalStatus.RELEASED.value,
                        JournalStatus.REVERSED.value,
                    ]
                ),
                JournalEntry.amount.is_not(None),
            )
        ).all()
        prior_amounts = [quantize_money(row[0]) for row in prior_rows if row[0] is not None]
        amount_eur = _to_eur(session, amount, source.currency)
        recent_eur_amounts = [_to_eur(session, prior, source.currency) for prior in prior_amounts]
        sanctions = aml_service.load_sanctions_list(settings)
        assessment = aml_service.assess_transaction(
            amount_eur=amount_eur,
            recent_eur_amounts=recent_eur_amounts,
            counterparty_name=destination.owner_name,
            counterparty_iban=destination.iban or "",
            params=aml_service.AmlRuleParameters.from_settings(settings),
            sanctions=sanctions,
        )
        base_entry_type = EntryType.FX_TRANSFER.value if not same_currency else EntryType.TRANSFER.value

        if assessment.triggered:
            entry = JournalEntry(
                reference=generate_reference(),
                external_ref=request.external_ref,
                status=JournalStatus.PENDING_COMPLIANCE.value,
                entry_type=base_entry_type,
                description=request.description,
                created_by=actor.id,
                source_account_id=source.id,
                destination_account_id=destination.id,
                amount=amount,
                target_amount=target_amount,
                fx_rate=fx_rate,
                fx_mid_rate=fx_mid_rate,
                created_at=now,
                updated_at=now,
            )
            session.add(entry)
            session.flush()
            hold_drafts = [
                LineDraft(source, LineDirection.DEBIT, amount, source_currency),
                LineDraft(suspense, LineDirection.CREDIT, amount, source_currency),
            ]
            balance_summary = _add_entry_lines(session, entry, hold_drafts)
            case = aml_service.create_case(
                session,
                entry_id=entry.id,
                created_by=actor.id,
                assessment=assessment,
            )
            append_audit(
                session,
                actor_id=actor.id,
                action="transfer.pending_compliance",
                entity_type="journal_entry",
                entity_id=entry.id,
                payload={
                    "entry_id": entry.id,
                    "reference": entry.reference,
                    "reference_external": entry.external_ref,
                    "from_account_id": source.id,
                    "to_account_id": destination.id,
                    "amount": amount,
                    "source_currency": source.currency,
                    "target_amount": target_amount,
                    "target_currency": destination.currency,
                    "fx_rate": fx_rate,
                    "fx_mid_rate": fx_mid_rate,
                    "case_id": case.id,
                    "rule_triggered": [hit.rule for hit in assessment.hits],
                    "risk_score": assessment.risk_score,
                    "currency_balances": balance_summary,
                },
            )
            append_audit(
                session,
                actor_id=actor.id,
                action="aml.case.opened",
                entity_type="aml_case",
                entity_id=case.id,
                payload={
                    "case_id": case.id,
                    "entry_id": entry.id,
                    "rule_triggered": [hit.model_dump(mode="json") for hit in assessment.hits],
                    "risk_score": assessment.risk_score,
                    "status": case.status,
                },
            )
            enqueue_event(
                session,
                aggregate_type="journal_entry",
                aggregate_id=entry.id,
                event_type="transfer.pending_compliance",
                payload={
                    "entry_id": entry.id,
                    "case_id": case.id,
                    "amount": amount,
                    "currency": source.currency,
                    "from_account_id": source.id,
                    "to_account_id": destination.id,
                },
            )
            enqueue_event(
                session,
                aggregate_type="aml_case",
                aggregate_id=case.id,
                event_type="aml.case.opened",
                payload={
                    "case_id": case.id,
                    "entry_id": entry.id,
                    "risk_score": case.risk_score,
                    "rules": [hit.rule for hit in assessment.hits],
                },
            )
            response = _build_transfer_response(entry, source=source, destination=destination, case=case)
        else:
            entry = JournalEntry(
                reference=generate_reference(),
                external_ref=request.external_ref,
                status=JournalStatus.POSTED.value,
                entry_type=base_entry_type,
                description=request.description,
                created_by=actor.id,
                source_account_id=source.id,
                destination_account_id=destination.id,
                amount=amount,
                target_amount=target_amount,
                fx_rate=fx_rate,
                fx_mid_rate=fx_mid_rate,
                created_at=now,
                updated_at=now,
            )
            session.add(entry)
            session.flush()
            if same_currency:
                drafts = [
                    LineDraft(source, LineDirection.DEBIT, amount, source_currency),
                    LineDraft(destination, LineDirection.CREDIT, target_amount, destination_currency),
                ]
            else:
                if clearing_source is None or clearing_destination is None or pnl_account is None:
                    raise RuntimeError("Cross-currency accounts were not resolved")
                clearing_source = locked[clearing_source.id]
                clearing_destination = locked[clearing_destination.id]
                pnl_account = locked[pnl_account.id]
                drafts = [
                    LineDraft(source, LineDirection.DEBIT, amount, source_currency),
                    LineDraft(clearing_source, LineDirection.CREDIT, amount, source_currency),
                    LineDraft(clearing_destination, LineDirection.DEBIT, mid_amount, destination_currency),
                    LineDraft(destination, LineDirection.CREDIT, target_amount, destination_currency),
                ]
                if pnl > 0:
                    drafts.append(LineDraft(pnl_account, LineDirection.CREDIT, pnl, destination_currency))
                elif pnl < 0:
                    drafts.append(LineDraft(pnl_account, LineDirection.DEBIT, -pnl, destination_currency))
            balance_summary = _add_entry_lines(session, entry, drafts)
            append_audit(
                session,
                actor_id=actor.id,
                action="transfer.posted",
                entity_type="journal_entry",
                entity_id=entry.id,
                payload={
                    "entry_id": entry.id,
                    "reference": entry.reference,
                    "reference_external": entry.external_ref,
                    "from_account_id": source.id,
                    "to_account_id": destination.id,
                    "amount": amount,
                    "source_currency": source.currency,
                    "target_amount": target_amount,
                    "target_currency": destination.currency,
                    "fx_rate": fx_rate,
                    "fx_mid_rate": fx_mid_rate,
                    "realised_fx_pnl": pnl,
                    "currency_balances": balance_summary,
                },
            )
            enqueue_event(
                session,
                aggregate_type="journal_entry",
                aggregate_id=entry.id,
                event_type="transfer.posted",
                payload={
                    "entry_id": entry.id,
                    "external_ref": entry.external_ref,
                    "from_account_id": source.id,
                    "to_account_id": destination.id,
                    "amount": amount,
                    "currency": source.currency,
                    "target_amount": target_amount,
                    "target_currency": destination.currency,
                    "realised_fx_pnl": pnl,
                },
            )
            response = _build_transfer_response(entry, source=source, destination=destination, case=None)

        response_body = response.model_dump(mode="json")
        key_row.response_status = 201
        key_row.response_body = response_body
        key_row.updated_at = utcnow()
        session.flush()
        session.commit()
    except Exception:
        session.rollback()
        raise

    _store_cached_outcome(
        cache,
        actor_id=actor.id,
        idem_key=clean_idem_key,
        request_hash=request_hash,
        response_status=201,
        response_body=response_body,
        ttl_seconds=cache_key_ttl,
    )
    return IdempotentOutcome(request_status=201, body=response_body, replayed=False)


def execute_reversal(
    session: Session,
    *,
    actor: User,
    entry_id: int,
    request: ReversalRequest,
    idem_key: str,
    cache: RedisCache | None = None,
) -> IdempotentOutcome:
    """Create an append-only reversing journal entry for a posted entry."""

    settings = get_settings()
    clean_idem_key = _validate_idempotency_key(idem_key)
    reason = request.reason.strip()
    request_hash = _request_hash(
        "reversal",
        actor.id,
        {"entry_id": entry_id, "reason": reason},
    )
    response_body: dict[str, Any] = {}
    try:
        cached = _read_cached_outcome(
            cache,
            actor_id=actor.id,
            idem_key=clean_idem_key,
            request_hash=request_hash,
        )
        if cached is not None:
            return cached
        key_row, replay = _claim_idempotency(session, idem_key=clean_idem_key, request_hash=request_hash)
        if replay is not None:
            return replay
        if key_row is None:  # pragma: no cover
            raise RuntimeError("Idempotency claim returned neither a key nor a replay")

        original = session.get(JournalEntry, entry_id)
        if original is None:
            raise NotFoundError(f"Journal entry {entry_id} was not found")
        if original.status == JournalStatus.PENDING_COMPLIANCE.value:
            raise ConflictError("Entry is pending compliance; use the AML decision endpoint instead")
        if original.entry_type == EntryType.REVERSAL.value or original.reversal_of_id is not None:
            raise UnprocessableError("A reversal journal entry cannot itself be reversed")
        if original.status != JournalStatus.POSTED.value:
            raise ConflictError(
                f"Journal entry {entry_id} is not reversible (status '{original.status}')"
            )
        original_lines = list(
            session.execute(
                select(LedgerLine).where(LedgerLine.entry_id == original.id).order_by(LedgerLine.id.asc())
            ).scalars()
        )
        if len(original_lines) < 2:
            raise UnbalancedEntryError(f"Journal entry {entry_id} has fewer than two lines")

        locked = lock_accounts(session, {line.account_id for line in original_lines})
        # Reload with a row lock after account locks so concurrent reversals of the same entry
        # observe the committed status of the first reversal.
        original = session.execute(
            select(JournalEntry)
            .where(JournalEntry.id == entry_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if original is None:
            raise NotFoundError(f"Journal entry {entry_id} was not found")
        if original.status != JournalStatus.POSTED.value:
            raise ConflictError(
                f"Journal entry {entry_id} is no longer reversible (status '{original.status}')"
            )

        now = utcnow()
        reversal = JournalEntry(
            reference=generate_reference("REV"),
            external_ref=None,
            status=JournalStatus.POSTED.value,
            entry_type=EntryType.REVERSAL.value,
            description=f"Reversal of {original.reference}: {reason}"[:512],
            created_by=actor.id,
            source_account_id=original.destination_account_id,
            destination_account_id=original.source_account_id,
            amount=original.amount,
            target_amount=original.target_amount,
            fx_rate=original.fx_rate,
            fx_mid_rate=original.fx_mid_rate,
            reversal_of_id=original.id,
            created_at=now,
            updated_at=now,
        )
        session.add(reversal)
        session.flush()
        reversal_drafts: list[LineDraft] = []
        for line in original_lines:
            opposite = (
                LineDirection.CREDIT if line.direction == LineDirection.DEBIT.value else LineDirection.DEBIT
            )
            reversal_drafts.append(
                LineDraft(
                    account=locked[line.account_id],
                    direction=opposite,
                    amount=quantize_money(line.amount),
                    currency=Currency(line.currency),
                )
            )
        balance_summary = _add_entry_lines(session, reversal, reversal_drafts)
        original.status = JournalStatus.REVERSED.value
        original.updated_at = now
        session.flush()
        append_audit(
            session,
            actor_id=actor.id,
            action="journal.reversed",
            entity_type="journal_entry",
            entity_id=reversal.id,
            payload={
                "reversal_entry_id": reversal.id,
                "reversal_reference": reversal.reference,
                "reversal_of_id": original.id,
                "original_reference": original.reference,
                "reason": reason,
                "currency_balances": balance_summary,
            },
        )
        enqueue_event(
            session,
            aggregate_type="journal_entry",
            aggregate_id=reversal.id,
            event_type="journal.reversed",
            payload={
                "reversal_entry_id": reversal.id,
                "reversal_of_id": original.id,
                "reason": reason,
            },
        )
        response_body = _build_reversal_response(reversal).model_dump(mode="json")
        key_row.response_status = 201
        key_row.response_body = response_body
        key_row.updated_at = utcnow()
        session.flush()
        session.commit()
    except Exception:
        session.rollback()
        raise

    _store_cached_outcome(
        cache,
        actor_id=actor.id,
        idem_key=clean_idem_key,
        request_hash=request_hash,
        response_status=201,
        response_body=response_body,
        ttl_seconds=settings.idempotency_cache_ttl_seconds,
    )
    return IdempotentOutcome(request_status=201, body=response_body, replayed=False)


def settle_compliance_hold(session: Session, *, hold_entry: JournalEntry, actor_id: int) -> JournalEntry:
    """Settle a previously held transfer after compliance approval.

    Must be called inside the AML decision transaction; this helper does not
    commit. The hold debited the customer and credited the source-currency
    suspense account. Settlement releases suspense into the destination, or
    through FX clearing and realised P&L accounts for cross-currency transfers.
    """

    if hold_entry.status != JournalStatus.PENDING_COMPLIANCE.value:
        raise ConflictError(f"Journal entry {hold_entry.id} is not pending compliance")
    if (
        hold_entry.amount is None
        or hold_entry.target_amount is None
        or hold_entry.destination_account_id is None
        or hold_entry.source_account_id is None
    ):
        raise UnbalancedEntryError(f"Held journal entry {hold_entry.id} is missing settlement metadata")

    source_currency, destination_currency = _hold_currencies(session, hold_entry)
    source_amount = quantize_money(hold_entry.amount)
    target_amount = quantize_money(hold_entry.target_amount)
    same_currency = source_currency == destination_currency
    required_codes = []
    fx_rate: Decimal | None = None
    fx_mid_rate: Decimal | None = None
    mid_amount = target_amount
    pnl = Decimal("0.0000")
    clearing_source = clearing_destination = pnl_account = None
    if same_currency:
        if target_amount != source_amount:
            raise UnbalancedEntryError("Same-currency held transfer has mismatched settlement amounts")
    else:
        if hold_entry.fx_rate is None or hold_entry.fx_mid_rate is None:
            raise UnbalancedEntryError("Cross-currency held transfer is missing its FX rate snapshot")
        fx_rate = quantize_rate(hold_entry.fx_rate)
        fx_mid_rate = quantize_rate(hold_entry.fx_mid_rate)
        mid_amount = quantize_money(source_amount * fx_mid_rate)
        target_amount = quantize_money(source_amount * fx_rate)
        pnl = quantize_money(mid_amount - target_amount)
        required_codes = [
            f"SYS_FX_CLEARING_{source_currency}",
            f"SYS_FX_CLEARING_{destination_currency}",
            f"SYS_FX_PNL_{destination_currency}",
        ]
    systems = ensure_system_accounts(session, required_codes)
    suspense = session.execute(
        select(Account).where(Account.account_code == f"SYS_AML_SUSPENSE_{source_currency}")
    ).scalar_one()
    involved_ids = {suspense.id, hold_entry.destination_account_id}
    if not same_currency:
        clearing_source = systems[f"SYS_FX_CLEARING_{source_currency}"]
        clearing_destination = systems[f"SYS_FX_CLEARING_{destination_currency}"]
        pnl_account = systems[f"SYS_FX_PNL_{destination_currency}"]
        involved_ids.update({clearing_source.id, clearing_destination.id, pnl_account.id})
    locked = lock_accounts(session, involved_ids)
    suspense = locked[suspense.id]
    destination = locked[hold_entry.destination_account_id]
    _require_customer_account(destination, "Destination")
    now = utcnow()
    settlement = JournalEntry(
        reference=generate_reference("STL"),
        external_ref=hold_entry.external_ref,
        status=JournalStatus.POSTED.value,
        entry_type=EntryType.SETTLEMENT.value,
        description=f"AML settlement for {hold_entry.reference}: {hold_entry.description}"[:512],
        created_by=actor_id,
        source_account_id=None,
        destination_account_id=destination.id,
        amount=source_amount,
        target_amount=target_amount,
        fx_rate=hold_entry.fx_rate,
        fx_mid_rate=hold_entry.fx_mid_rate,
        original_entry_id=hold_entry.id,
        created_at=now,
        updated_at=now,
    )
    session.add(settlement)
    session.flush()
    if same_currency:
        drafts = [
            LineDraft(suspense, LineDirection.DEBIT, source_amount, source_currency),
            LineDraft(destination, LineDirection.CREDIT, target_amount, destination_currency),
        ]
    else:
        if clearing_source is None or clearing_destination is None or pnl_account is None:
            raise RuntimeError("FX accounts were not resolved")
        drafts = [
            LineDraft(suspense, LineDirection.DEBIT, source_amount, source_currency),
            LineDraft(locked[clearing_source.id], LineDirection.CREDIT, source_amount, source_currency),
            LineDraft(
                locked[clearing_destination.id],
                LineDirection.DEBIT,
                mid_amount,
                destination_currency,
            ),
            LineDraft(destination, LineDirection.CREDIT, target_amount, destination_currency),
        ]
        if pnl > 0:
            drafts.append(
                LineDraft(locked[pnl_account.id], LineDirection.CREDIT, pnl, destination_currency)
            )
        elif pnl < 0:
            drafts.append(
                LineDraft(locked[pnl_account.id], LineDirection.DEBIT, -pnl, destination_currency)
            )
    _add_entry_lines(session, settlement, drafts)
    hold_entry.status = JournalStatus.RELEASED.value
    hold_entry.updated_at = now
    session.flush()
    return settlement


def refund_compliance_hold(session: Session, *, hold_entry: JournalEntry, actor_id: int) -> JournalEntry:
    """Return held funds to the source after compliance rejection (append-only)."""

    if hold_entry.status != JournalStatus.PENDING_COMPLIANCE.value:
        raise ConflictError(f"Journal entry {hold_entry.id} is not pending compliance")
    if hold_entry.amount is None or hold_entry.source_account_id is None:
        raise UnbalancedEntryError(f"Held journal entry {hold_entry.id} is missing refund metadata")
    source_currency, _ = _hold_currencies(session, hold_entry)
    hold_lines = list(
        session.execute(
            select(LedgerLine).where(LedgerLine.entry_id == hold_entry.id).order_by(LedgerLine.id.asc())
        ).scalars()
    )
    if len(hold_lines) != 2:
        raise UnbalancedEntryError(f"Held journal entry {hold_entry.id} must contain exactly two lines")
    suspense_line = next(
        (line for line in hold_lines if line.direction == LineDirection.CREDIT.value), None
    )
    if suspense_line is None:
        raise UnbalancedEntryError(f"Held journal entry {hold_entry.id} has no suspense credit line")
    locked = lock_accounts(session, {hold_entry.source_account_id, suspense_line.account_id})
    source_account = locked[hold_entry.source_account_id]
    suspense_account = locked[suspense_line.account_id]
    if not suspense_account.is_system:
        raise UnbalancedEntryError(f"Held journal entry {hold_entry.id} is not backed by a suspense account")
    now = utcnow()
    refund = JournalEntry(
        reference=generate_reference("RFD"),
        external_ref=None,
        status=JournalStatus.POSTED.value,
        entry_type=EntryType.REVERSAL.value,
        description=f"AML rejection refund for {hold_entry.reference}"[:512],
        created_by=actor_id,
        source_account_id=None,
        destination_account_id=source_account.id,
        amount=quantize_money(hold_entry.amount),
        target_amount=quantize_money(hold_entry.amount),
        fx_rate=hold_entry.fx_rate,
        fx_mid_rate=hold_entry.fx_mid_rate,
        reversal_of_id=hold_entry.id,
        original_entry_id=hold_entry.id,
        created_at=now,
        updated_at=now,
    )
    session.add(refund)
    session.flush()
    _add_entry_lines(
        session,
        refund,
        [
            LineDraft(suspense_account, LineDirection.DEBIT, quantize_money(hold_entry.amount), source_currency),
            LineDraft(source_account, LineDirection.CREDIT, quantize_money(hold_entry.amount), source_currency),
        ],
    )
    hold_entry.status = JournalStatus.REJECTED.value
    hold_entry.updated_at = now
    session.flush()
    return refund


def _hold_currencies(session: Session, entry: JournalEntry) -> tuple[Currency, Currency]:
    lines = list(
        session.execute(
            select(LedgerLine).where(LedgerLine.entry_id == entry.id).order_by(LedgerLine.id.asc())
        ).scalars()
    )
    if not lines or entry.destination_account_id is None:
        raise UnbalancedEntryError(f"Held journal entry {entry.id} is missing its lines or destination")
    destination = session.get(Account, entry.destination_account_id)
    if destination is None:
        raise NotFoundError(f"Destination account {entry.destination_account_id} was not found")
    return Currency(lines[0].currency), Currency(destination.currency)


def create_account(session: Session, *, actor: User, data: AccountCreate) -> Account:
    try:
        duplicate_code = session.execute(
            select(Account.id).where(Account.account_code == data.account_code)
        ).scalar_one_or_none()
        if duplicate_code is not None:
            raise ConflictError(f"Account code '{data.account_code}' already exists")
        duplicate_iban = session.execute(select(Account.id).where(Account.iban == data.iban)).scalar_one_or_none()
        if duplicate_iban is not None:
            raise ConflictError(f"IBAN '{data.iban}' is already assigned to another account")
        now = utcnow()
        account = Account(
            account_code=data.account_code,
            owner_name=data.owner_name,
            iban=data.iban,
            currency=data.currency.value,
            balance=Decimal("0.0000"),
            status=AccountStatus.ACTIVE.value,
            created_at=now,
            updated_at=now,
        )
        session.add(account)
        session.flush()
        append_audit(
            session,
            actor_id=actor.id,
            action="account.created",
            entity_type="account",
            entity_id=account.id,
            payload={
                "account_id": account.id,
                "account_code": account.account_code,
                "currency": account.currency,
                "iban_last4": account.iban[-4:] if account.iban else None,
                "owner_name": account.owner_name,
            },
        )
        enqueue_event(
            session,
            aggregate_type="account",
            aggregate_id=account.id,
            event_type="account.created",
            payload={"account_id": account.id, "account_code": account.account_code},
        )
        session.commit()
        return account
    except Exception:
        session.rollback()
        raise


def fund_account_opening(
    session: Session,
    *,
    actor: User,
    account_id: int,
    amount: Decimal,
) -> JournalEntry:
    """Credit a customer account from opening equity with a balanced opening entry."""

    opening_amount = quantize_money(amount)
    if opening_amount <= 0:
        raise UnprocessableError("Opening amount must be strictly positive")
    try:
        account = session.get(Account, account_id)
        if account is None:
            raise NotFoundError(f"Account {account_id} was not found")
        _require_customer_account(account, "Destination")
        opening_code = f"SYS_OPENING_EQUITY_{account.currency}"
        equity = ensure_system_accounts(session, [opening_code])[opening_code]
        locked = lock_accounts(session, {account.id, equity.id})
        account = locked[account.id]
        equity = locked[equity.id]
        _require_customer_account(account, "Destination")
        now = utcnow()
        entry = JournalEntry(
            reference=generate_reference("OPN"),
            external_ref=None,
            status=JournalStatus.POSTED.value,
            entry_type=EntryType.OPENING.value,
            description="Opening balance funding",
            created_by=actor.id,
            source_account_id=None,
            destination_account_id=account.id,
            amount=opening_amount,
            target_amount=opening_amount,
            created_at=now,
            updated_at=now,
        )
        session.add(entry)
        session.flush()
        currency = Currency(account.currency)
        summary = _add_entry_lines(
            session,
            entry,
            [
                LineDraft(equity, LineDirection.DEBIT, opening_amount, currency),
                LineDraft(account, LineDirection.CREDIT, opening_amount, currency),
            ],
        )
        append_audit(
            session,
            actor_id=actor.id,
            action="account.opening_funded",
            entity_type="journal_entry",
            entity_id=entry.id,
            payload={
                "entry_id": entry.id,
                "reference": entry.reference,
                "account_id": account.id,
                "amount": opening_amount,
                "currency": account.currency,
                "currency_balances": summary,
            },
        )
        enqueue_event(
            session,
            aggregate_type="journal_entry",
            aggregate_id=entry.id,
            event_type="account.opening_funded",
            payload={
                "entry_id": entry.id,
                "account_id": account.id,
                "amount": opening_amount,
                "currency": account.currency,
            },
        )
        session.commit()
        return entry
    except Exception:
        session.rollback()
        raise


def list_accounts(session: Session, *, limit: int = 200, offset: int = 0) -> list[Account]:
    return list(
        session.execute(
            select(Account).order_by(Account.id.asc()).limit(limit).offset(offset)
        ).scalars()
    )


def get_account_or_404(session: Session, account_id: int) -> Account:
    account = session.get(Account, account_id)
    if account is None:
        raise NotFoundError(f"Account {account_id} was not found")
    return account


def upsert_fx_rate(
    session: Session,
    *,
    actor: User,
    base: Currency,
    quote: Currency,
    data: FXRateUpsert,
) -> FXRate:
    if base is quote:
        raise UnprocessableError("Base and quote currencies must differ")
    rate = quantize_rate(data.rate)
    mid_rate = quantize_rate(data.mid_rate)
    if rate <= 0 or mid_rate <= 0:
        raise UnprocessableError("FX rate and mid rate must be strictly positive")
    try:
        row = session.execute(
            select(FXRate)
            .where(FXRate.base_currency == base.value, FXRate.quote_currency == quote.value)
            .with_for_update()
        ).scalar_one_or_none()
        now = utcnow()
        if row is None:
            row = FXRate(
                base_currency=base.value,
                quote_currency=quote.value,
                rate=rate,
                mid_rate=mid_rate,
                source=data.source.strip(),
                updated_by=actor.id,
                updated_at=now,
            )
            session.add(row)
        else:
            row.rate = rate
            row.mid_rate = mid_rate
            row.source = data.source.strip()
            row.updated_by = actor.id
            row.updated_at = now
        session.flush()
        append_audit(
            session,
            actor_id=actor.id,
            action="fx_rate.updated",
            entity_type="fx_rate",
            entity_id=f"{base.value}/{quote.value}",
            payload={
                "base_currency": base.value,
                "quote_currency": quote.value,
                "rate": rate,
                "mid_rate": mid_rate,
                "source": row.source,
            },
        )
        enqueue_event(
            session,
            aggregate_type="fx_rate",
            aggregate_id=f"{base.value}/{quote.value}",
            event_type="fx_rate.updated",
            payload={"base_currency": base.value, "quote_currency": quote.value, "rate": rate, "mid_rate": mid_rate},
        )
        session.commit()
        return row
    except Exception:
        session.rollback()
        raise


def list_fx_rates(session: Session) -> list[FXRate]:
    return list(
        session.execute(
            select(FXRate).order_by(FXRate.base_currency.asc(), FXRate.quote_currency.asc())
        ).scalars()
    )


def get_entry_or_404(session: Session, entry_id: int) -> JournalEntry:
    entry = session.get(JournalEntry, entry_id)
    if entry is None:
        raise NotFoundError(f"Journal entry {entry_id} was not found")
    return entry


def list_entries(session: Session, *, limit: int = 100, offset: int = 0) -> list[JournalEntry]:
    return list(
        session.execute(
            select(JournalEntry)
            .order_by(JournalEntry.created_at.desc(), JournalEntry.id.desc())
            .limit(limit)
            .offset(offset)
        ).scalars()
    )


def serialize_entry(entry: JournalEntry) -> JournalEntryResponse:
    return JournalEntryResponse(
        id=entry.id,
        reference=entry.reference,
        external_ref=entry.external_ref,
        status=JournalStatus(entry.status),
        entry_type=EntryType(entry.entry_type),
        description=entry.description,
        created_by=entry.created_by,
        source_account_id=entry.source_account_id,
        destination_account_id=entry.destination_account_id,
        amount=entry.amount,
        target_amount=entry.target_amount,
        fx_rate=entry.fx_rate,
        fx_mid_rate=entry.fx_mid_rate,
        reversal_of_id=entry.reversal_of_id,
        original_entry_id=entry.original_entry_id,
        created_at=entry.created_at,
        lines=[
            LedgerLineResponse(
                id=line.id,
                account_id=line.account_id,
                direction=LineDirection(line.direction),
                amount=line.amount,
                currency=Currency(line.currency),
            )
            for line in entry.lines
        ],
    )
