from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seq_no: int
    actor_id: int | None
    action: str
    entity_type: str
    entity_id: str
    payload_json: dict[str, Any]
    prev_hash: str
    curr_hash: str
    created_at: datetime


class AuditVerificationResponse(BaseModel):
    valid: bool
    checked_count: int
    total_count: int
    first_invalid_audit_id: int | None = None
    first_invalid_seq_no: int | None = None
    reason: str | None = None
