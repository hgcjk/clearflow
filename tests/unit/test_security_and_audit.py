from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import jwt
import pytest
from pydantic import BaseModel

from clearflow.core.config import get_settings
from clearflow.core.security import (
    InvalidTokenError,
    Permission,
    Role,
    TokenPayload,
    create_access_token,
    decode_access_token,
    hash_password,
    user_has_permission,
    verify_password,
)
from clearflow.models.enums import Currency, LineDirection
from clearflow.models.user import User
from clearflow.services.audit import (
    GENESIS_HASH,
    canonical_json,
    compute_audit_hash,
    format_audit_timestamp,
)


class _SampleModel(BaseModel):
    amount: Decimal
    currency: Currency
    direction: LineDirection


def test_password_hash_and_verify_roundtrip() -> None:
    hashed = hash_password("StrongPass123!")
    assert hashed != "StrongPass123!"
    assert hashed.startswith("$2")
    assert verify_password("StrongPass123!", hashed) is True
    assert verify_password("WrongPass123!", hashed) is False
    assert verify_password("anything", "not-a-bcrypt-hash") is False


def test_hash_password_rejects_over_72_bytes() -> None:
    with pytest.raises(ValueError, match="72 UTF-8 bytes"):
        hash_password("a" * 73)
    with pytest.raises(ValueError, match="72 UTF-8 bytes"):
        hash_password("é" * 37)  # 74 UTF-8 bytes


def test_access_token_roundtrip_and_payload() -> None:
    token = create_access_token(42, Role.ANALYST)
    payload = decode_access_token(token)
    assert payload.sub == "42"
    assert payload.role is Role.ANALYST
    assert payload.type == "access"
    assert payload.exp > payload.iat


def test_expired_token_is_rejected() -> None:
    token = create_access_token(7, Role.AUDITOR, expires_delta=timedelta(seconds=-5))
    with pytest.raises(InvalidTokenError):
        decode_access_token(token)


def test_tampered_token_is_rejected() -> None:
    token = create_access_token(7, Role.OPERATOR)
    with pytest.raises(InvalidTokenError):
        decode_access_token(token[:-2] + "xx")
    with pytest.raises(InvalidTokenError):
        decode_access_token("not.a.jwt")


def test_token_with_wrong_type_or_subject_is_rejected() -> None:
    settings = get_settings()
    now = int(datetime.now(UTC).timestamp())
    refresh = jwt.encode(
        {
            "sub": "1",
            "role": "operator",
            "type": "refresh",
            "iat": now,
            "exp": now + 600,
        },
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(InvalidTokenError, match="not an access token"):
        decode_access_token(refresh)
    bad_subject = jwt.encode(
        {
            "sub": "not-an-integer",
            "role": "operator",
            "type": "access",
            "iat": now,
            "exp": now + 600,
        },
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(InvalidTokenError):
        decode_access_token(bad_subject)
    zero_subject = jwt.encode(
        {
            "sub": "0",
            "role": "operator",
            "type": "access",
            "iat": now,
            "exp": now + 600,
        },
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )
    with pytest.raises(InvalidTokenError, match="Invalid token subject"):
        decode_access_token(zero_subject)


def test_token_payload_model_requires_role_and_timestamps() -> None:
    with pytest.raises(ValueError):
        TokenPayload.model_validate({"sub": "1", "type": "access"})


def _user(role: Role) -> User:
    return User(id=1, email="user@example.com", password_hash="x", role=role.value, is_active=True)


def test_rbac_permission_matrix_enforces_segregation_of_duties() -> None:
    operator = _user(Role.OPERATOR)
    analyst = _user(Role.ANALYST)
    compliance = _user(Role.COMPLIANCE_OFFICER)
    auditor = _user(Role.AUDITOR)

    assert user_has_permission(operator, Permission.TRANSFERS_CREATE)
    assert not user_has_permission(operator, Permission.AML_DECIDE)
    assert not user_has_permission(operator, Permission.AUDIT_VERIFY)
    assert not user_has_permission(operator, Permission.RECON_UPLOAD)

    assert user_has_permission(analyst, Permission.RECON_UPLOAD)
    assert user_has_permission(analyst, Permission.AML_REVIEW)
    assert not user_has_permission(analyst, Permission.AML_DECIDE)
    assert not user_has_permission(analyst, Permission.AUDIT_VERIFY)

    assert user_has_permission(compliance, Permission.AML_DECIDE)
    assert user_has_permission(compliance, Permission.AUDIT_VERIFY)
    assert user_has_permission(compliance, Permission.FX_RATES_MANAGE)
    assert not user_has_permission(compliance, Permission.TRANSFERS_CREATE)

    assert user_has_permission(auditor, Permission.AUDIT_VERIFY)
    assert user_has_permission(auditor, Permission.RECON_EXPORT)
    assert not user_has_permission(auditor, Permission.TRANSFERS_CREATE)
    assert not user_has_permission(auditor, Permission.COPILOT_INVESTIGATE)
    assert not user_has_permission(auditor, Permission.RECON_UPLOAD)


def test_user_with_invalid_role_has_no_permissions() -> None:
    rogue = User(id=9, email="rogue@example.com", password_hash="x", role="superuser", is_active=True)
    assert user_has_permission(rogue, Permission.AUDIT_READ) is False


def test_canonical_json_is_stable_and_serialises_financial_types() -> None:
    created_at = datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=UTC)
    payload = {
        "z": 1,
        "a": Decimal("12.3400"),
        "when": created_at,
        "model": _SampleModel(amount=Decimal("5.0000"), currency=Currency.USD, direction=LineDirection.CREDIT),
        "items": [Role.AUDITOR, Decimal("0.10")],
    }
    canonical = canonical_json(payload)
    assert canonical == (
        '{"a":"12.3400","items":["auditor","0.10"],"model":{"amount":"5.0000",'
        '"currency":"USD","direction":"credit"},"when":"2026-01-02T03:04:05.123456Z","z":1}'
    )
    assert canonical == canonical_json(dict(reversed(list(payload.items()))))
    assert format_audit_timestamp(created_at) == "2026-01-02T03:04:05.123456Z"
    naive = datetime(2026, 1, 2, 3, 4, 5)
    assert format_audit_timestamp(naive) == "2026-01-02T03:04:05.000000Z"


def test_compute_audit_hash_is_deterministic_and_field_sensitive() -> None:
    created_at = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    kwargs = {
        "prev_hash": GENESIS_HASH,
        "entity_type": "journal_entry",
        "entity_id": "7",
        "action": "transfer.posted",
        "actor_id": 3,
        "payload_canonical": '{"amount":"10.0000"}',
        "created_at": created_at,
    }
    first = compute_audit_hash(**kwargs)
    assert len(first) == 64
    assert first == compute_audit_hash(**kwargs)
    assert first != compute_audit_hash(**{**kwargs, "action": "transfer.held"})
    assert first != compute_audit_hash(**{**kwargs, "actor_id": None})
    assert first != compute_audit_hash(**{**kwargs, "payload_canonical": "{}"})
    assert first != compute_audit_hash(**{**kwargs, "created_at": created_at + timedelta(seconds=1)})
    assert first != compute_audit_hash(**{**kwargs, "prev_hash": "f" * 64})
