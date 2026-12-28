from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select

from clearflow.core.database import SessionLocal
from clearflow.core.security import Role, create_access_token, hash_password, verify_password
from clearflow.models.audit import AuditLog
from clearflow.models.enums import UserRole
from clearflow.models.user import User
from clearflow.services.audit import verify_audit_chain
from tests.conftest import TEST_PASSWORD, login_headers


def test_health_and_root_are_public(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["redis"] == "degraded"
    root = client.get("/")
    assert root.status_code == 200
    assert root.json()["health"] == "/health"
    assert root.json()["docs"] == "/docs"


def test_register_login_me_and_audit(client: TestClient) -> None:
    email = "new.operator@example.com"
    password = "LongPassword1!"
    register = client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert register.status_code == 201, register.text
    user = register.json()
    assert user["email"] == email
    assert user["role"] == "operator"
    assert user["is_active"] is True
    assert "password" not in user

    with SessionLocal() as session:
        stored = session.get(User, user["id"])
        assert stored is not None
        assert stored.password_hash != password
        assert verify_password(password, stored.password_hash)
        actions = list(session.execute(select(AuditLog.action)).scalars())
        assert "auth.user.registered" in actions
        assert verify_audit_chain(session).valid is True

    login = client.post(
        "/api/v1/auth/login",
        data={"username": " NEW.OPERATOR@example.com ", "password": password},
    )
    assert login.status_code == 200, login.text
    tokens = login.json()
    assert tokens["token_type"] == "bearer"
    assert tokens["expires_in"] > 0
    assert tokens["user"]["id"] == user["id"]
    me = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["email"] == email
    assert me.json()["role"] == "operator"


def test_register_validation_and_duplicate_email(client: TestClient) -> None:
    payload = {"email": "duplicate@example.com", "password": "LongPassword1!"}
    assert client.post("/api/v1/auth/register", json=payload).status_code == 201
    duplicate = client.post(
        "/api/v1/auth/register",
        json={"email": "DUPLICATE@example.com", "password": "AnotherPassword1!"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "conflict"

    assert (
        client.post(
            "/api/v1/auth/register", json={"email": "not-an-email", "password": "LongPassword1!"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/auth/register", json={"email": "short@example.com", "password": "short"}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/auth/register",
            json={"email": "long@example.com", "password": "x" * 73},
        ).status_code
        == 422
    )
    # The endpoint always provisions self-registered users as operators, never with a supplied role.
    privileged = client.post(
        "/api/v1/auth/register",
        json={
            "email": "would-be-admin@example.com",
            "password": "LongPassword1!",
            "role": "compliance_officer",
        },
    )
    assert privileged.status_code == 201
    assert privileged.json()["role"] == "operator"


def test_login_failures_and_invalid_tokens(client: TestClient) -> None:
    with SessionLocal() as session:
        session.add(
            User(
                email="active@example.com",
                password_hash=hash_password(TEST_PASSWORD),
                role=UserRole.OPERATOR.value,
                is_active=True,
            )
        )
        session.add(
            User(
                email="inactive@example.com",
                password_hash=hash_password(TEST_PASSWORD),
                role=UserRole.OPERATOR.value,
                is_active=False,
            )
        )
        session.commit()
        inactive = session.execute(select(User).where(User.email == "inactive@example.com")).scalar_one()
        inactive_id = inactive.id

    wrong_password = client.post(
        "/api/v1/auth/login",
        data={"username": "active@example.com", "password": "WrongPassword1!"},
    )
    assert wrong_password.status_code == 401
    unknown = client.post(
        "/api/v1/auth/login",
        data={"username": "nobody@example.com", "password": TEST_PASSWORD},
    )
    assert unknown.status_code == 401
    inactive_login = client.post(
        "/api/v1/auth/login",
        data={"username": "inactive@example.com", "password": TEST_PASSWORD},
    )
    assert inactive_login.status_code == 401

    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.get("/api/v1/auth/me", headers={"Authorization": "Bearer garbage"}).status_code == 401
    inactive_token = create_access_token(inactive_id, Role.OPERATOR)
    assert (
        client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {inactive_token}"}).status_code
        == 401
    )
    assert (
        client.get("/api/v1/auth/me", headers={"Authorization": "Basic abc"}).status_code == 401
    )


def test_rbac_isolation_across_sensitive_endpoints(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    operator = headers["operator"]
    analyst = headers["analyst"]
    compliance = headers["compliance_officer"]
    auditor = headers["auditor"]

    account_payload = {
        "account_code": "RBAC_ACCOUNT",
        "owner_name": "RBAC Test Company",
        "iban": "DE00500105175407324931",
        "currency": "EUR",
    }
    for role_header in (analyst, compliance, auditor):
        assert client.post("/api/v1/accounts", headers=role_header, json=account_payload).status_code == 403
    created = client.post("/api/v1/accounts", headers=operator, json=account_payload)
    assert created.status_code == 201, created.text
    account_id = created.json()["id"]
    assert client.get("/api/v1/accounts", headers=auditor).status_code == 200
    assert client.get("/api/v1/accounts").status_code == 401

    transfer_payload = {
        "from_account_id": account_id,
        "to_account_id": account_id + 999,
        "amount": "10.00",
        "description": "rbac probe",
    }
    for role_name in ("analyst", "compliance_officer", "auditor"):
        response = client.post(
            "/api/v1/transfers",
            headers={**headers[role_name], "Idempotency-Key": f"rbac-{role_name}"},
            json=transfer_payload,
        )
        assert response.status_code == 403, response.text
    assert (
        client.post("/api/v1/transfers", headers=operator, json=transfer_payload).status_code == 422
    )

    bad_xml = {"file": ("bad.xml", b"<not-camt/>", "application/xml")}
    for role_name in ("operator", "auditor"):
        assert (
            client.post(
                "/api/v1/reconciliation/upload", headers=headers[role_name], files=bad_xml
            ).status_code
            == 403
        )
    for role_name in ("analyst", "compliance_officer"):
        assert (
            client.post(
                "/api/v1/reconciliation/upload", headers=headers[role_name], files=bad_xml
            ).status_code
            == 422
        )

    for role_name in ("operator", "analyst", "auditor"):
        assert (
            client.post(
                "/api/v1/aml/cases/1/decision",
                headers=headers[role_name],
                json={"decision": "approve", "note": "Not allowed for this role."},
            ).status_code
            == 403
        )
    assert (
        client.post(
            "/api/v1/aml/cases/1/decision",
            headers=compliance,
            json={"decision": "approve", "note": "Case does not exist here."},
        ).status_code
        == 404
    )
    for role_name in ("operator", "auditor"):
        assert (
            client.post(
                "/api/v1/aml/cases/1/opinions",
                headers=headers[role_name],
                json={"note": "Not allowed to add an opinion."},
            ).status_code
            == 403
        )
    assert (
        client.post(
            "/api/v1/aml/cases/1/opinions",
            headers=analyst,
            json={"note": "Analyst has permission but case is missing."},
        ).status_code
        == 404
    )

    for role_name in ("operator", "analyst"):
        assert client.get("/api/v1/audit/verify", headers=headers[role_name]).status_code == 403
    for role_name in ("compliance_officer", "auditor"):
        verify = client.get("/api/v1/audit/verify", headers=headers[role_name])
        assert verify.status_code == 200
        assert verify.json()["valid"] is True
        assert verify.json()["total_count"] >= 1
    for role_name in ("operator", "analyst"):
        assert client.get("/api/v1/audit/logs", headers=headers[role_name]).status_code == 403
    assert client.get("/api/v1/audit/logs", headers=auditor).status_code == 200

    fx_payload = {"rate": "1.10000000", "mid_rate": "1.10500000", "source": "rbac-test"}
    for role_name in ("operator", "analyst", "auditor"):
        assert (
            client.put(
                "/api/v1/fx-rates/EUR/USD", headers=headers[role_name], json=fx_payload
            ).status_code
            == 403
        )
    assert (
        client.put("/api/v1/fx-rates/EUR/USD", headers=compliance, json=fx_payload).status_code == 200
    )
    assert client.get("/api/v1/fx-rates", headers=auditor).status_code == 200

    for role_name in ("operator", "auditor"):
        assert (
            client.post(
                "/api/v1/copilot/investigate/aml/1", headers=headers[role_name]
            ).status_code
            == 403
        )
    for role_name in ("analyst", "compliance_officer"):
        assert (
            client.post(
                "/api/v1/copilot/investigate/aml/1", headers=headers[role_name]
            ).status_code
            == 404
        )
    assert client.get("/api/v1/copilot/investigations", headers=auditor).status_code == 200
    assert client.get("/api/v1/copilot/investigations", headers=operator).status_code == 403


def test_seeded_login_returns_each_role(
    client: TestClient, seeded_users: dict[str, User]
) -> None:
    for role_value, user in seeded_users.items():
        headers = login_headers(client, user.email, TEST_PASSWORD)
        me = client.get("/api/v1/auth/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["role"] == role_value
