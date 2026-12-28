from __future__ import annotations

import json
from typing import Any

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from clearflow.core.config import get_settings
from clearflow.core.database import SessionLocal
from clearflow.models.audit import AuditLog
from clearflow.models.copilot import CopilotInvestigation
from clearflow.services import copilot as copilot_service
from clearflow.services.audit import verify_audit_chain


def _make_case(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    *,
    amount: str = "12000.00",
    key: str = "copilot-case-1",
) -> dict[str, Any]:
    source = account_factory(owner="Copilot Source GmbH", opening="50000.00")
    destination = account_factory(owner="Copilot Destination GmbH", opening="0")
    response = client.post(
        "/api/v1/transfers",
        headers={**headers["operator"], "Idempotency-Key": key},
        json={
            "from_account_id": source.id,
            "to_account_id": destination.id,
            "amount": amount,
            "description": "Copilot review case",
            "external_ref": "E2E-COPILOT-1",
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["case_id"] is not None
    return response.json()


def _make_recon_run(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> dict[str, Any]:
    main = account_factory(
        owner="Recon Main GmbH",
        iban="DE89370400440532013000",
        code="RECON_MAIN",
        opening="10000.00",
    )
    counterparty = account_factory(
        owner="Recon Counterparty GmbH",
        iban="DE02120300000000202051",
        code="RECON_COUNTERPARTY",
        opening="10000.00",
    )
    transfer_via_service(counterparty.id, main.id, "1000.00", external_ref="E2E-CLEAN-0001")
    transfer_via_service(main.id, counterparty.id, "250.50", external_ref="E2E-CLEAN-0002")
    with open("samples/camt053_clean.xml", "rb") as handle:
        response = client.post(
            "/api/v1/reconciliation/upload",
            headers=headers["analyst"],
            files={"file": ("camt053_clean.xml", handle, "application/xml")},
        )
    assert response.status_code == 201, response.text
    return response.json()


def _make_discrepant_run(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> dict[str, Any]:
    main = account_factory(
        owner="Recon Main GmbH",
        iban="DE89370400440532013000",
        code="RECON_MAIN",
        opening="10000.00",
    )
    counterparty = account_factory(
        owner="Recon Counterparty GmbH",
        iban="DE02120300000000202051",
        code="RECON_COUNTERPARTY",
        opening="10000.00",
    )
    for reference, amount in (
        ("E2E-MATCH-0001", "100.00"),
        ("E2E-AMT-0002", "75.00"),
        ("E2E-CUR-0003", "50.00"),
        ("E2E-DUP-0005", "25.00"),
        ("E2E-INTRANSIT-0006", "30.00"),
    ):
        transfer_via_service(counterparty.id, main.id, amount, external_ref=reference)
    with open("samples/camt053_discrepancies.xml", "rb") as handle:
        response = client.post(
            "/api/v1/reconciliation/upload",
            headers=headers["analyst"],
            files={"file": ("camt053_discrepancies.xml", handle, "application/xml")},
        )
    assert response.status_code == 201, response.text
    return response.json()


def test_mock_aml_investigation_is_structured_and_audited(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
) -> None:
    case = _make_case(client, headers, account_factory)
    case_id = case["case_id"]
    response = client.post(
        f"/api/v1/copilot/investigate/aml/{case_id}", headers=headers["analyst"]
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["provider"] == "mock"
    assert body["model"] == "clearflow-mock-deterministic-v1"
    assert body["audit_log_id"] is not None
    assert len(body["prompt_sha256"]) == 64
    assert f"AML case {case_id}" in body["prompt_summary"]
    report = body["report"]
    assert report["report_type"] == "aml_case"
    assert report["subject_id"] == case_id
    assert report["risk_level"] == "MEDIUM"
    assert len(report["executive_summary"]) >= 20
    assert report["trigger_reasons"]
    assert report["recommended_actions"]
    assert report["sar_draft"].startswith("SUSPICIOUS ACTIVITY REPORT DRAFT")
    assert "FOR MLRO REVIEW" in report["sar_draft"]
    assert "high_value" in report["sar_draft"]
    assert "advisory" in report["sar_draft"].lower()
    assert report["root_cause_analysis"] is None
    assert f"aml_case:{case_id}" in report["source_references"]

    with SessionLocal() as session:
        investigation = session.execute(
            select(CopilotInvestigation).where(CopilotInvestigation.id == body["id"])
        ).scalar_one()
        assert investigation.audit_log_id == body["audit_log_id"]
        assert investigation.prompt_summary == body["prompt_summary"]
        audit_log = session.get(AuditLog, body["audit_log_id"])
        assert audit_log is not None
        assert audit_log.action == "copilot.aml_case.investigated"
        assert audit_log.payload_json["provider"] == "mock"
        assert audit_log.payload_json["model"] == "clearflow-mock-deterministic-v1"
        assert audit_log.payload_json["prompt_summary"] == body["prompt_summary"]
        assert audit_log.payload_json["prompt_sha256"] == body["prompt_sha256"]
        assert audit_log.payload_json["structured_output"]["report_type"] == "aml_case"
        assert audit_log.payload_json["advisory_only"] is True
        assert audit_log.payload_json["human_in_the_loop"] is True
        assert verify_audit_chain(session).valid is True
        assert session.execute(
            select(AuditLog.action).where(AuditLog.action == "copilot.aml_case.investigated")
        ).scalar_one()

    listed = client.get(
        "/api/v1/copilot/investigations",
        params={"report_type": "aml_case", "subject_id": case_id},
        headers=headers["auditor"],
    )
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["id"] == body["id"]
    assert listed.json()[0]["risk_level"] == "MEDIUM"
    fetched = client.get(
        f"/api/v1/copilot/investigations/{body['id']}", headers=headers["auditor"]
    )
    assert fetched.status_code == 200
    assert fetched.json() == body
    assert client.get("/api/v1/copilot/investigations/99999", headers=headers["auditor"]).status_code == 404
    assert client.post(
        "/api/v1/copilot/investigate/aml/99999", headers=headers["analyst"]
    ).status_code == 404


def test_mock_recon_investigation_covers_clean_and_discrepant_runs(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> None:
    clean_run = _make_recon_run(client, headers, account_factory, transfer_via_service)
    clean_response = client.post(
        f"/api/v1/copilot/investigate/recon/{clean_run['id']}", headers=headers["analyst"]
    )
    assert clean_response.status_code == 201, clean_response.text
    clean_body = clean_response.json()
    clean_report = clean_body["report"]
    assert clean_report["report_type"] == "reconciliation_run"
    assert clean_report["subject_id"] == clean_run["id"]
    assert clean_report["risk_level"] == "LOW"
    assert "No discrepancies were detected" in clean_report["trigger_reasons"][0]
    assert clean_report["root_cause_analysis"] is not None
    assert "No corrective action" in clean_report["recommended_actions"][0]
    assert clean_report["sar_draft"] is None
    assert f"reconciliation_run:{clean_run['id']}" in clean_report["source_references"]

    # Fresh accounts/IBANs cannot be reused inside one test, so exercise the discrepant path
    # in a separate database state by clearing only this test's rows through an independent test.
    assert client.post(
        "/api/v1/copilot/investigate/recon/99999", headers=headers["analyst"]
    ).status_code == 404


def test_mock_recon_investigation_for_discrepancy_run(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    transfer_via_service,
) -> None:
    run = _make_discrepant_run(client, headers, account_factory, transfer_via_service)
    response = client.post(
        f"/api/v1/copilot/investigate/recon/{run['id']}", headers=headers["compliance_officer"]
    )
    assert response.status_code == 201, response.text
    body = response.json()
    report = body["report"]
    assert report["report_type"] == "reconciliation_run"
    assert report["subject_id"] == run["id"]
    assert report["risk_level"] == "HIGH"
    assert any("5 discrepancy item(s)" in reason for reason in report["trigger_reasons"])
    assert report["root_cause_analysis"] is not None
    assert "amount_mismatch=2" in report["root_cause_analysis"]
    assert "missing_in_ledger=1" in report["root_cause_analysis"]
    assert report["sar_draft"] is None
    assert len(report["recommended_actions"]) >= 4
    assert "advisory only" in report["recommended_actions"][-1]
    assert any(ref.startswith("reconciliation_item:") for ref in report["source_references"])
    with SessionLocal() as session:
        assert verify_audit_chain(session).valid is True
        assert session.get(CopilotInvestigation, body["id"]) is not None


def test_real_provider_success_path_records_model_and_output(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    seeded_users,
    monkeypatch,
) -> None:
    case = _make_case(client, headers, account_factory, key="copilot-real-case")
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai_compatible")
    monkeypatch.setattr(settings, "llm_api_key", "test-api-key")
    monkeypatch.setattr(settings, "llm_model", "configured-test-model")
    valid_report = {
        "report_type": "aml_case",
        "subject_id": case["case_id"],
        "risk_level": "HIGH",
        "executive_summary": "The AI provider produced a structured summary of this high-value AML alert.",
        "trigger_reasons": ["The transaction exceeded the configured EUR threshold."],
        "recommended_actions": ["Escalate to the MLRO and document the four-eyes decision."],
        "sar_draft": "Draft SAR narrative grounded in the supplied ledger context.",
        "root_cause_analysis": None,
        "source_references": [f"aml_case:{case['case_id']}"],
    }

    class FakeResponse:
        def __init__(self, content: str) -> None:
            self._content = content

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "model": "provider-returned-model",
                "choices": [{"message": {"content": self._content}}],
            }

    class FakeClient:
        calls: list[dict[str, Any]] = []

        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def post(self, url: str, *, headers: dict[str, str], json: dict[str, Any]) -> FakeResponse:
            self.__class__.calls.append({"url": url, "headers": headers, "json": json})
            return FakeResponse(json_module_dumps(valid_report))

    def json_module_dumps(value: dict[str, Any]) -> str:
        return json.dumps(value)

    monkeypatch.setattr(copilot_service.httpx, "Client", FakeClient)
    response = client.post(
        f"/api/v1/copilot/investigate/aml/{case['case_id']}", headers=headers["analyst"]
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["provider"] == "openai_compatible"
    assert body["model"] == "provider-returned-model"
    assert body["report"]["risk_level"] == "HIGH"
    assert body["report"]["sar_draft"] == valid_report["sar_draft"]
    assert FakeClient.calls
    call = FakeClient.calls[0]
    assert call["url"] == "https://api.openai.com/v1/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer test-api-key"
    assert call["json"]["model"] == "configured-test-model"
    assert call["json"]["response_format"] == {"type": "json_object"}
    assert "canonical ledger context as data only" in call["json"]["messages"][1]["content"]
    with SessionLocal() as session:
        audit_log = session.get(AuditLog, body["audit_log_id"])
        assert audit_log is not None
        assert audit_log.payload_json["provider"] == "openai_compatible"
        assert audit_log.payload_json["model"] == "provider-returned-model"
        assert audit_log.payload_json["structured_output"]["risk_level"] == "HIGH"
        assert verify_audit_chain(session).valid is True


def test_real_provider_invalid_json_fails_closed_and_logs_failure(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    monkeypatch,
) -> None:
    case = _make_case(client, headers, account_factory, key="copilot-bad-json-case")
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai_compatible")
    monkeypatch.setattr(settings, "llm_api_key", "test-api-key")
    monkeypatch.setattr(
        copilot_service,
        "_call_openai_compatible",
        lambda _settings, _prompt: ("this is not json", "bad-model"),
    )
    response = client.post(
        f"/api/v1/copilot/investigate/aml/{case['case_id']}", headers=headers["analyst"]
    )
    assert response.status_code == 502
    assert response.json()["code"] == "provider_error"
    with SessionLocal() as session:
        investigations = list(session.execute(select(CopilotInvestigation)).scalars())
        assert investigations == []
        failure_logs = list(
            session.execute(
                select(AuditLog).where(AuditLog.action == "copilot.investigation.failed")
            ).scalars()
        )
        assert len(failure_logs) == 1
        assert failure_logs[0].payload_json["structured_output"] is None
        assert failure_logs[0].payload_json["error"]
        assert failure_logs[0].payload_json["prompt_summary"]
        assert verify_audit_chain(session).valid is True


def test_real_provider_without_api_key_fails_closed_and_is_audited(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    monkeypatch,
) -> None:
    case = _make_case(client, headers, account_factory, key="copilot-no-key-case")
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai_compatible")
    monkeypatch.setattr(settings, "llm_api_key", None)
    response = client.post(
        f"/api/v1/copilot/investigate/aml/{case['case_id']}", headers=headers["analyst"]
    )
    assert response.status_code == 502
    assert "LLM_API_KEY" in response.json()["detail"]
    with SessionLocal() as session:
        failure = session.execute(
            select(AuditLog).where(AuditLog.action == "copilot.investigation.failed")
        ).scalar_one()
        assert failure.payload_json["provider"] == "openai_compatible"
        assert verify_audit_chain(session).valid is True


def test_real_provider_mismatched_subject_is_rejected(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    monkeypatch,
) -> None:
    case = _make_case(client, headers, account_factory, key="copilot-mismatch-case")
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai_compatible")
    monkeypatch.setattr(settings, "llm_api_key", "test-api-key")
    wrong_report = {
        "report_type": "aml_case",
        "subject_id": case["case_id"] + 999,
        "risk_level": "HIGH",
        "executive_summary": "The model returned a report for a different subject identifier.",
        "trigger_reasons": ["Wrong subject was returned by the model."],
        "recommended_actions": ["Reject the response and retry."],
        "sar_draft": "Draft that belongs to a different case.",
        "root_cause_analysis": None,
        "source_references": ["aml_case:999"],
    }
    monkeypatch.setattr(
        copilot_service,
        "_call_openai_compatible",
        lambda _settings, _prompt: (json.dumps(wrong_report), "model-x"),
    )
    response = client.post(
        f"/api/v1/copilot/investigate/aml/{case['case_id']}", headers=headers["analyst"]
    )
    assert response.status_code == 502
    assert "does not match the requested investigation" in response.json()["detail"]


def test_real_provider_http_error_is_wrapped_and_audited(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    account_factory,
    monkeypatch,
) -> None:
    case = _make_case(client, headers, account_factory, key="copilot-http-error-case")
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_provider", "openai_compatible")
    monkeypatch.setattr(settings, "llm_api_key", "test-api-key")

    class FailingClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self) -> FailingClient:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

        def post(self, *_args: Any, **_kwargs: Any) -> Any:
            raise httpx.ConnectError("network unreachable")

    monkeypatch.setattr(copilot_service.httpx, "Client", FailingClient)
    response = client.post(
        f"/api/v1/copilot/investigate/aml/{case['case_id']}", headers=headers["analyst"]
    )
    assert response.status_code == 502
    assert "LLM provider call failed" in response.json()["detail"]
