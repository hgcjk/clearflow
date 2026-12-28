from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from clearflow.core.config import get_settings
from clearflow.core.database import get_db
from clearflow.core.redis import (
    RateLimiter,
    RedisCache,
    get_redis_cache,
    get_transfer_rate_limiter,
)
from clearflow.core.security import Permission, require_permission
from clearflow.models.user import User
from clearflow.schemas.transfer import (
    JournalEntryResponse,
    ReversalRequest,
    ReversalResponse,
    TransferRequest,
    TransferResponse,
)
from clearflow.services import ledger as ledger_service

router = APIRouter(prefix="/transfers", tags=["transfers"])
ledger_router = APIRouter(prefix="/ledger", tags=["ledger"])


def _enforce_transfer_rate_limit(limiter: RateLimiter, actor: User) -> None:
    result = limiter.check(f"transfer:{actor.id}")
    if not result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Transfer rate limit exceeded",
            headers={"Retry-After": str(result.retry_after or limiter.window_seconds)},
        )


@router.post("", response_model=TransferResponse, status_code=status.HTTP_201_CREATED)
def create_transfer(
    payload: TransferRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
    current_user: User = Depends(require_permission(Permission.TRANSFERS_CREATE)),
    limiter: RateLimiter = Depends(get_transfer_rate_limiter),
    cache: RedisCache = Depends(get_redis_cache),
    session: Session = Depends(get_db),
) -> JSONResponse:
    _enforce_transfer_rate_limit(limiter, current_user)
    settings = get_settings()
    effective_cache = cache if settings.redis_enabled and settings.idempotency_cache_enabled else None
    outcome = ledger_service.execute_transfer(
        session,
        actor=current_user,
        request=payload,
        idem_key=idempotency_key,
        cache=effective_cache,
    )
    headers = {"Idempotency-Replayed": "true"} if outcome.replayed else None
    return JSONResponse(status_code=outcome.request_status, content=outcome.body, headers=headers)


@router.post(
    "/{entry_id}/reverse",
    response_model=ReversalResponse,
    status_code=status.HTTP_201_CREATED,
)
def reverse_transfer(
    entry_id: int,
    payload: ReversalRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)],
    current_user: User = Depends(require_permission(Permission.TRANSFERS_CREATE)),
    limiter: RateLimiter = Depends(get_transfer_rate_limiter),
    cache: RedisCache = Depends(get_redis_cache),
    session: Session = Depends(get_db),
) -> JSONResponse:
    _enforce_transfer_rate_limit(limiter, current_user)
    settings = get_settings()
    effective_cache = cache if settings.redis_enabled and settings.idempotency_cache_enabled else None
    outcome = ledger_service.execute_reversal(
        session,
        actor=current_user,
        entry_id=entry_id,
        request=payload,
        idem_key=idempotency_key,
        cache=effective_cache,
    )
    headers = {"Idempotency-Replayed": "true"} if outcome.replayed else None
    return JSONResponse(status_code=outcome.request_status, content=outcome.body, headers=headers)


@router.get("/{entry_id}", response_model=JournalEntryResponse)
def get_transfer(
    entry_id: int,
    _: User = Depends(require_permission(Permission.TRANSFERS_READ)),
    session: Session = Depends(get_db),
) -> JournalEntryResponse:
    entry = ledger_service.get_entry_or_404(session, entry_id)
    return ledger_service.serialize_entry(entry)


@ledger_router.get("/entries", response_model=list[JournalEntryResponse])
def list_ledger_entries(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    _: User = Depends(require_permission(Permission.LEDGER_READ)),
    session: Session = Depends(get_db),
) -> list[JournalEntryResponse]:
    entries = ledger_service.list_entries(session, limit=limit, offset=offset)
    return [ledger_service.serialize_entry(entry) for entry in entries]


@ledger_router.get("/entries/{entry_id}", response_model=JournalEntryResponse)
def get_ledger_entry(
    entry_id: int,
    _: User = Depends(require_permission(Permission.LEDGER_READ)),
    session: Session = Depends(get_db),
) -> JournalEntryResponse:
    entry = ledger_service.get_entry_or_404(session, entry_id)
    return ledger_service.serialize_entry(entry)
