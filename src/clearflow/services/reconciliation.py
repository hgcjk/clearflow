from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from clearflow.core.errors import NotFoundError, UnprocessableError
from clearflow.models.base import utcnow
from clearflow.models.enums import ReconciliationStatus
from clearflow.models.ledger import Account, JournalEntry, LedgerLine
from clearflow.models.reconciliation import ReconciliationItem, ReconciliationRun
from clearflow.models.user import User
from clearflow.schemas.reconciliation import (
    ReconciliationItemResponse,
    ReconciliationRunDetail,
    ReconciliationRunSummary,
)
from clearflow.services.audit import append_audit
from clearflow.services.outbox import enqueue_event

_FORBIDDEN_XML_DECLARATION = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class StatementParseError(ValueError):
    """Raised when an uploaded file is not a supported camt.053 statement."""


@dataclass(frozen=True)
class BankTransaction:
    index: int
    end_to_end_id: str
    amount: Decimal
    currency: str
    direction: str
    value_date: datetime
    booking_date: datetime | None
    counterparty_name: str | None
    counterparty_iban: str | None
    entry_ref: str | None


@dataclass(frozen=True)
class CamtStatement:
    statement_id: str
    account_iban: str
    currency: str | None
    created_at: datetime
    period_start: datetime | None
    period_end: datetime | None
    transactions: tuple[BankTransaction, ...]


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(element) if _local_name(child.tag) == name]


def _child(element: ET.Element | None, name: str) -> ET.Element | None:
    if element is None:
        return None
    for candidate in list(element):
        if _local_name(candidate.tag) == name:
            return candidate
    return None


def _path(element: ET.Element | None, *names: str) -> ET.Element | None:
    current = element
    for name in names:
        current = _child(current, name)
        if current is None:
            return None
    return current


def _child_text(element: ET.Element | None, name: str) -> str | None:
    child = _child(element, name)
    if child is None or child.text is None:
        return None
    value = child.text.strip()
    return value or None


def _parse_datetime(value: str | None, field_name: str) -> datetime:
    if not value:
        raise StatementParseError(f"Missing required date field: {field_name}")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            parsed_date = date.fromisoformat(value)
            return datetime(parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise StatementParseError(f"Invalid ISO date in {field_name}: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _optional_datetime(element: ET.Element | None, name: str) -> datetime | None:
    value = _child_text(element, name)
    if value is None:
        return None
    return _parse_datetime(value, name)


def _parse_amount(element: ET.Element | None, field_name: str) -> tuple[Decimal, str]:
    if element is None or element.text is None or not element.text.strip():
        raise StatementParseError(f"Missing required amount field: {field_name}")
    currency = (element.attrib.get("Ccy") or "").upper()
    if not _CURRENCY_RE.fullmatch(currency):
        raise StatementParseError(f"Invalid or missing currency attribute on {field_name}")
    try:
        raw_amount = Decimal(element.text.strip())
    except InvalidOperation as exc:
        raise StatementParseError(f"Invalid decimal amount in {field_name}: {element.text}") from exc
    if not raw_amount.is_finite() or raw_amount <= 0:
        raise StatementParseError(f"Amount in {field_name} must be a positive finite decimal")
    try:
        quantized = raw_amount.quantize(Decimal("0.0001"))
    except InvalidOperation as exc:
        raise StatementParseError(f"Amount in {field_name} exceeds the supported range") from exc
    if quantized >= Decimal("10000000000000000"):
        raise StatementParseError(f"Amount in {field_name} exceeds NUMERIC(20,4) capacity")
    return quantized, currency


def _counterparty(ntry: ET.Element, direction: str) -> tuple[str | None, str | None]:
    related_parties = _path(ntry, "NtryDtls", "TxDtls", "RltdPties")
    if related_parties is None:
        return None, None
    side = "Dbtr" if direction == "credit" else "Cdtr"
    party = _child(related_parties, side)
    name = _child_text(party, "Nm")
    iban = _child_text(_path(related_parties, side, "Acct", "Id"), "IBAN") or _child_text(
        _path(related_parties, f"{side}Acct", "Id"), "IBAN"
    )
    if name is None and iban is None:
        # Some banks put the account outside RltdPties and only the party inside.
        other_side = "Cdtr" if side == "Dbtr" else "Dbtr"
        fallback_name = _child_text(_child(related_parties, other_side), "Nm")
        fallback_iban = _child_text(
            _path(related_parties, f"{other_side}Acct", "Id"), "IBAN"
        )
        return fallback_name, fallback_iban
    return name, iban


def _entry_end_to_end_id(ntry: ET.Element, index: int) -> str:
    references: list[str] = []
    for ntry_details in _children(ntry, "NtryDtls"):
        for tx_details in _children(ntry_details, "TxDtls"):
            refs = _child(tx_details, "Refs")
            end_to_end_id = _child_text(refs, "EndToEndId")
            if end_to_end_id:
                references.append(end_to_end_id)
    unique_references = sorted(set(references))
    if len(unique_references) != 1:
        raise StatementParseError(
            f"Ntry[{index}] must contain exactly one distinct EndToEndId, found {len(unique_references)}"
        )
    return unique_references[0]


def parse_camt053(payload: bytes | str, *, max_bytes: int | None = None) -> CamtStatement:
    """Parse an ISO 20022 camt.053 XML document without DTD/entity expansion."""

    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    if max_bytes is not None and len(data) > max_bytes:
        raise StatementParseError(f"Statement exceeds the {max_bytes}-byte size limit")
    if not data.strip():
        raise StatementParseError("Statement file is empty")
    if _FORBIDDEN_XML_DECLARATION.search(data):
        raise StatementParseError("DTD and ENTITY declarations are not allowed in camt.053 files")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise StatementParseError(f"Malformed XML: {exc}") from exc
    if _local_name(root.tag) != "Document":
        raise StatementParseError("Root element must be Document")
    bank_to_customer = _child(root, "BkToCstmrStmt")
    if bank_to_customer is None:
        raise StatementParseError("Missing BkToCstmrStmt element")
    statements = _children(bank_to_customer, "Stmt")
    if len(statements) != 1:
        raise StatementParseError(f"Expected exactly one Stmt element, found {len(statements)}")
    statement = statements[0]

    statement_id = _child_text(statement, "Id")
    if not statement_id:
        raise StatementParseError("Missing Stmt/Id")
    account_iban = _child_text(_path(statement, "Acct", "Id"), "IBAN")
    if not account_iban:
        raise StatementParseError("Missing Stmt/Acct/Id/IBAN")
    account_iban = account_iban.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", account_iban):
        raise StatementParseError(f"Invalid statement account IBAN: {account_iban}")
    statement_currency = _child_text(_path(statement, "Acct"), "Ccy")
    if statement_currency is not None:
        statement_currency = statement_currency.upper()
        if not _CURRENCY_RE.fullmatch(statement_currency):
            raise StatementParseError(f"Invalid statement account currency: {statement_currency}")
    created_at = _parse_datetime(_child_text(statement, "CreDtTm"), "Stmt/CreDtTm")
    period = _child(statement, "FrToDt")
    period_start = _optional_datetime(period, "FrDtTm")
    period_end = _optional_datetime(period, "ToDtTm")

    transactions: list[BankTransaction] = []
    for index, ntry in enumerate(_children(statement, "Ntry"), start=1):
        amount, currency = _parse_amount(_child(ntry, "Amt"), f"Ntry[{index}]/Amt")
        credit_debit = (_child_text(ntry, "CdtDbtInd") or "").upper()
        if credit_debit == "CRDT":
            direction = "credit"
        elif credit_debit == "DBIT":
            direction = "debit"
        else:
            raise StatementParseError(
                f"Ntry[{index}]/CdtDbtInd must be CRDT or DBIT, found '{credit_debit or 'missing'}'"
            )
        end_to_end_id = _entry_end_to_end_id(ntry, index)
        value_date = _optional_datetime(_child(ntry, "ValDt"), "Dt") or _optional_datetime(
            _child(ntry, "ValDt"), "DtTm"
        )
        booking_date = _optional_datetime(_child(ntry, "BookgDt"), "Dt") or _optional_datetime(
            _child(ntry, "BookgDt"), "DtTm"
        )
        if value_date is None:
            if booking_date is None:
                raise StatementParseError(f"Ntry[{index}] is missing both ValDt and BookgDt")
            value_date = booking_date
        counterparty_name, counterparty_iban = _counterparty(ntry, direction)
        entry_ref = _child_text(ntry, "NtryRef")
        transactions.append(
            BankTransaction(
                index=index,
                end_to_end_id=end_to_end_id,
                amount=amount,
                currency=currency,
                direction=direction,
                value_date=value_date,
                booking_date=booking_date,
                counterparty_name=counterparty_name,
                counterparty_iban=counterparty_iban,
                entry_ref=entry_ref,
            )
        )

    return CamtStatement(
        statement_id=statement_id,
        account_iban=account_iban,
        currency=statement_currency,
        created_at=created_at,
        period_start=period_start,
        period_end=period_end,
        transactions=tuple(transactions),
    )


def _entry_line_for_account(entry: JournalEntry, account_id: int) -> LedgerLine | None:
    for line in entry.lines:
        if line.account_id == account_id:
            return line
    return None


def _empty_status_counts() -> dict[str, int]:
    return {status.value: 0 for status in ReconciliationStatus}


def _status_counts(items: list[ReconciliationItem]) -> dict[str, int]:
    counts = _empty_status_counts()
    for item in items:
        counts[item.status] = counts.get(item.status, 0) + 1
    return counts


def reconcile_statement(
    session: Session,
    *,
    statement: CamtStatement,
    filename: str,
    actor: User,
) -> ReconciliationRun:
    """Compare parsed bank transactions with internal ledger entries and persist a run."""

    try:
        account = session.execute(
            select(Account).where(Account.iban == statement.account_iban)
        ).scalar_one_or_none()
        if account is None:
            raise UnprocessableError(
                f"Statement account IBAN {statement.account_iban} is not mapped to a ledger account"
            )
        if statement.currency is not None and account.currency != statement.currency:
            raise UnprocessableError(
                f"Statement currency {statement.currency} does not match ledger account "
                f"{account.account_code} currency {account.currency}"
            )

        ledger_entries = list(
            session.execute(
                select(JournalEntry)
                .join(LedgerLine, LedgerLine.entry_id == JournalEntry.id)
                .where(
                    LedgerLine.account_id == account.id,
                    JournalEntry.external_ref.is_not(None),
                    JournalEntry.status.in_(["posted", "reversed"]),
                    JournalEntry.entry_type.in_(["transfer", "fx_transfer", "settlement", "reversal"]),
                )
                .order_by(JournalEntry.created_at.asc(), JournalEntry.id.asc())
                .distinct()
            ).scalars()
        )
        entries_by_ref: dict[str, list[JournalEntry]] = {}
        for entry in ledger_entries:
            if entry.external_ref is not None:
                entries_by_ref.setdefault(entry.external_ref, []).append(entry)

        now = utcnow()
        run = ReconciliationRun(
            filename=Path(filename).name[:255] or "statement.xml",
            statement_id=statement.statement_id,
            account_iban=statement.account_iban,
            period_start=statement.period_start,
            period_end=statement.period_end,
            total_bank_tx=len(statement.transactions),
            total_ledger_tx=len(ledger_entries),
            matched_count=0,
            discrepancy_count=0,
            created_by=actor.id,
            created_at=now,
        )
        session.add(run)
        session.flush()

        items: list[ReconciliationItem] = []
        seen_counts: dict[str, int] = {}
        bank_references: set[str] = set()
        matched_count = 0
        for transaction in statement.transactions:
            reference = transaction.end_to_end_id
            bank_references.add(reference)
            seen_counts[reference] = seen_counts.get(reference, 0) + 1
            occurrence = seen_counts[reference]
            candidate_entries = entries_by_ref.get(reference, [])
            matched_entry = candidate_entries[0] if candidate_entries else None
            ledger_line = (
                _entry_line_for_account(matched_entry, account.id) if matched_entry is not None else None
            )
            ledger_entry_id = matched_entry.id if matched_entry is not None else None
            ledger_amount = ledger_line.amount if ledger_line is not None else None
            ledger_currency = ledger_line.currency if ledger_line is not None else None
            common = {
                "run_id": run.id,
                "bank_end_to_end_id": reference,
                "ledger_entry_id": ledger_entry_id,
                "bank_amount": transaction.amount,
                "bank_currency": transaction.currency,
                "ledger_amount": ledger_amount,
                "ledger_currency": ledger_currency,
                "created_at": now,
            }
            if occurrence > 1:
                status = ReconciliationStatus.DUPLICATE_EXTERNAL_TX.value
                diff_detail: dict[str, Any] = {
                    "reason": "duplicate_end_to_end_id",
                    "occurrence": occurrence,
                    "first_occurrence": 1,
                    "entry_ref": transaction.entry_ref,
                    "counterparty_name": transaction.counterparty_name,
                }
            elif ledger_line is None or matched_entry is None:
                status = ReconciliationStatus.MISSING_IN_LEDGER.value
                diff_detail = {
                    "reason": "bank_transaction_not_found_in_ledger",
                    "bank_direction": transaction.direction,
                    "value_date": transaction.value_date.isoformat(),
                    "counterparty_name": transaction.counterparty_name,
                    "counterparty_iban": transaction.counterparty_iban,
                }
            else:
                differences: list[str] = []
                if transaction.amount != ledger_line.amount:
                    differences.append("amount")
                if transaction.currency != ledger_line.currency:
                    differences.append("currency")
                if transaction.direction != ledger_line.direction:
                    differences.append("direction")
                if not differences:
                    status = ReconciliationStatus.MATCHED.value
                    matched_count += 1
                    diff_detail = {}
                else:
                    status = ReconciliationStatus.AMOUNT_MISMATCH.value
                    diff_detail = {
                        "reason": "reference_matched_but_values_differ",
                        "differences": differences,
                        "bank_amount": format(transaction.amount, "f"),
                        "ledger_amount": format(ledger_line.amount, "f"),
                        "bank_currency": transaction.currency,
                        "ledger_currency": ledger_line.currency,
                        "bank_direction": transaction.direction,
                        "ledger_direction": ledger_line.direction,
                        "entry_reference": matched_entry.reference,
                    }
            items.append(ReconciliationItem(status=status, diff_detail=diff_detail, **common))

        missing_in_bank = 0
        for reference, entries in entries_by_ref.items():
            if reference in bank_references:
                continue
            for ledger_entry in entries:
                ledger_line = _entry_line_for_account(ledger_entry, account.id)
                if ledger_line is None:
                    continue
                missing_in_bank += 1
                items.append(
                    ReconciliationItem(
                        run_id=run.id,
                        bank_end_to_end_id=reference,
                        ledger_entry_id=ledger_entry.id,
                        status=ReconciliationStatus.MISSING_IN_BANK.value,
                        bank_amount=None,
                        ledger_amount=ledger_line.amount,
                        bank_currency=None,
                        ledger_currency=ledger_line.currency,
                        diff_detail={
                            "reason": "ledger_entry_absent_from_bank_statement",
                            "entry_reference": ledger_entry.reference,
                            "ledger_direction": ledger_line.direction,
                            "external_ref": reference,
                            "account_iban": account.iban,
                        },
                        created_at=now,
                    )
                )

        session.add_all(items)
        discrepancy_count = sum(
            1 for item in items if item.status != ReconciliationStatus.MATCHED.value
        )
        run.matched_count = matched_count
        run.discrepancy_count = discrepancy_count
        session.flush()
        counts = _status_counts(items)
        append_audit(
            session,
            actor_id=actor.id,
            action="reconciliation.completed",
            entity_type="reconciliation_run",
            entity_id=run.id,
            payload={
                "run_id": run.id,
                "statement_id": run.statement_id,
                "filename": run.filename,
                "account_iban_last4": run.account_iban[-4:],
                "total_bank_tx": run.total_bank_tx,
                "total_ledger_tx": run.total_ledger_tx,
                "matched_count": run.matched_count,
                "discrepancy_count": run.discrepancy_count,
                "status_counts": counts,
                "missing_in_bank_entries": missing_in_bank,
            },
        )
        enqueue_event(
            session,
            aggregate_type="reconciliation_run",
            aggregate_id=run.id,
            event_type="reconciliation.completed",
            payload={
                "run_id": run.id,
                "statement_id": run.statement_id,
                "matched_count": run.matched_count,
                "discrepancy_count": run.discrepancy_count,
            },
        )
        session.commit()
        return run
    except Exception:
        session.rollback()
        raise


def list_runs(session: Session, *, limit: int = 100, offset: int = 0) -> list[ReconciliationRun]:
    return list(
        session.execute(
            select(ReconciliationRun)
            .order_by(ReconciliationRun.created_at.desc(), ReconciliationRun.id.desc())
            .limit(limit)
            .offset(offset)
        ).scalars()
    )


def get_run_or_404(session: Session, run_id: int) -> ReconciliationRun:
    run = session.get(ReconciliationRun, run_id)
    if run is None:
        raise NotFoundError(f"Reconciliation run {run_id} was not found")
    return run


def _items_for_run(session: Session, run_id: int) -> list[ReconciliationItem]:
    return list(
        session.execute(
            select(ReconciliationItem)
            .where(ReconciliationItem.run_id == run_id)
            .order_by(ReconciliationItem.id.asc())
        ).scalars()
    )


def serialize_run_summary(session: Session, run: ReconciliationRun) -> ReconciliationRunSummary:
    items = _items_for_run(session, run.id)
    return ReconciliationRunSummary(
        id=run.id,
        filename=run.filename,
        statement_id=run.statement_id,
        account_iban=run.account_iban,
        total_bank_tx=run.total_bank_tx,
        total_ledger_tx=run.total_ledger_tx,
        matched_count=run.matched_count,
        discrepancy_count=run.discrepancy_count,
        status_counts=_status_counts(items),
        created_by=run.created_by,
        created_at=run.created_at,
    )


def serialize_run_detail(session: Session, run: ReconciliationRun) -> ReconciliationRunDetail:
    items = _items_for_run(session, run.id)
    summary = serialize_run_summary(session, run)
    return ReconciliationRunDetail(
        **summary.model_dump(),
        items=[
            ReconciliationItemResponse.model_validate(item)
            for item in items
        ],
    )


def _csv_safe(value: Any) -> str:
    """Guard spreadsheet exports against formula injection."""

    if value is None:
        return ""
    text = str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def export_run_csv(session: Session, run_id: int) -> str:
    run = get_run_or_404(session, run_id)
    items = _items_for_run(session, run.id)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        [
            "item_id",
            "status",
            "bank_end_to_end_id",
            "ledger_entry_id",
            "bank_amount",
            "bank_currency",
            "ledger_amount",
            "ledger_currency",
            "diff_detail",
        ]
    )
    for item in items:
        writer.writerow(
            [
                _csv_safe(item.id),
                _csv_safe(item.status),
                _csv_safe(item.bank_end_to_end_id),
                _csv_safe(item.ledger_entry_id),
                _csv_safe(format(item.bank_amount, "f") if item.bank_amount is not None else None),
                _csv_safe(item.bank_currency),
                _csv_safe(format(item.ledger_amount, "f") if item.ledger_amount is not None else None),
                _csv_safe(item.ledger_currency),
                _csv_safe(json.dumps(item.diff_detail, sort_keys=True, separators=(",", ":"))),
            ]
        )
    return output.getvalue()
