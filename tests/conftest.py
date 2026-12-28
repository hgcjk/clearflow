from __future__ import annotations

import itertools
import os
import re
import uuid
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic.config import Config
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

from alembic import command

ROOT = Path(__file__).resolve().parents[1]


def _resolve_test_database_url() -> str:
    file_values = dotenv_values(ROOT / ".env")
    base_url = (
        os.environ.get("DATABASE_URL")
        or file_values.get("DATABASE_URL")
        or "postgresql+psycopg://clearflow:clearflow@localhost:5432/clearflow"
    )
    explicit_test_url = os.environ.get("TEST_DATABASE_URL") or file_values.get("TEST_DATABASE_URL")
    if explicit_test_url:
        return str(explicit_test_url)
    parsed = make_url(base_url)
    database = parsed.database or "clearflow"
    test_database = database if database.endswith("_test") else f"{database}_test"
    return parsed.set(database=test_database).render_as_string(hide_password=False)


def _ensure_database_exists(url_string: str) -> None:
    parsed = make_url(url_string)
    database = parsed.database or "clearflow_test"
    if not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise RuntimeError(f"Unsafe test database name: {database!r}")
    with psycopg.connect(
        host=parsed.host or "localhost",
        port=parsed.port or 5432,
        user=parsed.username,
        password=parsed.password,
        dbname="postgres",
        autocommit=True,
    ) as connection:
        exists = connection.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (database,)
        ).fetchone()
        if exists is None:
            connection.execute(f'CREATE DATABASE "{database}"')


TEST_DATABASE_URL = _resolve_test_database_url()
_ensure_database_exists(TEST_DATABASE_URL)

# These overrides must happen before any clearflow module captures settings or creates engines.
os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DATABASE_URL": TEST_DATABASE_URL,
        "TEST_DATABASE_URL": TEST_DATABASE_URL,
        "REDIS_ENABLED": "false",
        "REDIS_URL": "redis://127.0.0.1:6399/15",
        "RATE_LIMIT_ENABLED": "false",
        "IDEMPOTENCY_CACHE_ENABLED": "false",
        "OUTBOX_DISPATCH_ENABLED": "false",
        "BCRYPT_ROUNDS": "4",
        "SECRET_KEY": "test-only-clearflow-secret-0123456789abcdef0123456789abcdef",
        "LLM_PROVIDER": "mock",
    }
)

_alembic_config = Config(str(ROOT / "alembic.ini"))
_alembic_config.set_main_option("script_location", str(ROOT / "alembic"))
_alembic_config.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
command.upgrade(_alembic_config, "head")

from clearflow.core.database import SessionLocal, engine  # noqa: E402
from clearflow.core.security import Role, hash_password  # noqa: E402
from clearflow.main import app  # noqa: E402
from clearflow.models import Base, FXRate, User  # noqa: E402
from clearflow.models.enums import Currency  # noqa: E402
from clearflow.schemas.account import AccountCreate  # noqa: E402
from clearflow.schemas.transfer import TransferRequest  # noqa: E402
from clearflow.services import ledger as ledger_service  # noqa: E402
from clearflow.services.ledger import IdempotentOutcome  # noqa: E402

TEST_PASSWORD = "StrongPass123!"
_TABLE_NAMES = ", ".join(f'"{table.name}"' for table in reversed(Base.metadata.sorted_tables))


def truncate_all_tables() -> None:
    with engine.begin() as connection:
        connection.execute(text(f"TRUNCATE TABLE {_TABLE_NAMES} RESTART IDENTITY CASCADE"))


@pytest.fixture(autouse=True)
def clean_database() -> Iterator[None]:
    truncate_all_tables()
    yield


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def seeded_users() -> dict[str, User]:
    users: dict[str, User] = {}
    with SessionLocal() as session:
        for role in Role:
            user = User(
                email=f"{role.value}@test.clearflow.local",
                password_hash=hash_password(TEST_PASSWORD),
                role=role.value,
                is_active=True,
            )
            session.add(user)
            users[role.value] = user
        session.commit()
    return users


def login_headers(client: TestClient, email: str, password: str = TEST_PASSWORD) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        data={"username": email, "password": password},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
def headers(client: TestClient, seeded_users: dict[str, User]) -> dict[str, dict[str, str]]:
    return {
        role: login_headers(client, user.email, TEST_PASSWORD)
        for role, user in seeded_users.items()
    }


@pytest.fixture
def account_factory(
    seeded_users: dict[str, User],
) -> Callable[..., Any]:
    counter = itertools.count(1)

    def _make(
        *,
        owner: str = "Test Owner",
        currency: str = "EUR",
        opening: Decimal | int | str | None = None,
        iban: str | None = None,
        code: str | None = None,
        actor: User | None = None,
    ) -> Any:
        index = next(counter)
        account_iban = iban or f"DE00{index:018d}"
        account_code = code or f"ACC_{index}"
        actor_user = actor or seeded_users["operator"]
        with SessionLocal() as session:
            actor_row = session.get(User, actor_user.id)
            assert actor_row is not None
            account = ledger_service.create_account(
                session,
                actor=actor_row,
                data=AccountCreate(
                    account_code=account_code,
                    owner_name=owner,
                    iban=account_iban,
                    currency=Currency(currency),
                ),
            )
            if opening is not None and Decimal(str(opening)) > 0:
                ledger_service.fund_account_opening(
                    session,
                    actor=actor_row,
                    account_id=account.id,
                    amount=Decimal(str(opening)),
                )
            return account

    return _make


@pytest.fixture
def fx_rates(seeded_users: dict[str, User]) -> None:
    with SessionLocal() as session:
        session.add_all(
            [
                FXRate(
                    base_currency=Currency.EUR.value,
                    quote_currency=Currency.USD.value,
                    rate=Decimal("1.07500000"),
                    mid_rate=Decimal("1.08000000"),
                    source="test",
                    updated_by=seeded_users["compliance_officer"].id,
                ),
                FXRate(
                    base_currency=Currency.USD.value,
                    quote_currency=Currency.CNY.value,
                    rate=Decimal("7.17000000"),
                    mid_rate=Decimal("7.20000000"),
                    source="test",
                    updated_by=seeded_users["compliance_officer"].id,
                ),
            ]
        )
        session.commit()


@pytest.fixture
def transfer_via_service(
    seeded_users: dict[str, User],
) -> Callable[..., IdempotentOutcome]:
    def _transfer(
        from_account_id: int,
        to_account_id: int,
        amount: Decimal | str,
        *,
        external_ref: str | None = None,
        description: str = "test transfer",
        idem_key: str | None = None,
    ) -> IdempotentOutcome:
        with SessionLocal() as session:
            actor = session.get(User, seeded_users["operator"].id)
            assert actor is not None
            return ledger_service.execute_transfer(
                session,
                actor=actor,
                request=TransferRequest(
                    from_account_id=from_account_id,
                    to_account_id=to_account_id,
                    amount=Decimal(str(amount)),
                    description=description,
                    external_ref=external_ref,
                ),
                idem_key=idem_key or f"test-{uuid.uuid4()}",
                cache=None,
            )

    return _transfer
