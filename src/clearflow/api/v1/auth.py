from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from clearflow.core.config import get_settings
from clearflow.core.database import get_db
from clearflow.core.errors import ConflictError, UnprocessableError
from clearflow.core.redis import RateLimiter, get_login_rate_limiter
from clearflow.core.security import (
    Role,
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from clearflow.models.user import User
from clearflow.schemas.auth import RegisterRequest, TokenResponse, UserResponse
from clearflow.services.audit import append_audit
from clearflow.services.outbox import enqueue_event

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register(payload: RegisterRequest, session: Session = Depends(get_db)) -> User:
    """Self-registration creates an operator only; privileged roles are provisioned by operations."""

    email = payload.email.strip().lower()
    try:
        existing = session.execute(select(User.id).where(User.email == email)).scalar_one_or_none()
        if existing is not None:
            raise ConflictError("An account with this email already exists")
        try:
            password_hash = hash_password(payload.password)
        except ValueError as exc:
            raise UnprocessableError(str(exc)) from exc
        user = User(
            email=email,
            password_hash=password_hash,
            role=Role.OPERATOR.value,
            is_active=True,
        )
        session.add(user)
        try:
            session.flush()
        except IntegrityError as exc:
            session.rollback()
            raise ConflictError("An account with this email already exists") from exc
        append_audit(
            session,
            actor_id=user.id,
            action="auth.user.registered",
            entity_type="user",
            entity_id=user.id,
            payload={"user_id": user.id, "email": user.email, "role": user.role},
        )
        enqueue_event(
            session,
            aggregate_type="user",
            aggregate_id=user.id,
            event_type="user.registered",
            payload={"user_id": user.id, "role": user.role},
        )
        session.commit()
        return user
    except Exception:
        session.rollback()
        raise


@router.post("/login", response_model=TokenResponse)
def login(
    form: OAuth2PasswordRequestForm = Depends(),
    limiter: RateLimiter = Depends(get_login_rate_limiter),
    session: Session = Depends(get_db),
) -> TokenResponse:
    email = form.username.strip().lower()
    limit_result = limiter.check(f"login:{email}")
    if not limit_result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts; retry later",
            headers={"Retry-After": str(limit_result.retry_after or limiter.window_seconds)},
        )
    user = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(form.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    settings = get_settings()
    role = Role(user.role)
    access_token = create_access_token(user_id=user.id, role=role)
    return TokenResponse(
        access_token=access_token,
        expires_in=settings.access_token_expire_minutes * 60,
        user=UserResponse.model_validate(user),
    )


@router.get("/me", response_model=UserResponse)
def me(current_user: User = Depends(get_current_user)) -> User:
    return current_user
