from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from clearflow.core.database import get_db
from clearflow.core.security import Permission, require_permission
from clearflow.models.enums import Currency
from clearflow.models.ledger import Account, FXRate
from clearflow.models.user import User
from clearflow.schemas.account import AccountCreate, AccountResponse, FXRateResponse, FXRateUpsert
from clearflow.services import ledger as ledger_service

router = APIRouter(prefix="/accounts", tags=["accounts"])
fx_router = APIRouter(prefix="/fx-rates", tags=["fx-rates"])


@router.get("", response_model=list[AccountResponse])
def list_accounts(
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
    _: User = Depends(require_permission(Permission.ACCOUNTS_READ)),
    session: Session = Depends(get_db),
) -> list[Account]:
    return ledger_service.list_accounts(session, limit=limit, offset=offset)


@router.post("", response_model=AccountResponse, status_code=status.HTTP_201_CREATED)
def create_account(
    payload: AccountCreate,
    current_user: User = Depends(require_permission(Permission.ACCOUNTS_CREATE)),
    session: Session = Depends(get_db),
) -> Account:
    return ledger_service.create_account(session, actor=current_user, data=payload)


@router.get("/{account_id}", response_model=AccountResponse)
def get_account(
    account_id: int,
    _: User = Depends(require_permission(Permission.ACCOUNTS_READ)),
    session: Session = Depends(get_db),
) -> Account:
    return ledger_service.get_account_or_404(session, account_id)


@fx_router.get("", response_model=list[FXRateResponse])
def list_fx_rates(
    _: User = Depends(require_permission(Permission.FX_RATES_READ)),
    session: Session = Depends(get_db),
) -> list[FXRate]:
    return ledger_service.list_fx_rates(session)


@fx_router.put("/{base}/{quote}", response_model=FXRateResponse)
def upsert_fx_rate(
    base: Currency,
    quote: Currency,
    payload: FXRateUpsert,
    current_user: User = Depends(require_permission(Permission.FX_RATES_MANAGE)),
    session: Session = Depends(get_db),
) -> FXRate:
    return ledger_service.upsert_fx_rate(
        session,
        actor=current_user,
        base=base,
        quote=quote,
        data=payload,
    )
