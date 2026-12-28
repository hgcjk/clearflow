from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from sqlalchemy.orm import Session

from clearflow.core.config import get_settings
from clearflow.core.database import get_db
from clearflow.models.user import User


class Role(StrEnum):
    OPERATOR = "operator"
    ANALYST = "analyst"
    COMPLIANCE_OFFICER = "compliance_officer"
    AUDITOR = "auditor"


class Permission(StrEnum):
    ACCOUNTS_READ = "accounts:read"
    ACCOUNTS_CREATE = "accounts:create"
    TRANSFERS_CREATE = "transfers:create"
    TRANSFERS_READ = "transfers:read"
    LEDGER_READ = "ledger:read"
    FX_RATES_READ = "fx_rates:read"
    FX_RATES_MANAGE = "fx_rates:manage"
    RECON_READ = "reconciliation:read"
    RECON_UPLOAD = "reconciliation:upload"
    RECON_EXPORT = "reconciliation:export"
    AML_READ_OWN = "aml:read_own"
    AML_READ_ALL = "aml:read_all"
    AML_REVIEW = "aml:review"
    AML_DECIDE = "aml:decide"
    COPILOT_INVESTIGATE = "copilot:investigate"
    COPILOT_READ = "copilot:read"
    AUDIT_READ = "audit:read"
    AUDIT_VERIFY = "audit:verify"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.OPERATOR: frozenset(
        {
            Permission.ACCOUNTS_READ,
            Permission.ACCOUNTS_CREATE,
            Permission.TRANSFERS_CREATE,
            Permission.TRANSFERS_READ,
            Permission.LEDGER_READ,
            Permission.FX_RATES_READ,
            Permission.AML_READ_OWN,
        }
    ),
    Role.ANALYST: frozenset(
        {
            Permission.ACCOUNTS_READ,
            Permission.TRANSFERS_READ,
            Permission.LEDGER_READ,
            Permission.FX_RATES_READ,
            Permission.RECON_READ,
            Permission.RECON_UPLOAD,
            Permission.RECON_EXPORT,
            Permission.AML_READ_ALL,
            Permission.AML_REVIEW,
            Permission.COPILOT_INVESTIGATE,
            Permission.COPILOT_READ,
        }
    ),
    Role.COMPLIANCE_OFFICER: frozenset(
        {
            Permission.ACCOUNTS_READ,
            Permission.TRANSFERS_READ,
            Permission.LEDGER_READ,
            Permission.FX_RATES_READ,
            Permission.FX_RATES_MANAGE,
            Permission.RECON_READ,
            Permission.RECON_UPLOAD,
            Permission.RECON_EXPORT,
            Permission.AML_READ_ALL,
            Permission.AML_REVIEW,
            Permission.AML_DECIDE,
            Permission.COPILOT_INVESTIGATE,
            Permission.COPILOT_READ,
            Permission.AUDIT_READ,
            Permission.AUDIT_VERIFY,
        }
    ),
    Role.AUDITOR: frozenset(
        {
            Permission.ACCOUNTS_READ,
            Permission.TRANSFERS_READ,
            Permission.LEDGER_READ,
            Permission.FX_RATES_READ,
            Permission.RECON_READ,
            Permission.RECON_EXPORT,
            Permission.AML_READ_ALL,
            Permission.COPILOT_READ,
            Permission.AUDIT_READ,
            Permission.AUDIT_VERIFY,
        }
    ),
}


class InvalidTokenError(ValueError):
    """Raised when an access token is malformed, expired, or has the wrong type."""


class TokenPayload(BaseModel):
    sub: str
    role: Role
    type: str
    iat: int
    exp: int


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login", auto_error=False)


def hash_password(password: str) -> str:
    encoded = password.encode("utf-8")
    if len(encoded) > 72:
        raise ValueError("Password must be at most 72 UTF-8 bytes")
    rounds = get_settings().bcrypt_rounds
    return bcrypt.hashpw(encoded, bcrypt.gensalt(rounds=rounds)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def create_access_token(
    user_id: int,
    role: Role,
    expires_delta: timedelta | None = None,
) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    expires_at = now + (expires_delta or timedelta(minutes=settings.access_token_expire_minutes))
    payload = {
        "sub": str(user_id),
        "role": role.value,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> TokenPayload:
    settings = get_settings()
    try:
        raw = jwt.decode(token, settings.secret_key, algorithms=[settings.jwt_algorithm])
        payload = TokenPayload.model_validate(raw)
    except (jwt.PyJWTError, ValueError) as exc:
        raise InvalidTokenError("Invalid or expired access token") from exc
    if payload.type != "access":
        raise InvalidTokenError("Token is not an access token")
    try:
        if int(payload.sub) <= 0:
            raise InvalidTokenError("Invalid token subject")
    except ValueError as exc:
        raise InvalidTokenError("Invalid token subject") from exc
    return payload


def get_current_user(
    token: str | None = Depends(oauth2_scheme),
    session: Session = Depends(get_db),
) -> User:
    credentials_error = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        raise credentials_error
    try:
        payload = decode_access_token(token)
    except InvalidTokenError as exc:
        raise credentials_error from exc
    user = session.get(User, int(payload.sub))
    if user is None or not user.is_active:
        raise credentials_error
    return user


def user_has_permission(user: User, permission: Permission) -> bool:
    try:
        role = Role(user.role)
    except ValueError:
        return False
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


def require_permission(permission: Permission) -> Callable[..., User]:
    def dependency(current_user: User = Depends(get_current_user)) -> User:
        if not user_has_permission(current_user, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{current_user.role}' lacks permission '{permission.value}'",
            )
        return current_user

    return dependency
