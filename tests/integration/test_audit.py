from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select, text

from clearflow.core.database import SessionLocal
from clearflow.models.audit import AuditLog
from clearflow.services.audit import GENESIS_HASH


def _create_accounts(client: TestClient, headers: dict[str, str], count: int) -> list[int]:
    account_ids: list[int] = []
    for index in range(1, count + 1):
        response = client.post(
            "/api/v1/accounts",
            headers=headers,
            json={
                "account_code": f"AUDIT_ACC_{index}",
                "owner_name": f"Audit Company {index}",
                "iban": f"DE00{index:018d}",
                "currency": "EUR",
            },
        )
        assert response.status_code == 201, response.text
        account_ids.append(response.json()["id"])
    return account_ids


def _logs() -> list[AuditLog]:
    with SessionLocal() as session:
        return list(session.execute(select(AuditLog).order_by(AuditLog.seq_no.asc())).scalars())


def test_empty_audit_chain_is_valid(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    response = client.get("/api/v1/audit/verify", headers=headers["auditor"])
    assert response.status_code == 200
    assert response.json() == {
        "valid": True,
        "checked_count": 0,
        "total_count": 0,
        "first_invalid_audit_id": None,
        "first_invalid_seq_no": None,
        "reason": None,
    }
    assert client.get("/api/v1/audit/logs", headers=headers["auditor"]).json() == []


def test_ten_audit_events_form_a_valid_hash_chain(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    _create_accounts(client, headers["operator"], 10)
    logs = _logs()
    assert len(logs) == 10
    assert [log.seq_no for log in logs] == list(range(1, 11))
    assert logs[0].prev_hash == GENESIS_HASH
    assert {log.action for log in logs} == {"account.created"}
    for previous, current in zip(logs, logs[1:], strict=False):
        assert current.prev_hash == previous.curr_hash
        assert current.curr_hash != previous.curr_hash
        assert len(current.curr_hash) == 64

    verify = client.get("/api/v1/audit/verify", headers=headers["auditor"])
    assert verify.status_code == 200
    assert verify.json()["valid"] is True
    assert verify.json()["checked_count"] == verify.json()["total_count"] == 10

    listed = client.get(
        "/api/v1/audit/logs", params={"limit": 3}, headers=headers["auditor"]
    )
    assert listed.status_code == 200
    assert [entry["seq_no"] for entry in listed.json()] == [10, 9, 8]
    assert set(listed.json()[0]) >= {"id", "seq_no", "prev_hash", "curr_hash", "payload_json"}
    assert client.get(
        "/api/v1/audit/logs", params={"limit": 0}, headers=headers["auditor"]
    ).status_code == 422


def test_direct_sql_payload_tampering_is_detected_at_exact_audit_id(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    _create_accounts(client, headers["operator"], 6)
    logs = _logs()
    target = logs[3]
    assert target.seq_no == 4
    with SessionLocal() as session:
        session.execute(
            text(
                "UPDATE audit_logs "
                "SET payload_json = jsonb_set(payload_json, '{tampered}', 'true'::jsonb, true) "
                "WHERE id = :audit_id"
            ),
            {"audit_id": target.id},
        )
        session.commit()

    response = client.get("/api/v1/audit/verify", headers=headers["auditor"])
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["first_invalid_audit_id"] == target.id
    assert body["first_invalid_seq_no"] == 4
    assert body["checked_count"] == 3
    assert body["total_count"] == 6
    assert "hash" in body["reason"]


def test_direct_sql_created_at_tampering_is_detected_at_exact_audit_id(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    _create_accounts(client, headers["operator"], 4)
    logs = _logs()
    target = logs[2]
    with SessionLocal() as session:
        session.execute(
            text("UPDATE audit_logs SET created_at = created_at + interval '1 second' WHERE id = :audit_id"),
            {"audit_id": target.id},
        )
        session.commit()
    body = client.get("/api/v1/audit/verify", headers=headers["auditor"]).json()
    assert body["valid"] is False
    assert body["first_invalid_audit_id"] == target.id
    assert body["first_invalid_seq_no"] == target.seq_no
    assert "hash" in body["reason"]


def test_deleting_an_audit_row_breaks_sequence_and_is_reported(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    _create_accounts(client, headers["operator"], 4)
    logs = _logs()
    deleted = logs[1]
    next_log = logs[2]
    with SessionLocal() as session:
        session.execute(text("DELETE FROM audit_logs WHERE id = :audit_id"), {"audit_id": deleted.id})
        session.commit()
    body = client.get("/api/v1/audit/verify", headers=headers["auditor"]).json()
    assert body["valid"] is False
    assert body["first_invalid_audit_id"] == next_log.id
    assert body["first_invalid_seq_no"] == next_log.seq_no
    assert body["checked_count"] == 1
    assert body["total_count"] == 3
    assert "sequence gap" in body["reason"]


def test_audit_payload_does_not_expose_passwords_or_tokens(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    _create_accounts(client, headers["operator"], 1)
    logs = client.get("/api/v1/audit/logs", headers=headers["auditor"]).json()
    serialized = str(logs).lower()
    assert "password" not in serialized
    assert "bearer " not in serialized
    assert "access_token" not in serialized
