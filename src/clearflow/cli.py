from __future__ import annotations

import argparse
import sys
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from clearflow.core.config import Settings, get_settings
from clearflow.core.database import SessionLocal
from clearflow.core.errors import AppError
from clearflow.core.redis import RedisCache
from clearflow.core.security import Role, hash_password
from clearflow.models.enums import Currency
from clearflow.models.ledger import Account, FXRate, JournalEntry
from clearflow.models.user import User
from clearflow.schemas.account import AccountCreate, FXRateUpsert
from clearflow.schemas.transfer import TransferRequest
from clearflow.services import ledger as ledger_service
from clearflow.services.audit import append_audit, verify_audit_chain
from clearflow.services.outbox import dispatch_pending_events, make_redis_publisher

DEMO_USERS: tuple[tuple[str, Role], ...] = (
    ("operator@clearflow.dev", Role.OPERATOR),
    ("analyst@clearflow.dev", Role.ANALYST),
    ("compliance@clearflow.dev", Role.COMPLIANCE_OFFICER),
    ("auditor@clearflow.dev", Role.AUDITOR),
)

DEMO_ACCOUNTS: tuple[tuple[str, str, str, Currency], ...] = (
    ("DEMO_EUR_MAIN", "ClearFlow Demo GmbH", "DE89370400440532013000", Currency.EUR),
    ("DEMO_EUR_PAYER", "Northwind Components GmbH", "DE44500105175407324931", Currency.EUR),
    ("DEMO_USD_TREASURY", "ClearFlow Treasury USD", "DE75512108001245126199", Currency.USD),
    ("DEMO_CNY_OPERATIONS", "ClearFlow Operations CNY", "DE12500105170648489890", Currency.CNY),
)

DEMO_FX_RATES: tuple[tuple[Currency, Currency, str, str], ...] = (
    (Currency.EUR, Currency.USD, "1.07500000", "1.08000000"),
    (Currency.USD, Currency.EUR, "0.92500000", "0.92592593"),
    (Currency.USD, Currency.CNY, "7.17000000", "7.20000000"),
    (Currency.CNY, Currency.USD, "0.13800000", "0.13888889"),
    (Currency.EUR, Currency.CNY, "7.76000000", "7.80000000"),
    (Currency.CNY, Currency.EUR, "0.12760000", "0.12820513"),
)


def _ensure_user(session: Session, email: str, role: Role, password: str) -> User:
    user = session.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if user is not None:
        return user
    user = User(
        email=email,
        password_hash=hash_password(password),
        role=role.value,
        is_active=True,
    )
    session.add(user)
    session.flush()
    append_audit(
        session,
        actor_id=user.id,
        action="auth.user.provisioned",
        entity_type="user",
        entity_id=user.id,
        payload={"user_id": user.id, "email": user.email, "role": user.role},
    )
    session.commit()
    return user


def _ensure_account(
    session: Session, actor: User, code: str, owner: str, iban: str, currency: Currency
) -> Account:
    account = session.execute(select(Account).where(Account.account_code == code)).scalar_one_or_none()
    if account is not None:
        return account
    return ledger_service.create_account(
        session,
        actor=actor,
        data=AccountCreate(account_code=code, owner_name=owner, iban=iban, currency=currency),
    )


def _ensure_fx_rate(
    session: Session,
    actor: User,
    base: Currency,
    quote: Currency,
    rate: str,
    mid_rate: str,
) -> None:
    existing = session.execute(
        select(FXRate).where(FXRate.base_currency == base.value, FXRate.quote_currency == quote.value)
    ).scalar_one_or_none()
    if existing is not None:
        return
    ledger_service.upsert_fx_rate(
        session,
        actor=actor,
        base=base,
        quote=quote,
        data=FXRateUpsert(rate=Decimal(rate), mid_rate=Decimal(mid_rate), source="seed-demo"),
    )


def seed_demo(settings: Settings) -> None:
    """Create deterministic demo users, accounts, FX rates and clean-statement entries."""

    if len(settings.demo_password) < 10:
        raise ValueError("DEMO_PASSWORD must contain at least 10 characters")
    with SessionLocal() as session:
        ledger_service.ensure_system_accounts(session, ledger_service.all_system_account_codes())
        session.commit()
        users = {
            role: _ensure_user(session, email, role, settings.demo_password)
            for email, role in DEMO_USERS
        }
        actor = users[Role.OPERATOR]
        compliance = users[Role.COMPLIANCE_OFFICER]
        for base, quote, rate, mid_rate in DEMO_FX_RATES:
            _ensure_fx_rate(session, compliance, base, quote, rate, mid_rate)
        accounts: dict[str, Account] = {}
        for code, owner, iban, currency in DEMO_ACCOUNTS:
            accounts[code] = _ensure_account(session, actor, code, owner, iban, currency)
        for code, _owner, _iban, _currency in DEMO_ACCOUNTS:
            account = accounts[code]
            opening_exists = session.execute(
                select(JournalEntry.id).where(
                    JournalEntry.entry_type == "opening",
                    JournalEntry.destination_account_id == account.id,
                )
            ).first()
            if opening_exists is None:
                opening_amount = {
                    "DEMO_EUR_MAIN": Decimal("100000.0000"),
                    "DEMO_EUR_PAYER": Decimal("100000.0000"),
                    "DEMO_USD_TREASURY": Decimal("50000.0000"),
                    "DEMO_CNY_OPERATIONS": Decimal("200000.0000"),
                }[code]
                ledger_service.fund_account_opening(
                    session,
                    actor=actor,
                    account_id=account.id,
                    amount=opening_amount,
                )
        clean_entries = (
            (
                "seed-demo-clean-0001",
                "DEMO_EUR_PAYER",
                "DEMO_EUR_MAIN",
                Decimal("1000.0000"),
                "Clean statement incoming customer receipt",
                "E2E-CLEAN-0001",
            ),
            (
                "seed-demo-clean-0002",
                "DEMO_EUR_MAIN",
                "DEMO_EUR_PAYER",
                Decimal("250.5000"),
                "Clean statement outgoing supplier payment",
                "E2E-CLEAN-0002",
            ),
        )
        for idem_key, source_code, destination_code, amount, description, external_ref in clean_entries:
            already_seeded = session.execute(
                select(JournalEntry.id).where(JournalEntry.external_ref == external_ref)
            ).first()
            if already_seeded is not None:
                continue
            ledger_service.execute_transfer(
                session,
                actor=actor,
                request=TransferRequest(
                    from_account_id=accounts[source_code].id,
                    to_account_id=accounts[destination_code].id,
                    amount=amount,
                    description=description,
                    external_ref=external_ref,
                ),
                idem_key=idem_key,
            )
    print("ClearFlow demo seed completed.")
    print(f"Demo password for all users: {settings.demo_password}")
    for email, role in DEMO_USERS:
        print(f"  {role.value:18s} {email}")
    print("Accounts:")
    for code, owner, iban, currency in DEMO_ACCOUNTS:
        print(f"  {code:20s} {currency.value} {iban} {owner}")
    print("FX pairs seeded: EUR/USD, USD/EUR, USD/CNY, CNY/USD, EUR/CNY, CNY/EUR")
    print("Clean reconciliation sample: samples/camt053_clean.xml (statement IBAN DE89370400440532013000)")


def create_user(email: str, role: Role, password: str) -> None:
    with SessionLocal() as session:
        normalized = email.strip().lower()
        if session.execute(select(User.id).where(User.email == normalized)).scalar_one_or_none() is not None:
            raise ValueError(f"User {normalized} already exists")
        user = User(
            email=normalized,
            password_hash=hash_password(password),
            role=role.value,
            is_active=True,
        )
        session.add(user)
        session.flush()
        append_audit(
            session,
            actor_id=user.id,
            action="auth.user.provisioned",
            entity_type="user",
            entity_id=user.id,
            payload={"user_id": user.id, "email": user.email, "role": user.role},
        )
        session.commit()
        print(f"Created {role.value} user {normalized} (id={user.id})")


def dispatch_outbox(settings: Settings) -> None:
    cache = RedisCache(
        settings.redis_url,
        timeout_seconds=settings.redis_socket_timeout_seconds,
        enabled=settings.redis_enabled,
    )
    try:
        if not cache.enabled or not cache.ping():
            raise RuntimeError("Redis is unavailable; pending outbox events were left untouched")
        with SessionLocal() as session:
            publisher = make_redis_publisher(cache, settings.outbox_stream_name)
            result = dispatch_pending_events(
                session, publisher=publisher, limit=settings.outbox_batch_size
            )
            session.commit()
            print(
                f"Outbox dispatch scanned={result.scanned} published={result.published} failed={result.failed}"
            )
    finally:
        cache.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="clearflow", description="ClearFlow operational CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("seed-demo", help="Seed deterministic demo users, accounts, FX rates and clean data")
    user_parser = subparsers.add_parser("create-user", help="Provision a user with an explicit role")
    user_parser.add_argument("--email", required=True)
    user_parser.add_argument("--role", required=True, choices=[role.value for role in Role])
    user_parser.add_argument("--password", required=True)
    subparsers.add_parser("dispatch-outbox", help="Publish pending outbox events to the Redis Stream once")
    subparsers.add_parser("verify-audit", help="Verify the full SHA-256 audit hash chain")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        if args.command == "seed-demo":
            seed_demo(settings)
        elif args.command == "create-user":
            create_user(args.email, Role(args.role), args.password)
        elif args.command == "dispatch-outbox":
            dispatch_outbox(settings)
        elif args.command == "verify-audit":
            with SessionLocal() as session:
                result = verify_audit_chain(session)
            print(
                f"valid={result.valid} checked={result.checked_count} total={result.total_count} "
                f"first_invalid_audit_id={result.first_invalid_audit_id} "
                f"first_invalid_seq_no={result.first_invalid_seq_no} reason={result.reason}"
            )
            return 0 if result.valid else 1
        else:  # pragma: no cover - argparse enforces command choices.
            parser.error(f"Unknown command: {args.command}")
        return 0
    except (AppError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
