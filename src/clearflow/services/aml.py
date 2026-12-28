from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from clearflow.core.config import Settings
from clearflow.core.errors import ConflictError, ForbiddenError, NotFoundError
from clearflow.models.aml import AmlCase, AmlCaseNote
from clearflow.models.base import utcnow
from clearflow.models.enums import AmlCaseStatus, AmlDecision, JournalStatus
from clearflow.models.ledger import JournalEntry, LedgerLine
from clearflow.models.user import User
from clearflow.schemas.aml import AmlCaseNoteResponse, AmlCaseResponse
from clearflow.services.audit import append_audit
from clearflow.services.outbox import enqueue_event

RISK_POINTS_HIGH_VALUE = 40
RISK_POINTS_STRUCTURING = 50
RISK_POINTS_SANCTIONS = 70


class AmlRuleHit(BaseModel):
    rule: str
    risk_points: int = Field(ge=0, le=100)
    details: dict[str, Any]


class AmlAssessment(BaseModel):
    hits: list[AmlRuleHit] = Field(default_factory=list)
    risk_score: int = Field(ge=0, le=100)

    @property
    def triggered(self) -> bool:
        return bool(self.hits)


@dataclass(frozen=True)
class AmlRuleParameters:
    high_value_threshold_eur: Decimal = Decimal("10000")
    structuring_lower_eur: Decimal = Decimal("7000")
    structuring_upper_eur: Decimal = Decimal("9999")
    structuring_cumulative_threshold_eur: Decimal = Decimal("10000")
    structuring_window_hours: int = 24
    structuring_min_transactions: int = 3
    sanctions_fuzzy_threshold: float = 0.86

    @classmethod
    def from_settings(cls, settings: Settings) -> AmlRuleParameters:
        return cls(
            high_value_threshold_eur=settings.aml_high_value_threshold_eur,
            structuring_lower_eur=settings.aml_structuring_lower_eur,
            structuring_upper_eur=settings.aml_structuring_upper_eur,
            structuring_cumulative_threshold_eur=settings.aml_structuring_cumulative_threshold_eur,
            structuring_window_hours=settings.aml_structuring_window_hours,
            structuring_min_transactions=settings.aml_structuring_min_transactions,
            sanctions_fuzzy_threshold=settings.aml_sanctions_fuzzy_threshold,
        )


@dataclass(frozen=True)
class SanctionsEntry:
    name: str
    aliases: tuple[str, ...]
    program: str


@dataclass(frozen=True)
class SanctionsMatch:
    reason: Literal["name", "country", "name_and_country"]
    matched_name: str | None
    matched_alias: str | None
    similarity: float
    iban_country: str
    program: str | None


def normalize_name(value: str) -> str:
    """Normalize Unicode names for sanctions screening.

    NFKD strips diacritics, casefolding removes case differences, and all
    non-alphanumeric characters become single spaces so punctuation cannot
    trivially evade fuzzy matching.
    """

    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(char for char in decomposed if not unicodedata.combining(char))
    folded = without_marks.casefold()
    alphanumeric = "".join(char if char.isalnum() else " " for char in folded)
    return " ".join(alphanumeric.split())


@dataclass(frozen=True)
class SanctionsList:
    entries: tuple[SanctionsEntry, ...]
    country_codes: frozenset[str]
    fuzzy_threshold: float

    @classmethod
    def from_file(cls, path: str | Path, fuzzy_threshold: float = 0.86) -> SanctionsList:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("names"), list):
            raise ValueError("Sanctions list must be a JSON object with a 'names' array")
        entries: list[SanctionsEntry] = []
        for item in raw["names"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip():
                raise ValueError("Each sanctions entry requires a non-empty 'name'")
            aliases_raw = item.get("aliases", [])
            if not isinstance(aliases_raw, list) or not all(isinstance(alias, str) for alias in aliases_raw):
                raise ValueError("Sanctions aliases must be an array of strings")
            program = item.get("program", "SIMULATED")
            entries.append(
                SanctionsEntry(
                    name=item["name"].strip(),
                    aliases=tuple(alias.strip() for alias in aliases_raw if alias.strip()),
                    program=str(program),
                )
            )
        countries_raw = raw.get("country_codes", [])
        if not isinstance(countries_raw, list) or not all(isinstance(code, str) for code in countries_raw):
            raise ValueError("Sanctions country_codes must be an array of strings")
        countries = frozenset(code.strip().upper() for code in countries_raw if len(code.strip()) == 2)
        return cls(entries=tuple(entries), country_codes=countries, fuzzy_threshold=fuzzy_threshold)

    def screen(self, counterparty_name: str, counterparty_iban: str) -> SanctionsMatch | None:
        normalized_target = normalize_name(counterparty_name)
        best_ratio = 0.0
        best_entry: SanctionsEntry | None = None
        best_alias: str | None = None
        if normalized_target:
            for entry in self.entries:
                candidates = [entry.name, *entry.aliases]
                for candidate in candidates:
                    normalized_candidate = normalize_name(candidate)
                    if not normalized_candidate:
                        continue
                    ratio = (
                        1.0
                        if normalized_candidate == normalized_target
                        else SequenceMatcher(None, normalized_target, normalized_candidate).ratio()
                    )
                    if ratio > best_ratio:
                        best_ratio = ratio
                        best_entry = entry
                        best_alias = candidate

        name_match = best_entry is not None and best_ratio >= self.fuzzy_threshold
        iban_country = counterparty_iban.strip()[:2].upper() if len(counterparty_iban.strip()) >= 2 else ""
        country_match = iban_country in self.country_codes
        if not name_match and not country_match:
            return None

        if name_match and country_match:
            reason: Literal["name", "country", "name_and_country"] = "name_and_country"
        elif name_match:
            reason = "name"
        else:
            reason = "country"
        return SanctionsMatch(
            reason=reason,
            matched_name=best_entry.name if name_match and best_entry is not None else None,
            matched_alias=best_alias if name_match else None,
            similarity=round(best_ratio, 4) if name_match else 0.0,
            iban_country=iban_country,
            program=best_entry.program if name_match and best_entry is not None else None,
        )


@lru_cache(maxsize=8)
def _load_sanctions_cached(path: str, fuzzy_threshold: float) -> SanctionsList:
    return SanctionsList.from_file(path, fuzzy_threshold)


def load_sanctions_list(settings: Settings) -> SanctionsList:
    path = settings.resolve_path(settings.aml_sanctions_list_path)
    return _load_sanctions_cached(str(path), settings.aml_sanctions_fuzzy_threshold)


def _format_money(amount: Decimal) -> str:
    return format(amount.quantize(Decimal("0.0001")), "f")


def assess_transaction(
    *,
    amount_eur: Decimal,
    recent_eur_amounts: list[Decimal],
    counterparty_name: str,
    counterparty_iban: str,
    params: AmlRuleParameters,
    sanctions: SanctionsList,
) -> AmlAssessment:
    """Evaluate high-value, smurfing and sanctions rules against one transfer."""

    hits: list[AmlRuleHit] = []

    if amount_eur > params.high_value_threshold_eur:
        hits.append(
            AmlRuleHit(
                rule="high_value",
                risk_points=RISK_POINTS_HIGH_VALUE,
                details={
                    "amount_eur": _format_money(amount_eur),
                    "threshold_eur": _format_money(params.high_value_threshold_eur),
                },
            )
        )

    lower = params.structuring_lower_eur
    upper = params.structuring_upper_eur
    qualifying: list[Decimal] = [amount for amount in recent_eur_amounts if lower <= amount <= upper]
    if lower <= amount_eur <= upper:
        qualifying.append(amount_eur)
    cumulative = sum(qualifying, Decimal("0"))
    if (
        len(qualifying) >= params.structuring_min_transactions
        and cumulative > params.structuring_cumulative_threshold_eur
    ):
        hits.append(
            AmlRuleHit(
                rule="structuring_smurfing",
                risk_points=RISK_POINTS_STRUCTURING,
                details={
                    "qualifying_transaction_count": len(qualifying),
                    "cumulative_amount_eur": _format_money(cumulative),
                    "window_hours": params.structuring_window_hours,
                    "lower_eur": _format_money(lower),
                    "upper_eur": _format_money(upper),
                    "cumulative_threshold_eur": _format_money(params.structuring_cumulative_threshold_eur),
                },
            )
        )

    sanctions_match = sanctions.screen(counterparty_name, counterparty_iban)
    if sanctions_match is not None:
        hits.append(
            AmlRuleHit(
                rule="sanctions_screening",
                risk_points=RISK_POINTS_SANCTIONS,
                details={
                    "match_reason": sanctions_match.reason,
                    "matched_name": sanctions_match.matched_name,
                    "matched_alias": sanctions_match.matched_alias,
                    "similarity": sanctions_match.similarity,
                    "iban_country": sanctions_match.iban_country,
                    "program": sanctions_match.program,
                },
            )
        )

    return AmlAssessment(hits=hits, risk_score=min(100, sum(hit.risk_points for hit in hits)))


def create_case(
    session: Session,
    *,
    entry_id: int,
    created_by: int,
    assessment: AmlAssessment,
) -> AmlCase:
    case = AmlCase(
        entry_id=entry_id,
        rule_triggered=[hit.model_dump(mode="json") for hit in assessment.hits],
        risk_score=assessment.risk_score,
        status=AmlCaseStatus.OPEN.value,
        created_by=created_by,
    )
    session.add(case)
    session.flush()
    return case


def _settlement_entry_id(session: Session, entry_id: int) -> int | None:
    return session.execute(
        select(JournalEntry.id)
        .where(
            JournalEntry.original_entry_id == entry_id,
            JournalEntry.entry_type == "settlement",
            JournalEntry.status == "posted",
        )
        .order_by(JournalEntry.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def serialize_case(session: Session, case: AmlCase) -> AmlCaseResponse:
    entry = session.get(JournalEntry, case.entry_id)
    currency: str | None = None
    if entry is not None:
        first_line = session.execute(
            select(LedgerLine).where(LedgerLine.entry_id == entry.id).order_by(LedgerLine.id.asc()).limit(1)
        ).scalar_one_or_none()
        currency = first_line.currency if first_line is not None else None
    notes = list(
        session.execute(
            select(AmlCaseNote).where(AmlCaseNote.case_id == case.id).order_by(AmlCaseNote.id.asc())
        ).scalars()
    )
    return AmlCaseResponse(
        id=case.id,
        entry_id=case.entry_id,
        entry_reference=entry.reference if entry is not None else "",
        entry_status=entry.status if entry is not None else "",
        amount=entry.amount if entry is not None else None,
        currency=currency,  # type: ignore[arg-type]
        status=case.status,  # type: ignore[arg-type]
        risk_score=case.risk_score,
        rules=list(case.rule_triggered),
        created_by=case.created_by,
        reviewed_by=case.reviewed_by,
        decision=case.decision,  # type: ignore[arg-type]
        decision_note=case.decision_note,
        settlement_entry_id=_settlement_entry_id(session, case.entry_id),
        created_at=case.created_at,
        reviewed_at=case.reviewed_at,
        notes=[
            AmlCaseNoteResponse(
                id=note.id,
                author_id=note.author_id,
                note=note.note,
                created_at=note.created_at,
            )
            for note in notes
        ],
    )


def list_cases(
    session: Session,
    *,
    status: str | None = None,
    created_by: int | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[AmlCase]:
    statement = select(AmlCase).order_by(AmlCase.created_at.desc(), AmlCase.id.desc())
    if status is not None:
        statement = statement.where(AmlCase.status == status)
    if created_by is not None:
        statement = statement.where(AmlCase.created_by == created_by)
    statement = statement.limit(limit).offset(offset)
    return list(session.execute(statement).scalars())


def case_counts(session: Session, *, created_by: int | None = None) -> dict[str, int]:
    statement = select(AmlCase.status, func.count(AmlCase.id)).group_by(AmlCase.status)
    if created_by is not None:
        statement = statement.where(AmlCase.created_by == created_by)
    counts = {status.value: 0 for status in AmlCaseStatus}
    for status_value, count in session.execute(statement).all():
        counts[str(status_value)] = int(count)
    return counts


def add_opinion(
    session: Session,
    *,
    actor: User,
    case_id: int,
    note: str,
) -> AmlCase:
    try:
        case = session.execute(
            select(AmlCase)
            .where(AmlCase.id == case_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if case is None:
            raise NotFoundError(f"AML case {case_id} was not found")
        if case.status not in (AmlCaseStatus.OPEN.value, AmlCaseStatus.UNDER_REVIEW.value):
            raise ConflictError(f"AML case {case_id} is already finalised with status '{case.status}'")
        clean_note = note.strip()
        if len(clean_note) < 5:
            raise ConflictError("Investigation note must contain at least five characters")
        case_note = AmlCaseNote(case_id=case.id, author_id=actor.id, note=clean_note)
        session.add(case_note)
        if case.status == AmlCaseStatus.OPEN.value:
            case.status = AmlCaseStatus.UNDER_REVIEW.value
        case.updated_at = utcnow()
        session.flush()
        append_audit(
            session,
            actor_id=actor.id,
            action="aml.opinion.added",
            entity_type="aml_case",
            entity_id=case.id,
            payload={
                "case_id": case.id,
                "entry_id": case.entry_id,
                "note_id": case_note.id,
                "note": clean_note,
                "case_status": case.status,
            },
        )
        enqueue_event(
            session,
            aggregate_type="aml_case",
            aggregate_id=case.id,
            event_type="aml.opinion.added",
            payload={"case_id": case.id, "entry_id": case.entry_id, "note_id": case_note.id},
        )
        session.commit()
        return case
    except Exception:
        session.rollback()
        raise


def decide_case(
    session: Session,
    *,
    actor: User,
    case_id: int,
    decision: AmlDecision,
    note: str,
) -> AmlCase:
    """Apply a final four-eyes decision and settle or refund held funds.

    The service-level actor/creator check and the database CHECK constraint
    ``ck_aml_cases_four_eyes`` independently enforce the four-eyes principle.
    """

    from clearflow.services import ledger as ledger_service

    try:
        case = session.execute(
            select(AmlCase)
            .where(AmlCase.id == case_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if case is None:
            raise NotFoundError(f"AML case {case_id} was not found")
        if actor.id == case.created_by:
            raise ForbiddenError(
                "Four-eyes principle violation: the transaction originator cannot decide their own AML case"
            )
        if case.status not in (AmlCaseStatus.OPEN.value, AmlCaseStatus.UNDER_REVIEW.value):
            raise ConflictError(f"AML case {case_id} is already finalised with status '{case.status}'")
        clean_note = note.strip()
        if len(clean_note) < 5:
            raise ConflictError("Decision note must contain at least five characters")
        entry = session.get(JournalEntry, case.entry_id)
        if entry is None:
            raise NotFoundError(f"Journal entry {case.entry_id} for AML case {case_id} was not found")
        if entry.status != JournalStatus.PENDING_COMPLIANCE.value:
            raise ConflictError(
                f"Journal entry {entry.id} is not pending compliance (status '{entry.status}')"
            )

        settlement_entry_id: int | None = None
        resolution_entry_id: int
        if decision is AmlDecision.APPROVE:
            settlement = ledger_service.settle_compliance_hold(
                session, hold_entry=entry, actor_id=actor.id
            )
            settlement_entry_id = settlement.id
            resolution_entry_id = settlement.id
            case.status = AmlCaseStatus.APPROVED.value
            audit_action = "aml.case.approved"
            outbox_event = "aml.case.approved"
        else:
            refund = ledger_service.refund_compliance_hold(
                session, hold_entry=entry, actor_id=actor.id
            )
            resolution_entry_id = refund.id
            case.status = AmlCaseStatus.REJECTED.value
            audit_action = "aml.case.rejected"
            outbox_event = "aml.case.rejected"

        case.reviewed_by = actor.id
        case.decision = decision.value
        case.decision_note = clean_note
        case.reviewed_at = utcnow()
        case.updated_at = utcnow()
        session.flush()

        append_audit(
            session,
            actor_id=actor.id,
            action=audit_action,
            entity_type="aml_case",
            entity_id=case.id,
            payload={
                "case_id": case.id,
                "entry_id": case.entry_id,
                "created_by": case.created_by,
                "reviewed_by": actor.id,
                "decision": decision.value,
                "note": clean_note,
                "risk_score": case.risk_score,
                "resolution_entry_id": resolution_entry_id,
                "settlement_entry_id": settlement_entry_id,
                "four_eyes_enforced": actor.id != case.created_by,
            },
        )
        enqueue_event(
            session,
            aggregate_type="aml_case",
            aggregate_id=case.id,
            event_type=outbox_event,
            payload={
                "case_id": case.id,
                "entry_id": case.entry_id,
                "decision": decision.value,
                "resolution_entry_id": resolution_entry_id,
            },
        )
        session.commit()
        return case
    except Exception:
        session.rollback()
        raise
