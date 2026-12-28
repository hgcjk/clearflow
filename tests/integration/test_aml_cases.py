from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from clearflow.core.database import SessionLocal
from clearflow.core.errors import ForbiddenError
from clearflow.core.security import Role, hash_password
from clearflow.models.aml import AmlCase
from clearflow.models.audit import AuditLog
from clearflow.models.enums import AmlDecision
from clearflow.models.ledger import Account, JournalEntry, OutboxEvent
from clearflow.models.user import User
from clearflow.services import aml as aml_service
from clearflow.services.audit import verify_audit_chain
from tests.conftest import TEST_PASSWORD, login_headers


def _post_transfer(
    client: TestClient,
    headers: dict[str, str],
    source_id: int,
    destination_id: int,
    amount: str,
    key: str,
    external_ref: str | None = None,
):
    payload: dict[str, object] = {
        "from_account_id": source_id,
        "to_account_id": destination_id,
        "amount": amount,
        "description": f"AML integration test {amount}",
    }
    if external_ref is not None:
        payload["external_ref"] = external_ref
    return client.post(
        "/api/v1/transfers",
        headers={**headers, "Idempotency-Key": key},
        json=payload,
    )


def _balance(account_id: int) -> Decimal:
    with SessionLocal() as session:
        account = session.get(Account, account_id)
        assert account is not None
        return account.balance


def _system_balance(code: str) -> Decimal:
    with SessionLocal() as session:
        account = session.execute(select(Account).where(Account.account_code == code)).scalar_one()
        return account.balance


def test_high_value_transfer_is_held_then_approved_by_four_eyes(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(opening="50000.00")
    destination = account_factory(opening="100.00")
    response = _post_transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "12000.00",
        "high-value-1",
        external_ref="E2E-HIGH-VALUE-1",
    )
    assert response.status_code == 201, response.text
    held = response.json()
    assert held["status"] == "pending_compliance"
    assert held["entry_type"] == "transfer"
    case_id = held["case_id"]
    assert isinstance(case_id, int)
    assert held["case_status"] == "open"

    assert _balance(source.id) == Decimal("38000.0000")
    assert _balance(destination.id) == Decimal("100.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("12000.0000")

    with SessionLocal() as session:
        entry = session.get(JournalEntry, held["entry_id"])
        assert entry is not None
        assert entry.status == "pending_compliance"
        assert entry.external_ref == "E2E-HIGH-VALUE-1"
        assert [(line.direction, line.amount) for line in entry.lines] == [
            ("debit", Decimal("12000.0000")),
            ("credit", Decimal("12000.0000")),
        ]
        case = session.get(AmlCase, case_id)
        assert case is not None
        assert case.created_by == seeded_users["operator"].id
        assert case.reviewed_by is None
        assert case.risk_score == 40
        assert case.status == "open"
        assert [rule["rule"] for rule in case.rule_triggered] == ["high_value"]
        event_types = set(
            session.execute(
                select(OutboxEvent.event_type).where(OutboxEvent.aggregate_id.in_([str(case.id), str(entry.id)]))
            ).scalars()
        )
        assert {"transfer.pending_compliance", "aml.case.opened"}.issubset(event_types)

    own_case = client.get(f"/api/v1/aml/cases/{case_id}", headers=headers["operator"])
    assert own_case.status_code == 200
    assert own_case.json()["status"] == "open"
    assert own_case.json()["entry_status"] == "pending_compliance"
    assert own_case.json()["amount"] == "12000.0000"
    assert own_case.json()["currency"] == "EUR"

    # RBAC blocks the operator at the API boundary.
    assert (
        client.post(
            f"/api/v1/aml/cases/{case_id}/decision",
            headers=headers["operator"],
            json={"decision": "approve", "note": "Operator must never approve their own case."},
        ).status_code
        == 403
    )

    # The service layer independently enforces four-eyes even if RBAC is bypassed.
    with SessionLocal() as session:
        actor = session.get(User, seeded_users["operator"].id)
        assert actor is not None
        with pytest.raises(ForbiddenError, match="Four-eyes"):
            aml_service.decide_case(
                session,
                actor=actor,
                case_id=case_id,
                decision=AmlDecision.APPROVE,
                note="Direct service call attempts self-approval.",
            )
        case = session.get(AmlCase, case_id)
        assert case is not None and case.status == "open" and case.reviewed_by is None

    opinion = client.post(
        f"/api/v1/aml/cases/{case_id}/opinions",
        headers=headers["analyst"],
        json={"note": "Source-of-funds documents reviewed; escalation to MLRO recommended."},
    )
    assert opinion.status_code == 200, opinion.text
    assert opinion.json()["status"] == "under_review"
    assert len(opinion.json()["notes"]) == 1
    assert opinion.json()["notes"][0]["author_id"] == seeded_users["analyst"].id

    decision = client.post(
        f"/api/v1/aml/cases/{case_id}/decision",
        headers=headers["compliance_officer"],
        json={
            "decision": "approve",
            "note": "MLRO confirmed the source of funds; release to the beneficiary.",
        },
    )
    assert decision.status_code == 200, decision.text
    decided = decision.json()
    assert decided["status"] == "approved"
    assert decided["decision"] == "approve"
    assert decided["reviewed_by"] == seeded_users["compliance_officer"].id
    assert decided["created_by"] == seeded_users["operator"].id
    assert decided["entry_status"] == "released"
    settlement_id = decided["settlement_entry_id"]
    assert isinstance(settlement_id, int)
    assert decided["reviewed_at"] is not None

    assert _balance(source.id) == Decimal("38000.0000")
    assert _balance(destination.id) == Decimal("12100.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("0.0000")
    with SessionLocal() as session:
        hold = session.get(JournalEntry, held["entry_id"])
        settlement = session.get(JournalEntry, settlement_id)
        assert hold is not None and hold.status == "released"
        assert settlement is not None and settlement.status == "posted"
        assert settlement.entry_type == "settlement"
        assert settlement.original_entry_id == hold.id
        assert settlement.external_ref == "E2E-HIGH-VALUE-1"
        assert [(line.direction, line.amount) for line in settlement.lines] == [
            ("debit", Decimal("12000.0000")),
            ("credit", Decimal("12000.0000")),
        ]
        verification = verify_audit_chain(session)
        assert verification.valid is True
        actions = set(session.execute(select(AuditLog.action)).scalars())
        assert {
            "transfer.pending_compliance",
            "aml.case.opened",
            "aml.opinion.added",
            "aml.case.approved",
        }.issubset(actions)

    assert (
        client.post(
            f"/api/v1/aml/cases/{case_id}/decision",
            headers=headers["compliance_officer"],
            json={"decision": "reject", "note": "A final case cannot be decided twice."},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/v1/aml/cases/{case_id}/opinions",
            headers=headers["analyst"],
            json={"note": "A final case cannot receive further investigation notes."},
        ).status_code
        == 409
    )
    counts = client.get("/api/v1/aml/cases/counts", headers=headers["compliance_officer"])
    assert counts.status_code == 200
    assert counts.json() == {"open": 0, "under_review": 0, "approved": 1, "rejected": 0}


def test_high_value_rejection_refunds_source_with_reversal_entry(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(opening="50000.00")
    destination = account_factory(opening="100.00")
    response = _post_transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "15000.00",
        "high-value-reject-1",
        external_ref="E2E-HIGH-VALUE-REJECT",
    )
    assert response.status_code == 201
    held = response.json()
    case_id = held["case_id"]
    assert _balance(source.id) == Decimal("35000.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("15000.0000")

    decision = client.post(
        f"/api/v1/aml/cases/{case_id}/decision",
        headers=headers["compliance_officer"],
        json={"decision": "reject", "note": "Source of funds could not be substantiated."},
    )
    assert decision.status_code == 200, decision.text
    decided = decision.json()
    assert decided["status"] == "rejected"
    assert decided["decision"] == "reject"
    assert decided["settlement_entry_id"] is None
    assert decided["reviewed_by"] == seeded_users["compliance_officer"].id
    assert decided["entry_status"] == "rejected"

    assert _balance(source.id) == Decimal("50000.0000")
    assert _balance(destination.id) == Decimal("100.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("0.0000")
    with SessionLocal() as session:
        hold = session.get(JournalEntry, held["entry_id"])
        assert hold is not None and hold.status == "rejected"
        refund = session.execute(
            select(JournalEntry).where(
                JournalEntry.reversal_of_id == hold.id,
                JournalEntry.entry_type == "reversal",
            )
        ).scalar_one()
        assert refund.status == "posted"
        assert refund.external_ref is None
        assert refund.original_entry_id == hold.id
        lines = sorted(refund.lines, key=lambda line: line.id)
        assert [(line.direction, line.amount) for line in lines] == [
            ("debit", Decimal("15000.0000")),
            ("credit", Decimal("15000.0000")),
        ]
        assert verify_audit_chain(session).valid is True
        events = set(session.execute(select(OutboxEvent.event_type)).scalars())
        assert "aml.case.rejected" in events

    retry_decision = client.post(
        f"/api/v1/aml/cases/{case_id}/decision",
        headers=headers["compliance_officer"],
        json={"decision": "approve", "note": "Attempted decision after final rejection."},
    )
    assert retry_decision.status_code == 409
    reject_again = client.post(
        f"/api/v1/transfers/{held['entry_id']}/reverse",
        headers={**headers["operator"], "Idempotency-Key": "reverse-held-case"},
        json={"reason": "A held entry must be resolved through AML decision."},
    )
    assert reject_again.status_code == 409


def test_structuring_smurfing_holds_third_qualifying_transfer(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    source = account_factory(opening="100000.00")
    destination = account_factory(opening="0")
    first = _post_transfer(
        client, headers["operator"], source.id, destination.id, "7000.00", "smurf-1"
    )
    second = _post_transfer(
        client, headers["operator"], source.id, destination.id, "7100.00", "smurf-2"
    )
    assert first.status_code == second.status_code == 201
    assert first.json()["status"] == "posted"
    assert first.json()["case_id"] is None
    assert second.json()["status"] == "posted"
    assert _balance(source.id) == Decimal("85900.0000")
    assert _balance(destination.id) == Decimal("14100.0000")

    third = _post_transfer(
        client, headers["operator"], source.id, destination.id, "7200.00", "smurf-3"
    )
    assert third.status_code == 201, third.text
    body = third.json()
    assert body["status"] == "pending_compliance"
    assert body["case_id"] is not None
    assert _balance(source.id) == Decimal("78700.0000")
    assert _balance(destination.id) == Decimal("14100.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("7200.0000")

    case_response = client.get(
        f"/api/v1/aml/cases/{body['case_id']}", headers=headers["compliance_officer"]
    )
    assert case_response.status_code == 200
    case = case_response.json()
    assert case["risk_score"] == 50
    assert [rule["rule"] for rule in case["rules"]] == ["structuring_smurfing"]
    details = case["rules"][0]["details"]
    assert details["qualifying_transaction_count"] == 3
    assert details["cumulative_amount_eur"] == "21300.0000"
    assert details["window_hours"] == 24


def test_sanctions_screening_by_normalised_name_and_iban_country(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    source = account_factory(opening="5000.00")
    named = account_factory(
        owner="Iván Petrov",
        currency="EUR",
        iban="DE44500105175407324931",
        code="SANCTIONS_NAME",
        opening="0",
    )
    by_country = account_factory(
        owner="Clean Trading GmbH",
        currency="EUR",
        iban="IR820540102680020817909002",
        code="SANCTIONS_COUNTRY",
        opening="0",
    )
    name_response = _post_transfer(
        client, headers["operator"], source.id, named.id, "100.00", "sanctions-name-1"
    )
    assert name_response.status_code == 201, name_response.text
    assert name_response.json()["status"] == "pending_compliance"
    name_case = client.get(
        f"/api/v1/aml/cases/{name_response.json()['case_id']}", headers=headers["analyst"]
    ).json()
    assert [rule["rule"] for rule in name_case["rules"]] == ["sanctions_screening"]
    assert name_case["risk_score"] == 70
    name_details = name_case["rules"][0]["details"]
    assert name_details["match_reason"] == "name"
    assert name_details["matched_name"] == "Ivan Petrov"
    assert name_details["program"] == "EU-SIM-2026-001"

    country_response = _post_transfer(
        client, headers["operator"], source.id, by_country.id, "100.00", "sanctions-country-1"
    )
    assert country_response.status_code == 201, country_response.text
    assert country_response.json()["status"] == "pending_compliance"
    country_case = client.get(
        f"/api/v1/aml/cases/{country_response.json()['case_id']}", headers=headers["analyst"]
    ).json()
    country_details = country_case["rules"][0]["details"]
    assert country_details["match_reason"] == "country"
    assert country_details["iban_country"] == "IR"
    assert country_details["matched_name"] is None


def test_high_value_boundary_is_strictly_above_ten_thousand(
    client: TestClient, headers: dict[str, dict[str, str]], account_factory
) -> None:
    source = account_factory(opening="50000.00")
    destination = account_factory(opening="0")
    at_boundary = _post_transfer(
        client, headers["operator"], source.id, destination.id, "10000.00", "boundary-10000"
    )
    assert at_boundary.status_code == 201
    assert at_boundary.json()["status"] == "posted"
    assert at_boundary.json()["case_id"] is None
    above_boundary = _post_transfer(
        client, headers["operator"], source.id, destination.id, "10000.01", "boundary-10000-01"
    )
    assert above_boundary.status_code == 201
    assert above_boundary.json()["status"] == "pending_compliance"
    assert above_boundary.json()["case_id"] is not None


def test_aml_case_access_is_isolated_per_operator_and_auditor_is_read_only(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(opening="50000.00")
    destination = account_factory(opening="0")
    created = _post_transfer(
        client, headers["operator"], source.id, destination.id, "12000.00", "isolation-1"
    )
    case_id = created.json()["case_id"]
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
    operator2 = login_headers(client, "operator2@test.clearflow.local")
    assert client.get(f"/api/v1/aml/cases/{case_id}", headers=operator2).status_code == 403
    assert client.get("/api/v1/aml/cases", headers=operator2).json() == []
    assert client.get("/api/v1/aml/cases/counts", headers=operator2).json()["open"] == 0
    assert client.get("/api/v1/aml/cases", headers=headers["operator"]).json()[0]["id"] == case_id
    assert len(client.get("/api/v1/aml/cases", headers=headers["analyst"]).json()) == 1
    assert len(client.get("/api/v1/aml/cases", headers=headers["auditor"]).json()) == 1
    assert (
        client.get("/api/v1/aml/cases", params={"status": "approved"}, headers=headers["auditor"]).json()
        == []
    )
    assert client.get("/api/v1/aml/cases/99999", headers=headers["auditor"]).status_code == 404
    assert (
        client.post(
            f"/api/v1/aml/cases/{case_id}/opinions",
            headers=headers["auditor"],
            json={"note": "Auditors are read-only and cannot add opinions."},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/aml/cases/{case_id}/decision",
            headers=headers["auditor"],
            json={"decision": "approve", "note": "Auditors cannot make decisions."},
        ).status_code
        == 403
    )


def test_database_four_eyes_constraint_rejects_same_user_reviewer(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(opening="50000.00")
    destination = account_factory(opening="0")
    created = _post_transfer(
        client, headers["operator"], source.id, destination.id, "12000.00", "db-four-eyes-1"
    )
    case_id = created.json()["case_id"]
    with SessionLocal() as session:
        with pytest.raises(IntegrityError, match="ck_aml_cases_four_eyes"):
            session.execute(
                update(AmlCase)
                .where(AmlCase.id == case_id)
                .values(
                    reviewed_by=seeded_users["operator"].id,
                    status="approved",
                    decision="approve",
                )
            )
            session.commit()
        session.rollback()
        case = session.get(AmlCase, case_id)
        assert case is not None and case.reviewed_by is None and case.status == "open"


def test_failed_settlement_rolls_back_and_leaves_case_open(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    source = account_factory(opening="50000.00")
    destination = account_factory(opening="0")
    created = _post_transfer(
        client, headers["operator"], source.id, destination.id, "12000.00", "failed-settlement-1"
    )
    case_id = created.json()["case_id"]
    with SessionLocal() as session:
        row = session.get(Account, destination.id)
        assert row is not None
        row.status = "frozen"
        session.commit()
    failed = client.post(
        f"/api/v1/aml/cases/{case_id}/decision",
        headers=headers["compliance_officer"],
        json={"decision": "approve", "note": "Attempting release to a frozen account."},
    )
    assert failed.status_code == 409
    assert "not active" in failed.json()["detail"]
    with SessionLocal() as session:
        case = session.get(AmlCase, case_id)
        hold = session.get(JournalEntry, created.json()["entry_id"])
        assert case is not None and case.status == "open" and case.reviewed_by is None
        assert hold is not None and hold.status == "pending_compliance"
        destination_row = session.get(Account, destination.id)
        assert destination_row is not None and destination_row.balance == Decimal("0.0000")
        assert verify_audit_chain(session).valid is True
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("12000.0000")


def test_cross_currency_hold_settles_using_persisted_fx_rate_snapshot(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    fx_rates: None,
) -> None:
    source = account_factory(owner="FX Hold Source", currency="EUR", opening="50000.00")
    destination = account_factory(owner="FX Hold Destination", currency="USD", opening="100.00")
    held = _post_transfer(
        client,
        headers["operator"],
        source.id,
        destination.id,
        "12000.00",
        "fx-aml-hold-1",
        external_ref="E2E-FX-HOLD-1",
    )
    assert held.status_code == 201, held.text
    held_body = held.json()
    assert held_body["status"] == "pending_compliance"
    assert held_body["target_amount"] == "12900.0000"
    assert held_body["fx_rate"] == "1.07500000"
    assert held_body["fx_mid_rate"] == "1.08000000"
    assert _balance(source.id) == Decimal("38000.0000")
    assert _balance(destination.id) == Decimal("100.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("12000.0000")

    # Move the market after the hold. The decision must use the rate snapshot stored on the entry.
    rate_update = client.put(
        "/api/v1/fx-rates/EUR/USD",
        headers=headers["compliance_officer"],
        json={"rate": "1.20000000", "mid_rate": "1.21000000", "source": "rate-moved"},
    )
    assert rate_update.status_code == 200

    decision = client.post(
        f"/api/v1/aml/cases/{held_body['case_id']}/decision",
        headers=headers["compliance_officer"],
        json={"decision": "approve", "note": "Approved using the original execution rate snapshot."},
    )
    assert decision.status_code == 200, decision.text
    body = decision.json()
    assert body["status"] == "approved"
    settlement_id = body["settlement_entry_id"]
    assert isinstance(settlement_id, int)

    assert _balance(source.id) == Decimal("38000.0000")
    assert _balance(destination.id) == Decimal("13000.0000")
    assert _system_balance("SYS_AML_SUSPENSE_EUR") == Decimal("0.0000")
    assert _system_balance("SYS_FX_CLEARING_EUR") == Decimal("12000.0000")
    assert _system_balance("SYS_FX_CLEARING_USD") == Decimal("-12960.0000")
    assert _system_balance("SYS_FX_PNL_USD") == Decimal("60.0000")
    with SessionLocal() as session:
        settlement = session.get(JournalEntry, settlement_id)
        assert settlement is not None
        assert settlement.entry_type == "settlement"
        assert settlement.fx_rate == Decimal("1.07500000")
        assert settlement.fx_mid_rate == Decimal("1.08000000")
        assert settlement.target_amount == Decimal("12900.0000")
        assert len(settlement.lines) == 5
        assert verify_audit_chain(session).valid is True
