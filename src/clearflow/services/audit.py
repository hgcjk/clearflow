from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from clearflow.models.audit import AuditLog
from clearflow.models.base import utcnow

GENESIS_HASH = "0" * 64
AUDIT_CHAIN_LOCK_KEY = 1_129_072_215  # 0x434C4657 ("CFGW"), a fixed PostgreSQL advisory lock key.


@dataclass(frozen=True)
class AuditVerification:
    valid: bool
    checked_count: int
    total_count: int
    first_invalid_audit_id: int | None = None
    first_invalid_seq_no: int | None = None
    reason: str | None = None


def _jsonable(value: Any) -> Any:
    """Convert Python/domain values into stable JSON-compatible primitives."""

    if isinstance(value, BaseModel):
        return _jsonable(value.model_dump(mode="json"))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return format_audit_timestamp(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return value


def canonical_json(payload: Any) -> str:
    return json.dumps(_jsonable(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def format_audit_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def compute_audit_hash(
    *,
    prev_hash: str,
    entity_type: str,
    entity_id: str,
    action: str,
    actor_id: int | None,
    payload_canonical: str,
    created_at: datetime,
) -> str:
    actor = "" if actor_id is None else str(actor_id)
    material = "|".join(
        [
            prev_hash,
            entity_type,
            entity_id,
            action,
            actor,
            payload_canonical,
            format_audit_timestamp(created_at),
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_audit(
    session: Session,
    *,
    actor_id: int | None,
    action: str,
    entity_type: str,
    entity_id: str | int,
    payload: dict[str, Any],
    created_at: datetime | None = None,
) -> AuditLog:
    """Append an audit event to the SHA-256 hash chain in the caller's transaction.

    A transaction-scoped PostgreSQL advisory lock serialises chain extension.
    Ledger operations acquire account row locks before calling this function,
    keeping the global lock order (idempotency row -> account IDs -> audit chain).
    """

    session.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": AUDIT_CHAIN_LOCK_KEY})
    previous = session.execute(
        select(AuditLog).order_by(AuditLog.seq_no.desc()).limit(1)
    ).scalar_one_or_none()
    seq_no = 1 if previous is None else previous.seq_no + 1
    prev_hash = GENESIS_HASH if previous is None else previous.curr_hash
    timestamp = created_at or utcnow()
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)

    payload_canonical = canonical_json(payload)
    payload_json: dict[str, Any] = json.loads(payload_canonical)
    entity_id_str = str(entity_id)
    curr_hash = compute_audit_hash(
        prev_hash=prev_hash,
        entity_type=entity_type,
        entity_id=entity_id_str,
        action=action,
        actor_id=actor_id,
        payload_canonical=payload_canonical,
        created_at=timestamp,
    )

    log = AuditLog(
        seq_no=seq_no,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id_str,
        payload_json=payload_json,
        prev_hash=prev_hash,
        curr_hash=curr_hash,
        created_at=timestamp,
    )
    session.add(log)
    session.flush()
    return log


def verify_audit_chain(session: Session) -> AuditVerification:
    logs = list(session.execute(select(AuditLog).order_by(AuditLog.seq_no.asc())).scalars())
    expected_prev = GENESIS_HASH
    expected_seq = 1
    for index, log in enumerate(logs):
        candidate_reason: str | None = (
            f"sequence gap: expected seq_no {expected_seq}, found {log.seq_no}"
            if log.seq_no != expected_seq
            else None
        )
        if candidate_reason is None and log.prev_hash != expected_prev:
            candidate_reason = "previous hash does not match the preceding audit event"
        if candidate_reason is None:
            recomputed = compute_audit_hash(
                prev_hash=log.prev_hash,
                entity_type=log.entity_type,
                entity_id=log.entity_id,
                action=log.action,
                actor_id=log.actor_id,
                payload_canonical=canonical_json(log.payload_json),
                created_at=log.created_at,
            )
            if recomputed != log.curr_hash:
                candidate_reason = "stored current hash does not match recomputed content hash"
        if candidate_reason is not None:
            return AuditVerification(
                valid=False,
                checked_count=index,
                total_count=len(logs),
                first_invalid_audit_id=log.id,
                first_invalid_seq_no=log.seq_no,
                reason=candidate_reason,
            )
        expected_prev = log.curr_hash
        expected_seq += 1
    return AuditVerification(
        valid=True,
        checked_count=len(logs),
        total_count=len(logs),
    )
