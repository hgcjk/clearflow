from __future__ import annotations

from collections import Counter
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import text, update

from clearflow.core.config import get_settings
from clearflow.core.database import SessionLocal
from clearflow.models.ledger import Account
from clearflow.services.audit import verify_audit_chain

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = ROOT / "samples"
MAIN_IBAN = "DE89370400440532013000"
COUNTERPARTY_IBAN = "DE02120300000000202051"


def _setup_main_and_counterparty(account_factory, *, currency: str = "EUR", iban: str = MAIN_IBAN):
    main = account_factory(
        owner="ClearFlow Demo GmbH",
        currency=currency,
        iban=iban,
        code="MAIN",
        opening="10000.00",
    )
    counterparty = account_factory(
        owner="Alpine Machinery GmbH",
        iban=COUNTERPARTY_IBAN,
        code="COUNTERPARTY",
        opening="10000.00",
    )
    return main, counterparty


def _upload(client: TestClient, headers: dict[str, str], filename: str, content: bytes | None = None):
    data = content if content is not None else (SAMPLES / filename).read_bytes()
    return client.post(
        "/api/v1/reconciliation/upload",
        headers=headers,
        files={"file": (filename, data, "application/xml")},
    )


def test_clean_statement_reconciles_all_transactions(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> None:
    main, counterparty = _setup_main_and_counterparty(account_factory)
    transfer_via_service(
        counterparty.id, main.id, "1000.00", external_ref="E2E-CLEAN-0001"
    )
    transfer_via_service(
        main.id, counterparty.id, "250.50", external_ref="E2E-CLEAN-0002"
    )

    response = _upload(client, headers["analyst"], "camt053_clean.xml")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["filename"] == "camt053_clean.xml"
    assert body["statement_id"] == "STMT-CLEAN-2026-01-15"
    assert body["account_iban"] == MAIN_IBAN
    assert body["total_bank_tx"] == 2
    assert body["total_ledger_tx"] == 2
    assert body["matched_count"] == 2
    assert body["discrepancy_count"] == 0
    assert body["status_counts"] == {
        "matched": 2,
        "amount_mismatch": 0,
        "missing_in_ledger": 0,
        "missing_in_bank": 0,
        "duplicate_external_tx": 0,
    }
    assert len(body["items"]) == 2
    assert {item["status"] for item in body["items"]} == {"matched"}
    assert {item["bank_end_to_end_id"] for item in body["items"]} == {
        "E2E-CLEAN-0001",
        "E2E-CLEAN-0002",
    }
    assert all(item["ledger_entry_id"] is not None for item in body["items"])
    assert all(item["diff_detail"] == {} for item in body["items"])
    assert body["created_by"] is not None

    runs = client.get("/api/v1/reconciliation/runs", headers=headers["auditor"])
    assert runs.status_code == 200
    assert len(runs.json()) == 1
    assert runs.json()[0]["id"] == body["id"]
    assert runs.json()[0]["matched_count"] == 2
    assert runs.json()[0]["status_counts"]["matched"] == 2
    detail = client.get(f"/api/v1/reconciliation/runs/{body['id']}", headers=headers["auditor"])
    assert detail.status_code == 200
    assert len(detail.json()["items"]) == 2

    csv_export = client.get(
        f"/api/v1/reconciliation/runs/{body['id']}/export",
        params={"format": "csv"},
        headers=headers["auditor"],
    )
    assert csv_export.status_code == 200
    assert csv_export.headers["content-type"].startswith("text/csv")
    assert "reconciliation-run-" in csv_export.headers["content-disposition"]
    csv_lines = csv_export.text.strip().splitlines()
    assert csv_lines[0] == (
        "item_id,status,bank_end_to_end_id,ledger_entry_id,bank_amount,bank_currency,"
        "ledger_amount,ledger_currency,diff_detail"
    )
    assert len(csv_lines) == 3
    assert csv_lines[1].split(",")[1] == "matched"
    assert "1000.0000" in csv_export.text

    json_export = client.get(
        f"/api/v1/reconciliation/runs/{body['id']}/export",
        params={"format": "json"},
        headers=headers["analyst"],
    )
    assert json_export.status_code == 200
    assert json_export.headers["content-type"].startswith("application/json")
    assert json_export.json()["matched_count"] == 2
    assert len(json_export.json()["items"]) == 2
    assert (
        client.get(
            f"/api/v1/reconciliation/runs/{body['id']}/export",
            params={"format": "xml"},
            headers=headers["analyst"],
        ).status_code
        == 422
    )

    with SessionLocal() as session:
        assert verify_audit_chain(session).valid is True


def test_discrepancy_statement_detects_all_five_statuses(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> None:
    main, counterparty = _setup_main_and_counterparty(account_factory)
    for external_ref, amount in (
        ("E2E-MATCH-0001", "100.00"),
        ("E2E-AMT-0002", "75.00"),
        ("E2E-CUR-0003", "50.00"),
        ("E2E-DUP-0005", "25.00"),
        ("E2E-INTRANSIT-0006", "30.00"),
    ):
        transfer_via_service(counterparty.id, main.id, amount, external_ref=external_ref)

    response = _upload(client, headers["analyst"], "camt053_discrepancies.xml")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["total_bank_tx"] == 6
    assert body["total_ledger_tx"] == 5
    assert body["matched_count"] == 2
    assert body["discrepancy_count"] == 5
    status_counts = Counter(item["status"] for item in body["items"])
    assert status_counts == {
        "matched": 2,
        "amount_mismatch": 2,
        "missing_in_ledger": 1,
        "duplicate_external_tx": 1,
        "missing_in_bank": 1,
    }
    assert body["status_counts"]["matched"] == 2
    assert body["status_counts"]["missing_in_bank"] == 1
    assert sum(body["status_counts"].values()) == len(body["items"]) == 7

    items = body["items"]
    missing_in_ledger = next(item for item in items if item["status"] == "missing_in_ledger")
    assert missing_in_ledger["bank_end_to_end_id"] == "E2E-MISSING-0004"
    assert missing_in_ledger["ledger_entry_id"] is None
    assert missing_in_ledger["ledger_amount"] is None
    assert missing_in_ledger["ledger_currency"] is None
    assert missing_in_ledger["bank_amount"] == "40.0000"
    assert missing_in_ledger["bank_currency"] == "EUR"

    missing_in_bank = next(item for item in items if item["status"] == "missing_in_bank")
    assert missing_in_bank["bank_end_to_end_id"] == "E2E-INTRANSIT-0006"
    assert missing_in_bank["ledger_entry_id"] is not None
    assert missing_in_bank["bank_amount"] is None
    assert missing_in_bank["ledger_amount"] == "30.0000"
    assert missing_in_bank["diff_detail"]["reason"] == "ledger_entry_absent_from_bank_statement"

    amount_mismatches = [item for item in items if item["status"] == "amount_mismatch"]
    by_reference = {item["bank_end_to_end_id"]: item for item in amount_mismatches}
    assert by_reference["E2E-AMT-0002"]["bank_amount"] == "80.0000"
    assert by_reference["E2E-AMT-0002"]["ledger_amount"] == "75.0000"
    assert "amount" in by_reference["E2E-AMT-0002"]["diff_detail"]["differences"]
    assert by_reference["E2E-CUR-0003"]["bank_currency"] == "USD"
    assert by_reference["E2E-CUR-0003"]["ledger_currency"] == "EUR"
    assert by_reference["E2E-CUR-0003"]["diff_detail"]["differences"] == ["currency"]

    duplicates = [item for item in items if item["status"] == "duplicate_external_tx"]
    assert len(duplicates) == 1
    assert duplicates[0]["bank_end_to_end_id"] == "E2E-DUP-0005"
    assert duplicates[0]["ledger_entry_id"] is not None
    assert duplicates[0]["diff_detail"]["reason"] == "duplicate_end_to_end_id"
    assert duplicates[0]["diff_detail"]["occurrence"] == 2

    # The first duplicate occurrence was matched; only the second is anomalous.
    matched_refs = [item["bank_end_to_end_id"] for item in items if item["status"] == "matched"]
    assert sorted(matched_refs) == ["E2E-DUP-0005", "E2E-MATCH-0001"]

    csv_export = client.get(
        f"/api/v1/reconciliation/runs/{body['id']}/export",
        headers=headers["auditor"],
    )
    assert csv_export.status_code == 200
    csv_text = csv_export.text
    for expected in (
        "amount_mismatch",
        "missing_in_ledger",
        "missing_in_bank",
        "duplicate_external_tx",
    ):
        assert expected in csv_text
    assert len(csv_text.strip().splitlines()) == 8
    with SessionLocal() as session:
        assert verify_audit_chain(session).valid is True


def test_missing_and_duplicate_sample(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> None:
    main, counterparty = _setup_main_and_counterparty(account_factory)
    transfer_via_service(counterparty.id, main.id, "25.00", external_ref="E2E-DUP-0005")
    transfer_via_service(counterparty.id, main.id, "30.00", external_ref="E2E-INTRANSIT-0006")
    response = _upload(client, headers["analyst"], "camt053_missing_duplicates.xml")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["statement_id"] == "STMT-MISSING-DUP-2026-01-17"
    assert body["total_bank_tx"] == 3
    assert body["total_ledger_tx"] == 2
    assert body["matched_count"] == 1
    assert body["discrepancy_count"] == 3
    assert Counter(item["status"] for item in body["items"]) == {
        "matched": 1,
        "duplicate_external_tx": 1,
        "missing_in_ledger": 1,
        "missing_in_bank": 1,
    }


def test_csv_export_neutralises_spreadsheet_formulas(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    _setup_main_and_counterparty(account_factory)
    payload = (SAMPLES / "camt053_clean.xml").read_text(encoding="utf-8")
    payload = payload.replace(
        "<Id>STMT-CLEAN-2026-01-15</Id>", "<Id>STMT-FORMULA-2026-01-15</Id>"
    ).replace("E2E-CLEAN-0001", "=1+1")
    response = _upload(client, headers["analyst"], "formula.xml", payload.encode())
    assert response.status_code == 201, response.text
    export = client.get(
        f"/api/v1/reconciliation/runs/{response.json()['id']}/export",
        headers=headers["auditor"],
    )
    assert export.status_code == 200
    assert "'=1+1" in export.text


def test_reconciliation_rejects_invalid_empty_and_oversized_uploads(
    client: TestClient, headers: dict[str, dict[str, str]], monkeypatch
) -> None:
    analyst = headers["analyst"]
    assert _upload(client, analyst, "bad.xml", b"<not-camt/>").status_code == 422
    assert _upload(client, analyst, "empty.xml", b"").status_code == 422
    with SessionLocal() as session:
        # These requests fail before any ledger lookup, so the database remains untouched.
        assert session.execute(text("SELECT count(*) FROM reconciliation_runs")).scalar_one() == 0
    settings = get_settings()
    monkeypatch.setattr(settings, "max_statement_bytes", 512)
    too_large = _upload(client, analyst, "camt053_clean.xml")
    assert too_large.status_code == 413
    assert too_large.json()["code"] == "payload_too_large"

    for path in (
        "/api/v1/reconciliation/runs/99999",
        "/api/v1/reconciliation/runs/99999/export",
    ):
        assert client.get(path, headers=headers["auditor"]).status_code == 404


def test_reconciliation_rejects_unmapped_iban_and_currency_mismatch(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    _setup_main_and_counterparty(account_factory, currency="USD")
    mismatched = _upload(client, headers["analyst"], "camt053_clean.xml")
    assert mismatched.status_code == 422
    assert "does not match ledger account" in mismatched.json()["detail"]

    # A fresh test database state is supplied per test; this branch starts with no mapped IBAN.
    other = account_factory(
        owner="Unrelated Company",
        iban="DE44500105175407324931",
        code="OTHER",
        opening="10.00",
    )
    assert other.iban != MAIN_IBAN
    # Re-point the MAIN account's IBAN to exercise the unmapped branch.
    with SessionLocal() as session:
        session.execute(
            update(Account)
            .where(Account.account_code == "MAIN")
            .values(iban="DE00999999999999999999")
        )
        session.commit()
    unmapped = _upload(client, headers["analyst"], "camt053_clean.xml")
    assert unmapped.status_code == 422
    assert "not mapped to a ledger account" in unmapped.json()["detail"]
