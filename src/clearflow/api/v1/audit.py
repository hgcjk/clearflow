from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from clearflow.core.database import get_db
from clearflow.core.security import Permission, require_permission
from clearflow.models.audit import AuditLog
from clearflow.models.user import User
from clearflow.schemas.audit import AuditLogResponse, AuditVerificationResponse
from clearflow.services import audit as audit_service

router = APIRouter(prefix="/audit", tags=["audit"])


@router.get("/logs", response_model=list[AuditLogResponse])
def list_audit_logs(
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _: User = Depends(require_permission(Permission.AUDIT_READ)),
    session: Session = Depends(get_db),
) -> list[AuditLog]:
    return list(
        session.execute(
            select(AuditLog)
            .order_by(AuditLog.seq_no.desc())
            .limit(limit)
            .offset(offset)
        ).scalars()
    )


@router.get("/verify", response_model=AuditVerificationResponse)
def verify_audit_logs(
    _: User = Depends(require_permission(Permission.AUDIT_VERIFY)),
    session: Session = Depends(get_db),
) -> AuditVerificationResponse:
    result = audit_service.verify_audit_chain(session)
    return AuditVerificationResponse(
        valid=result.valid,
        checked_count=result.checked_count,
        total_count=result.total_count,
        first_invalid_audit_id=result.first_invalid_audit_id,
        first_invalid_seq_no=result.first_invalid_seq_no,
        reason=result.reason,
    )
