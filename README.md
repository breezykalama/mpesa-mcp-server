# M-Pesa MCP Server

[![CI](https://github.com/breezykalama/mpesa-mcp-server/actions/workflows/ci.yml/badge.svg)](https://github.com/breezykalama/mpesa-mcp-server/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)

> **Not production-ready.** This repository is a production-shaped prototype. A hardened production configuration can now start (MVP activation E1), but it cannot send payments: `GOVERNED_EXECUTION_ENABLED=true` is refused, and the durable payment controls described below are not yet wired into a live payment path. See [Production Readiness](#10-production-readiness).

## Contents

1. [Project Overview](#1-project-overview)
2. [Core Capabilities](#2-core-capabilities)
3. [Architecture](#3-architecture)
4. [Payment Lifecycle](#4-payment-lifecycle)
5. [Security and Financial Safety](#5-security-and-financial-safety)
6. [Getting Started](#6-getting-started)
7. [API and MCP Reference](#7-api-and-mcp-reference)
8. [Testing and Quality](#8-testing-and-quality)
9. [Implementation Status and Roadmap](#9-implementation-status-and-roadmap)
10. [Production Readiness](#10-production-readiness)

## 1. Project Overview

M-Pesa MCP Server is a Python backend that exposes guarded payment workflows to AI agents through the [Model Context Protocol](https://modelcontextprotocol.io/) (MCP), and to human operators through a FastAPI HTTP API. The first payment rail is Safaricom M-Pesa via the Daraja API.

The project explores AI-native financial infrastructure. An agent may check a payment's status or ask for analytics. It can never *authorize* a payment: approval belongs to authenticated humans, and payment execution sits behind services and provider adapters that the agent cannot reach. Since E3.3b the MCP payment tools also refuse to *request* payments, because MCP callers have no authenticated requester identity (see [Payment Lifecycle](#4-payment-lifecycle)).

The repository has two layers:

- **The live application.** MCP tools, operator and approval HTTP routes, callbacks, reconciliation, receipts and analytics. It runs in mock mode by default, with Daraja sandbox support.
- **Durable governance infrastructure** on PostgreSQL. This includes:
  - governed payment admission (requester-scoped payment intents bound to durable approval requests);
  - human approvals with quorum and requester-approver separation;
  - exclusive execution claims, attempts and append-only evidence;
  - execution preparation and controlled single-dispatch provider submission;
  - recovery cases and investigations.

  Much of this layer is implemented and tested but **isolated**: no entry point initiates or executes payments through it yet. [Payment Lifecycle](#4-payment-lifecycle) states exactly which stages are wired. **No route, MCP tool or worker can submit a payment to a provider.**

## 2. Core Capabilities

| Capability | What exists | Wired into the live app? |
| --- | --- | --- |
| M-Pesa / Daraja integration | `RealDarajaClient`: sandbox and production-mode OAuth, STK Push, Transaction Status, STK Push Query, timeouts, circuit breaker, normalized error categories. `MockDarajaClient` for local use. `DarajaPaymentProvider` adapter, plus an `AirtelMoneyMockProvider` that demonstrates multiple rails. | Yes (mock by default) |
| MCP tools | 8 tools ([reference](#mcp-tools)). No approval tools: approve and reject are permanently forbidden to agents. The two payment tools validate input and then fail closed (`payment_initiation_unavailable`). | Yes (payment tools refuse) |
| HTTP APIs | Operator, approval, durable-approval, recovery-case, callback and health routes ([reference](#http-routes)). | Yes |
| Legacy in-memory approvals | Process-local requests. Nothing creates them since E3.3b. Listing, reading, rejecting and expiring remain; approving is retired (`410 Gone`). They never execute a payment. | Read and reject only |
| Governed payment admission | `PaymentAdmissionService` (E3.3a/b) turns a validated request from a verified requester into one canonical, requester-scoped payment intent and its pending durable approval request. Every amount needs human approval. | Isolated: no entry point is connected |
| Durable human approvals | PostgreSQL approval requests with a canonical payload hash, a snapshot of the policy, append-only decisions, and expiry by the database clock. | Decisions only, through `/durable-approvals` (`STORAGE_MODE=postgres`). Nothing in the app creates durable requests yet. |
| Approval quorum and authorization | Distinct verified human reviewers (OIDC JWKS, trusted issuer, approver role), bound to the payload hash; any rejection is final. The verified requester of an admitted payment can never approve it. | Durable decisions: yes. |
| Execution claims and attempts | One exclusive claim per approved request, protected by a token. One execution attempt per claim. Append-only, unverified evidence. | Isolated |
| Durable payment preparation | One locked transaction binds a payment intent to its approval, claim and attempt; at most one preparation per intent. | Isolated |
| Controlled provider submission | Dispatch of a prepared payment, at most once, through the provider adapter, with a durable state machine and an external-call boundary. | Isolated |
| Provider correlation and evidence | Correlation of provider observations to attempts, STK Push Query evidence, and a conservative financial-outcome assessment. | Used by the recovery API |
| Reconciliation | `ReconciliationService` detects mismatches between local and provider status and stale pending transactions over the transactions table. | Yes (MCP tool and admin route) |
| Recovery cases and investigations | Durable recovery cases with append-only history, and investigations by an operator using read-only STK Push Query. | Inspection and investigation API: yes. Opening cases: isolated. |
| Authenticated operator recovery API | `/api/v1/operator/recovery-cases`: approver role, verified OIDC JWKS human, trusted issuer, scoped to the operator's issuer. | Yes (`STORAGE_MODE=postgres`; investigations need a real Daraja client) |
| Callbacks | STK callback route with an optional shared secret, replay protection, source-verification modes and amount/phone consistency checks. Legacy callbacks update the transactions table; a callback whose `CheckoutRequestID` is registered to a governed dispatch is recorded as unverified evidence instead (E3.5b). | Yes |
| Operator consoles | A React dashboard (`frontend/`) and a minimal HTML console at `/operator/ui`. | Yes (demo) |

## 3. Architecture

```mermaid
flowchart TB
    agent["AI agent / MCP client"] --> mcp["FastMCP server<br/>app/mcp"]
    operator["Human operator"] --> http["FastAPI routes<br/>app/approvals, app/operator"]
    provider_cb["M-Pesa callbacks"] --> cb["Callback route<br/>app/callbacks"]

    http --> auth["Operator authentication and RBAC<br/>token, development OIDC, OIDC JWKS<br/>app/auth"]

    mcp --> policy["Tool policy and rate limits<br/>app/policy, app/rate_limit"]
    policy --> refused["Payment tools fail closed<br/>no service, admission or provider"]
    policy --> services["Status, receipts, analytics, reconciliation<br/>app/services, app/reconciliation"]
    auth --> services
    services --> adapter["PaymentProviderProtocol<br/>DarajaPaymentProvider / Airtel mock<br/>status queries only<br/>app/payments/providers.py"]
    adapter --> daraja["Daraja client<br/>mock, sandbox, production mode<br/>app/daraja"]
    services --> txstore["Transactions and audit<br/>memory or PostgreSQL<br/>app/storage, app/audit"]
    cb --> txstore

    subgraph durable["Durable PostgreSQL controls (STORAGE_MODE=postgres)"]
        admission["Payment admission (E3.3a/b)"]
        dapprovals["Durable approvals and decisions<br/>app/approvals/postgres_repository.py"]
        claims["Execution claims (E1)"]
        evidence["Attempts and evidence (E2.1)"]
        prep["Execution preparation (E3.1)"]
        submit["Controlled submission (E3.2)"]
        recovery["Recovery cases and investigations (E2.3)"]
    end

    auth --> dapprovals
    admission -.-> dapprovals
    auth --> recovery
    dapprovals -.-> prep
    prep -.-> claims
    prep -.-> evidence
    submit -.-> adapter
    submit -.-> evidence
    recovery --> evidence

    classDef isolated stroke-dasharray: 5 5;
    class admission,claims,prep,submit isolated;
```

Solid arrows are wired in the running application. Dashed boxes and arrows are implemented and tested but not called by any entry point. The only code that calls the provider's payment-submission method is the isolated controlled submission (E3.2); `tests/unit/test_provider_entry_points.py` pins this.

| Component | Location | Notes |
| --- | --- | --- |
| MCP server and tools | [`app/mcp/`](app/mcp/) | Thin wrappers that validate input, apply tool policy and rate limits, then delegate to services. The payment tools delegate to nothing and refuse. |
| HTTP application | [`app/main.py`](app/main.py) | Mounts callback, approval, durable-approval, operator, recovery-case, UI and observability routers. |
| Authentication and authorization | [`app/auth/`](app/auth/), [`app/approvals/reviewer.py`](app/approvals/reviewer.py) | Bearer token, development OIDC or OIDC JWKS (`AUTH_MODE`, `OIDC_PROVIDER_MODE`). Roles: `viewer`, `approver`, `admin`. |
| Payment admission | [`app/payments/payment_admission.py`](app/payments/payment_admission.py), [`app/safety/policy.py`](app/safety/policy.py) | Governed admission (isolated). The legacy [`PaymentService`](app/services/payment_service.py) holds no provider and refuses every request. |
| Durable approvals | [`app/approvals/`](app/approvals/) | `durable_store.py` (creation and expiry), `durable_decisions.py` (human decisions), `postgres_repository.py`. |
| Execution controls | [`app/payments/`](app/payments/) | `execution_claims.py`, `execution_evidence.py`, `execution_preparation.py`, `payment_submission.py`. |
| Correlation and outcome assessment | [`app/payments/`](app/payments/) | `provider_verification.py`, `stk_query_evidence.py`, `outcome_policy.py`, `financial_outcome.py`. |
| Recovery | [`app/payments/recovery_cases.py`](app/payments/recovery_cases.py), [`app/payments/recovery_operations.py`](app/payments/recovery_operations.py), [`app/operator/recovery_routes.py`](app/operator/recovery_routes.py) | Cases, investigations and the operator API. |
| Persistence | [`app/storage/`](app/storage/), [`alembic/versions/`](alembic/versions/) | SQLAlchemy models and Alembic migrations `0001` to `0022`. PostgreSQL triggers enforce append-only and state-machine rules. |
| Daraja provider | [`app/daraja/`](app/daraja/), [`app/payments/providers.py`](app/payments/providers.py) | Endpoints restricted to the official sandbox and production base URLs. |
| Wiring | [`app/bootstrap/container.py`](app/bootstrap/container.py) | `AppContainer` builds live dependencies. It does not build admission, claims, preparation or submission services. |

## 4. Payment Lifecycle

```mermaid
flowchart LR
    A["1. Intent<br/>governed admission"] --> B["2. Human approval"]
    B --> C["3. Durable execution preparation"]
    C --> D["4. Exclusive execution ownership<br/>claim and attempt"]
    D --> E["5. Controlled provider submission"]
    E --> F["6. Provider evidence"]
    F --> G["7. Investigation and recovery"]
```

| Stage | Durable implementation | Status in the running application |
| --- | --- | --- |
| 1. Intent | `PaymentAdmissionService` validates the requester and every field before storage, applies the amount policy, and creates the canonical intent and its pending durable approval request in one locked transaction (E3.3a). The client key is scoped to the verified requester, so unrelated requesters can never occupy or replay each other's intents; a rejected or expired approval is replayed as `approval_closed`, never as pending (E3.3b). | **Isolated.** No entry point is connected. The MCP payment tools refuse (`payment_initiation_unavailable`): MCP callers have no authenticated requester identity, so their intent keys cannot be kept apart. Direct provider initiation through `PaymentService` is retired. |
| 2. Human approval | Durable requests with a canonical SHA-256 payload hash, a quorum of distinct verified humans, and database-clock expiry. The verified requester of an admitted payment cannot approve it. | **Decisions wired.** `/durable-approvals` records decisions and never executes a payment. The legacy `POST /approvals/{id}/approve` is retired (`410 Gone`) and never calls a provider. |
| 3. Durable execution preparation | `PaymentExecutionPreparationService` re-verifies the approved request, quorum, deadline and exact intent match, and (E3.3b) requires a verified requester admission whose requester is not among the approvers. It then reserves the claim, records the attempt and writes the preparation in one transaction. An approval without a verified requester (`mcp_agent`, or no admission) is never prepared. | **Isolated.** Not built by the container. |
| 4. Exclusive execution ownership | One claim per approval and one preparation per intent, enforced by unique keys and row locks. The claim token is returned once, never re-issued, and never released or taken over. | **Isolated.** |
| 5. Controlled provider submission | `PaymentSubmissionService` checks the execution authority, claim ownership and token, and the payload. It commits `dispatch_started` with `submission_started` evidence before calling the provider once with no transaction open, then records the outcome. | **Isolated.** No HTTP or MCP entry point. |
| 6. Provider evidence | Append-only, always `unverified` evidence: submission started, outcome unknown, initiation response, STK Push Query results. Correlation to the attempt uses owner-recorded identifiers only. | **Partly wired.** The recovery API records STK Push Query evidence. The callback route records callbacks for governed dispatches (E3.5b); legacy callbacks still update only the transactions table. |
| 7. Investigation and recovery | Recovery cases opened from a conservative assessment of the outcome. Read-only investigations reserved before the provider call, with a database-clock cooldown. | **Partly wired.** The authenticated recovery API can inspect and investigate *existing* cases. Nothing in the app opens cases, and no entry point creates claims or attempts for them to refer to. |

Two properties hold throughout the durable design:

- **Acknowledgement is not completion.** An accepted STK Push request (`ResponseCode` `0` with a `CheckoutRequestID`) only means the provider accepted the request. Callbacks and STK Push Query results are recorded as unverified, provider-reported observations. No component in this repository establishes financial completion or settlement, and no verification authority exists yet.
- **No automatic resubmission.** Once a dispatch operation reaches `dispatch_started`, the request may have reached the provider. Crashes, timeouts and database failures leave it in doubt, and it is never sent again automatically. This is *at most one dispatch attempt per payment intent*; it is not exactly-once delivery, which an external provider cannot guarantee.

### Controlled submission states (E3.2)

| `payment_dispatch_operations.status` | Meaning |
| --- | --- |
| `reserved` | Committed; no provider call has started. Only the same submission key can continue it. |
| `dispatch_started` | Committed with `submission_started` evidence before the provider call. The request may have been sent. |
| `acknowledged` | The provider accepted the request and returned a `CheckoutRequestID`. Not proof of payment. |
| `provider_rejected` | The provider returned a non-zero `ResponseCode`. Unverified. |
| `uncertain` | Timeout, transport failure, or a response without usable correlation. The outcome is not established. |
| `refused` | Refused locally before the boundary; nothing was sent. |

PostgreSQL triggers enforce these transitions, require each row to match its preparation and claim owner, and forbid updates to finished rows, deletion and truncation.

## 5. Security and Financial Safety

- **Human-only approval.** No MCP tool can approve or reject. `approve_payment_request` and `reject_payment_request` are not registered, the tool policy blocks them unconditionally, and no `ENABLED_MCP_TOOLS` value re-enables them. The reviewer is always the server-authenticated principal; request bodies cannot supply it.
- **Verified OIDC/JWKS authentication.** The JWKS provider verifies token signature, issuer and audience. Only delegated user tokens (`scp` claim) count as verified humans; app-only tokens (`idtyp=app`) are application principals and cannot decide approvals. Durable decisions and the recovery API trust only `OIDC_ISSUER` with `AUTH_MODE=oidc` and `OIDC_PROVIDER_MODE=jwks`. Static tokens, the development OIDC provider and disabled auth trust no issuer.
- **Reviewer eligibility for legacy in-memory requests** (reject only; approving them is retired):

  | Authentication | Outside local development | Local development tier |
  | --- | --- | --- |
  | OIDC JWKS delegated user token | Approve and reject; counts toward quorum | Same |
  | OIDC JWKS app-only or unclassified token | Denied (`403 reviewer_not_authorized`) | Denied |
  | Static bearer token, development OIDC, disabled auth | Denied | Single-reviewer approvals only |

  See [Approval Authority](docs/security-model.md#approval-authority) and [deployment tiers](docs/security-model.md#deployment-tiers).
- **Approval and payload binding.** Durable payloads are stored canonically and hashed with SHA-256. Decisions, claims, attempts, preparations and dispatch operations all carry the hash, joined by composite foreign keys, and stored payloads are re-verified before each use. Approval rows cannot change once resolved, and their immutable fields are protected by triggers.
- **Requester-approver separation.** The verified requester of an admitted payment can never approve it. The durable decision path refuses the approval (`409 requester_self_approval`), and preparation re-checks the persisted decisions against the persisted requester, so the rule holds across processes and restarts. Payments without a verified requester are never preparable: separation cannot be established for them.
- **Execution authority is separate from approval authority.** Controlled submission accepts only an execution identity minted by its `ExecutionAuthenticator` (E3.3c, [`app/auth/execution_identity.py`](app/auth/execution_identity.py)) from a verified OIDC JWKS token. The token must be app-only (`idtyp=app`, no `scp`), issued by `OIDC_ISSUER` for `EXECUTION_OIDC_AUDIENCE` (which must differ from `OIDC_AUDIENCE`), within its lifetime, carry the `EXECUTION_REQUIRED_APP_ROLE` app role, and have a subject listed in `EXECUTION_ALLOWED_SUBJECTS`. Caller-built identity objects are refused. Submission also requires the claim-owning worker and the claim token; a claim token alone is never enough. Execution tokens are not accepted by the operator API, so the execution service cannot approve, and humans and agents cannot dispatch. The settings are empty by default, so execution stays unavailable, and nothing wires the authenticator or the service to any entry point.
- **Idempotency and concurrency controls.** Durable state changes run in READ COMMITTED transactions with row locks (`SELECT ... FOR UPDATE`) and bounded lock timeouts. Database unique keys back them up: one claim per approval, one attempt per claim, one preparation per intent, one dispatch operation per preparation and submission key. Admission's requester-scoped intent key is the primary key of `payment_intent_admissions`, so concurrent admissions of one intent resolve to a single approval request.
- **Append-only audit evidence.** Approval decisions, execution evidence, preparations, recovery-case events and finished dispatch and investigation records cannot be updated, deleted or truncated (PostgreSQL triggers). Operational audit events record operator identity, never credentials or raw tokens.
- **Secrets management.** `.env` is ignored by git, and `.env.example` contains no secrets. Startup validation rejects unsafe configurations, and gitleaks scans every push and pull request. See [Secret Handling](docs/security-model.md#secret-handling) and [CI Secret Scanning](docs/security-model.md#ci-secret-scanning).
- **Information disclosure.** The recovery API returns allowlisted fields only. Notes, closure rationales, provider payloads and exception text are never returned, and unknown and out-of-scope cases receive the same 404.
- **Callbacks.** Optional `X-Callback-Secret`, replay protection (memory or Redis), source-verification modes (`development`, `trusted_proxy`, `strict_block`), and consistency checks against the stored transaction. This is a prototype control, not provider-grade verification. See [Callback Source Verification](docs/security-model.md#callback-source-verification).

## 6. Getting Started

### Prerequisites

- Python 3.12 and [`uv`](https://docs.astral.sh/uv/)
- Docker (optional: Docker Compose runtime, or a disposable PostgreSQL for integration tests)
- Node.js 24 and npm (optional: React dashboard; CI uses Node 24)

### Environment setup

```bash
uv sync --group dev
cp .env.example .env
```

[`.env.example`](.env.example) is an explicit local development configuration:

- `APP_ENV=development` and `STORAGE_MODE=memory`;
- `DARAJA_MODE=mock` and `PAYMENT_PROVIDER=daraja`;
- `AUTH_MODE=token` with `OPERATOR_AUTH_ENABLED=false`, which gives a synthetic local principal;
- in-memory rate limiting and callback replay protection.

It lists every supported setting, with credentials left empty. Never commit real credentials.

Startup classifies the configuration as local development, non-production testing (`APP_ENV=staging`) or production-grade, and refuses unsafe combinations before serving. See [Production Configuration Safety Gate](docs/security-model.md#production-configuration-safety-gate).

Frequently used settings:

| Setting | Purpose |
| --- | --- |
| `STORAGE_MODE` | `memory` or `postgres`. Durable approvals, the recovery API and every durable control require `postgres`. |
| `DATABASE_URL` | SQLAlchemy URL. `postgresql+asyncpg://` URLs are normalized to the `psycopg` driver. |
| `DARAJA_MODE` | `mock`, `sandbox` or `production` (production is blocked by the startup gate). |
| `PAYMENT_PROVIDER` | `daraja` or `airtel_mock`. |
| `MAX_STK_AMOUNT` | Amount-policy limit (default `10000`). It never bypasses approval: every admitted payment needs durable human approval. |
| `APPROVAL_EXPIRY_MINUTES`, `APPROVAL_REQUIRED_REVIEWERS`, `HIGH_RISK_APPROVAL_REQUIRED_REVIEWERS`, `HIGH_RISK_AMOUNT_THRESHOLD` | Approval expiry and quorum policy. |
| `AUTH_MODE`, `OIDC_PROVIDER_MODE`, `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_*_GROUPS` | Operator authentication and group-to-role mapping. See [Operator Identity](docs/operator-identity.md) and [Entra ID setup](docs/entra-id-setup.md). |
| `RATE_LIMIT_MODE`, `CALLBACK_REPLAY_MODE`, `REDIS_URL` | `memory` or `redis` for rate limiting and callback replay protection. |
| `ENABLED_MCP_TOOLS`, `BLOCKED_MCP_TOOLS`, `APPROVAL_REQUIRED_MCP_TOOLS` | MCP tool governance. |

### Database setup and migrations

With `STORAGE_MODE=postgres`, apply the Alembic migrations to the database in `DATABASE_URL`:

```bash
uv run alembic upgrade head
```

`scripts/start_app.py` runs `alembic upgrade head` automatically before starting the server when `STORAGE_MODE=postgres`, and a migration failure stops startup. The current head is `0022_approved_account_binding`.

### Local development

Run the API server (port 8000):

```bash
uv run python scripts/start_app.py
```

Run the MCP server (stdio, built from the environment):

```bash
uv run python scripts/run_mcp_server.py
```

Run the in-memory MCP smoke demo. It calls the tool wrappers directly and needs no Docker, credentials or MCP client. It shows the payment tools refusing and the read-only tools working:

```bash
uv run python scripts/smoke_mcp_tools.py
```

Run the React dashboard. It reads `VITE_API_BASE_URL`, defaulting to `http://localhost:8000`:

```bash
cd frontend
cp .env.example .env
npm ci
npm run dev
```

The minimal HTML console is served at `http://localhost:8000/operator/ui`. Paste an operator bearer token into the console before loading protected data.

### Running with Docker Compose

```bash
docker compose up --build
curl http://localhost:8000/health
```

Compose starts the API with PostgreSQL 16 and Redis 7. It uses `STORAGE_MODE=postgres`, `RATE_LIMIT_MODE=redis`, `CALLBACK_REPLAY_MODE=redis`, `DARAJA_MODE=mock` and `OPERATOR_AUTH_ENABLED=false`. No Safaricom credentials are required. The MCP server is not part of Compose.

### Running tests

```bash
uv run pytest
```

PostgreSQL integration tests run only when `MPESA_TEST_POSTGRES_URL` is set; otherwise they are skipped. The URL must point at a **local, disposable** database whose name ends in `_test`, because each test module downgrades the schema to `base` and re-applies every migration. For example:

```bash
docker run -d --name mpesa-test-pg -e POSTGRES_USER=ci_test -e POSTGRES_PASSWORD=ci_test \
  -e POSTGRES_DB=mpesa_ci_test -p 15432:5432 postgres:16
export MPESA_TEST_POSTGRES_URL=postgresql+psycopg://ci_test:ci_test@127.0.0.1:15432/mpesa_ci_test
uv run pytest
```

Never point it at a database you need: the tests destroy and recreate the schema. Before any destructive step, a shared test-only guard (`tests/integration/postgres_target.py`) checks the URL statically and then the live connection that does the work. The URL must name a loopback host, an explicit port and a `_test` database, with no query-string or `PG*` environment overrides. The live connection must report that database name, a non-public server address, and the database comment `mpesa-mcp-server:disposable-test-database`. An empty database is marked automatically (as in CI); a database that already holds tables must be marked once by hand, for example with `psql -c "COMMENT ON DATABASE mpesa_ci_test IS 'mpesa-mcp-server:disposable-test-database'"`.

## 7. API and MCP Reference

Interactive OpenAPI documentation is served at `/docs` and `/redoc`.

### HTTP routes

Protected routes take `Authorization: Bearer <credential>`. The credential is either an operator token (`AUTH_MODE=token`) or an OIDC access token.

| Route | Access | Notes |
| --- | --- | --- |
| `GET /health`, `GET /health/ready`, `GET /metrics` | Public | Liveness, dependency readiness and in-memory metrics. |
| `POST /callbacks/mpesa/stk` | Callback controls | Optional `X-Callback-Secret` and source verification; ownership by exact `CheckoutRequestID` through the database-enforced ownership registry; legacy callbacks use replay protection and the transaction handler, governed callbacks become unverified evidence. |
| `GET /operator/transactions`, `GET /operator/transactions/{transaction_id}` | `viewer` | |
| `GET /operator/audit-events`, `GET /operator/analytics/today`, `GET /operator/system/status` | `viewer` | |
| `GET /operator/receipts/{reference}` | `viewer` | Structured receipt data. |
| `POST /operator/reconciliation/run` | `admin` | Read-only reconciliation run. |
| `GET /operator/ui` | Public page; data calls need a token | Minimal HTML console. |
| `GET /approvals/pending`, `GET /approvals/{approval_id}`, `POST /approvals/expire-stale` | `approver` | In-memory approvals. |
| `POST /approvals/{approval_id}/approve` | `approver` | **Retired** (`410 Gone`, `legacy_approval_retired`). Changes nothing and never calls a provider. |
| `POST /approvals/{approval_id}/reject` | `approver`, eligible reviewer | |
| `GET /durable-approvals/{approval_id}` | `approver`, verified OIDC JWKS human, trusted issuer | `STORAGE_MODE=postgres` only. Owner-scoped (issue #48): only an approver of the request's owner issuer may read it; any other request answers `404`, like an unknown ID. |
| `POST /durable-approvals/{approval_id}/approve`, `.../reject` | `approver`, verified OIDC JWKS human, trusted issuer | Records a durable decision. **Never executes a payment.** A payment's verified requester cannot approve it (`409 requester_self_approval`). Owner-scoped (issue #48): another issuer's or an ownerless request answers `404` and records nothing. |
| `GET /api/v1/operator/recovery-cases/{case_id}` | `approver`, verified OIDC JWKS human, trusted issuer | Scoped to cases whose approval was approved by a verified human from the operator's issuer; unknown and out-of-scope cases both return 404. |
| `POST /api/v1/operator/recovery-cases/{case_id}/investigations` | Same, plus an `Idempotency-Key` header | One read-only STK Push Query per key, with a per-case database cooldown (`RECOVERY_INVESTIGATION_COOLDOWN_SECONDS`, default 300). Requires a real Daraja client; otherwise refused before reservation. |
| `GET /api/v1/operator/recovery-cases/{case_id}/investigations/{operation_id}` | Same | |
| `GET /api/v1/operator/callback-intake` | `approver`, verified OIDC JWKS human, trusted issuer | Issuer-scoped like recovery cases: only retained callbacks whose identifier is registered to a governed payment approved by a verified human of the operator's issuer. Keyset-paginated (`limit` 1-100, opaque `cursor`, `next_cursor`); identifiers and provider codes only, never the receipt or description, and no counts. Ownerless, legacy-owned and other issuers' callbacks are never listed. |
| `POST /api/v1/operator/callback-intake/{intake_id}/attributions` | Same | One idempotent attribution (correlation) attempt; appends unverified evidence to the registered governed owner only. Unknown and out-of-scope identifiers both return the same `404`. |

There are no HTTP routes for payment admission, execution claims, preparation or provider submission.

### MCP tools

| Tool | Behavior |
| --- | --- |
| `initiate_payment` | Validates input, then refuses with `payment_initiation_unavailable`. Reaches no payment service, admission or provider. |
| `initiate_stk_push` | Same as `initiate_payment` (M-Pesa-named compatibility tool). |
| `check_payment_status` | Provider status check by reference. For Daraja it is currently unavailable for every reference and sends nothing: a stored `CheckoutRequestID` gives `unsupported_reference`, and any other value (including a receipt-shaped one) gives `unverified_reference`. The payment outcome stays unknown. `data` adds `reference_kind`, `reference_provenance` and `reference_verification` (always `unverified`). |
| `check_transaction_status` | Status check by STK Push `CheckoutRequestID`. For Daraja no request is sent (`unsupported_reference`); the payment outcome is unknown. |
| `generate_receipt` | Structured receipt for completed transactions only. |
| `get_today_summary` | Daily counts; revenue includes completed transactions only. |
| `get_failed_transactions` | Transactions with `failed` status. |
| `run_reconciliation` | Read-only reconciliation summary. Each finding's `provider_evidence` separates a provider-reported outcome from an acknowledgement, a rejected request or unavailable evidence; a timeout is never reported as a payment failure. |

The payment tools stay registered so that clients receive an explicit refusal. They will be connected to governed admission only once MCP requests carry an authenticated requester identity. Payment-initiation and status-check tools are rate limited when `RATE_LIMIT_ENABLED=true`.

### Further documentation

- [Security Model](docs/security-model.md): secrets, configuration gate, approval authority, callbacks, dependency failure policy
- [Operator Identity](docs/operator-identity.md), [Entra ID setup](docs/entra-id-setup.md), [Entra validation runbook](docs/entra-validation-runbook.md)
- [Demo guide](docs/demo-guide.md)
- [Production readiness checklist](docs/production-readiness-checklist.md), [Production validation runbook](docs/production-validation-runbook.md) (currently blocked)

## 8. Testing and Quality

| Area | How |
| --- | --- |
| Unit tests | `tests/unit/`: services, policies, Daraja client (mocked HTTP), correlation, outcome policy, configuration validation. |
| PostgreSQL integration tests | `tests/integration/`. These cover the migrations, triggers and constraints, and the durable approval, claim, evidence, preparation, submission and recovery repositories. Concurrency is tested with independent engines. No test calls a real provider; provider clients are fakes. |
| Static analysis | `uv run ruff check app tests scripts alembic`, `uv run ruff format --check`, `uv run mypy app tests scripts` |
| Compile check | `python -m compileall app tests scripts alembic` |
| Secret scanning | gitleaks (v8.24.3, [`.gitleaks.toml`](.gitleaks.toml)) over the commit range of every push and pull request. |
| Frontend | `npm run test` (Vitest) and `npm run build` in `frontend/`. |

The [CI workflow](.github/workflows/ci.yml) runs on every push and pull request:

- **Secret Scan:** gitleaks.
- **Test:** Python 3.12 and `uv`, with a PostgreSQL 16 service container. It runs the compile check, pytest, Ruff and mypy, and **fails if the PostgreSQL tests were skipped**.
- **Frontend Build:** Node 24, Vitest and a production build.

CI uses no repository secrets beyond the default `GITHUB_TOKEN` and never contacts Daraja.

## 9. Implementation Status and Roadmap

### Implemented and integrated

- MCP server with 8 tools, tool policy and rate limiting (memory or Redis).
- Legacy payment paths contained (E3.3b): the MCP payment tools and `PaymentService` refuse every request, and the legacy approve route is retired. Legacy in-memory requests can still be listed, read, rejected and expired.
- Daraja mock, sandbox and production-mode clients (production blocked at startup), and the Airtel Money mock rail.
- PostgreSQL persistence for transactions and audit events, with Alembic migrations.
- Operator RBAC, with token, development OIDC and OIDC JWKS authentication.
- Callbacks with secret, replay and source-verification controls.
- Reconciliation, receipts, analytics, health, readiness and metrics.
- React dashboard and HTML console.
- Durable human decisions through `/durable-approvals`, with requester-approver separation for admitted payments.
- Authenticated recovery-case inspection and read-only investigations through `/api/v1/operator/recovery-cases`.

### Implemented but isolated (not called by any entry point)

- Governed payment admission (E3.3a), with requester-scoped intent keys, closed-approval replay and correlation-ID validation (E3.3b).

- Durable approval creation and expiry (`DurableApprovalStore`); expiry is not scheduled.
- Execution claims (E1), attempts and append-only evidence (E2.1).
- Provider correlation (E2.2), STK Push Query evidence (E2.3a) and the outcome assessment (E2.3b).
- Recovery-case opening (`RecoveryCaseService.evaluate_and_open`).
- Durable payment preparation (E3.1).
- Controlled provider submission (E3.2). Since E3.4a it also requires its worker ID to be the claim owner derived from the authenticated executor (`execution_owner_id`).
- Authenticated execution orchestration (E3.4a): `PaymentExecutionOrchestrator` lets an authenticated execution identity prepare an admitted, human-approved payment by calling E3.1 preparation with the owner derived from that identity. It never dispatches, returns the claim token once in a redacting wrapper, and never reissues it. It is not connected to any runtime worker, route or tool.
- Execution worker inspection (E3.4b.1): `ExecutionWorker` authenticates as the execution service and inspects one named approval at a time, **read-only**: every eligibility check runs in a `READ ONLY` transaction without row locks, and nothing is reserved or written. It has no operation that prepares, claims, submits or dispatches, and no setting can add one. Durable preparation is exercised only by the test suite, through a test-only harness that verifies it is running against the disposable test database; it is not an application feature.
- Controlled-submission handoff (E3.4b.2): `ControlledExecutionHandoff` prepares one approved payment and passes its one-time claim token straight to `PaymentSubmissionService` under the same verified execution identity and claim owner. It re-verifies that identity before the irreversible step and reports outcomes from the persisted dispatch record. A provider acknowledgement is not settlement, and uncertain deliveries are never resent. It is **inactive**: nothing in the application builds or calls it, and no setting turns it on. It is exercised only by tests with a fake provider on the disposable test database.
- Governed provider evidence (E3.5a): `GovernedCallbackEvidence` correlates an STK callback to a governed dispatch only when its `CheckoutRequestID` is registered to that dispatch (since E3.5b, checked in the same transaction as the evidence write); unmatched or inconsistently owned callbacks are attached to nothing. It appends the callback as **unverified** evidence through the existing evidence repository: duplicates are idempotent, a changed body under the same key is refused, and conflicting results stay visible. `assess_dispatch_verification` is a read-only view of the dispatch and its evidence. Its categories run from awaiting customer outcome, callback or query observed, conflicting and delivery uncertain, up to "provider outcome corroborated", which requires a callback *and* an independent STK Push Query to agree. Nothing is ever verified, completed or settled, because no settlement authority exists. Since E3.5b the recorder is fed by the live callback route; the assessment is still referenced by nothing.
- Governed callback integration (E3.5b): after the shared-secret and source-verification checks, `POST /callbacks/mpesa/stk` decides ownership by the callback's exact `CheckoutRequestID` (never phone, amount, time or `correlation_id`) in `payment_checkout_ownership` (migration `0017`). PostgreSQL triggers register the owner, a legacy transaction or a governed dispatch, in the same statement that persists an identifier on either table; an identifier has exactly one owner across both, registrations are never changed or removed, and assigned identifiers are immutable. A second owner fails (`unique_violation`) and rolls the write back, including direct SQL that bypasses the repositories. Migration `0018` keeps owners from disappearing: deleting a registered legacy transaction is refused (also through foreign-key actions), and `TRUNCATE transactions` is refused while any legacy owner is registered. Because every legacy transaction is registered, legacy transactions are in effect no longer deletable; dispatches already were not. The migration refuses to install if a registration already dangles, and never rebuilds or removes one. If the identifier is unregistered or registered to a legacy transaction, the callback takes the unchanged legacy path (route replay protection, then `StkCallbackHandler`; an unknown identifier is still `unknown_transaction`, and a legacy transaction carrying the identifier is always its registered owner). If it is registered to a governed dispatch, the recorder re-checks the registration inside the transaction that appends the evidence and appends it as **unverified** evidence; route replay protection is not consulted, so an identical redelivery is idempotent and a contradiction is retained rather than discarded. If a provider returns a `CheckoutRequestID` that another payment already owns, ownership never moves: the new dispatch becomes `uncertain` (`provider_identifier_collision`) for investigation, its provider response is kept as evidence without that identifier, and nothing is retried. The migration backfills existing identifiers and refuses (changing nothing) if any is held by two dispatches, by a legacy transaction and a dispatch, or is empty; it never chooses an owner. Governed responses are `200` once the observation is durably held, `400` for a malformed callback, `409` for an inconsistent owner and `503` (retryable) when ownership or evidence storage is unavailable. They always report `success: false`, `verified`, `completion_established` and `settlement_established` as `false`; no dispatch, transaction or payment state changes, and nothing is queried, retried or resent. Passing the transport controls does not authenticate the provider: Daraja callbacks carry no signature, so a callback is an observation, not an authorization. This requires `STORAGE_MODE=postgres`; with in-memory storage every callback takes the legacy path.
- Durable provider callback intake (E3.5c): a structurally valid callback that cannot be attributed when it arrives is retained in `provider_callback_intake` (migration `0019`) instead of being kept only as an audit event. That covers an unregistered identifier (an early callback, an unknown identifier or an uncertain dispatch), an inconsistent owner, a governed evidence-write failure and an ownership-lookup outage. The intake is provider-scoped (`provider`, `event_type`, the provider's own reference identifiers and result code; M-Pesa is the first adapter, `app/callbacks/mpesa_adapter.py`), append-only and content-addressed: an identical redelivery is one row, a materially different one another. It keeps the `CheckoutRequestID`, `MerchantRequestID`, `ResultCode`, `ResultDesc` and the receipt (restricted: never logged, audited, returned or listed), and never the phone number, amount, date or raw payload. Malformed and unauthenticated callbacks are not retained. A response reports retention (`intake_recorded`) only after the row is committed; if the intake cannot be written the route answers `503` before route replay protection runs, so a redelivery is not mistaken for a duplicate. A verified human operator can attribute a retained callback through `/api/v1/operator/callback-intake` with the recovery authorization *and* the recovery scope: the callback's identifier must be registered to a governed payment that a verified human of the operator's own issuer approved (`app/approvals/issuer_scope.py`, shared with recovery cases). Scope is derived from the ownership registry and the persisted approval decisions, never from the request or the payload, and it is re-checked inside the evidence transaction (against the owner the recorder locked) and the correlation transaction. Ownerless, legacy-owned and other-provider callbacks belong to no approved payment: they stay retained but are listed to no one and return `404`. Attribution matches only by the exact identifier through `payment_checkout_ownership`; the observation is appended through the E3.5a recorder (same observation key as a live delivery, conflicts kept). Since migration `0020` the database admits a successful correlation only when the evidence is a callback observation on the owner's attempt matching the retained `CheckoutRequestID`, `MerchantRequestID`, `ResultCode`, `ResultDesc`, receipt, provider, event type and observation identity, and each evidence row backs at most one correlation. Every attempt is kept in `provider_callback_correlations` with the operator's issuer and subject. Nothing is verified, completed, settled, queried, retried or resubmitted, and there is no background worker.
- Integration-account attribution (E3.6b.3a): every new governed dispatch reservation records the provider account it is sent through, an `IntegrationAccountScope` (`app/payments/account_scope.py`: provider, rail, environment, integration account, collection account, transaction type and a SHA-256 hash of their canonical JSON; no credential). For M-Pesa these are the Daraja environment, `BusinessShortCode`, `PartyB` and `TransactionType`, which `RealDarajaClient` resolves once per instance from a private copy of its settings. Submission reads the adapter's scope before reserving (none, or one for another provider or rail than the attempt's, reserves nothing), compares it again under the operation lock before `dispatch_started` (a difference writes and sends nothing; the reservation continues only with its own submission key and the same account) and passes it to the adapter, which refuses before any OAuth or STK Push request if the request would use another account; past the boundary that refusal is `uncertain` and never resent. Migration `0021` stores the scope on `payment_dispatch_operations`, requires a complete scope with a database-recomputed hash for the attempt's provider and rail on every insert, makes it immutable (including NULL to a value) and stops a reservation without a scope from crossing the boundary. Rows from before `0021` keep no scope: their account is unknown and is never inferred from current configuration. A recovery STK Push Query of a dispatched payment is refused unless the query client reports the dispatch's own account. The downgrade refuses while any scope exists. Since E3.6b.3b that account must also be the one the human approved (below); a scope is necessary but never sufficient for reconciliation, completion or settlement.
- Approval-time account binding (E3.6b.3b): the human approval now covers the provider account. Admission stamps the trusted adapter's `IntegrationAccountScope` (never caller input) into a v2 approval payload, `payload_version: 2` plus `account_scope`, under the existing payload digest, so every decision, preparation, claim and dispatch is bound to it; the durable approval view (`GET /durable-approvals/{id}`) shows the provider, rail, environment, collection and integration accounts and transaction type, never credentials. Admission refuses without a valid scope (`account_scope_unavailable`) or with one this service cannot execute (`account_scope_unsupported`: anything but Daraja / M-Pesa while execution attempts are recorded as such). Preparation refuses a legacy v1 approval (`approval_account_unbound`): v1 payloads keep their exact digest and stay readable, but a new payment needs a new intent key and a fresh approval. A new reservation, the continuation of a reserved one and the boundary require the adapter's scope to equal the approved one (`integration_account_not_approved`), writing and sending nothing otherwise. Migration `0022` makes the database refuse any reservation, or boundary crossing, whose account is not field-for-field (with JSON types) the approved one; a matching hash alone is not enough. Crossed dispatches still replay their durable state whatever the adapter reports. This is account consistency with the human approval, not verified merchant ownership: no tenant or account-ownership model exists (see also issue #48 on durable approval read scoping).
- Durable approval resource authorization (issue #48): a durable approval request is owned by the issuer of the verified operator who requested it (`payment_intent_admissions`, the record preparation already requires). Only a verified human approver (OIDC JWKS, approver role, trusted issuer) of that issuer may read it (`GET /durable-approvals/{id}`) or approve or reject it; the decision check runs inside the locked decision transaction, before any other check. Requests with no proven owner (`mcp_agent` admissions, or no admission at all) are inaccessible: a configured issuer never establishes ownership retroactively, and such requests could never be prepared anyway. Out-of-scope and ownerless requests answer exactly like unknown IDs (`404`), and refused decisions change nothing. Application principals can no longer read durable approvals, and durable reads now require an authenticated human approver (no read with operator authentication disabled). Requester-approver separation, self-rejection (withdrawal), distinct-reviewer quorum and immutable decisions are unchanged. Authorized reads and every refusal are recorded in `audit_events` (best effort, in their own transaction, so a refusal is recorded although its decision transaction rolled back) with the operator identity, the request ID when well formed and an application-controlled reason; never the payload, customer data, comments or tokens. This is issuer scoping, not a tenant or reviewer-assignment model.
- Financial outcome authority (E3.6a): `app/payments/financial_outcome.py` separates nine facts that are not interchangeable: payment intent, authorization, provider request submitted, request acknowledged, customer outcome reported, provider outcome corroborated, financial movement reconciled, financial completion and settlement. Each is reported as established, not established, uncertain, contradicted or unsupported, with reasons. A provider declares its evidence sources (kind, authentication, the records they report from) and whether it has any reconciliation, completion or settlement authority; a provider interpreter maps its own evidence into a shared contract, so M-Pesa result codes are never assumed for another provider, and a source the provider never declared (for example a claimed settlement report) makes the assessment conflicting. The M-Pesa interpreter reuses the E3.5a dispatch assessment and adds callbacks retained in the E3.5c intake but not yet attributed: while one exists the payment is `reconciliation_required`. An STK callback and an STK Push Query that agree are *provider corroboration* from the same provider's operational records, never independent evidence, and corroboration also requires no unresolved evidence. M-Pesa declares no reconciliation, completion or settlement authority (callbacks are unsigned, the Transaction Status result is not ingested, and no statement or settlement report is integrated), so those stages are `unsupported`; the assessment cannot represent completion or settlement as established for any provider. `FinancialOutcomeAuthorityService` is an issuer-scoped read for a verified human operator (the recovery-case rule; unknown and other-issuer payments are indistinguishable; application principals and agents are refused). It is read-only, adds no table or migration, and nothing in the application builds it: no route, MCP tool, worker or startup path.
- Reconciliation evidence contract (E3.6b.1): `app/payments/reconciliation_evidence.py` defines what a financial record must carry to reconcile a governed payment (provider-scoped references, integration account, payee, exact amount and currency, source authority and integrity) and keeps customer payment, collection-account credit and merchant settlement apart: each is evidenced only by a source that declares that fact, a record must belong to the payment's provider before any authority is consulted, a conflicting version of a record blocks a match even under another reference, and a settlement counts only when it explicitly covers the payment one-to-one. Its matching rules link records only by `(provider, kind, value)` references, never by amount, phone or time, and treat wrong accounts, amount or currency differences, duplicates, conflicting records, reversals and undeclared sources as exceptions. The best result is a `candidate_match`; completion, settlement and finalization are typed `Literal[False]`. Every M-Pesa source is registered as operational or unverified, so none can produce a candidate. The module is pure and unwired, tested only with synthetic records; see `docs/reconciliation-source-assessment.md` for the source assessment, the pre-existing reconciliation defects it found and the prerequisites for a real integration.
- Transport uncertainty (E3.6b.2a): the legacy Daraja Transaction Status request no longer reports transport problems as payment failures. Its synchronous answer is `query_accepted` (acknowledgement only), `request_rejected` (an explicit non-zero `ResponseCode`, or HTTP 4xx other than 408 and 429) or `unavailable` (timeouts, network or TLS failures, HTTP 5xx, 408, 429, redirects, an open circuit breaker, invalid or malformed responses, including a `ResponseCode` longer than 8 digits), with fixed descriptions that carry no raw exception or provider error text; the provider's `ResponseDescription` is never returned, logged or audited, and only a validated numeric `ResponseCode` is kept as `result_code`. The legacy reconciliation reports all three as `provider_status_unknown` with a `provider_evidence` of `acknowledgement_only`, `request_rejected` or `unavailable`; only an adapter that reports a transaction-level `completed` or `failed` produces a mismatch finding. The mock client now returns `query_accepted` instead of claiming `completed`. The `TransactionID` mapping and the un-ingested `ResultURL` are unchanged.
- STK Push error sanitization (E3.6b.2b): `RealDarajaClient.initiate_stk_push` raises `DarajaProviderError` with application-controlled messages only. The provider's `errorMessage`, any HTTP error body and `httpx` exception text (which carries request URLs and network detail) are never put in the message or logged; only the numeric HTTP status and the existing `error_category` are kept. An HTTP 4xx other than 408 and 429 is reported as a rejected request; HTTP 5xx, 408, 429, redirects, timeouts and network or protocol failures say the submission outcome is unknown and never that the payment failed; an OAuth failure says no STK push request was sent. Error categories, retries (none for STK Push) and the governed submission's classification, which reads only the category and treats every provider error as uncertain, are unchanged. No HTTP route or MCP tool reaches STK Push at runtime: the MCP payment tools refuse, and the governed submission is built only by the inactive execution handoff.
- Transaction Status containment (issue #42, P0): a reference proven to be an STK Push `CheckoutRequestID` is never sent as a Transaction Status `TransactionID`. That covers the `check_transaction_status` MCP tool's declared input, a `check_payment_status` reference matching a stored transaction, and each legacy reconciliation row's own `CheckoutRequestID`. Both Daraja clients refuse it before any request: no OAuth, no status query and no substitute STK Push Query. They answer `status` `unsupported_reference` with a fixed description, and reconciliation reports `provider_status_unknown` with `provider_evidence` `not_queried`. The payment outcome stays unknown. Issue #45 made the boundary default-deny. No reference is currently eligible, so both clients refuse every reference before any request. A reference of unknown kind, a receipt-shaped string, a callback receipt or a governed `CheckoutRequestID` gets `unverified_reference`. Neither refusal is a payment failure, completion or settlement, and a refused value is never echoed as a provider identity. `docs/transaction-status-contract.md` records the provider evidence (no requirement is VERIFIED), the reference classification and the provisional result-intake design.

### Known gaps in the current increment

- The execution-service identity can be configured (deny-by-default), but nothing builds the authenticator, the orchestrator, the handoff or controlled submission, or wires them to a worker or entry point.
- An uncertain dispatch without a `CheckoutRequestID` opens a recovery case, but it cannot be investigated with STK Push Query. That query requires an identifier recorded by the claim owner, and none is ever invented.
- A provider `CheckoutRequestID` that collides with another payment's is not stored durably on the colliding dispatch (only its response code and description are, as evidence); the identifier itself is returned to the caller of the submission service, which nothing in the application calls yet.
- A callback that arrives before its dispatch has recorded the provider's `CheckoutRequestID` (or for an uncertain dispatch that never learned one) matches nothing and is answered as `unknown_transaction`. Since E3.5c it is retained durably and becomes evidence only when an operator correlates it after the identifier is registered; nothing correlates automatically. A retained callback whose identifier is owned by a legacy transaction is never applied to it.
- Retained callbacks have no retention period or archival path yet (the intake is append-only), the receipt is protected only by database access control, as in the existing evidence table (no field-level encryption), and unmatched intake has no rate limit beyond the callback secret and source verification.
- Ownerless callbacks (no registered owner) are not visible to any operator through the API; a durable, separately authorized quarantine review does not exist yet. They become attributable only once their identifier is registered to an approved governed payment.
- Settlement is not established by any source: callback and STK Push Query agreement is still only provider-reported, and there is no reconciliation against settled funds.

### Planned or blocked

- Connecting payment requests to governed admission: an authenticated requester identity for MCP callers, and a requester role and permission model for an HTTP admission route.
- Runtime activation of the handoff: a production execution credential, a decided trigger for which approvals run, operations for lost tokens and in-doubt dispatches, and live provider validation.
- A verification authority for financial outcomes. Today, nothing establishes completion or settlement.
- Scheduled approval expiry and recovery-case opening.
- Tenant or organization scope.
- Controlled low-value production validation, after the gate below is lifted.

## 10. Production Readiness

**Do not treat the current implementation as production-ready, and do not use it with real money.**

- **Production startup gate (MVP activation E1).** Startup validation reports `APPROVAL_PERSISTENCE` for a production-grade configuration only when durable approval authority is unavailable: storage other than PostgreSQL, no verified OIDC JWKS reviewer issuer, or development approval authority. Payments are approved only through durable PostgreSQL requests and verified human decisions; the process-local approval workflow has no execution authority (its approval route is retired with `410`, and legacy and MCP payment initiation refuse every request). `GOVERNED_EXECUTION_ENABLED` (strictly `true` or `false`, default `false`; any other value fails Settings loading) is an operator intent, never a capability: startup refuses `true` in every tier while governed execution is not wired (`app/activation.py`). Every other production control is unchanged. See [Durable approval blocker](docs/security-model.md#durable-approval-blocker).
- **Governed payment admission (MVP activation E2).** `POST /api/v1/operator/payments` (MVP activation E2) admits a payment through the existing `PaymentAdmissionService`, PostgreSQL storage only. The requester must be a verified OIDC JWKS human with the approver role from a trusted issuer; application, static-token, development and disabled-auth principals are refused. The request body holds exactly `phone_number`, `amount`, `account_reference` and `description`, and an `Idempotency-Key` header (scoped to the requester) is required. The approved account comes only from the trusted payment adapter (approval payload v2). The route creates one durable approval request that a different verified human must decide, returns `201` (new) or `200` (identical replay, `created: false`), and never prepares, dispatches or sends a payment. The phone number must be the canonical M-Pesa STK Push form `2547XXXXXXXX` or `2541XXXXXXXX`; national (`07…`), `+254`, spaced or other forms are refused with `422`, never converted. `PaymentIntent` enforces this for every caller. There is no separate requester role yet, so requesting needs `approver`; a requester can never approve its own request.
- **Remaining lifecycle integration.** The legacy direct-provider paths are retired (E3.3b), so no entry point can initiate or execute a payment. What is missing is the governed path end to end:
  - No entry point is connected to admission. MCP lacks an authenticated requester identity, and no requester role exists for an HTTP admission route.
  - An admitted and approved payment stays non-executing: the orchestrator, preparation and controlled submission are not wired to any route, tool or worker.
- **Missing verification authority.** Provider acknowledgements, callbacks and STK Push Query results are recorded as unverified observations. Nothing establishes financial completion, settlement or safe resubmission.
- **Execution identity.** The execution-service identity boundary exists but is unconfigured by default and wired to nothing. No worker holds credentials for it.
- **Tenant isolation.** There is no organization or tenant model. Recovery-case access is scoped by OIDC issuer only, so operators from the same trusted issuer share visibility. Currency is assumed to be KES, because approval payloads do not store it.
- **Operational gaps.** These are tracked in the [production readiness checklist](docs/production-readiness-checklist.md): production Daraja onboarding, provider-grade callback verification, secret-manager integration, alerting, backups and runbooks.
