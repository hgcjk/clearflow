from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from clearflow.core.database import get_db
from clearflow.core.errors import NotFoundError
from clearflow.core.security import Permission, require_permission
from clearflow.models.copilot import CopilotInvestigation
from clearflow.models.enums import CopilotReportType
from clearflow.models.user import User
from clearflow.schemas.copilot import (
    CopilotInvestigationResponse,
    CopilotInvestigationSummary,
)
from clearflow.services import copilot as copilot_service

router = APIRouter(prefix="/copilot", tags=["copilot"])


@router.post(
    "/investigate/aml/{case_id}",
    response_model=CopilotInvestigationResponse,
    status_code=status.HTTP_201_CREATED,
)
def investigate_aml(
    case_id: int,
    current_user: User = Depends(require_permission(Permission.COPILOT_INVESTIGATE)),
    session: Session = Depends(get_db),
) -> CopilotInvestigationResponse:
    investigation = copilot_service.investigate_aml_case(session, actor=current_user, case_id=case_id)
    return copilot_service.serialize_investigation(investigation)


@router.post(
    "/investigate/recon/{run_id}",
    response_model=CopilotInvestigationResponse,
    status_code=status.HTTP_201_CREATED,
)
def investigate_recon(
    run_id: int,
    current_user: User = Depends(require_permission(Permission.COPILOT_INVESTIGATE)),
    session: Session = Depends(get_db),
) -> CopilotInvestigationResponse:
    investigation = copilot_service.investigate_reconciliation_run(
        session, actor=current_user, run_id=run_id
    )
    return copilot_service.serialize_investigation(investigation)


@router.get("/investigations", response_model=list[CopilotInvestigationSummary])
def list_investigations(
    report_type: Annotated[CopilotReportType | None, Query()] = None,
    subject_id: Annotated[int | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _: User = Depends(require_permission(Permission.COPILOT_READ)),
    session: Session = Depends(get_db),
) -> list[CopilotInvestigationSummary]:
    investigations = copilot_service.list_investigations(
        session,
        report_type=report_type.value if report_type is not None else None,
        subject_id=subject_id,
        limit=limit,
        offset=offset,
    )
    return [copilot_service.serialize_investigation_summary(item) for item in investigations]


@router.get("/investigations/{investigation_id}", response_model=CopilotInvestigationResponse)
def get_investigation(
    investigation_id: int,
    _: User = Depends(require_permission(Permission.COPILOT_READ)),
    session: Session = Depends(get_db),
) -> CopilotInvestigationResponse:
    investigation = session.get(CopilotInvestigation, investigation_id)
    if investigation is None:
        raise NotFoundError(f"Copilot investigation {investigation_id} was not found")
    return copilot_service.serialize_investigation(investigation)
