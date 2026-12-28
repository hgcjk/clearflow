# ClearFlow

**Idempotent Payment Ledger, ISO 20022 Reconciliation & Real-Time AML Monitoring**

ClearFlow is a production-oriented reference implementation of the financial
back-office controls a European bank, FinTech, or audit team expects to see in
a payment platform:

- a multi-currency **double-entry ledger** using `Decimal` and PostgreSQL `NUMERIC(20,4)`;
- **idempotent transfers** enforced by a database unique key and **deadlock-free ordered row locks**;
- **transactional outbox** events committed atomically with business state;
- automated **ISO 20022 `camt.053` reconciliation** with five explicit statuses and CSV/JSON export;
- **real-time AML rules** for high-value payments, structuring/smurfing, and sanctions screening;
- **RBAC** plus **four-eyes approval** enforced in both application code and a PostgreSQL `CHECK` constraint;
- a **SHA-256 hash-chained audit log** with `/api/v1/audit/verify` tamper detection;
- an auditable **AI Compliance Copilot** with deterministic mock mode and an OpenAI-compatible real provider;
- Alembic migrations, PostgreSQL 16 + Redis 7 Docker Compose, GitHub Actions CI, and a full `pytest` suite.

All sanctions data and AI output in this repository are simulated and advisory.
The project is a reference/demo system, not a certified production banking platform.

## Architecture

```mermaid
flowchart TD
    Client["Client / Swagger UI / Batch Job"] --> API["FastAPI Layer<br/>JWT Auth + RBAC + Idempotency + Rate Limit"]

    API --> Ledger["Double-Entry Ledger Engine<br/>Decimal + NUMERIC(20,4)<br/>Ordered row locks + Outbox"]
    API --> Recon["ISO 20022 Reconciliation<br/>camt.053 XML parser + 5-status matcher"]
    API --> AML["AML & Case Engine<br/>High-value / Smurfing / Sanctions<br/>Four-Eyes approval"]

    Ledger --> PG[("PostgreSQL 16<br/>ACID + Constraints + Numeric")]
    Recon --> PG
    AML --> PG

    Ledger --> Audit["Hash-Chained Audit Log<br/>SHA-256 + advisory serialisation"]
    Recon --> Audit
    AML --> Audit
    Audit --> PG

    API --> Redis[("Redis 7<br/>Idempotency fast path<br/>Rate limiting<br/>Outbox stream")]
    AML --> Copilot["AI Compliance Copilot<br/>SAR draft & root-cause analysis<br/>Mock or OpenAI-compatible"]
    Recon --> Copilot
    Copilot --> Audit
```

## Quick Start

Prerequisites: [uv](https://docs.astral.sh/uv/), Python 3.12+, Docker Desktop/Engine, and Git. Commands below work
from the repository root in PowerShell or a POSIX shell.

### Option A — local environment with `uv`

```powershell
uv sync
Copy-Item .env.example .env           # POSIX: cp .env.example .env
docker compose up -d db redis
uv run alembic upgrade head
uv run python -m clearflow.cli seed-demo
uv run uvicorn clearflow.main:app --reload
```

Open <http://127.0.0.1:8000/docs> for Swagger UI and
<http://127.0.0.1:8000/health> for health checks.

If port `5432`, `6379` or `8000` is already occupied locally, set
`POSTGRES_PORT`, `REDIS_PORT` and/or `APP_PORT` for Compose and update
`DATABASE_URL` / `REDIS_URL` in your local `.env` to the same ports. Those local
overrides are not committed.

### Option B — full Docker Compose stack

```powershell
Copy-Item .env.example .env
docker compose up -d --build
docker compose exec app python -m clearflow.cli seed-demo
```

The stack contains `postgres:16-alpine`, `redis:7-alpine`, and the multi-stage
ClearFlow application image. The app runs `alembic upgrade head` before starting
Uvicorn. Compose overrides database/Redis hosts with `db` and `redis`; `.env`
holds local secrets such as `SECRET_KEY` and optional LLM credentials.

### Demo credentials and one-command demo

`seed-demo` is idempotent and creates four users with the password from
`DEMO_PASSWORD` (default `ClearFlow-Demo-2026!`):

| Role | Email | Main responsibility |
| :--- | :--- | :--- |
| `operator` | `operator@clearflow.dev` | Create accounts and initiate transfers |
| `analyst` | `analyst@clearflow.dev` | Reconcile statements, investigate AML cases, call Copilot |
| `compliance_officer` | `compliance@clearflow.dev` | Manage FX rates, final four-eyes AML decision, audit verification |
| `auditor` | `auditor@clearflow.dev` | Global read-only access, export and audit-chain verification |

It also creates EUR/USD/CNY demo customer accounts, system ledger accounts,
six FX rate pairs, opening-capital entries, and two balanced transfers matching
`samples/camt053_clean.xml`.

```powershell
uv run python scripts/demo.py
```

The demo script logs in as each role, reconciles the clean statement, executes
an FX conversion, triggers a high-value AML hold, records an analyst opinion,
obtains a four-eyes approval, runs the mock Compliance Copilot, and verifies the
audit chain. It never calls an external AI service.

## API Overview

All business endpoints are under `/api/v1`. Except for registration and login,
requests need a JWT bearer token. Use Swagger UI for the generated OpenAPI
schema.

### Authentication

```bash
curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -d "username=operator@clearflow.dev&password=ClearFlow-Demo-2026!"
```

```bash
TOKEN="<access_token>"
curl -s http://localhost:8000/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

`POST /api/v1/auth/register` self-registers an `operator` only. Privileged roles
must be provisioned with `python -m clearflow.cli create-user --email ... --role ... --password ...`.

### Accounts and FX rates

| Method | Path | Purpose | Permission |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/accounts` | List accounts with live balances | `accounts:read` |
| `POST` | `/api/v1/accounts` | Create a customer EUR/USD/CNY account | `accounts:create` (operator) |
| `GET` | `/api/v1/accounts/{id}` | Get one account | `accounts:read` |
| `GET` | `/api/v1/fx-rates` | List current rate snapshots | `fx_rates:read` |
| `PUT` | `/api/v1/fx-rates/{base}/{quote}` | Upsert execution and mid rate | `fx_rates:manage` (compliance) |

### Transfers, ledger, idempotency and reversal

```bash
curl -s -X POST http://localhost:8000/api/v1/transfers \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: transfer-2026-0001" \
  -H "Content-Type: application/json" \
  -d '{"from_account_id":14,"to_account_id":13,"amount":"125.50","description":"Customer payment","external_ref":"E2E-2026-0001"}'
```

```bash
curl -s -X POST http://localhost:8000/api/v1/transfers/7/reverse \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: reversal-2026-0001" \
  -H "Content-Type: application/json" \
  -d '{"reason":"Duplicate settlement identified during reconciliation"}'
```

`Idempotency-Key` is mandatory on transfer and reversal endpoints. Replaying the
same key, actor and canonical payload returns the original HTTP status and JSON
body with `Idempotency-Replayed: true`. Reusing a key with a different payload
or actor returns `409 Conflict`. Failed requests roll back their key reservation,
so a transient failure can be retried safely.

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `POST` | `/api/v1/transfers` | Balanced same-currency or FX transfer |
| `POST` | `/api/v1/transfers/{entry_id}/reverse` | Append-only reversing journal entry |
| `GET` | `/api/v1/transfers/{entry_id}` | Entry detail with ledger lines |
| `GET` | `/api/v1/ledger/entries` | List journal entries |
| `GET` | `/api/v1/ledger/entries/{entry_id}` | Journal entry with lines |

### ISO 20022 `camt.053` reconciliation

| Method | Path | Purpose | Permission |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/reconciliation/upload` | Parse and reconcile an uploaded XML statement | `reconciliation:upload` (analyst, compliance) |
| `GET` | `/api/v1/reconciliation/runs` | List reconciliation runs | `reconciliation:read` |
| `GET` | `/api/v1/reconciliation/runs/{id}` | Run detail and discrepancy items | `reconciliation:read` |
| `GET` | `/api/v1/reconciliation/runs/{id}/export?format=csv` | CSV discrepancy report (`format=json` supported) | `reconciliation:export` |

```bash
curl -s -X POST http://localhost:8000/api/v1/reconciliation/upload \
  -H "Authorization: Bearer $ANALYST_TOKEN" \
  -F "file=@samples/camt053_discrepancies.xml;type=application/xml"
```

The matcher emits one of five statuses per item:

| Status | Meaning |
| :--- | :--- |
| `matched` | Reference, direction, amount and currency all agree |
| `amount_mismatch` | Reference exists, but amount, currency, or direction differs |
| `missing_in_ledger` | Bank-cleared transaction has no internal entry with that `EndToEndId` |
| `missing_in_bank` | Posted internal entry with an external reference is absent from the statement |
| `duplicate_external_tx` | The same `EndToEndId` appears more than once in the bank statement |

Uploads are guarded by a byte limit, reject DTD/ENTITY declarations, require a
single `Stmt`, and persist runs and items. The clean sample reconciles two
matched items. `camt053_discrepancies.xml` plus the accompanying demo/test data
produces all five statuses. `camt053_missing_duplicates.xml` focuses on missing
and duplicate flows. CSV cells are escaped against spreadsheet formula injection.

### AML cases and four-eyes approval

| Method | Path | Purpose | Permission |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/aml/cases` | List cases; operators see only cases they originated | own/all AML read |
| `GET` | `/api/v1/aml/cases/counts` | Case counts by status | own/all AML read |
| `GET` | `/api/v1/aml/cases/{id}` | Case detail, rules, risk score and notes | own/all AML read |
| `POST` | `/api/v1/aml/cases/{id}/opinions` | Analyst investigation note; moves `open` to `under_review` | `aml:review` (analyst, compliance) |
| `POST` | `/api/v1/aml/cases/{id}/decision` | Approve and settle, or reject and refund | `aml:decide` (compliance only) |

```bash
curl -s -X POST http://localhost:8000/api/v1/aml/cases/1/decision \
  -H "Authorization: Bearer $COMPLIANCE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"decision":"approve","note":"MLRO confirmed source of funds; release to beneficiary."}'
```

A transfer that hits any AML rule debits the originator and credits a
currency-specific `SYS_AML_SUSPENSE_*` account. The destination is not credited
until a compliance officer approves the case. Approval creates a separate
settlement journal entry; rejection creates an append-only refund (reversal)
entry. The originator can never decide their own case: this is rejected in
`services/aml.py`, in API permissions, and by
`CHECK (reviewed_by IS NULL OR reviewed_by <> created_by)` on `aml_cases`.

AML rules are configurable through `.env`:

- **High-value:** single transfer with EUR-equivalent amount strictly greater than `10,000 EUR`.
- **Structuring / smurfing:** at least three transfers in the sliding `24h` window, each
  between `7,000` and `9,999 EUR`, with a cumulative amount strictly greater than `10,000 EUR`.
- **Sanctions:** normalized and fuzzy counterparty-name matching plus IBAN country
  matching against `samples/sanctions_list.json` (simulated data only).

Any triggered rule opens an `aml_case` with a 0–100 risk score; rule weights are
high-value `40`, structuring `50`, and sanctions `70`, capped at `100`.
Non-EUR transfers are converted to EUR using current FX rate snapshots.

### AI Compliance Copilot

| Method | Path | Purpose | Permission |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/copilot/investigate/aml/{case_id}` | Structured AML/SAR draft | `copilot:investigate` (analyst, compliance) |
| `POST` | `/api/v1/copilot/investigate/recon/{run_id}` | Structured reconciliation root-cause report | `copilot:investigate` |
| `GET` | `/api/v1/copilot/investigations` | List stored investigations | `copilot:read` |
| `GET` | `/api/v1/copilot/investigations/{id}` | Retrieve a stored structured report | `copilot:read` |

Default configuration is `LLM_PROVIDER=mock`, which deterministically builds a
validated `CopilotReport` from actual ledger/case/reconciliation data and needs
no API key. Set:

```dotenv
LLM_PROVIDER=openai_compatible
LLM_API_KEY=your-key
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
```

to call a Chat Completions-compatible endpoint with `response_format:
{"type":"json_object"}`. The response is parsed and validated against a strict
Pydantic schema (`extra="forbid"`, required report type/subject, type-specific
SAR or root-cause section). Invalid output, subject mismatch, HTTP errors and a
missing key fail closed with `502` and are still recorded in the audit chain as
`copilot.investigation.failed`.

Every provider call records the prompt summary, full-prompt SHA-256, provider,
model and structured output in `copilot_investigations` and `audit_logs` in the
same database transaction. Copilot output is explicitly advisory; it never
approves payments and cannot mutate AML case state. Human review is mandatory.

### Audit chain

| Method | Path | Purpose | Permission |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/v1/audit/logs` | List audit events newest-first | `audit:read` (compliance, auditor) |
| `GET` | `/api/v1/audit/verify` | Recompute and verify the full chain | `audit:verify` (compliance, auditor) |

Each `audit_logs` row stores `seq_no`, `actor_id`, action, entity type/id,
canonical JSON payload, `created_at`, `prev_hash`, and `curr_hash`, where:

```text
curr_hash = SHA256(prev_hash | entity_type | entity_id | action | actor_id
                   | canonical_json(payload_json) | created_at)
```

The genesis `prev_hash` is 64 zeroes and `created_at` is canonicalized as a
six-microsecond UTC timestamp. Chain appends acquire a transaction-scoped
PostgreSQL advisory lock, and `seq_no` plus `curr_hash` are unique. A direct SQL
change to a payload or timestamp makes that row's recomputed hash differ;
`/audit/verify` returns `valid: false` with the exact `first_invalid_audit_id`
and sequence number. Deleting a row is detected as a sequence gap or broken
previous-hash link.

## Financial and Engineering Controls

### 1. Decimal and database precision

- Monetary inputs and calculations use Python `Decimal`; no binary float is
  accepted on financial paths.
- All money columns are PostgreSQL `NUMERIC(20,4)`; FX rates are `NUMERIC(24,8)`;
  values are rounded with `ROUND_HALF_UP` only at explicit boundaries.
- Pydantic request schemas enforce positive amounts, max 4 decimal places, and
  supported currencies (`EUR`, `USD`, `CNY`).

### 2. Double-entry invariant

- Every `JournalEntry` has two or more `ledger_lines`.
- For **each currency separately**, `SUM(debit) == SUM(credit)` is checked in
  `validate_double_entry_lines` before rows or balances are written; unbalanced
  entries raise `422 unbalanced_journal_entry` and roll back.
- Customer accounts cannot go negative. System accounts (FX clearing, FX P&L,
  AML suspense, opening equity) may carry opposite positions.
- `ledger_lines` is append-only: a PostgreSQL trigger blocks every `UPDATE` and
  `DELETE`. Corrections use a reversal journal entry and never edit history.

### 3. FX conversion

For a cross-currency transfer, EUR `100.00` to USD at execution rate `1.0750`
and mid rate `1.0800` produces:

| Currency | Debit | Credit |
| :--- | :--- | :--- |
| EUR | Customer source `100.0000` | FX clearing EUR `100.0000` |
| USD | FX clearing USD `108.0000` | Customer destination `107.5000` + FX P&L USD `0.5000` |

Both currency groups balance independently. The execution/mid spread is
recognised in the destination-currency `SYS_FX_PNL_*` account. Direct rates are
used when present; inverse pairs are derived when absent. The rate snapshot is
stored on the entry so an AML settlement uses the original quote.

### 4. Idempotency and concurrency

- `idempotency_keys.idem_key` is unique. `INSERT ... ON CONFLICT DO NOTHING
  RETURNING` atomically reserves a key; concurrent requests wait for the winner,
  then read its stored status/body. Request hashes include actor and canonical
  payload, so a different actor or payload gets `409`.
- Responses are stored as JSONB with status `201`. Redis provides an optional
  fast-path cache, but never the source of truth; cache or Redis unavailability
  degrades open to PostgreSQL.
- Transfers lock all involved account rows with `SELECT ... FOR UPDATE` in
  **ascending `account_id` order** (`lock_accounts`). This breaks circular waits
  between A→B and B→A transfers. The lock query uses `populate_existing=True` so
  SQLAlchemy refreshes stale identity-map balances after waiting for a lock; the
  concurrency tests specifically exercise this.
- Structuring evaluation runs after the source row lock is held, so concurrent
  transfers from the same account cannot slip past the window threshold.
- Lock order is consistent: idempotency row → sorted account rows → audit-chain
  advisory lock.

### 5. Transactional outbox

Business state, audit events and `outbox_events` rows commit in one PostgreSQL
transaction. The dispatcher uses `FOR UPDATE SKIP LOCKED`, publishes envelopes
to the Redis Stream `clearflow:outbox`, marks `published`, and retries failures
up to 5 attempts before marking `failed`. Enable the in-process poller with
`OUTBOX_DISPATCH_ENABLED=true` (Compose does this), or run
`python -m clearflow.cli dispatch-outbox` once.

### 6. RBAC permissions

| Capability | operator | analyst | compliance_officer | auditor |
| :--- | :---: | :---: | :---: | :---: |
| Read accounts / ledger / FX rates | ✓ | ✓ | ✓ | ✓ |
| Create accounts | ✓ | — | — | — |
| Create / reverse transfers | ✓ | — | — | — |
| Upload reconciliation | — | ✓ | ✓ | — |
| Read / export reconciliation | — | ✓ | ✓ | ✓ |
| Read all AML cases | — (own only) | ✓ | ✓ | ✓ |
| Add AML investigation opinion | — | ✓ | ✓ | — |
| Final AML decision | — | — | ✓ | — |
| Manage FX rates | — | — | ✓ | — |
| Investigate with Copilot | — | ✓ | ✓ | — |
| Read Copilot investigations | — | ✓ | ✓ | ✓ |
| Read audit log / verify chain | — | — | ✓ | ✓ |

## Project Layout

```text
clearflow/
├── .github/workflows/ci.yml       # ruff, mypy, alembic, pytest coverage
├── alembic/
│   ├── env.py
│   ├── script.py.mako
│   └── versions/                  # initial schema + append-only ledger trigger
├── samples/
│   ├── camt053_clean.xml
│   ├── camt053_discrepancies.xml
│   ├── camt053_missing_duplicates.xml
│   └── sanctions_list.json        # simulated screening data
├── scripts/demo.py                # one-command end-to-end demo
├── src/clearflow/
│   ├── main.py                    # FastAPI app, lifespan, health, outbox poller
│   ├── cli.py                     # seed-demo, create-user, dispatch-outbox, verify-audit
│   ├── core/                      # config, database, Redis, security/RBAC, errors
│   ├── models/                    # SQLAlchemy 2 ORM models by domain
│   ├── schemas/                   # Pydantic v2 API and Copilot contracts
│   ├── services/                  # ledger, reconciliation, aml, audit, copilot, outbox
│   └── api/v1/                    # auth, accounts, transfers, reconciliation, aml, audit, copilot
├── tests/
│   ├── conftest.py                # independent PostgreSQL test DB + Alembic + fixtures
│   ├── unit/                      # accounting, FX, AML, XML, security, Redis tests
│   ├── integration/               # API, RBAC, four-eyes, reconciliation, Copilot, CLI/outbox
│   └── test_concurrency_and_tamper.py
├── .env.example
├── .gitignore
├── alembic.ini
├── docker-compose.yml             # PostgreSQL 16 + Redis 7 + app
├── Dockerfile                     # multi-stage, non-root runtime
└── pyproject.toml
```

## Database Schema

The initial migration creates:

- `users`
- `accounts`, `journal_entries`, `ledger_lines`, `idempotency_keys`, `fx_rates`, `outbox_events`
- `reconciliation_runs`, `reconciliation_items`
- `aml_cases`, `aml_case_notes`
- `audit_logs`
- `copilot_investigations`

Key database-level protections include unique email/IBAN/account code, unique
journal reference, unique `Idempotency-Key`, `NUMERIC(20,4)` monetary columns,
positive-amount checks, restricted enum-like `CHECK` constraints, the four-eyes
constraint, unique audit sequence and hash, and the append-only trigger on
`ledger_lines`.

## Testing and CI

The test suite uses a dedicated PostgreSQL database (derived as
`<DATABASE_URL database>_test` unless `TEST_DATABASE_URL` is set), runs Alembic
migrations, and truncates all application tables between tests. Redis is
disabled in the default integration configuration to prove fail-open
degradation; Redis behaviour is tested separately with `fakeredis`.

```bash
uv run ruff check .
uv run mypy src
uv run pytest --cov=clearflow --cov-report=term-missing
```

Current verified suite: **117 tests pass, 93.02% combined line/branch coverage**
with `pytest --cov=clearflow --cov-report=term-missing`. Covered behaviour includes:

- double-entry balance errors, multi-currency FX clearing and realised P&L;
- amount precision, idempotent replay/conflict, actor isolation, and failed-request retry;
- 20-thread same-key transfer stress (one entry, 19 replays);
- 20-thread concurrent debit stress (exactly 10 of 20 debits succeed against a 100 EUR balance, no overdraft);
- 100 bidirectional concurrent transfers with no deadlock and preserved total balance;
- five-status reconciliation with clean, discrepancy and missing/duplicate XML samples;
- CSV formula-injection escaping and upload size/DTD/parse rejection;
- high-value, smurfing, and sanctions screening plus hold/approve/reject settlement flows;
- cross-currency AML settlement using the persisted FX rate snapshot after the market rate moves;
- RBAC isolation, application-level self-approval rejection, and the PostgreSQL four-eyes `CHECK`;
- direct SQL mutation/deletion tamper detection with exact audit IDs;
- mock and OpenAI-compatible Copilot success/failure paths and audit-chain integration;
- outbox dispatch, retries and Redis fail-open cache/rate-limiter behaviour;
- idempotent demo seeding and CLI user/audit commands.

GitHub Actions (`.github/workflows/ci.yml`) starts PostgreSQL 16 and Redis 7 service
containers, installs the project, then runs:

```text
ruff check . → mypy src → alembic upgrade head
→ pytest --cov=clearflow --cov-report=term-missing --cov-fail-under=80
```

## Configuration Reference

See `.env.example` for all settings and defaults. Important groups:

- `DATABASE_URL`, `TEST_DATABASE_URL`, `REDIS_URL`, `REDIS_ENABLED`
- `SECRET_KEY`, `JWT_ALGORITHM`, `ACCESS_TOKEN_EXPIRE_MINUTES`, `BCRYPT_ROUNDS`
- `IDEMPOTENCY_CACHE_ENABLED`, `RATE_LIMIT_ENABLED`, `RATE_LIMIT_TRANSFER_REQUESTS`, `RATE_LIMIT_LOGIN_REQUESTS`
- `AML_HIGH_VALUE_THRESHOLD_EUR`, `AML_STRUCTURING_LOWER_EUR`, `AML_STRUCTURING_UPPER_EUR`,
  `AML_STRUCTURING_CUMULATIVE_THRESHOLD_EUR`, `AML_STRUCTURING_WINDOW_HOURS`,
  `AML_STRUCTURING_MIN_TRANSACTIONS`, `AML_SANCTIONS_FUZZY_THRESHOLD`, `AML_SANCTIONS_LIST_PATH`
- `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_TIMEOUT_SECONDS`, `LLM_MOCK_MODEL`
- `OUTBOX_DISPATCH_ENABLED`, `OUTBOX_POLL_INTERVAL_SECONDS`, `OUTBOX_BATCH_SIZE`, `OUTBOX_STREAM_NAME`
- `MAX_STATEMENT_BYTES`

In `ENVIRONMENT=production`, startup validation rejects the development default
secret and requires an API key when `LLM_PROVIDER=openai_compatible`.

## Operational CLI

```bash
uv run python -m clearflow.cli seed-demo
uv run python -m clearflow.cli create-user --email ops@example.com --role compliance_officer --password '<strong-password>'
uv run python -m clearflow.cli dispatch-outbox
uv run python -m clearflow.cli verify-audit
```

`verify-audit` exits non-zero when the chain is invalid.

## Production Hardening Notes

This reference implementation deliberately keeps deployment simple. Before
using it with real funds or personal data, add at least: secret-manager/KMS key
handling, TLS termination and trusted proxy configuration, per-tenant database
isolation, externalised sanctions-list ingestion with versioned licensing,
independent audit-chain anchoring outside the database, asynchronous outbox
workers with dead-letter operations, backup/PITR drills, observability, and
independent security/accounting review. The bundled sanctions list, demo
credentials and deterministic mock AI output are for local demonstration and
testing only.
