from __future__ import annotations

from decimal import Decimal

import fakeredis
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError

from clearflow.core.database import SessionLocal
from clearflow.core.errors import ConflictError
from clearflow.core.redis import RedisCache
from clearflow.core.security import Role, hash_password
from clearflow.models.ledger import (
    Account,
    IdempotencyKey,
    JournalEntry,
    LedgerLine,
    OutboxEvent,
)
from clearflow.models.user import User
from clearflow.schemas.transfer import TransferRequest
from clearflow.services import ledger as ledger_service
from clearflow.services.audit import verify_audit_chain
from tests.conftest import TEST_PASSWORD, login_headers


def _transfer(
    client: TestClient,
    headers: dict[str, str],
    source_id: int,
    destination_id: int,
    amount: str = "125.50",
    *,
    key: str = "transfer-key-1",
    external_ref: str | None = None,
    description: str = "Integration test transfer",
):
    payload: dict[str, object] = {
        "from_account_id": source_id,
        "to_account_id": destination_id,
        "amount": amount,
        "description": description,
    }
    if external_ref is not None:
        payload["external_ref"] = external_ref
    return client.post(
        "/api/v1/transfers",
        headers={**headers, "Idempotency-Key": key},
        json=payload,
    )


def _assert_entry_balanced(session, entry_id: int) -> None:
    lines = list(session.execute(select(LedgerLine).where(LedgerLine.entry_id == entry_id)).scalars())
    assert len(lines) >= 2
    by_currency: dict[str, dict[str, Decimal]] = {}
    for line in lines:
        bucket = by_currency.setdefault(line.currency, {"debit": Decimal("0"), "credit": Decimal("0")})
        bucket[line.direction] += line.amount
    for bucket in by_currency.values():
        assert bucket["debit"] == bucket["credit"]


def test_account_api_create_list_get_and_validation(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    operator = headers["operator"]
    payload = {
        "account_code": "ACME_EUR_1",
        "owner_name": "Acme  GmbH",
        "iban": "de89 3704 0044 0532 0130 00",
        "currency": "EUR",
    }
    created = client.post("/api/v1/accounts", headers=operator, json=payload)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["account_code"] == "ACME_EUR_1"
    assert body["owner_name"] == "Acme GmbH"
    assert body["iban"] == "DE89370400440532013000"
    assert body["currency"] == "EUR"
    assert body["balance"] == "0.0000"
    assert body["status"] == "active"

    duplicate_code = client.post(
        "/api/v1/accounts",
        headers=operator,
        json={**payload, "iban": "DE44500105175407324931"},
    )
    assert duplicate_code.status_code == 409
    duplicate_iban = client.post(
        "/api/v1/accounts",
        headers=operator,
        json={**payload, "account_code": "ACME_EUR_2"},
    )
    assert duplicate_iban.status_code == 409

    for bad_payload in (
        {**payload, "account_code": "SYS_FX_CLEARING_EUR", "iban": "DE44500105175407324931"},
        {**payload, "account_code": "bad code!", "iban": "DE44500105175407324931"},
        {**payload, "account_code": "OK_CODE", "iban": "NOT-AN-IBAN"},
        {**payload, "account_code": "OK_CODE_2", "iban": "DE44500105175407324931", "currency": "GBP"},
        {**payload, "account_code": "OK_CODE_3", "iban": "DE44500105175407324931", "owner_name": " "},
    ):
        assert client.post("/api/v1/accounts", headers=operator, json=bad_payload).status_code == 422

    listed = client.get("/api/v1/accounts", headers=operator)
    assert listed.status_code == 200
    assert [account["account_code"] for account in listed.json()] == ["ACME_EUR_1"]
    fetched = client.get(f"/api/v1/accounts/{body['id']}", headers=operator)
    assert fetched.status_code == 200
    assert fetched.json() == body
    assert client.get("/api/v1/accounts/99999", headers=operator).status_code == 404
    assert client.get("/api/v1/accounts", params={"limit": 0}, headers=operator).status_code == 422

    with SessionLocal() as session:
        assert verify_audit_chain(session).valid is True
        assert session.execute(select(func.count(OutboxEvent.id))).scalar_one() == 1


def test_fx_rate_validation_list_and_update(
    client: TestClient, headers: dict[str, dict[str, str]]
) -> None:
    compliance = headers["compliance_officer"]
    assert client.get("/api/v1/fx-rates", headers=compliance).json() == []
    created = client.put(
        "/api/v1/fx-rates/EUR/USD",
        headers=compliance,
        json={"rate": "1.075", "mid_rate": "1.080", "source": "ecb-snapshot"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["rate"] == "1.07500000"
    assert created.json()["mid_rate"] == "1.08000000"
    assert created.json()["source"] == "ecb-snapshot"
    updated = client.put(
        "/api/v1/fx-rates/EUR/USD",
        headers=compliance,
        json={"rate": "1.09000000", "mid_rate": "1.09500000", "source": "manual"},
    )
    assert updated.status_code == 200
    assert updated.json()["rate"] == "1.09000000"
    listed = client.get("/api/v1/fx-rates", headers=compliance)
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["rate"] == "1.09000000"

    assert (
        client.put(
            "/api/v1/fx-rates/EUR/EUR",
            headers=compliance,
            json={"rate": "1.00000000", "mid_rate": "1.00000000"},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/v1/fx-rates/EUR/GBP",
            headers=compliance,
            json={"rate": "0.85000000", "mid_rate": "0.86000000"},
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/api/v1/fx-rates/USD/CNY",
            headers=compliance,
            json={"rate": "-1", "mid_rate": "7.2"},
        ).status_code
        == 422
    )


def test_same_currency_transfer_updates_balances_lines_outbox_and_audit(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    source = account_factory(owner="Source Company", opening="1000.00")
    destination = account_factory(owner="Destination Company", opening="100.00")
    response = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "125.50",
        key="balanced-transfer-1",
        external_ref="E2E-BALANCED-1",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "posted"
    assert body["entry_type"] == "transfer"
    assert body["amount"] == "125.5000"
    assert body["currency"] == "EUR"
    assert body["target_amount"] == "125.5000"
    assert body["target_currency"] == "EUR"
    assert body["fx_rate"] is None
    assert body["case_id"] is None
    assert response.headers.get("Idempotency-Replayed") is None

    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and destination_row is not None
        assert source_row.balance == Decimal("874.5000")
        assert destination_row.balance == Decimal("225.5000")
        entry = session.get(JournalEntry, body["entry_id"])
        assert entry is not None
        assert entry.external_ref == "E2E-BALANCED-1"
        lines = sorted(entry.lines, key=lambda line: line.id)
        assert [(line.direction, line.amount, line.currency) for line in lines] == [
            ("debit", Decimal("125.5000"), "EUR"),
            ("credit", Decimal("125.5000"), "EUR"),
        ]
        _assert_entry_balanced(session, entry.id)
        idem = session.execute(
            select(IdempotencyKey).where(IdempotencyKey.idem_key == "balanced-transfer-1")
        ).scalar_one()
        assert idem.response_status == 201
        assert idem.response_body is not None and idem.response_body["entry_id"] == body["entry_id"]
        events = list(
            session.execute(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_type == "journal_entry",
                    OutboxEvent.aggregate_id == str(entry.id),
                )
            ).scalars()
        )
        assert [event.event_type for event in events] == ["transfer.posted"]
        assert events[0].payload_json["amount"] == "125.5000"
        assert events[0].status == "pending"
        verification = verify_audit_chain(session)
        assert verification.valid is True
        assert verification.total_count >= 5

    detail = client.get(f"/api/v1/transfers/{body['entry_id']}", headers=headers["auditor"])
    assert detail.status_code == 200
    assert detail.json()["reference"] == body["reference"]
    assert len(detail.json()["lines"]) == 2
    ledger_list = client.get("/api/v1/ledger/entries", headers=headers["auditor"])
    assert ledger_list.status_code == 200
    assert any(entry["id"] == body["entry_id"] for entry in ledger_list.json())
    ledger_item = client.get(
        f"/api/v1/ledger/entries/{body['entry_id']}", headers=headers["operator"]
    )
    assert ledger_item.status_code == 200
    assert ledger_item.json()["id"] == body["entry_id"]
    assert client.get("/api/v1/transfers/99999", headers=headers["operator"]).status_code == 404


def test_idempotency_replay_conflict_and_actor_isolation(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    seeded_users: dict[str, User],
) -> None:
    source = account_factory(opening="1000.00")
    destination = account_factory(opening="0")
    first = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "10",
        key="idem-replay-1",
        external_ref="E2E-IDEM-1",
    )
    assert first.status_code == 201
    entry_id = first.json()["entry_id"]

    replay = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "10.00",
        key="idem-replay-1",
        external_ref="E2E-IDEM-1",
    )
    assert replay.status_code == 201
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.json() == first.json()

    different_amount = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "11.00",
        key="idem-replay-1",
        external_ref="E2E-IDEM-1",
    )
    assert different_amount.status_code == 409
    assert different_amount.json()["code"] == "conflict"

    with SessionLocal() as session:
        session.add(
            User(
                email="operator2@test.clearflow.local",
                password_hash=hash_password(TEST_PASSWORD),
                role=Role.OPERATOR.value,
                is_active=True,
            )
        )
        session.commit()
    other_operator = login_headers(client, "operator2@test.clearflow.local")
    cross_actor = _transfer(
        client,
        other_operator,
        source.id,
        destination.id,
        "10.00",
        key="idem-replay-1",
        external_ref="E2E-IDEM-1",
    )
    assert cross_actor.status_code == 409

    with SessionLocal() as session:
        assert session.execute(select(func.count(JournalEntry.id))).scalar_one() >= 2  # openings + transfer
        transfer_entries = list(
            session.execute(
                select(JournalEntry).where(JournalEntry.external_ref == "E2E-IDEM-1")
            ).scalars()
        )
        assert len(transfer_entries) == 1
        assert session.get(JournalEntry, entry_id) is not None
        assert (
            session.execute(
                select(func.count(IdempotencyKey.id)).where(IdempotencyKey.idem_key == "idem-replay-1")
            ).scalar_one()
            == 1
        )
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("990.0000")
        assert destination_row is not None and destination_row.balance == Decimal("10.0000")
        assert verify_audit_chain(session).valid is True


def test_redis_idempotency_fast_path_serves_cached_first_result(
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(opening="1000.00")
    destination = account_factory(opening="0")
    cache = RedisCache(
        "redis://unused:6379/0",
        client=fakeredis.FakeRedis(decode_responses=True),
    )
    request = TransferRequest(
        from_account_id=source.id,
        to_account_id=destination.id,
        amount=Decimal("10.0000"),
        description="Redis fast-path test",
        external_ref="E2E-REDIS-FASTPATH",
    )
    with SessionLocal() as session:
        actor = session.get(User, seeded_users["operator"].id)
        assert actor is not None
        first = ledger_service.execute_transfer(
            session,
            actor=actor,
            request=request,
            idem_key="redis-fast-path-key",
            cache=cache,
        )
    assert first.replayed is False
    assert cache.get_json(
        ledger_service._idempotency_cache_key(seeded_users["operator"].id, "redis-fast-path-key")
    ) is not None

    # Remove the PostgreSQL idempotency row to prove that a repeated request can be
    # answered entirely from the Redis fast path without double-posting.
    with SessionLocal() as session:
        session.execute(
            delete(IdempotencyKey).where(IdempotencyKey.idem_key == "redis-fast-path-key")
        )
        session.commit()

    with SessionLocal() as session:
        actor = session.get(User, seeded_users["operator"].id)
        assert actor is not None
        second = ledger_service.execute_transfer(
            session,
            actor=actor,
            request=request,
            idem_key="redis-fast-path-key",
            cache=cache,
        )
        assert second.replayed is True
        assert second.body == first.body
        assert second.request_status == 201
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("990.0000")
        assert destination_row is not None and destination_row.balance == Decimal("10.0000")
        assert (
            session.execute(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.external_ref == "E2E-REDIS-FASTPATH"
                )
            ).scalar_one()
            == 1
        )

    different_request = TransferRequest(
        from_account_id=source.id,
        to_account_id=destination.id,
        amount=Decimal("11.0000"),
        description="Redis fast-path test",
        external_ref="E2E-REDIS-FASTPATH",
    )
    with SessionLocal() as session:
        actor = session.get(User, seeded_users["operator"].id)
        assert actor is not None
        with pytest.raises(ConflictError, match="different request"):
            ledger_service.execute_transfer(
                session,
                actor=actor,
                request=different_request,
                idem_key="redis-fast-path-key",
                cache=cache,
            )


def test_transfer_request_validation_and_missing_idempotency_key(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(opening="100.00")
    destination = account_factory(opening="0")
    missing_key = client.post(
        "/api/v1/transfers",
        headers=headers["operator"],
        json={
            "from_account_id": source.id,
            "to_account_id": destination.id,
            "amount": "10.00",
        },
    )
    assert missing_key.status_code == 422
    bad_key = _transfer(
        client, headers["operator"], source.id, destination.id, "10.00", key="bad key!"
    )
    assert bad_key.status_code == 400
    same_account = _transfer(
        client, headers["operator"], source.id, source.id, "10.00", key="same-account"
    )
    assert same_account.status_code == 422
    too_precise = _transfer(
        client, headers["operator"], source.id, destination.id, "10.00001", key="too-precise"
    )
    assert too_precise.status_code == 422
    zero = _transfer(client, headers["operator"], source.id, destination.id, "0", key="zero")
    assert zero.status_code == 422
    negative = _transfer(client, headers["operator"], source.id, destination.id, "-5", key="neg")
    assert negative.status_code == 422
    unknown_source = _transfer(
        client, headers["operator"], 99999, destination.id, "10.00", key="unknown-source"
    )
    assert unknown_source.status_code == 404
    unknown_destination = _transfer(
        client, headers["operator"], source.id, 99999, "10.00", key="unknown-destination"
    )
    assert unknown_destination.status_code == 404
    with SessionLocal() as session:
        assert session.execute(select(func.count(IdempotencyKey.id))).scalar_one() == 0
        source_row = session.get(Account, source.id)
        assert source_row is not None and source_row.balance == Decimal("100.0000")


def test_insufficient_funds_rolls_back_idempotency_and_allows_retry(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    seeded_users: dict[str, User],
) -> None:
    source = account_factory(opening="50.00")
    destination = account_factory(opening="0")
    rejected = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "100.00",
        key="retry-after-funding",
        external_ref="E2E-RETRY",
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "conflict"
    with SessionLocal() as session:
        assert (
            session.execute(
                select(IdempotencyKey).where(IdempotencyKey.idem_key == "retry-after-funding")
            ).scalar_one_or_none()
            is None
        )
        assert (
            session.execute(
                select(func.count(JournalEntry.id)).where(JournalEntry.external_ref == "E2E-RETRY")
            ).scalar_one()
            == 0
        )
        actor = session.get(User, seeded_users["operator"].id)
        assert actor is not None
        ledger_service.fund_account_opening(
            session, actor=actor, account_id=source.id, amount=Decimal("100.00")
        )

    retried = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "100.00",
        key="retry-after-funding",
        external_ref="E2E-RETRY",
    )
    assert retried.status_code == 201, retried.text
    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("50.0000")
        assert destination_row is not None and destination_row.balance == Decimal("100.0000")


def test_frozen_accounts_and_system_accounts_are_rejected(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(opening="100.00")
    destination = account_factory(opening="0")
    with SessionLocal() as session:
        row = session.get(Account, source.id)
        assert row is not None
        row.status = "frozen"
        session.commit()
    frozen_response = _transfer(
        client, headers["operator"], source.id, destination.id, "10.00", key="frozen-source"
    )
    assert frozen_response.status_code == 409
    assert "not active" in frozen_response.json()["detail"]

    source_two = account_factory(opening="100.00")
    destination_two = account_factory(opening="0")
    with SessionLocal() as session:
        row = session.get(Account, destination_two.id)
        assert row is not None
        row.status = "closed"
        session.commit()
    closed_destination = _transfer(
        client, headers["operator"], source_two.id, destination_two.id, "10.00", key="closed-destination"
    )
    assert closed_destination.status_code == 409

    with SessionLocal() as session:
        systems = ledger_service.ensure_system_accounts(session, ["SYS_FX_CLEARING_EUR"])
        session.commit()
        system_id = systems["SYS_FX_CLEARING_EUR"].id
    system_source = _transfer(
        client, headers["operator"], system_id, destination.id, "10.00", key="system-source"
    )
    assert system_source.status_code == 422
    system_destination = _transfer(
        client, headers["operator"], source_two.id, system_id, "10.00", key="system-destination"
    )
    assert system_destination.status_code == 422


def test_cross_currency_transfer_records_fx_clearing_and_realised_pnl(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    fx_rates: None,
) -> None:
    source = account_factory(owner="Euro Seller", currency="EUR", opening="1000.00")
    destination = account_factory(owner="Dollar Buyer", currency="USD", opening="200.00")
    response = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "100.00",
        key="fx-transfer-1",
        external_ref="E2E-FX-1",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "posted"
    assert body["entry_type"] == "fx_transfer"
    assert body["amount"] == "100.0000"
    assert body["currency"] == "EUR"
    assert body["target_amount"] == "107.5000"
    assert body["target_currency"] == "USD"
    assert body["fx_rate"] == "1.07500000"
    assert body["fx_mid_rate"] == "1.08000000"

    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("900.0000")
        assert destination_row is not None and destination_row.balance == Decimal("307.5000")
        expected_balances = {
            "SYS_FX_CLEARING_EUR": Decimal("100.0000"),
            "SYS_FX_CLEARING_USD": Decimal("-108.0000"),
            "SYS_FX_PNL_USD": Decimal("0.5000"),
        }
        for code, expected in expected_balances.items():
            system_account = session.execute(
                select(Account).where(Account.account_code == code)
            ).scalar_one()
            assert system_account.balance == expected
        entry = session.get(JournalEntry, body["entry_id"])
        assert entry is not None
        assert len(entry.lines) == 5
        _assert_entry_balanced(session, entry.id)
        usd_lines = [line for line in entry.lines if line.currency == "USD"]
        assert {(line.direction, line.amount) for line in usd_lines} == {
            ("debit", Decimal("108.0000")),
            ("credit", Decimal("107.5000")),
            ("credit", Decimal("0.5000")),
        }
        assert verify_audit_chain(session).valid is True


def test_inverse_fx_rate_records_negative_realised_pnl(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    fx_rates: None,
) -> None:
    source = account_factory(owner="Dollar Seller", currency="USD", opening="1000.00")
    destination = account_factory(owner="Euro Buyer", currency="EUR", opening="0")
    response = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "100.00",
        key="fx-inverse-1",
        external_ref="E2E-FX-INV-1",
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["target_amount"] == "93.0233"
    assert body["fx_rate"] == "0.93023256"
    assert body["fx_mid_rate"] == "0.92592593"
    with SessionLocal() as session:
        destination_row = session.get(Account, destination.id)
        assert destination_row is not None and destination_row.balance == Decimal("93.0233")
        pnl = session.execute(select(Account).where(Account.account_code == "SYS_FX_PNL_EUR")).scalar_one()
        assert pnl.balance == Decimal("-0.4307")
        _assert_entry_balanced(session, body["entry_id"])


def test_cross_currency_without_rate_fails_atomically(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(currency="EUR", opening="1000.00")
    destination = account_factory(currency="CNY", opening="0")
    response = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "100.00",
        key="fx-no-rate",
        external_ref="E2E-NO-RATE",
    )
    assert response.status_code == 422
    assert "No FX rate" in response.json()["detail"]
    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("1000.0000")
        assert destination_row is not None and destination_row.balance == Decimal("0.0000")
        assert (
            session.execute(
                select(func.count(IdempotencyKey.id)).where(IdempotencyKey.idem_key == "fx-no-rate")
            ).scalar_one()
            == 0
        )


def test_transfer_reversal_is_append_only_idempotent_and_reverses_balances(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(opening="1000.00")
    destination = account_factory(opening="100.00")
    transfer = _transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "200.00",
        key="reverse-original",
    )
    original_id = transfer.json()["entry_id"]
    reverse_payload = {"reason": "Duplicate settlement identified by reconciliation"}
    reverse = client.post(
        f"/api/v1/transfers/{original_id}/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-key-1"},
        json=reverse_payload,
    )
    assert reverse.status_code == 201, reverse.text
    reversal = reverse.json()
    assert reversal["entry_type"] == "reversal"
    assert reversal["status"] == "posted"
    assert reversal["reversal_of_id"] == original_id
    assert reversal["description"].startswith("Reversal of")

    replay = client.post(
        f"/api/v1/transfers/{original_id}/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-key-1"},
        json=reverse_payload,
    )
    assert replay.status_code == 201
    assert replay.headers.get("Idempotency-Replayed") == "true"
    assert replay.json() == reversal

    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("1000.0000")
        assert destination_row is not None and destination_row.balance == Decimal("100.0000")
        original = session.get(JournalEntry, original_id)
        reversal_entry = session.get(JournalEntry, reversal["entry_id"])
        assert original is not None and original.status == "reversed"
        assert reversal_entry is not None and reversal_entry.status == "posted"
        assert original.external_ref is None
        _assert_entry_balanced(session, reversal["entry_id"])
        assert [(line.direction, line.amount) for line in original.lines] == [
            ("debit", Decimal("200.0000")),
            ("credit", Decimal("200.0000")),
        ]
        assert sorted((line.direction, line.amount) for line in reversal_entry.lines) == [
            ("credit", Decimal("200.0000")),
            ("debit", Decimal("200.0000")),
        ]
        assert verify_audit_chain(session).valid is True

    second_reverse = client.post(
        f"/api/v1/transfers/{original_id}/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-key-2"},
        json={"reason": "Attempt to reverse the same entry twice"},
    )
    assert second_reverse.status_code == 409
    reverse_a_reversal = client.post(
        f"/api/v1/transfers/{reversal['entry_id']}/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-key-3"},
        json={"reason": "Attempt to reverse a reversal entry"},
    )
    assert reverse_a_reversal.status_code == 422
    missing = client.post(
        "/api/v1/transfers/99999/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-key-4"},
        json={"reason": "Missing original entry"},
    )
    assert missing.status_code == 404


def test_reversal_fails_when_recipient_has_spent_the_funds(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(opening="1000.00")
    destination = account_factory(opening="0")
    third = account_factory(opening="0")
    transfer = _transfer(
        client, headers["operator"], source.id, destination.id, "200.00", key="reverse-spent-1"
    )
    original_id = transfer.json()["entry_id"]
    spent = _transfer(
        client, headers["operator"], destination.id, third.id, "200.00", key="reverse-spent-2"
    )
    assert spent.status_code == 201
    blocked = client.post(
        f"/api/v1/transfers/{original_id}/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-spent-3"},
        json={"reason": "Counterparty already spent the received funds"},
    )
    assert blocked.status_code == 409
    with SessionLocal() as session:
        destination_row = session.get(Account, destination.id)
        assert destination_row is not None and destination_row.balance == Decimal("0.0000")
        assert (
            session.execute(
                select(func.count(IdempotencyKey.id)).where(IdempotencyKey.idem_key == "reverse-spent-3")
            ).scalar_one()
            == 0
        )


def test_ledger_lines_are_append_only_at_database_level(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(opening="100.00")
    destination = account_factory(opening="0")
    response = _transfer(
        client, headers["operator"], source.id, destination.id, "10.00", key="append-only-1"
    )
    assert response.status_code == 201
    with SessionLocal() as session:
        line = session.execute(
            select(LedgerLine).where(LedgerLine.entry_id == response.json()["entry_id"]).limit(1)
        ).scalar_one()
        line_id = line.id
        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(text("UPDATE ledger_lines SET amount = 1 WHERE id = :id"), {"id": line_id})
            session.commit()
        session.rollback()
        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(text("DELETE FROM ledger_lines WHERE id = :id"), {"id": line_id})
            session.commit()
        session.rollback()
        line_after = session.get(LedgerLine, line_id)
        assert line_after is not None and line_after.amount == Decimal("10.0000")
