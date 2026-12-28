"""One-command ClearFlow demo against the configured PostgreSQL database.

Run after `alembic upgrade head`:
    python scripts/demo.py

The script is idempotent for seeding, uses unique idempotency keys for the
transfers it creates, and never calls external AI providers (mock mode only).
"""

from __future__ import annotations

import io
import os
import uuid
from contextlib import redirect_stdout
from pathlib import Path

from fastapi.testclient import TestClient

from clearflow.cli import seed_demo
from clearflow.core.config import get_settings
from clearflow.main import app

ROOT = Path(__file__).resolve().parents[1]
DEMO_PASSWORD = "ClearFlow-Demo-2026!"


def _expect(response, expected_status: int, label: str) -> dict:
    if response.status_code != expected_status:
        raise SystemExit(f"{label} failed: HTTP {response.status_code} {response.text}")
    body = response.json()
    return body if isinstance(body, dict) else {"data": body}


def main() -> None:
    settings = get_settings()
    os.chdir(ROOT)
    with redirect_stdout(io.StringIO()):
        seed_demo(settings)

    with TestClient(app) as client:
        health = client.get("/health")
        print(f"[health] HTTP {health.status_code} {health.json()}")

        tokens: dict[str, dict[str, str]] = {}
        for role, email in (
            ("operator", "operator@clearflow.dev"),
            ("analyst", "analyst@clearflow.dev"),
            ("compliance_officer", "compliance@clearflow.dev"),
            ("auditor", "auditor@clearflow.dev"),
        ):
            login = client.post(
                "/api/v1/auth/login",
                data={"username": email, "password": DEMO_PASSWORD},
            )
            body = _expect(login, 200, f"login {role}")
            tokens[role] = {"Authorization": f"Bearer {body['access_token']}"}
        print("[auth] logged in operator, analyst, compliance officer and auditor")

        accounts = client.get("/api/v1/accounts", headers=tokens["operator"]).json()
        by_code = {account["account_code"]: account for account in accounts}
        main_account = by_code["DEMO_EUR_MAIN"]
        payer_account = by_code["DEMO_EUR_PAYER"]
        usd_account = by_code["DEMO_USD_TREASURY"]
        print(
            "[accounts] "
            f"EUR main={main_account['balance']} EUR payer={payer_account['balance']} "
            f"USD treasury={usd_account['balance']}"
        )

        with (ROOT / "samples" / "camt053_clean.xml").open("rb") as handle:
            recon = client.post(
                "/api/v1/reconciliation/upload",
                headers=tokens["analyst"],
                files={"file": ("camt053_clean.xml", handle, "application/xml")},
            )
        recon_body = _expect(recon, 201, "clean statement reconciliation")
        print(
            "[reconciliation] "
            f"matched={recon_body['matched_count']} discrepancies={recon_body['discrepancy_count']} "
            f"run_id={recon_body['id']}"
        )
        csv_export = client.get(
            f"/api/v1/reconciliation/runs/{recon_body['id']}/export",
            headers=tokens["auditor"],
        )
        _expect_csv = csv_export.status_code == 200 and "matched" in csv_export.text
        print(f"[reconciliation] CSV export available={_expect_csv}")

        run_tag = uuid.uuid4().hex[:10]
        fx = client.post(
            "/api/v1/transfers",
            headers={**tokens["operator"], "Idempotency-Key": f"demo-fx-{run_tag}"},
            json={
                "from_account_id": main_account["id"],
                "to_account_id": usd_account["id"],
                "amount": "250.00",
                "description": "Demo FX conversion EUR to USD",
            },
        )
        fx_body = _expect(fx, 201, "FX transfer")
        print(
            "[fx transfer] "
            f"entry={fx_body['entry_id']} {fx_body['amount']} {fx_body['currency']} -> "
            f"{fx_body['target_amount']} {fx_body['target_currency']} at {fx_body['fx_rate']}"
        )

        held = client.post(
            "/api/v1/transfers",
            headers={**tokens["operator"], "Idempotency-Key": f"demo-high-value-{run_tag}"},
            json={
                "from_account_id": main_account["id"],
                "to_account_id": payer_account["id"],
                "amount": "12000.00",
                "description": "Demo high-value transfer requiring four-eyes review",
            },
        )
        held_body = _expect(held, 201, "high-value transfer")
        if held_body["status"] != "pending_compliance":
            raise SystemExit(f"Expected a compliance hold, got {held_body['status']}")
        case_id = held_body["case_id"]
        print(
            f"[aml hold] entry={held_body['entry_id']} status={held_body['status']} "
            f"case_id={case_id}"
        )

        opinion = client.post(
            f"/api/v1/aml/cases/{case_id}/opinions",
            headers=tokens["analyst"],
            json={"note": "Demo analyst review: source-of-funds evidence appears consistent."},
        )
        opinion_body = _expect(opinion, 200, "analyst opinion")
        print(f"[aml review] analyst opinion recorded, case status={opinion_body['status']}")

        decision = client.post(
            f"/api/v1/aml/cases/{case_id}/decision",
            headers=tokens["compliance_officer"],
            json={
                "decision": "approve",
                "note": "Demo MLRO approval: independent four-eyes review completed.",
            },
        )
        decision_body = _expect(decision, 200, "compliance decision")
        print(
            "[four-eyes] "
            f"case status={decision_body['status']} settlement_entry={decision_body['settlement_entry_id']} "
            f"created_by={decision_body['created_by']} reviewed_by={decision_body['reviewed_by']}"
        )

        copilot = client.post(
            f"/api/v1/copilot/investigate/aml/{case_id}",
            headers=tokens["analyst"],
        )
        copilot_body = _expect(copilot, 201, "copilot investigation")
        report = copilot_body["report"]
        print(
            f"[copilot] provider={copilot_body['provider']} model={copilot_body['model']} "
            f"risk={report['risk_level']} audit_log_id={copilot_body['audit_log_id']}"
        )
        print(f"[copilot] summary: {report['executive_summary']}")

        verify = client.get("/api/v1/audit/verify", headers=tokens["auditor"])
        verify_body = _expect(verify, 200, "audit verification")
        if not verify_body["valid"]:
            raise SystemExit(f"Audit chain verification failed: {verify_body}")
        print(
            f"[audit] valid={verify_body['valid']} checked={verify_body['checked_count']} "
            f"total={verify_body['total_count']}"
        )
    print("ClearFlow demo completed successfully.")


if __name__ == "__main__":
    main()
