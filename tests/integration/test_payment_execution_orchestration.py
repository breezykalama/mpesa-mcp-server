"""PostgreSQL tests for authenticated, non-dispatching execution orchestration (E3.4a).

The orchestrator joins governed admission (E3.3a/b), verified human approval, the E3.3c
execution identity and E3.1 preparation. It reserves the execution right for an admitted,
approved payment and never dispatches. Tokens are signed RS256 JWTs verified against a
mock JWKS; no provider is ever called.
"""

from __future__ import annotations

import logging
import pickle
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals import postgres_repository
from app.approvals.durable_decisions import DurableApprovalDecisionService
from app.approvals.durable_store import DurableApprovalStore
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.auth.execution_identity import (
    ExecutionAuthenticator,
    ExecutionPrincipal,
    VerifiedExecutionIdentity,
    execution_owner_id,
)
from app.config import Settings
from app.config_validation import APPROVAL_PERSISTENCE_ISSUE, collect_config_issues
from app.daraja.client import MockDarajaClient
from app.payments import execution_orchestration
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_orchestration import (
    ExecutionClaimToken,
    OrchestrationResult,
    PaymentExecutionOrchestrator,
)
from app.payments.payment_admission import (
    MCP_AGENT,
    PaymentAdmissionRequest,
    PaymentAdmissionService,
)
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from app.safety.policy import PaymentPolicy
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import ScopedDaraja
from tests.identity_fixtures import (
    VERIFIED_TEST_ISSUER,
    application_principal,
    static_token_identity,
    verified_human,
)
from tests.integration.postgres_support import decide_owned_or_historically
from tests.unit.test_execution_identity import (
    EXECUTOR,
    execution_token,
    make_execution_authenticator,
)
from tests.unit.test_oidc_jwks_provider import ISSUER as EXECUTION_ISSUER

TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
OTHER_ISSUER = "https://login.example.test/other-tenant/v2.0"
SECOND_EXECUTOR = "svc-payment-executor-2"
AUTHENTICATOR = make_execution_authenticator(
    execution_allowed_subjects=f"{EXECUTOR},{SECOND_EXECUTOR}"
)
OWNER = execution_owner_id(ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR))
MAX_STK_AMOUNT = 10_000
HIGH_RISK_THRESHOLD = 50_000
EXECUTION_TABLES = (
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_preparations",
    "payment_dispatch_operations",
    "payment_execution_evidence",
)


@pytest.fixture(autouse=True)
def no_dispatch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail the test on any provider call or controlled-submission call."""

    calls: list[str] = []

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        calls.append("dispatch")
        raise AssertionError("orchestration must never dispatch")

    monkeypatch.setattr(DarajaPaymentProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(AirtelMoneyMockProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(MockDarajaClient, "initiate_stk_push", forbidden)
    monkeypatch.setattr(PaymentSubmissionService, "submit", forbidden)
    return calls


def _settings() -> Settings:
    return Settings(
        approval_expiry_minutes=30,
        approval_required_reviewers=1,
        high_risk_approval_required_reviewers=2,
        high_risk_amount_threshold=HIGH_RISK_THRESHOLD,
        max_stk_amount=MAX_STK_AMOUNT,
    )


def _admissions(session_factory: sessionmaker[Session]) -> PaymentAdmissionService:
    return PaymentAdmissionService(
        session_factory,
        approval_store=DurableApprovalStore.from_settings(_settings(), session_factory),
        policy=PaymentPolicy(max_stk_amount=MAX_STK_AMOUNT),
        trusted_requester_issuers=TRUSTED,
        payment_provider=DarajaPaymentProvider(ScopedDaraja()),
    )


def _decisions(session_factory: sessionmaker[Session]) -> DurableApprovalDecisionService:
    return DurableApprovalDecisionService(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
    )


def _orchestrator(
    session_factory: sessionmaker[Session],
    *,
    authenticator: ExecutionAuthenticator | None = AUTHENTICATOR,
    trusted: frozenset[str] = TRUSTED,
) -> PaymentExecutionOrchestrator:
    return PaymentExecutionOrchestrator(
        session_factory,
        execution_authenticator=authenticator,
        trusted_reviewer_issuers=trusted,
    )


@pytest.fixture
def orchestrator(session_factory: sessionmaker[Session]) -> PaymentExecutionOrchestrator:
    return _orchestrator(session_factory)


@pytest.fixture
def make_orchestrator(postgres_url: str) -> Iterator[Callable[..., PaymentExecutionOrchestrator]]:
    """Orchestrators on independent engines (separate worker processes' pools)."""

    engines: list[Engine] = []

    def factory(**kwargs: Any) -> PaymentExecutionOrchestrator:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return _orchestrator(
            sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False),
            **kwargs,
        )

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _executor(
    authenticator: ExecutionAuthenticator = AUTHENTICATOR, *, subject: str = EXECUTOR
) -> VerifiedExecutionIdentity:
    result = authenticator.authenticate(execution_token(subject=subject))
    assert result.identity is not None, result
    return result.identity


def _admit(
    session_factory: sessionmaker[Session],
    *,
    requester: Any = None,
    amount: int = 4_500,
) -> tuple[str, str]:
    result = _admissions(session_factory).admit(
        PaymentAdmissionRequest(
            phone_number="254700000034",
            amount=amount,
            account_reference="INV-E34A",
            description="Supplier settlement",
            idempotency_key=f"e34a-{uuid4()}",
        ),
        requester=requester if requester is not None else application_principal(),
    )
    assert result.approval_id is not None, result
    return result.approval_id, result.intent_key


def _approved(
    session_factory: sessionmaker[Session],
    *,
    requester: Any = None,
    amount: int = 4_500,
    approvers: tuple[str, ...] = ("bob",),
) -> str:
    approval_id, _intent_key = _admit(session_factory, requester=requester, amount=amount)
    decisions = _decisions(session_factory)
    for approver in approvers:
        # MCP-agent requests have no owner and can no longer be decided (issue #48); they
        # are approved as before #48 so execution can be shown to refuse them on its own.
        decide_owned_or_historically(
            decisions._repository,  # noqa: SLF001
            approval_id,
            verified_human(approver),
        )
    return approval_id


def _rows(engine: Engine, approval_id: str) -> list[int]:
    with engine.connect() as connection:
        return [
            int(
                connection.execute(
                    text(f"SELECT count(*) FROM {table} WHERE approval_id = :id"),  # noqa: S608
                    {"id": approval_id},
                ).scalar_one()
            )
            for table in EXECUTION_TABLES
        ]


def _refused(result: OrchestrationResult, status: str) -> None:
    assert result.status == status, result
    assert result.prepared is False
    assert result.claim_token is None
    _never_dispatched(result)


def _never_dispatched(result: OrchestrationResult) -> None:
    assert result.dispatch_enabled is False
    assert result.payment_initiated is False
    assert result.provider_called is False
    assert result.completion_established is False


# --- Authorized preparation ---------------------------------------------------------------


def test_authenticated_executor_prepares_an_admitted_approved_payment(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
    no_dispatch: list[str],
) -> None:
    approval_id = _approved(session_factory)

    result = orchestrator.prepare(approval_id, executor=_executor())

    assert (result.status, result.prepared) == ("ready", True)
    _never_dispatched(result)
    assert isinstance(result.claim_token, ExecutionClaimToken)
    assert result.preparation is not None
    assert result.preparation.prepared_by == OWNER  # bound to the authenticated principal
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]
    assert no_dispatch == []


def test_two_distinct_human_approvers_satisfy_a_high_risk_quorum(
    orchestrator: PaymentExecutionOrchestrator, session_factory: sessionmaker[Session]
) -> None:
    approval_id = _approved(
        session_factory, amount=HIGH_RISK_THRESHOLD + 1, approvers=("bob", "carol")
    )

    assert orchestrator.prepare(approval_id, executor=_executor()).status == "ready"


# --- Execution identity --------------------------------------------------------------------


def _tampered() -> VerifiedExecutionIdentity:
    genuine = _executor()
    forged = object.__new__(VerifiedExecutionIdentity)
    for name in VerifiedExecutionIdentity.__slots__:
        object.__setattr__(forged, name, object.__getattribute__(genuine, name))
    object.__setattr__(forged, "subject", SECOND_EXECUTOR)
    return forged


@pytest.mark.parametrize(
    "executor",
    [
        lambda: None,
        lambda: MCP_AGENT,
        lambda: verified_human("bob"),
        lambda: application_principal(EXECUTOR),
        lambda: static_token_identity(),
        lambda: EXECUTOR,
        lambda: execution_token(),
        lambda: ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR),
        lambda: _executor(make_execution_authenticator()),
        _tampered,
    ],
    ids=[
        "none",
        "mcp-agent",
        "human-operator",
        "application-operator-identity",
        "static-token",
        "bare-subject",
        "raw-token",
        "raw-principal",
        "other-authenticator",
        "tampered",
    ],
)
def test_only_an_authenticated_execution_identity_can_orchestrate(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
    executor: Callable[[], Any],
) -> None:
    approval_id = _approved(session_factory)

    _refused(orchestrator.prepare(approval_id, executor=executor()), "execution_not_authorized")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_an_expired_execution_identity_cannot_orchestrate(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    now = [datetime.now(UTC).timestamp()]
    authenticator = make_execution_authenticator(clock=lambda: now[0])
    identity = _executor(authenticator)
    approval_id = _approved(session_factory)
    now[0] = identity.expires_at

    result = _orchestrator(session_factory, authenticator=authenticator).prepare(
        approval_id, executor=identity
    )

    _refused(result, "execution_not_authorized")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_a_subject_removed_from_the_allowlist_cannot_orchestrate(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    # Configuration changes mean a new authenticator; earlier identities do not verify.
    identity = _executor()
    reconfigured = make_execution_authenticator(execution_allowed_subjects=SECOND_EXECUTOR)
    approval_id = _approved(session_factory)

    result = _orchestrator(session_factory, authenticator=reconfigured).prepare(
        approval_id, executor=identity
    )

    _refused(result, "execution_not_authorized")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_unconfigured_execution_authority_is_unavailable(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    approval_id = _approved(session_factory)
    unavailable = make_execution_authenticator(execution_allowed_subjects="")

    for authenticator in (None, unavailable):
        result = _orchestrator(session_factory, authenticator=authenticator).prepare(
            approval_id, executor=_executor()
        )
        _refused(result, "execution_unavailable")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


# --- Admission and approval eligibility ----------------------------------------------------


def test_approval_without_an_admission_record_is_refused(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    record = DurableApprovalStore.from_settings(
        _settings(), session_factory
    ).create_approval_request(
        action="initiate_stk_push",
        payload={
            "idempotency_key": f"legacy-{uuid4()}",
            "phone_number": "254700000034",
            "amount": 4_500,
            "account_reference": "INV-E34A",
            "description": "Standalone durable approval",
        },
        reason="Created through an older API, without admission",
        request_origin="operator:human",
    )
    approval_id = record.approval.approval_id
    decide_owned_or_historically(
        _decisions(session_factory)._repository, approval_id, verified_human("bob"), "approve"
    )

    _refused(orchestrator.prepare(approval_id, executor=_executor()), "admission_not_found")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_mcp_agent_admission_is_never_executable(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory, requester=MCP_AGENT)

    _refused(orchestrator.prepare(approval_id, executor=_executor()), "requester_unverified")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_unknown_or_malformed_approval_ids_are_refused(
    orchestrator: PaymentExecutionOrchestrator,
) -> None:
    for approval_id in (str(uuid4()), "", "x" * 300, 12345, None):
        result = orchestrator.prepare(approval_id, executor=_executor())  # type: ignore[arg-type]
        assert result.status in {"admission_not_found", "approval_not_found"}, result
        assert result.prepared is False and result.claim_token is None


def test_pending_approval_is_not_prepared(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id, _ = _admit(session_factory)

    _refused(orchestrator.prepare(approval_id, executor=_executor()), "approval_pending")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_partial_high_risk_quorum_is_not_prepared(
    orchestrator: PaymentExecutionOrchestrator, session_factory: sessionmaker[Session]
) -> None:
    approval_id = _approved(session_factory, amount=HIGH_RISK_THRESHOLD + 1, approvers=("bob",))

    _refused(orchestrator.prepare(approval_id, executor=_executor()), "approval_pending")


def test_rejected_approval_is_not_prepared(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id, _ = _admit(session_factory)
    decide_owned_or_historically(
        _decisions(session_factory)._repository, approval_id, verified_human("bob"), "reject"
    )

    _refused(orchestrator.prepare(approval_id, executor=_executor()), "approval_rejected")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def _force_deadline_passed(engine: Engine, approval_id: str) -> None:
    """Moves an approval's deadline into the past (test-only trigger bypass)."""

    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET"
                    " created_at = clock_timestamp() - make_interval(hours => 2),"
                    " expires_at = clock_timestamp() - make_interval(hours => 1)"
                    " WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )


def test_expired_approval_is_not_prepared(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)
    _force_deadline_passed(engine, approval_id)

    _refused(orchestrator.prepare(approval_id, executor=_executor()), "approval_expired")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_approvers_from_issuers_no_longer_trusted_do_not_count(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    approval_id = _approved(session_factory)
    untrusting = _orchestrator(session_factory, trusted=frozenset({OTHER_ISSUER}))

    _refused(untrusting.prepare(approval_id, executor=_executor()), "quorum_not_met")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_persisted_self_approval_is_refused(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id, _ = _admit(session_factory, requester=verified_human("alice"))
    with monkeypatch.context() as patched:
        # Simulates a self-approval persisted without the decision-time check.
        patched.setattr(postgres_repository, "_is_payment_requester", lambda *_a: False)
        decide_owned_or_historically(
            _decisions(session_factory)._repository, approval_id, verified_human("alice"), "approve"
        )

    result = orchestrator.prepare(approval_id, executor=_executor())

    _refused(result, "requester_self_approval")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def _tamper_payload(engine: Engine, approval_id: str, field: str, value_json: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET payment_payload = jsonb_set("
                    "payment_payload, CAST(:path AS text[]), CAST(:value AS jsonb))"
                    " WHERE approval_id = :id"
                ),
                {"path": "{" + field + "}", "value": value_json, "id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )


@pytest.mark.parametrize(
    ("field", "value"),
    [("amount", "1"), ("phone_number", '"254711111111"'), ("idempotency_key", '"other-key"')],
    ids=["amount", "recipient", "intent-key"],
)
def test_tampered_approval_payload_cannot_be_prepared(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
    field: str,
    value: str,
) -> None:
    approval_id = _approved(session_factory)
    _tamper_payload(engine, approval_id, field, value)

    result = orchestrator.prepare(approval_id, executor=_executor())

    _refused(result, "approval_integrity_failure")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


# --- Idempotency, ownership and concurrency ------------------------------------------------


def test_duplicate_preparation_never_reissues_the_claim_token(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)
    first = orchestrator.prepare(approval_id, executor=_executor())
    assert first.status == "ready"

    # Same executor (for example after a lost response) and a different executor.
    for identity in (_executor(), _executor(subject=SECOND_EXECUTOR)):
        again = orchestrator.prepare(approval_id, executor=identity)
        _refused(again, "already_prepared")
        assert again.preparation is not None
        assert again.preparation.prepared_by == OWNER
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_concurrent_workers_create_exactly_one_preparation(
    make_orchestrator: Callable[..., PaymentExecutionOrchestrator],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)
    workers = [make_orchestrator() for _ in range(6)]
    identities = [_executor(subject=EXECUTOR if i % 2 else SECOND_EXECUTOR) for i in range(6)]
    barrier = threading.Barrier(len(workers))
    results: list[Any] = [None] * len(workers)

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = workers[index].prepare(approval_id, executor=identities[index])
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(workers))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(isinstance(result, OrchestrationResult) for result in results), results
    assert sum(result.prepared for result in results) == 1
    assert {result.status for result in results} <= {"ready", "already_prepared"}
    assert sum(result.claim_token is not None for result in results) == 1
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_failure_inside_preparation_rolls_back_atomically(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def failing(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        patched.setattr(PostgresExecutionEvidenceRepository, "record_attempt_within", failing)
        _refused(orchestrator.prepare(approval_id, executor=_executor()), "storage_unavailable")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]

    # Nothing was committed, so a later attempt reserves the right exactly once.
    assert orchestrator.prepare(approval_id, executor=_executor()).status == "ready"


def test_database_outage_fails_closed(session_factory: sessionmaker[Session]) -> None:
    approval_id = _approved(session_factory)

    def unavailable() -> Any:
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    broken = _orchestrator(unavailable)  # type: ignore[arg-type]

    _refused(broken.prepare(approval_id, executor=_executor()), "storage_unavailable")


def test_committed_preparation_survives_a_restart_without_its_token(
    orchestrator: PaymentExecutionOrchestrator,
    make_orchestrator: Callable[..., PaymentExecutionOrchestrator],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)
    assert orchestrator.prepare(approval_id, executor=_executor()).status == "ready"

    restarted = make_orchestrator()
    record = restarted.get_preparation(approval_id)

    assert record is not None and record.prepared_by == OWNER
    assert not hasattr(record, "claim_token")
    _refused(restarted.prepare(approval_id, executor=_executor()), "already_prepared")
    assert restarted.get_preparation(str(uuid4())) is None
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


# --- Claim-token confidentiality -----------------------------------------------------------


def test_claim_token_is_never_logged_or_rendered(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    approval_id = _approved(session_factory)
    with caplog.at_level(logging.DEBUG):
        result = orchestrator.prepare(approval_id, executor=_executor())
    assert result.claim_token is not None
    secret = result.claim_token.reveal()

    assert len(secret) >= 32
    for rendered in (repr(result), str(result), repr(result.claim_token), str(result.claim_token)):
        assert secret not in rendered
    assert secret not in caplog.text
    assert secret not in f"{result.claim_token}"
    with pytest.raises(TypeError):
        pickle.dumps(result.claim_token)
    record = orchestrator.get_preparation(approval_id)
    assert record is not None and secret not in record.model_dump_json()


def test_invalid_correlation_id_is_refused_before_storage(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)
    for correlation_id in ("", "c" * 129, "bad\x00id", 7):
        result = orchestrator.prepare(
            approval_id,
            executor=_executor(),
            correlation_id=correlation_id,  # type: ignore[arg-type]
        )
        _refused(result, "invalid_request")
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


# --- Isolation -----------------------------------------------------------------------------


def test_orchestrator_never_imports_submission_or_providers() -> None:
    source = Path(execution_orchestration.__file__ or "").read_text(encoding="utf-8")
    for forbidden in (
        "payment_submission",
        "PaymentSubmissionService",
        "providers",
        "app.daraja",
        "app.services",
        "app.mcp",
        "initiate_payment",
    ):
        assert forbidden not in source, forbidden


def test_production_gate_is_unchanged() -> None:
    issues = collect_config_issues(Settings(app_env="production"))

    assert APPROVAL_PERSISTENCE_ISSUE in {issue.setting for issue in issues}


# --- Read-only inspection (E3.4b.1) ----------------------------------------------------------


def test_inspection_reports_eligibility_without_reserving_anything(
    orchestrator: PaymentExecutionOrchestrator,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)

    inspected = orchestrator.inspect(approval_id, executor=_executor())

    assert (inspected.status, inspected.prepared) == ("eligible", False)
    assert inspected.claim_token is None
    _never_dispatched(inspected)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]
    # The authoritative, locked preparation still decides.
    assert orchestrator.prepare(approval_id, executor=_executor()).status == "ready"
    after = orchestrator.inspect(approval_id, executor=_executor())
    assert (after.status, after.claim_token) == ("already_prepared", None)


def test_inspection_applies_the_same_refusals_as_preparation(
    orchestrator: PaymentExecutionOrchestrator, session_factory: sessionmaker[Session]
) -> None:
    pending, _ = _admit(session_factory)
    mcp = _approved(session_factory, requester=MCP_AGENT)

    assert orchestrator.inspect(pending, executor=_executor()).status == "approval_pending"
    assert orchestrator.inspect(mcp, executor=_executor()).status == "requester_unverified"
    assert orchestrator.inspect(pending, executor=None).status == "execution_not_authorized"
