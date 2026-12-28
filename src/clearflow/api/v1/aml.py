from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from clearflow.core.database import get_db
from clearflow.core.errors import ForbiddenError, NotFoundError
from clearflow.core.security import (
    Permission,
    get_current_user,
    require_permission,
    user_has_permission,
)
from clearflow.models.aml import AmlCase
from clearflow.models.enums import AmlCaseStatus
from clearflow.models.user import User
from clearflow.schemas.aml import (
    AmlCaseCounts,
    AmlCaseResponse,
    AmlDecisionRequest,
    AmlOpinionRequest,
)
from clearflow.services import aml as aml_service

router = APIRouter(prefix="/aml", tags=["aml"])


def require_aml_read(current_user: User = Depends(get_current_user)) -> User:
    can_read_own = user_has_permission(current_user, Permission.AML_READ_OWN)
    can_read_all = user_has_permission(current_user, Permission.AML_READ_ALL)
    if not (can_read_own or can_read_all):
        raise ForbiddenError("This role cannot read AML cases")
    return current_user


def _case_or_404(session: Session, case_id: int) -> AmlCase:
    case = session.get(AmlCase, case_id)
    if case is None:
        raise NotFoundError(f"AML case {case_id} was not found")
    return case


@router.get("/cases", response_model=list[AmlCaseResponse])
def list_cases(
    case_status: Annotated[AmlCaseStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    current_user: User = Depends(require_aml_read),
    session: Session = Depends(get_db),
) -> list[AmlCaseResponse]:
    read_all = user_has_permission(current_user, Permission.AML_READ_ALL)
    cases = aml_service.list_cases(
        session,
        status=case_status.value if case_status is not None else None,
        created_by=None if read_all else current_user.id,
        limit=limit,
        offset=offset,
    )
    return [aml_service.serialize_case(session, case) for case in cases]


@router.get("/cases/counts", response_model=AmlCaseCounts)
def case_counts(
    current_user: User = Depends(require_aml_read),
    session: Session = Depends(get_db),
) -> AmlCaseCounts:
    read_all = user_has_permission(current_user, Permission.AML_READ_ALL)
    return AmlCaseCounts(
        **aml_service.case_counts(session, created_by=None if read_all else current_user.id)
    )


@router.get("/cases/{case_id}", response_model=AmlCaseResponse)
def get_case(
    case_id: int,
    current_user: User = Depends(require_aml_read),
    session: Session = Depends(get_db),
) -> AmlCaseResponse:
    case = _case_or_404(session, case_id)
    if not user_has_permission(current_user, Permission.AML_READ_ALL) and case.created_by != current_user.id:
        raise ForbiddenError("Operators may only view AML cases they originated")
    return aml_service.serialize_case(session, case)


@router.post("/cases/{case_id}/opinions", response_model=AmlCaseResponse)
def add_case_opinion(
    case_id: int,
    payload: AmlOpinionRequest,
    current_user: User = Depends(require_permission(Permission.AML_REVIEW)),
    session: Session = Depends(get_db),
) -> AmlCaseResponse:
    case = aml_service.add_opinion(
        session,
        actor=current_user,
        case_id=case_id,
        note=payload.note,
    )
    return aml_service.serialize_case(session, case)


@router.post("/cases/{case_id}/decision", response_model=AmlCaseResponse)
def decide_case(
    case_id: int,
    payload: AmlDecisionRequest,
    current_user: User = Depends(require_permission(Permission.AML_DECIDE)),
    session: Session = Depends(get_db),
) -> AmlCaseResponse:
    case = aml_service.decide_case(
        session,
        actor=current_user,
        case_id=case_id,
        decision=payload.decision,
        note=payload.note,
    )
    return aml_service.serialize_case(session, case)
