from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from clearflow.core.database import SessionLocal
from clearflow.core.errors import ConflictError
from clearflow.models.audit import AuditLog
from clearflow.models.ledger import Account, IdempotencyKey, JournalEntry
from clearflow.models.user import User
from clearflow.schemas.transfer import TransferRequest
from clearflow.services import ledger as ledger_service
from clearflow.services.audit import verify_audit_chain


def _parallel_transfer_worker(
    *,
    barrier: threading.Barrier,
    actor_id: int,
    request: TransferRequest,
    idem_key: str,
) -> tuple[str, object]:
    barrier.wait(timeout=30)
    with SessionLocal() as session:
        actor = session.get(User, actor_id)
        if actor is None:
            return ("error", "MissingActor")
        try:
            outcome = ledger_service.execute_transfer(
                session,
                actor=actor,
                request=request,
                idem_key=idem_key,
                cache=None,
            )
            return ("ok", outcome)
        except Exception as exc:  # noqa: BLE001 - surfaced to the test for precise assertions.
            return ("error", exc)


def test_twenty_threads_same_idempotency_key_account_once(
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(owner="Concurrent Source", opening="1000.00")
    destination = account_factory(owner="Concurrent Destination", opening="0")
    request = TransferRequest(
        from_account_id=source.id,
        to_account_id=destination.id,
        amount=Decimal("250.0000"),
        description="20-thread same-key idempotency stress",
        external_ref="E2E-CONCURRENT-IDEM",
    )
    barrier = threading.Barrier(20)
    actor_id = seeded_users["operator"].id
    with ThreadPoolExecutor(max_workers=20) as executor:
        futures = [
            executor.submit(
                _parallel_transfer_worker,
                barrier=barrier,
                actor_id=actor_id,
                request=request,
                idem_key="concurrent-same-key",
            )
            for _ in range(20)
        ]
        results = [future.result(timeout=60) for future in futures]

    errors = [result for result in results if result[0] != "ok"]
    assert errors == [], errors
    outcomes = [result[1] for result in results]
    entry_ids = {outcome.body["entry_id"] for outcome in outcomes}  # type: ignore[union-attr]
    assert len(entry_ids) == 1
    replayed_flags = [outcome.replayed for outcome in outcomes]  # type: ignore[union-attr]
    assert replayed_flags.count(False) == 1
    assert replayed_flags.count(True) == 19

    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("750.0000")
        assert destination_row is not None and destination_row.balance == Decimal("250.0000")
        assert (
            session.execute(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.external_ref == "E2E-CONCURRENT-IDEM"
                )
            ).scalar_one()
            == 1
        )
        assert (
            session.execute(
                select(func.count(IdempotencyKey.id)).where(
                    IdempotencyKey.idem_key == "concurrent-same-key"
                )
            ).scalar_one()
            == 1
        )
        verification = verify_audit_chain(session)
        assert verification.valid is True
        assert verification.total_count >= 3


def test_concurrent_debits_never_double_spend(
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(owner="Double Spend Source", opening="100.00")
    destination = account_factory(owner="Double Spend Destination", opening="0")
    actor_id = seeded_users["operator"].id
    barrier = threading.Barrier(20)
    request = TransferRequest(
        from_account_id=source.id,
        to_account_id=destination.id,
        amount=Decimal("10.0000"),
        description="Concurrent debit stress",
        external_ref=None,
    )
    with ThreadPoolExecutor(max_workers=20) as executor:
        futures = [
            executor.submit(
                _parallel_transfer_worker,
                barrier=barrier,
                actor_id=actor_id,
                request=request,
                idem_key=f"double-spend-{index}",
            )
            for index in range(20)
        ]
        results = [future.result(timeout=60) for future in futures]

    successes = [result for result in results if result[0] == "ok"]
    failures = [result for result in results if result[0] == "error"]
    assert len(successes) == 10
    assert len(failures) == 10
    assert all(isinstance(result[1], ConflictError) for result in failures)
    assert all("Insufficient funds" in str(result[1]) for result in failures)

    with SessionLocal() as session:
        source_row = session.get(Account, source.id)
        destination_row = session.get(Account, destination.id)
        assert source_row is not None and source_row.balance == Decimal("0.0000")
        assert destination_row is not None and destination_row.balance == Decimal("100.0000")
        assert (
            session.execute(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.source_account_id == source.id,
                    JournalEntry.entry_type == "transfer",
                )
            ).scalar_one()
            == 10
        )
        assert verify_audit_chain(session).valid is True


def test_bidirectional_concurrent_transfers_have_no_deadlocks(
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    account_a = account_factory(owner="Bidirectional Account A", opening="1000000.00")
    account_b = account_factory(owner="Bidirectional Account B", opening="1000000.00")
    actor_id = seeded_users["operator"].id
    workers = 20
    iterations = 5
    barrier = threading.Barrier(workers)

    def worker(index: int) -> list[tuple[str, object]]:
        barrier.wait(timeout=30)
        outcomes: list[tuple[str, object]] = []
        for iteration in range(iterations):
            if (index + iteration) % 2 == 0:
                source_id, destination_id = account_a.id, account_b.id
            else:
                source_id, destination_id = account_b.id, account_a.id
            request = TransferRequest(
                from_account_id=source_id,
                to_account_id=destination_id,
                amount=Decimal("10.0000"),
                description=f"Bidirectional stress worker {index} iteration {iteration}",
            )
            with SessionLocal() as session:
                actor = session.get(User, actor_id)
                assert actor is not None
                try:
                    outcome = ledger_service.execute_transfer(
                        session,
                        actor=actor,
                        request=request,
                        idem_key=f"bidirectional-{index}-{iteration}",
                        cache=None,
                    )
                    outcomes.append(("ok", outcome))
                except Exception as exc:  # noqa: BLE001 - any deadlock must fail the test.
                    outcomes.append(("error", exc))
        return outcomes

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(worker, index) for index in range(workers)]
        all_results = [item for future in futures for item in future.result(timeout=120)]

    errors = [result for result in all_results if result[0] == "error"]
    assert errors == [], errors
    assert len(all_results) == workers * iterations
    assert all("deadlock" not in str(result[1]).lower() for result in errors)

    with SessionLocal() as session:
        accounts = [
            session.get(Account, account.id) for account in (account_a, account_b)
        ]
        assert all(account is not None for account in accounts)
        assert sum(account.balance for account in accounts if account is not None) == Decimal("2000000.0000")
        assert (
            session.execute(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.source_account_id.in_([account_a.id, account_b.id]),
                    JournalEntry.entry_type == "transfer",
                )
            ).scalar_one()
            == workers * iterations
        )
        assert verify_audit_chain(session).valid is True


def test_audit_chain_tampering_is_detected_after_concurrent_writes(
    client: TestClient,
    headers: dict[str, dict[str, str]],
    seeded_users: dict[str, User],
    account_factory,
) -> None:
    source = account_factory(owner="Tamper Source", opening="5000.00")
    destination = account_factory(owner="Tamper Destination", opening="0")
    barrier = threading.Barrier(8)
    actor_id = seeded_users["operator"].id

    def worker(index: int) -> tuple[str, object]:
        barrier.wait(timeout=30)
        payload = TransferRequest(
            from_account_id=source.id,
            to_account_id=destination.id,
            amount=Decimal("10.0000"),
            description=f"Tamper-chain writer {index}",
        )
        with SessionLocal() as session:
            actor = session.get(User, actor_id)
            assert actor is not None
            try:
                return (
                    "ok",
                    ledger_service.execute_transfer(
                        session,
                        actor=actor,
                        request=payload,
                        idem_key=f"tamper-chain-{index}",
                        cache=None,
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                return ("error", exc)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = [future.result(timeout=60) for future in [executor.submit(worker, i) for i in range(8)]]
    assert all(result[0] == "ok" for result in results)
    assert client.get("/api/v1/audit/verify", headers=headers["auditor"]).json()["valid"] is True

    with SessionLocal() as session:
        logs = list(session.execute(select(AuditLog).order_by(AuditLog.seq_no.asc())).scalars())
        assert len(logs) >= 8
        target = logs[len(logs) // 2]
        target_id = target.id
        target_seq = target.seq_no
        session.execute(
            text("UPDATE audit_logs SET payload_json = CAST(:payload AS jsonb) WHERE id = :audit_id"),
            {"audit_id": target_id, "payload": '{"tampered": true}'},
        )
        session.commit()

    tampered = client.get("/api/v1/audit/verify", headers=headers["auditor"])
    assert tampered.status_code == 200
    body = tampered.json()
    assert body["valid"] is False
    assert body["first_invalid_audit_id"] == target_id
    assert body["first_invalid_seq_no"] == target_seq
    assert "hash" in body["reason"]
