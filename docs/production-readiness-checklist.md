# Production Readiness Checklist

This project is a production-shaped prototype, not a live production payment platform yet.

The backend and frontend already include tested vertical slices for MCP tools, Daraja sandbox requests, PostgreSQL persistence, Redis-backed controls, callback handling, approvals, reconciliation, audit logging, observability, Docker runtime, and an operator dashboard. The remaining work is mainly about real-money safety, identity, operational resilience, compliance, and production deployment discipline.

Status labels:

- **Done:** implemented in the current codebase.
- **Todo:** required before the relevant production stage.

## P0: Must-Have Before Any Real-Money Test

These items should be complete before sending even a small real payment through the system.

### Scope And Controls

- [x] **Done:** Define payment-capable actions behind explicit MCP tools.
- [x] **Done:** Keep MCP and FastAPI layers thin.
- [x] **Done:** Isolate business logic in services, policies, handlers, and providers.
- [x] **Done:** Preserve mock mode for local development and tests.
- [x] **Done:** Add provider abstraction for payment execution.
- [x] **Done:** Keep Daraja production mode disabled unless explicitly configured.
- [ ] **Todo:** Define the first real-money test scenario.
- [ ] **Todo:** Define the first real-money operator group.
- [ ] **Todo:** Define the first real-money maximum transaction amount.
- [ ] **Todo:** Define allowed production MCP tools.
- [ ] **Todo:** Confirm whether MCP access is internal-only for the first test.
- [x] **Done:** Add controlled first real-money production validation runbook.
- [ ] **Todo:** Execute controlled first real-money production validation.

### Daraja Real-Money Readiness

- [x] **Done:** Implement Daraja sandbox OAuth token retrieval.
- [x] **Done:** Implement Daraja sandbox STK Push submission.
- [x] **Done:** Implement Daraja sandbox Transaction Status submission.
- [x] **Done:** Keep Daraja sandbox behavior covered by mocked HTTP tests.
- [ ] **Todo:** Obtain production Safaricom Daraja credentials.
- [x] **Done:** Add carefully gated `DARAJA_MODE=production`.
- [x] **Done:** Separate sandbox and production credentials with backwards-compatible fallback variables.
- [ ] **Todo:** Validate production OAuth token flow with controlled credentials.
- [ ] **Todo:** Validate production STK Push with a low-value controlled test.
- [ ] **Todo:** Validate production transaction status with the correct Daraja transaction reference.
- [ ] **Todo:** Confirm production shortcode/till/paybill configuration.
- [ ] **Todo:** Confirm production callback URLs.
- [ ] **Todo:** Confirm production security credential generation process.
- [x] **Done:** Document production-mode configuration and hardening behavior.
- [ ] **Todo:** Add full production Daraja onboarding/setup runbook.

### Payment Safety

- [x] **Done:** Validate STK Push amount is present.
- [x] **Done:** Validate phone number is present.
- [x] **Done:** Block non-positive amounts.
- [x] **Done:** Require approval for above-limit payments.
- [x] **Done:** Block unknown payment actions.
- [x] **Done:** Add idempotency for payment initiation.
- [x] **Done:** Prevent duplicate provider calls for repeated idempotency keys.
- [x] **Done:** Add transaction state machine for local status changes.
- [x] **Done:** Protect terminal transaction states from illegal transitions.
- [x] **Done:** Prevent duplicate or late callbacks from overwriting completed or failed transactions.
- [x] **Done:** Add high-risk approval thresholds.
- [x] **Done:** Add multi-reviewer approval support.
- [x] **Done (MVP activation E2):** Governed payments accept only the canonical STK Push phone form `2547XXXXXXXX` / `2541XXXXXXXX` (`app/payments/phone_numbers.py`); the legacy paths are retired.
- [ ] **Todo:** Add configurable limits per environment.
- [ ] **Todo:** Add merchant-specific or tenant-specific limits if needed.
- [ ] **Todo:** Add recipient allowlist/blocklist if needed.
- [ ] **Todo:** Add dynamic risk scoring.
- [ ] **Todo:** Add manual override policy and runbook.

### Approval Workflow

- [x] **Done:** Create approval requests for risky payments.
- [x] **Done:** Avoid calling provider while approval is pending.
- [x] **Done (single process only):** Execute approved payment exactly once. Decisions, expiry, and execution are serialized by a process-local lock that is held across the payment-provider call; this can temporarily block approval listing and expiry, and it is **not** a guarantee across processes or workers.
- [x] **Done:** Check reviewer eligibility before any approval state handling, expiry, or execution; ineligible principals receive `403 reviewer_not_authorized` with no state change.
- [ ] **Todo:** Remove the process-local approval lock. Blocked on durable, transactional approval persistence and database-backed execution claims; the provider call must not run under a lock or open transaction.
- [ ] **Todo:** Add durable execution claims for direct (below-limit) payments; today they rely on a non-atomic idempotency lookup before the provider call.
- [x] **Done:** Preserve idempotency during approval execution.
- [x] **Done:** Support approval expiry.
- [x] **Done:** Support stale approval expiration.
- [x] **Done:** Prevent expired approvals from executing.
- [x] **Done:** Prevent rejected approvals from executing.
- [x] **Done:** Prevent the same reviewer approving twice.
- [x] **Done:** Show review progress in the React dashboard.
- [x] **Done:** Remove AI agent approval authority. `approve_payment_request` and `reject_payment_request` are not registered as MCP tools, are unconditionally denied by `ToolPolicyEngine`, cannot be re-enabled by configuration, and the MCP server refuses to start if a forbidden tool is registered.
- [x] **Done:** Remove synthetic reviewer identities (`mcp_operator`, `system_operator`). Approve and reject require a server-authenticated `OperatorIdentity`; there is no default reviewer.
- [x] **Done:** Allow rejection only from `pending`; approved, rejected, and expired approvals keep their state.
- [x] **Done:** Count only IdP-verified human identities (OIDC JWKS delegated tokens) toward multi-reviewer quorums.
- [x] **Done:** Deny app-only (`idtyp=app`) and non-delegated tokens as reviewers.
- [x] **Done:** Deny static-token, development-OIDC, and auth-disabled reviewers outside development environments.
- [x] **Done:** Deny unclassified (`unknown`) and app-only OIDC JWKS reviewers in every environment; restrict the development exception to development authentication methods.
- [x] **Done:** Record the authenticated operator identity (subject, email, display name, roles) on approval decision and denied-attempt audit events; record agent requests with actor `mcp_agent`.
- [ ] **Todo:** Add durable, atomic approval persistence shared by the MCP and API processes. Until then, approvals created by the MCP server process cannot be seen or completed by human operators and will expire (intentionally blocked).
- [ ] **Todo:** Make approval execution concurrency-safe across processes and workers (atomic state transition before the provider call).
- [ ] **Todo:** Validate human approval authority end to end against a real identity provider tenant.
- [ ] **Todo:** Add approval comments or decision reason fields.
- [ ] **Todo:** Add operator notification mechanism for pending approvals.
- [ ] **Todo:** Add scheduled stale approval expiry outside manual endpoint calls.
- [ ] **Todo:** Add high-risk approval runbook.

### Callback Security

- [x] **Done:** Add optional callback shared secret validation.
- [x] **Done:** Reject missing or invalid callback secret when configured.
- [x] **Done:** Add callback replay protection.
- [x] **Done:** Support Redis-backed replay protection.
- [x] **Done:** Audit rejected callbacks.
- [x] **Done:** Audit duplicate callbacks.
- [x] **Done:** Add strict callback payload validation.
- [x] **Done:** Reject callbacks for unknown transactions.
- [x] **Done:** Validate callback amount against the local transaction when supplied.
- [x] **Done:** Validate callback phone number against the local transaction when supplied.
- [x] **Done:** Add source verification abstraction with development, trusted proxy, and strict block modes.
- [x] **Done:** Add trusted proxy header verification for production deployment.
- [x] **Done:** Disallow development callback source verification when Daraja production mode is enabled.
- [x] **Done:** Require callback secret outside local development (enforced for staging and production-grade tiers; at least 32 non-placeholder characters for production-grade).
- [x] **Done:** Add production callback source verification strategy using a trusted proxy boundary.
- [ ] **Todo:** Add stronger payload integrity checks if provider support is available.
- [ ] **Todo:** Document callback verification process.

### Persistence And Data Safety

- [x] **Done:** Add PostgreSQL transaction persistence.
- [x] **Done:** Add SQLAlchemy models.
- [x] **Done:** Add Alembic migrations.
- [x] **Done:** Add PostgreSQL audit persistence.
- [x] **Done:** Add unique idempotency lookup support.
- [x] **Done:** Add provider-aware transaction fields.
- [x] **Done:** Add database status check constraint for transaction states.
- [x] **Done:** Add database uniqueness enforcement for idempotency keys.
- [x] **Done:** Add database uniqueness enforcement for provider transaction IDs.
- [x] **Done:** Add production lookup indexes for transaction and audit paths.
- [ ] **Todo:** Add database-backed approval request persistence before adding approval request indexes.
- [ ] **Todo:** Add production database backup strategy.
- [ ] **Todo:** Test database restore process.
- [ ] **Todo:** Define audit retention policy.
- [ ] **Todo:** Define PII retention policy.

### Secrets And Configuration

- [x] **Done:** Keep `.env` ignored.
- [x] **Done:** Keep `.env.example` placeholder-based.
- [x] **Done:** Avoid real credentials in README and demo docs.
- [x] **Done:** Avoid logging known secret fields.
- [x] **Done:** Add startup validation for Daraja production credentials.
- [x] **Done:** Add startup validation for operator auth configuration.
- [x] **Done:** Add startup validation for callback shared secret outside development.
- [x] **Done:** Add startup validation for Redis and Postgres mode configuration.
- [x] **Done:** Add a centralized deployment classification (local development, non-production testing, production-grade) that does not rely on `APP_ENV` alone; `DARAJA_MODE=production` and production Daraja hosts always require production-grade controls.
- [x] **Done:** Reject production-grade configurations that use in-memory storage, in-memory or disabled rate limiting, in-memory or disabled callback replay protection, development callback verification, weak or placeholder secrets, placeholder Daraja credentials, non-https Daraja or OIDC URLs, or default database credentials.
- [x] **Done:** Enforce startup validation from the FastAPI lifespan, `scripts/start_app.py`, and MCP server startup; build the application container only after validation.
- [x] **Done:** Make serving protection independent of the ASGI lifespan: the environment container factory validates before construction, and request middleware refuses every route with `503` until a validated container exists (covers `uvicorn --lifespan off`).
- [x] **Done:** Replace production-host detection with an explicit Daraja endpoint allowlist (official sandbox and production URLs only; no gateways, IP literals, ports, userinfo, or ambiguous forms); disable HTTP redirects in the Daraja client.
- [x] **Done:** Share credential resolution between validator and client; honour legacy unprefixed `DARAJA_*` credentials only in local development.
- [x] **Done:** Validate production Transaction Status settings (initiator, security credential, result and timeout URLs on the trusted callback host) and reject private, loopback, link-local, internal, and malformed callback destinations.
- [x] **Done:** Reject numeric address forms (leading-zero, octal, hex, short-form, integer) and numeric top-level labels in callback destinations and Daraja endpoints; preserve DNS and Punycode names.
- [x] **Done:** Parse `DATABASE_URL` and `REDIS_URL` offline with the runtime constructors so malformed URLs fail validation without exposing credentials.
- [ ] **Todo (operational):** Prove callback host DNS ownership, private-address-free resolution (including wildcard DNS), TLS certificates, secure ingress, trusted proxy injection, and callback access controls before production.
- [ ] **Todo:** Configure logging when serving without the ASGI lifespan so the single rejection line is structured.
- [x] **Done:** Canonicalize mode-like settings once at load time so classification, validation, and runtime agree.
- [ ] **Todo:** Define a reviewed production gateway policy if a non-official Daraja endpoint is ever required.
- [x] **Done (MVP activation E1):** Since MVP activation E1, production-grade startup reports `APPROVAL_PERSISTENCE` only when durable approval authority is unavailable (storage other than PostgreSQL, no verified OIDC JWKS reviewer issuer, or development approval authority), and refuses `GOVERNED_EXECUTION_ENABLED=true` because governed payment execution is not wired in this release.
- [x] **Done (MVP activation E2):** `POST /api/v1/operator/payments` (MVP activation E2) admits a payment through the existing `PaymentAdmissionService`, PostgreSQL storage only. The requester must be a verified OIDC JWKS human with the approver role from a trusted issuer; application, static-token, development and disabled-auth principals are refused. The request body holds exactly `phone_number`, `amount`, `account_reference` and `description`, and an `Idempotency-Key` header (scoped to the requester) is required. The approved account comes only from the trusted payment adapter (approval payload v2). The route creates one durable approval request that a different verified human must decide, returns `201` (new) or `200` (identical replay, `created: false`), and never prepares, dispatches or sends a payment. The phone number must be the canonical M-Pesa STK Push form `2547XXXXXXXX` or `2541XXXXXXXX`; national (`07…`), `+254`, spaced or other forms are refused with `422`, never converted. `PaymentIntent` enforces this for every caller. There is no separate requester role yet, so requesting needs `approver`; a requester can never approve its own request.
- [ ] **Todo (blocker):** Governed payment execution is not wired; `GOVERNED_EXECUTION_ENABLED` must stay `false` until it is (activation E2-E4).
- [x] **Done:** Add startup dependency validation for configured Postgres and Redis modes.
- [x] **Done:** Add graceful infrastructure failure policy for Postgres and Redis outages.
- [x] **Done:** Fail closed when Redis-backed rate limiting or callback replay protection is unavailable.
- [x] **Done:** Strengthen readiness checks with dependency details.
- [x] **Done:** Add CI secret scanning with gitleaks.
- [x] **Done:** Make CI secret scanning effective: extend gitleaks' default rules, apply `.gitleaks.toml` through supported settings, and scan push and pull request commit ranges with full history.
- [x] **Done:** Add security model documentation for secret handling expectations.
- [ ] **Todo:** Use a real secret manager for production credentials.
- [ ] **Todo:** Store Daraja credentials outside flat files.
- [ ] **Todo:** Store callback secret outside flat files.
- [ ] **Todo:** Store operator auth secrets outside flat files.
- [ ] **Todo:** Add secret rotation process.
- [ ] **Todo:** Run a one-time full-history secret scan; scans before the rule-set fix ran with no detection rules.
- [ ] **Todo:** Evaluate `gitleaks-action@v3` (v2 targets the deprecated Node 20 runtime).

### Observability

- [x] **Done:** Add structured JSON application logs.
- [x] **Done:** Add audit logging separate from operational logs.
- [x] **Done:** Add correlation ID tracing.
- [x] **Done:** Add `/health`.
- [x] **Done:** Add `/health/ready`.
- [x] **Done:** Add `/metrics`.
- [x] **Done:** Track payment, approval, callback, and receipt metrics.
- [ ] **Todo:** Add production alerting for failed payments.
- [ ] **Todo:** Add production alerting for callback failures.
- [ ] **Todo:** Add production alerting for provider downtime.
- [ ] **Todo:** Add production alerting for approval backlog.

## P1: Required Before Controlled Internal Launch

These items should be complete before internal users or operators depend on the system.

### Authentication And Authorization

- [x] **Done:** Add lightweight operator bearer-token authentication.
- [x] **Done:** Add normalized operator identity and OIDC provider abstractions.
- [x] **Done:** Add OIDC group-to-platform-role mapping architecture.
- [x] **Done:** Add standards-based OIDC JWT verification using discovery and JWKS.
- [x] **Done:** Add no-network development OIDC identity provider for tests and architecture validation.
- [x] **Done:** Add optional operator identity and mapped role fields to audit events.
- [x] **Done:** Populate operator identity fields on approval decision audit events.
- [x] **Done:** Classify OIDC principals as delegated human, application, or unknown; record authentication method on every operator identity.
- [x] **Done:** Block `OPERATOR_AUTH_ENABLED=false`, `OIDC_PROVIDER_MODE=development`, and shared static operator tokens at startup for production-grade deployments.
- [x] **Done:** Make the production environment gate fail closed: `APP_ENV` must be explicit unless `DARAJA_MODE=mock`, unknown values are rejected and treated as production-grade, and `DARAJA_MODE=production` requires `APP_ENV=production`.
- [ ] **Todo:** Harden OIDC verification: reuse one provider per container so discovery/JWKS caching works, refresh JWKS on unknown `kid`, validate the discovery `issuer`, validate token type, allowlist operator client IDs (`azp`/`appid`), and require a specific delegated scope before treating a token as a verified human.
- [x] **Done:** Add startup validation for required OIDC issuer and audience configuration.
- [x] **Done:** Add viewer, approver, and admin roles.
- [x] **Done:** Protect operator endpoints.
- [x] **Done:** Protect approval endpoints.
- [x] **Done:** Prevent viewers from approving payments.
- [x] **Done:** Restrict reconciliation run endpoint to admins.
- [x] **Done:** Avoid logging raw tokens.
- [ ] **Todo:** Configure and validate a real Entra ID, Google Workspace, or equivalent OIDC tenant.
- [ ] **Todo:** Add real operator identity provider.
- [ ] **Todo:** Add token/session expiry.
- [ ] **Todo:** Add token rotation process.
- [ ] **Todo:** Add least-privilege access review process.

### MCP Governance

- [x] **Done:** Add configurable MCP tool policy.
- [x] **Done:** Support enabled, blocked, and approval-required tool lists.
- [x] **Done:** Rate limit sensitive MCP tools.
- [x] **Done:** Add Redis-backed rate limiter.
- [x] **Done:** Audit MCP-driven payment activity, attributed to `mcp_agent`.
- [x] **Done:** Ensure MCP agents cannot approve or reject approval requests.
- [ ] **Todo:** Define trusted MCP clients.
- [ ] **Todo:** Add MCP client authentication if MCP is exposed beyond local/internal use.
- [ ] **Todo:** Add per-client rate limits.
- [ ] **Todo:** Add per-client audit attribution.
- [ ] **Todo:** Document safe MCP access boundaries.

### Provider Resilience

- [x] **Done:** Handle Daraja HTTP/network failures with clean failed responses for implemented flows.
- [x] **Done:** Handle invalid Daraja JSON responses for transaction status.
- [ ] **Todo:** Add provider timeout settings per call.
- [x] **Done:** Add retry policy with backoff for OAuth and transaction status transient failures.
- [x] **Done:** Avoid retrying STK Push in the Daraja client without explicit idempotency safety context.
- [x] **Done:** Add circuit breaker for Daraja outages.
- [x] **Done:** Add provider error classification.
- [ ] **Todo:** Add provider latency metrics.

### Reconciliation

- [x] **Done:** Add reconciliation service.
- [x] **Done:** Detect local/provider status mismatches.
- [x] **Done:** Detect stale pending transactions.
- [x] **Done:** Add MCP reconciliation tool.
- [x] **Done:** Add operator reconciliation endpoint.
- [x] **Done:** Add reconciliation panel in the dashboard.
- [ ] **Todo:** Add scheduled reconciliation job.
- [ ] **Todo:** Add reconciliation alerting.
- [ ] **Todo:** Add reconciliation report export.
- [ ] **Todo:** Add manual remediation workflow.

### Operator Experience

- [x] **Done:** Add operator APIs for transactions, audit events, analytics, reconciliation, receipts, and approvals.
- [x] **Done:** Add React operator dashboard.
- [x] **Done:** Add login/token screen.
- [x] **Done:** Add dashboard overview.
- [x] **Done:** Add transaction filtering, search, and sorting.
- [x] **Done:** Add pending approvals panel.
- [x] **Done:** Add audit and callback timelines.
- [x] **Done:** Add receipt lookup and JSON export.
- [x] **Done:** Add system status panel.
- [ ] **Todo:** Add server-side pagination for large transaction lists.
- [ ] **Todo:** Add server-side filtering and search for large datasets.
- [ ] **Todo:** Add transaction detail page.
- [ ] **Todo:** Add approval decision comments in UI.
- [ ] **Todo:** Add frontend error reporting.
- [ ] **Todo:** Complete accessibility review.

### Docker And Deployment

- [x] **Done:** Add Dockerfile.
- [x] **Done:** Add Docker Compose with app, PostgreSQL, and Redis.
- [x] **Done:** Add PostgreSQL healthcheck.
- [x] **Done:** Add Redis healthcheck.
- [x] **Done:** Add automatic Alembic migrations on Docker startup.
- [x] **Done:** Add local Docker health validation instructions.
- [ ] **Todo:** Add non-root container user.
- [ ] **Todo:** Review image size and dependency layers.
- [ ] **Todo:** Decide whether production migrations run as a separate job.
- [ ] **Todo:** Add staging deployment environment.
- [ ] **Todo:** Add rollback process.

### CI And Quality Gates

- [x] **Done:** Add GitHub Actions backend CI.
- [x] **Done:** Run compile checks in CI.
- [x] **Done:** Run pytest in CI.
- [x] **Done:** Run Ruff in CI.
- [x] **Done:** Run mypy in CI.
- [x] **Done:** Add frontend CI.
- [x] **Done:** Run frontend tests in CI.
- [x] **Done:** Run frontend production build in CI.
- [ ] **Todo:** Add dependency vulnerability scanning.
- [ ] **Todo:** Add Docker image build in CI.
- [ ] **Todo:** Add Docker image vulnerability scanning.
- [ ] **Todo:** Add migration validation in CI.
- [ ] **Todo:** Add release tagging.

## P2: Required Before Broader Production Use

These items matter once more users, higher amounts, or external dependencies enter the picture.

### Production Identity And Access

- [ ] **Todo:** Implement SSO/OAuth-backed operator identity.
- [ ] **Todo:** Add reviewer groups or delegated approval policy.
- [ ] **Todo:** Add admin access review workflow.
- [ ] **Todo:** Add environment-specific role assignments.
- [ ] **Todo:** Add break-glass admin process.

### Payment And Risk Maturity

- [ ] **Todo:** Add dynamic risk scoring.
- [ ] **Todo:** Add velocity checks for repeated payment requests.
- [ ] **Todo:** Add suspicious activity detection.
- [ ] **Todo:** Add environment-specific and merchant-specific limits.
- [ ] **Todo:** Add approval escalation rules.
- [ ] **Todo:** Add refund, reversal, or cancellation strategy if in scope.
- [ ] **Todo:** Add formal compliance review for live payment use.

### Callback And Provider Verification

- [ ] **Todo:** Validate callback source using provider-supported methods.
- [ ] **Todo:** Add payload integrity verification where available.
- [ ] **Todo:** Add provider reference matching rules.
- [ ] **Todo:** Add stronger reconciliation between callback state and provider query state.
- [ ] **Todo:** Add alerting for suspicious callback patterns.

### Data Protection And Compliance

- [ ] **Todo:** Identify all stored personal data.
- [ ] **Todo:** Mask phone numbers in logs and UI where appropriate.
- [ ] **Todo:** Define data deletion process.
- [ ] **Todo:** Define audit event retention period.
- [ ] **Todo:** Review Safaricom/Daraja terms.
- [ ] **Todo:** Review local data protection requirements.
- [ ] **Todo:** Add privacy notice if user-facing.
- [ ] **Todo:** Add compliance documentation for operators.

### Receipts And Reporting

- [x] **Done:** Generate structured receipts for completed transactions.
- [x] **Done:** Add receipt lookup endpoint.
- [x] **Done:** Add JSON export in dashboard.
- [ ] **Todo:** Add PDF receipt export.
- [ ] **Todo:** Add receipt template.
- [ ] **Todo:** Add legal/tax receipt review.
- [ ] **Todo:** Add durable receipt storage strategy if required.
- [ ] **Todo:** Add report export for finance operations.

### Reliability And Scale

- [ ] **Todo:** Add load testing for payment initiation.
- [ ] **Todo:** Add load testing for callback ingestion.
- [ ] **Todo:** Add database connection pooling review.
- [ ] **Todo:** Add Redis outage behavior tests.
- [ ] **Todo:** Add database outage behavior tests.
- [ ] **Todo:** Add dead-letter or retry queue for failed callback processing if needed.
- [ ] **Todo:** Add high-availability deployment plan.

### Operations And Runbooks

- [ ] **Todo:** Add Daraja outage runbook.
- [ ] **Todo:** Add callback outage runbook.
- [ ] **Todo:** Add Redis outage runbook.
- [ ] **Todo:** Add PostgreSQL outage runbook.
- [ ] **Todo:** Add reconciliation mismatch runbook.
- [ ] **Todo:** Add approval backlog runbook.
- [ ] **Todo:** Add suspicious activity runbook.
- [ ] **Todo:** Add credential rotation runbook.

## P3: Post-Launch Maturity

These items improve long-term maintainability, operations, and product depth after a controlled launch.

### Provider Expansion

- [x] **Done:** Prove multi-rail architecture with Airtel Money mock provider.
- [ ] **Todo:** Add more real payment rails beyond Daraja.
- [ ] **Todo:** Add real Airtel Money provider if required.
- [ ] **Todo:** Add MTN MoMo provider if required.
- [ ] **Todo:** Add bank transfer provider if required.
- [ ] **Todo:** Add provider capability matrix.

### Advanced Operations

- [ ] **Todo:** Add production dashboard for logs, metrics, and alerts.
- [ ] **Todo:** Add SLOs and error budgets.
- [ ] **Todo:** Add monthly access review.
- [ ] **Todo:** Add automated backup restore drills.
- [ ] **Todo:** Add incident review process.
- [ ] **Todo:** Add operational analytics for provider reliability.

### Product And Dashboard Maturity

- [ ] **Todo:** Add role-aware dashboard navigation.
- [ ] **Todo:** Add richer transaction detail views.
- [ ] **Todo:** Add reconciliation remediation UI.
- [ ] **Todo:** Add approval notification inbox.
- [ ] **Todo:** Add finance export workflows.
- [ ] **Todo:** Add dashboard deployment pipeline.

### Documentation Maturity

- [x] **Done:** Add README.
- [x] **Done:** Add demo guide.
- [x] **Done:** Add production readiness checklist.
- [x] **Done:** Add controlled production validation runbook.
- [ ] **Todo:** Add production setup guide.
- [ ] **Todo:** Add Daraja production setup guide.
- [ ] **Todo:** Add environment variable reference.
- [ ] **Todo:** Add operator handbook.
- [ ] **Todo:** Add architecture decision records.
- [ ] **Todo:** Add API and MCP tool reference.

## Pre-Launch Gate

Before any controlled real-money launch, verify:

- [ ] **Todo:** All P0 items are complete.
- [ ] **Todo:** CI is green.
- [ ] **Todo:** No production secrets are committed.
- [ ] **Todo:** Production environment variables are configured securely.
- [ ] **Todo:** Database migrations are applied in staging.
- [ ] **Todo:** Staging smoke test passes.
- [ ] **Todo:** Callback endpoint is reachable.
- [ ] **Todo:** Callback security is enabled.
- [ ] **Todo:** Redis is enabled for rate limiting and callback replay protection.
- [ ] **Todo:** Operator auth is enabled.
- [ ] **Todo:** Admin, approver, and viewer roles are tested.
- [ ] **Todo:** Monitoring and alerting are active.
- [ ] **Todo:** Backup and restore process is tested.
- [ ] **Todo:** Rollback process is documented.
- [ ] **Todo:** First low-value production transaction test plan is approved.
- [ ] **Todo:** Controlled production validation runbook is executed and reviewed.
