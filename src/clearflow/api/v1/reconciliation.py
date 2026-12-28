from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from clearflow.core.config import get_settings
from clearflow.core.database import get_db
from clearflow.core.errors import PayloadTooLargeError, UnprocessableError
from clearflow.core.security import Permission, require_permission
from clearflow.models.user import User
from clearflow.schemas.reconciliation import (
    ReconciliationRunDetail,
    ReconciliationRunSummary,
)
from clearflow.services import reconciliation as reconciliation_service

router = APIRouter(prefix="/reconciliation", tags=["reconciliation"])


@router.post("/upload", response_model=ReconciliationRunDetail, status_code=status.HTTP_201_CREATED)
def upload_statement(
    file: UploadFile = File(...),
    current_user: User = Depends(require_permission(Permission.RECON_UPLOAD)),
    session: Session = Depends(get_db),
) -> ReconciliationRunDetail:
    settings = get_settings()
    try:
        payload = file.file.read(settings.max_statement_bytes + 1)
    finally:
        file.file.close()
    if len(payload) > settings.max_statement_bytes:
        raise PayloadTooLargeError(
            f"Statement file exceeds the {settings.max_statement_bytes}-byte limit"
        )
    if not payload:
        raise UnprocessableError("Statement file is empty")
    try:
        statement = reconciliation_service.parse_camt053(payload, max_bytes=settings.max_statement_bytes)
    except reconciliation_service.StatementParseError as exc:
        raise UnprocessableError(str(exc)) from exc
    run = reconciliation_service.reconcile_statement(
        session,
        statement=statement,
        filename=file.filename or "statement.xml",
        actor=current_user,
    )
    return reconciliation_service.serialize_run_detail(session, run)


@router.get("/runs", response_model=list[ReconciliationRunSummary])
def list_runs(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _: User = Depends(require_permission(Permission.RECON_READ)),
    session: Session = Depends(get_db),
) -> list[ReconciliationRunSummary]:
    runs = reconciliation_service.list_runs(session, limit=limit, offset=offset)
    return [reconciliation_service.serialize_run_summary(session, run) for run in runs]


@router.get("/runs/{run_id}", response_model=ReconciliationRunDetail)
def get_run(
    run_id: int,
    _: User = Depends(require_permission(Permission.RECON_READ)),
    session: Session = Depends(get_db),
) -> ReconciliationRunDetail:
    run = reconciliation_service.get_run_or_404(session, run_id)
    return reconciliation_service.serialize_run_detail(session, run)


@router.get("/runs/{run_id}/export")
def export_run(
    run_id: int,
    export_format: Annotated[Literal["csv", "json"], Query(alias="format")] = "csv",
    _: User = Depends(require_permission(Permission.RECON_EXPORT)),
    session: Session = Depends(get_db),
) -> Response:
    run = reconciliation_service.get_run_or_404(session, run_id)
    if export_format == "csv":
        csv_text = reconciliation_service.export_run_csv(session, run_id)
        return Response(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="reconciliation-run-{run.id}.csv"'},
        )
    detail = reconciliation_service.serialize_run_detail(session, run)
    return JSONResponse(
        content=detail.model_dump(mode="json"),
        headers={"Content-Disposition": f'attachment; filename="reconciliation-run-{run.id}.json"'},
    )
