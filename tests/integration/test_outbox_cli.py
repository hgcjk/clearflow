from __future__ import annotations

import fakeredis
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from clearflow import cli
from clearflow.core.database import SessionLocal
from clearflow.core.redis import RedisCache
from clearflow.core.security import Role
from clearflow.models.ledger import FXRate, JournalEntry, OutboxEvent
from clearflow.models.user import User
from clearflow.services import outbox as outbox_service
from clearflow.services.audit import verify_audit_chain
from tests.conftest import login_headers


def _fake_redis_cache() -> RedisCache:
    return RedisCache(
        "redis://unused:6379/0",
        client=fakeredis.FakeRedis(decode_responses=True),
    )


def test_outbox_dispatcher_publishes_committed_events_to_redis_stream(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    created = client.post(
        "/api/v1/accounts",
        headers=headers["operator"],
        json={
            "account_code": "OUTBOX_ACC",
            "owner_name": "Outbox Company",
            "iban": "DE00500105175407324931",
            "currency": "EUR",
        },
    )
    assert created.status_code == 201
    cache = _fake_redis_cache()
    with SessionLocal() as session:
        pending = session.execute(select(OutboxEvent).where(OutboxEvent.status == "pending")).scalars().all()
        assert len(pending) == 1
        publisher = outbox_service.make_redis_publisher(cache, "clearflow:test-outbox")
        result = outbox_service.dispatch_pending_events(session, publisher=publisher, limit=100)
        session.commit()
        assert result.scanned == 1
        assert result.published == 1
        assert result.failed == 0
        event = session.execute(select(OutboxEvent)).scalar_one()
        assert event.status == "published"
        assert event.attempts == 1
        assert event.published_at is not None
        assert event.last_error is None
    entries = cache._client.xrange("clearflow:test-outbox")
    assert len(entries) == 1
    assert entries[0][1]["event_type"] == "account.created"
    assert entries[0][1]["payload"]

    with SessionLocal() as session:
        second = outbox_service.dispatch_pending_events(
            session,
            publisher=outbox_service.make_redis_publisher(cache, "clearflow:test-outbox"),
        )
        session.commit()
        assert second.scanned == 0
        assert verify_audit_chain(session).valid is True


def test_outbox_dispatcher_retries_failures_then_marks_failed() -> None:
    with SessionLocal() as session:
        outbox_service.enqueue_event(
            session,
            aggregate_type="test",
            aggregate_id="1",
            event_type="test.failure",
            payload={"value": "x"},
        )
        session.commit()

    def broken_publisher(_envelope: dict[str, object]) -> bool:
        raise RuntimeError("broker unavailable")

    for attempt in range(1, outbox_service.MAX_OUTBOX_ATTEMPTS + 1):
        with SessionLocal() as session:
            result = outbox_service.dispatch_pending_events(
                session, publisher=broken_publisher, limit=10
            )
            session.commit()
            event = session.execute(select(OutboxEvent)).scalar_one()
            assert result.scanned == 1
            assert result.failed == 1
            assert result.published == 0
            assert event.attempts == attempt
            assert event.last_error is not None and "broker unavailable" in event.last_error
            expected_status = "failed" if attempt == outbox_service.MAX_OUTBOX_ATTEMPTS else "pending"
            assert event.status == expected_status
            if attempt < outbox_service.MAX_OUTBOX_ATTEMPTS:
                assert event.published_at is None


def test_outbox_dispatcher_treats_false_publisher_result_as_failure() -> None:
    with SessionLocal() as session:
        outbox_service.enqueue_event(
            session,
            aggregate_type="test",
            aggregate_id="2",
            event_type="test.false",
            payload={"value": "y"},
        )
        session.commit()
    with SessionLocal() as session:
        result = outbox_service.dispatch_pending_events(
            session, publisher=lambda _envelope: False
        )
        session.commit()
        assert result.failed == 1
        event = session.execute(select(OutboxEvent)).scalar_one()
        assert event.status == "pending"
        assert event.last_error == "publisher returned false"


def test_cli_create_user_and_verify_audit(
    client: TestClient, capsys
) -> None:
    exit_code = cli.main(
        [
            "create-user",
            "--email",
            "cli.user@example.com",
            "--role",
            "analyst",
            "--password",
            "CliPassword123!",
        ]
    )
    assert exit_code == 0
    output = capsys.readouterr().out
    assert "Created analyst user cli.user@example.com" in output
    analyst_headers = login_headers(client, "cli.user@example.com", "CliPassword123!")
    me = client.get("/api/v1/auth/me", headers=analyst_headers)
    assert me.status_code == 200 and me.json()["role"] == Role.ANALYST.value

    duplicate = cli.main(
        [
            "create-user",
            "--email",
            "cli.user@example.com",
            "--role",
            "analyst",
            "--password",
            "CliPassword123!",
        ]
    )
    assert duplicate == 1
    assert "already exists" in capsys.readouterr().err

    verify = cli.main(["verify-audit"])
    assert verify == 0
    assert "valid=True" in capsys.readouterr().out

    with SessionLocal() as session:
        session.execute(text("UPDATE audit_logs SET payload_json = '{}'::jsonb"))
        session.commit()
    tampered = cli.main(["verify-audit"])
    assert tampered == 1
    assert "valid=False" in capsys.readouterr().out


def test_cli_seed_demo_is_idempotent_and_clean_statement_reconciles(
    client: TestClient, capsys
) -> None:
    assert cli.main(["seed-demo"]) == 0
    first_output = capsys.readouterr().out
    assert "ClearFlow demo seed completed." in first_output
    assert "demo@clearflow.dev" not in first_output
    assert "operator@clearflow.dev" in first_output

    with SessionLocal() as session:
        assert len(list(session.execute(select(User)).scalars())) == 4
        assert len(list(session.execute(select(FXRate)).scalars())) == 6
        assert session.execute(select(FXRate)).first() is not None

    assert cli.main(["seed-demo"]) == 0
    capsys.readouterr()
    with SessionLocal() as session:
        assert len(list(session.execute(select(User)).scalars())) == 4
        clean_refs = list(
            session.execute(
                select(JournalEntry).where(
                    JournalEntry.external_ref.in_(["E2E-CLEAN-0001", "E2E-CLEAN-0002"])
                )
            ).scalars()
        )
        assert len(clean_refs) == 2
        assert verify_audit_chain(session).valid is True

    analyst_headers = login_headers(client, "analyst@clearflow.dev", "ClearFlow-Demo-2026!")
    with open("samples/camt053_clean.xml", "rb") as handle:
        upload = client.post(
            "/api/v1/reconciliation/upload",
            headers=analyst_headers,
            files={"file": ("camt053_clean.xml", handle, "application/xml")},
        )
    assert upload.status_code == 201, upload.text
    assert upload.json()["matched_count"] == 2
    assert upload.json()["discrepancy_count"] == 0


def test_cli_dispatch_outbox_reports_disabled_redis(capsys) -> None:
    exit_code = cli.main(["dispatch-outbox"])
    assert exit_code == 1
    assert "Redis is unavailable" in capsys.readouterr().err
