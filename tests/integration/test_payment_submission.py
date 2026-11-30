"""PostgreSQL tests for controlled, single-dispatch provider submission (Slice E3.2).

Submission dispatches an E3.1-prepared payment through the existing provider adapter at
most once. A ``payment_dispatch_operations`` row is reserved, then moved across the
external-call boundary together with ``submission_started`` evidence and committed,
and only then is the provider called with no transaction open. The outcome is recorded
afterwards. These tests prove that only an authorized execution service holding the
claim token can dispatch, that the provider is called at most once in every failure and
concurrency scenario, that uncertainty never becomes retry eligibility, and that nothing
infers completion or settlement.

The provider is a fake Daraja client behind the real ``DarajaPaymentProvider`` adapter;
nothing reaches a network. Fixtures live in ``tests/integration/conftest.py``; these tests
skip unless ``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.auth.oidc import OperatorIdentity
from app.bootstrap.container import AppContainer
from app.config import Settings
from app.config_validation import APPROVAL_PERSISTENCE_ISSUE, collect_config_issues
from app.daraja.client import (
    CircuitBreakerOpenError,
    DarajaProviderError,
    StkPushResponse,
)
from app.payments import payment_submission
from app.payments.execution_claims import PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_preparation import (
    PaymentExecutionPreparationService,
    PaymentIntent,
)
from app.payments.payment_submission import PaymentSubmissionService, SubmissionResult
from app.payments.provider_verification import AttemptCorrelationContext
from app.payments.providers import DarajaPaymentProvider
from app.payments.recovery_cases import PostgresRecoveryCaseRepository, RecoveryCaseService
from app.payments.stk_query_evidence import (
    AttemptNotQueryableError,
    queryable_checkout_request_id,
)
from app.policy.tool_policy import CURRENT_MCP_TOOLS
from app.services.payment_service import PaymentService
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import (
    VERIFIED_TEST_ISSUER,
    application_principal,
    static_token_identity,
    verified_human,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
OTHER_ISSUER = "https://login.example.test/other-tenant/v2.0"
WORKER = "submission-worker-1"
EXECUTOR_SUBJECT = "payment-execution-service"
ALLOWED_EXECUTORS = frozenset({EXECUTOR_SUBJECT})
RESTRICT_VIOLATION = "23001"
UNIQUE_VIOLATION = "23505"
POLICY_SNAPSHOT: dict[str, Any] = {
    "required_reviewers": 1,
    "decision_authority": "verified_human_oidc",
    "minimum_reviewer_role": "approver",
}
CHECKOUT_ID = "ws_CO_e32_checkout"
MERCHANT_ID = "e32-merchant-request"


class _Crash(BaseException):
    """Simulates a process dying (not an ordinary, catchable error)."""


def _executor(**overrides: Any) -> OperatorIdentity:
    values: dict[str, Any] = {
        "subject": EXECUTOR_SUBJECT,
        "display_name": "Payment Execution Service",
        "roles": ["viewer"],
        "authentication_method": "oidc_jwks",
        "principal_type": "application",
        "issuer": VERIFIED_TEST_ISSUER,
    }
    values.update(overrides)
    return OperatorIdentity(**values)


def _accepted(checkout: str | None = CHECKOUT_ID) -> StkPushResponse:
    return StkPushResponse(
        checkout_request_id=checkout or "",
        merchant_request_id=MERCHANT_ID,
        response_code="0",
        response_description="Success. Request accepted for processing",
        raw_response={"CheckoutRequestID": checkout or "", "ResponseCode": "0"},
    )


class FakeDaraja:
    """Records every STK Push call; never touches a network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str]] = []
        self.behavior: Callable[[], StkPushResponse] = _accepted
        self.gate: threading.Event | None = None
        self._lock = threading.Lock()

    def initiate_stk_push(
        self, phone_number: str, amount: int, account_reference: str, description: str
    ) -> StkPushResponse:
        with self._lock:
            self.calls.append((phone_number, amount, account_reference, description))
        if self.gate is not None:
            self.gate.wait(10)
        return self.behavior()

    def check_transaction_status(self, checkout_request_id: str) -> Any:
        raise AssertionError("submission must never query transaction status")


@pytest.fixture(autouse=True)
def no_live_payment_path(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("the live payment service must not be used")

    monkeypatch.setattr(PaymentService, "initiate_stk_push", forbidden)
    monkeypatch.setattr(PaymentService, "execute_approved_payment", forbidden)


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


@pytest.fixture
def approvals(session_factory: sessionmaker[Session]) -> PostgresApprovalRepository:
    return PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)


@pytest.fixture
def preparations(session_factory: sessionmaker[Session]) -> PaymentExecutionPreparationService:
    return PaymentExecutionPreparationService(
        session_factory, worker_id=WORKER, trusted_reviewer_issuers=TRUSTED
    )


def _service(
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    *,
    worker_id: str = WORKER,
    issuers: frozenset[str] = TRUSTED,
    executors: frozenset[str] = ALLOWED_EXECUTORS,
) -> PaymentSubmissionService:
    return PaymentSubmissionService(
        session_factory,
        worker_id=worker_id,
        provider=DarajaPaymentProvider(daraja),
        trusted_execution_issuers=issuers,
        allowed_execution_subjects=executors,
    )


@pytest.fixture
def service(session_factory: sessionmaker[Session], daraja: FakeDaraja) -> PaymentSubmissionService:
    return _service(session_factory, daraja)


@pytest.fixture
def make_service(
    postgres_url: str, daraja: FakeDaraja
) -> Iterator[Callable[..., PaymentSubmissionService]]:
    """Build services on independent engines (separate processes' connection pools)."""

    engines: list[Engine] = []

    def factory(**kwargs: Any) -> PaymentSubmissionService:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        factory_ = sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)
        return _service(factory_, kwargs.pop("daraja", daraja), **kwargs)

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _intent(**overrides: Any) -> PaymentIntent:
    values: dict[str, Any] = {
        "intent_key": f"idem-e32-{uuid4()}",
        "phone_number": "254700000032",
        "amount": 91_000,
        "account_reference": "INV-E32",
        "description": "Supplier settlement",
    }
    values.update(overrides)
    return PaymentIntent(**values)


def _approved(approvals: PostgresApprovalRepository, intent: PaymentIntent) -> str:
    with approvals._session_factory() as session:  # noqa: SLF001 - database clock
        now = session.execute(text("SELECT clock_timestamp()")).scalar_one()
    record = approvals.create(
        action="initiate_stk_push",
        payload=intent.canonical_payload(),
        reason="High-value payment requires approval",
        created_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(minutes=30),
        required_reviewers=1,
        policy_version="approval-policy/v1",
        policy_snapshot=POLICY_SNAPSHOT,
        requested_by="mcp_agent",
        correlation_id="corr-e32",
    )
    approval_id = record.approval.approval_id
    approvals.record_decision(
        approval_id, reviewer=verified_human(f"approver-{uuid4()}"), decision="approve"
    )
    return approval_id


class Prepared:
    def __init__(self, intent: PaymentIntent, approval_id: str, result: Any) -> None:
        self.intent = intent
        self.approval_id = approval_id
        self.preparation = result.preparation
        self.token: str = result.claim_token
        self.preparation_id: str = result.preparation.preparation_id
        self.claim_id: str = result.preparation.claim_id
        self.attempt_id: str = result.preparation.attempt_id


@pytest.fixture
def prepared(
    approvals: PostgresApprovalRepository, preparations: PaymentExecutionPreparationService
) -> Callable[..., Prepared]:
    def make(intent: PaymentIntent | None = None) -> Prepared:
        resolved = intent or _intent()
        approval_id = _approved(approvals, resolved)
        result = preparations.prepare(approval_id, intent=resolved)
        assert result.status == "ready"
        return Prepared(resolved, approval_id, result)

    return make


def _submit(
    service: PaymentSubmissionService,
    prep: Prepared,
    *,
    key: str | None = None,
    token: str | None = None,
    executor: OperatorIdentity | None = None,
) -> SubmissionResult:
    return service.submit(
        prep.preparation_id,
        claim_token=prep.token if token is None else token,
        submission_key=key or f"submit-{prep.preparation_id}",
        executor=executor or _executor(),
    )


def _operations(engine: Engine, preparation_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text("SELECT * FROM payment_dispatch_operations WHERE preparation_id = :id"),
                {"id": preparation_id},
            ).mappings()
        ]


def _evidence(engine: Engine, attempt_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT * FROM payment_execution_evidence WHERE attempt_id = :id"
                    " ORDER BY sequence"
                ),
                {"id": attempt_id},
            ).mappings()
        ]


def _claim_row(engine: Engine, claim_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text("SELECT * FROM payment_execution_claims WHERE claim_id = :id"),
                {"id": claim_id},
            ).one()
        )


def _never_complete(result: SubmissionResult) -> None:
    assert result.completion_established is False
    assert result.settlement_established is False
    assert result.resubmission_safe is False


def _refused(result: SubmissionResult, status: str) -> None:
    assert result.status == status, result
    assert result.dispatched is False
    assert result.provider_call_may_have_occurred is False
    _never_complete(result)


# --- Authorized dispatch ----------------------------------------------------------------


def test_authorized_submission_dispatches_exactly_once_from_the_approved_payload(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    claim_before = _claim_row(engine, prep.claim_id)

    result = _submit(service, prep, key="submit-once")

    assert result.status == "acknowledged" and result.dispatched is True
    assert result.provider_call_may_have_occurred is True
    _never_complete(result)
    intent = prep.intent
    assert daraja.calls == [
        (intent.phone_number, intent.amount, intent.account_reference, intent.description)
    ]
    operation = result.operation
    assert operation is not None
    assert (operation.status, operation.checkout_request_id, operation.merchant_request_id) == (
        "acknowledged",
        CHECKOUT_ID,
        MERCHANT_ID,
    )
    assert (operation.preparation_id, operation.intent_key, operation.approval_id) == (
        prep.preparation_id,
        intent.intent_key,
        prep.approval_id,
    )
    assert (operation.claim_id, operation.attempt_id, operation.payload_hash) == (
        prep.claim_id,
        prep.attempt_id,
        intent.payload_hash(),
    )
    assert (operation.submission_key, operation.response_code) == ("submit-once", "0")
    assert (operation.requested_by_subject, operation.requested_by_issuer) == (
        EXECUTOR_SUBJECT,
        VERIFIED_TEST_ISSUER,
    )
    assert operation.executor_worker == WORKER
    assert operation.dispatch_started_at is not None and operation.finished_at is not None
    assert "token" not in " ".join(type(operation).model_fields)

    evidence = _evidence(engine, prep.attempt_id)
    assert [(row["evidence_type"], row["evidence_source"]) for row in evidence] == [
        ("submission_started", "execution_worker"),
        ("provider_response_observed", "provider_initiation_response"),
    ]
    assert evidence[1]["result_code"] == "0"
    assert evidence[1]["checkout_request_id"] == CHECKOUT_ID
    assert {row["verification_level"] for row in evidence} == {"unverified"}
    assert evidence[0]["evidence_id"] == operation.submission_evidence_id
    assert evidence[1]["evidence_id"] == operation.outcome_evidence_id

    # The claim is untouched: never released, completed or reassigned.
    assert _claim_row(engine, prep.claim_id) == claim_before
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM transactions WHERE idempotency_key = :k"),
                {"k": intent.intent_key},
            ).scalar_one()
            == 0
        )


def test_replay_of_a_completed_operation_never_calls_the_provider_again(
    service: PaymentSubmissionService, prepared: Callable[..., Prepared], daraja: FakeDaraja
) -> None:
    prep = prepared()
    first = _submit(service, prep, key="submit-replay")

    for _ in range(3):
        again = _submit(service, prep, key="submit-replay")
        assert (again.status, again.dispatched, again.replayed) == ("acknowledged", False, True)
        assert again.provider_call_may_have_occurred is True
        assert again.operation == first.operation
    different = _submit(service, prep, key="submit-another-key")
    assert (different.status, different.dispatched) == ("dispatch_exists", False)
    assert len(daraja.calls) == 1


# --- Authority, ownership and binding refusals ------------------------------------------


@pytest.mark.parametrize(
    "executor",
    [
        verified_human("human-approver"),
        application_principal(),
        _executor(issuer=OTHER_ISSUER),
        _executor(subject="not-the-execution-service"),
        _executor(principal_type="unknown"),
        _executor(principal_type="human"),
        static_token_identity(),
        _executor(authentication_method="static_token", issuer=None),
        _executor(issuer=None),
    ],
    ids=[
        "human-approver",
        "unlisted-application",
        "untrusted-issuer",
        "unlisted-subject",
        "unknown-principal",
        "human-principal",
        "static-token",
        "static-token-application",
        "no-issuer",
    ],
)
def test_only_the_authorized_execution_service_can_dispatch(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    executor: OperatorIdentity,
) -> None:
    prep = prepared()

    _refused(_submit(service, prep, executor=executor), "execution_not_authorized")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_an_unconfigured_execution_authority_refuses_everything(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    for issuers, executors in ((frozenset(), ALLOWED_EXECUTORS), (TRUSTED, frozenset())):
        closed = _service(session_factory, daraja, issuers=issuers, executors=executors)
        _refused(_submit(closed, prep), "execution_not_authorized")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_missing_preparation_is_refused(
    service: PaymentSubmissionService, daraja: FakeDaraja
) -> None:
    result = service.submit(
        str(uuid4()), claim_token="x" * 43, submission_key="submit-missing", executor=_executor()
    )
    _refused(result, "preparation_not_found")
    assert daraja.calls == []


@pytest.mark.parametrize("token", ["wrong-token", "", "x" * 43])
def test_invalid_or_lost_claim_token_is_refused(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    token: str,
) -> None:
    prep = prepared()

    _refused(_submit(service, prep, token=token), "claim_token_invalid")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_claim_token_cannot_be_recovered_from_lookups(
    service: PaymentSubmissionService,
    preparations: PaymentExecutionPreparationService,
    prepared: Callable[..., Prepared],
) -> None:
    prep = prepared()
    _submit(service, prep)

    for record in (
        preparations.get_preparation(prep.approval_id),
        service.get_operation(prep.preparation_id),
    ):
        assert record is not None
        assert prep.token not in repr(record) and "token" not in " ".join(type(record).model_fields)
    again = preparations.prepare(prep.approval_id, intent=prep.intent)
    assert again.status == "already_prepared" and again.claim_token is None


def test_a_worker_that_does_not_own_the_claim_cannot_dispatch(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    other = _service(session_factory, daraja, worker_id="another-worker")

    _refused(_submit(other, prep), "claim_not_owned")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def _tamper_amount(engine: Engine, approval_id: str, amount: int) -> None:
    """Simulates a privileged actor who bypasses the D1 guard trigger."""

    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET payment_payload = jsonb_set("
                    "payment_payload, '{amount}', to_jsonb(CAST(:amount AS integer)))"
                    " WHERE approval_id = :id"
                ),
                {"amount": amount, "id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )


def test_payload_changed_after_authorization_is_refused(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    _tamper_amount(engine, prep.approval_id, 1)

    _refused(_submit(service, prep), "payload_integrity_failure")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_standalone_claim_and_attempt_or_competing_approvals_cannot_dispatch(
    service: PaymentSubmissionService,
    preparations: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    prepared: Callable[..., Prepared],
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    identical = _approved(approvals, prep.intent)
    different = PaymentIntent(
        intent_key=prep.intent.intent_key,
        phone_number="254700000099",
        amount=prep.intent.amount + 1,
        account_reference="INV-E32-OTHER",
        description="Different payload, same intent key",
    )
    different_approval = _approved(approvals, different)

    # Neither competing approval can be prepared, so neither can reach dispatch.
    assert preparations.prepare(identical, intent=prep.intent).status == "intent_already_prepared"
    assert (
        preparations.prepare(different_approval, intent=different).status
        == "intent_already_prepared"
    )
    # A standalone E1 claim and E2.1 attempt for the competing approval are not enough.
    standalone = PostgresExecutionClaimRepository(session_factory, worker_id=WORKER)
    claim = standalone.claim_execution(identical)
    PostgresExecutionEvidenceRepository(session_factory).record_attempt(
        claim.claim.claim_id, claim_token=claim.claim_token
    )
    for target in (claim.claim.claim_id, identical, claim.claim.approval_id):
        result = service.submit(
            target,
            claim_token=claim.claim_token,
            submission_key=f"k-{uuid4()}",
            executor=_executor(),
        )
        _refused(result, "preparation_not_found")

    assert _submit(service, prep).status == "acknowledged"
    assert len(daraja.calls) == 1


# --- Concurrency ------------------------------------------------------------------------


def _race(
    services: list[PaymentSubmissionService],
    prep: Prepared,
    keys: list[str],
    daraja: FakeDaraja,
) -> list[SubmissionResult]:
    barrier = threading.Barrier(len(services))
    results: list[SubmissionResult | BaseException] = [RuntimeError("not run")] * len(services)
    daraja.gate = threading.Event()

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = _submit(services[index], prep, key=keys[index])
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(services))]
    for thread in threads:
        thread.start()
    # Hold the winner inside the provider call so every loser races a live dispatch.
    for thread in threads:
        thread.join(timeout=3)
    daraja.gate.set()
    for thread in threads:
        thread.join(timeout=30)
    assert all(isinstance(result, SubmissionResult) for result in results), results
    return [result for result in results if isinstance(result, SubmissionResult)]


def test_concurrent_workers_with_the_same_key_dispatch_once(
    make_service: Callable[..., PaymentSubmissionService],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    services = [make_service() for _ in range(6)]

    results = _race(services, prep, ["submit-same"] * 6, daraja)

    assert len(daraja.calls) == 1
    assert sum(result.dispatched for result in results) == 1
    for loser in (result for result in results if not result.dispatched):
        assert loser.status in {"dispatch_in_doubt", "acknowledged"}, loser
        assert loser.provider_call_may_have_occurred is True
        _never_complete(loser)
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == ["acknowledged"]


def test_concurrent_workers_with_different_keys_dispatch_once(
    make_service: Callable[..., PaymentSubmissionService],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    services = [make_service() for _ in range(6)]

    results = _race(services, prep, [f"submit-{index}" for index in range(6)], daraja)

    assert len(daraja.calls) == 1
    assert sum(result.dispatched for result in results) == 1
    statuses = {result.status for result in results if not result.dispatched}
    assert statuses <= {"dispatch_exists"}, statuses
    assert len(_operations(engine, prep.preparation_id)) == 1


# --- Crashes and storage failures -------------------------------------------------------


def test_crash_before_reservation_leaves_nothing_and_can_be_retried_once(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash("worker died before reserving")

    monkeypatch.setattr(payment_submission, "_insert_operation", crash)
    with pytest.raises(_Crash):
        _submit(service, prep, key="submit-a")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []

    monkeypatch.undo()
    assert _submit(service, prep, key="submit-a").status == "acknowledged"
    assert len(daraja.calls) == 1


def test_crash_after_reservation_before_the_boundary_resumes_only_with_the_same_key(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash("worker died after reserving")

    monkeypatch.setattr(payment_submission, "_mark_dispatch_started", crash)
    with pytest.raises(_Crash):
        _submit(service, prep, key="submit-b")
    monkeypatch.undo()

    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == ["reserved"]
    assert daraja.calls == [] and _evidence(engine, prep.attempt_id) == []
    reserved = service.get_operation(prep.preparation_id)
    assert reserved is not None and reserved.status == "reserved"

    # Reserved never crossed the boundary: only the same key may continue it.
    assert _submit(service, prep, key="submit-other").status == "dispatch_exists"
    assert daraja.calls == []
    resumed = _submit(service, prep, key="submit-b")
    assert (resumed.status, resumed.dispatched) == ("acknowledged", True)
    assert len(daraja.calls) == 1


def test_crash_after_the_boundary_before_http_stays_in_doubt(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash("worker died after committing dispatch_started")

    monkeypatch.setattr(PaymentSubmissionService, "_call_provider", crash)
    with pytest.raises(_Crash):
        _submit(service, prep, key="submit-c")
    monkeypatch.undo()

    assert daraja.calls == []
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == [
        "dispatch_started"
    ]
    # The request may or may not have been sent: never resend automatically.
    for key in ("submit-c", "submit-d"):
        again = _submit(service, prep, key=key)
        assert again.dispatched is False and again.provider_call_may_have_occurred is True
        assert again.status == ("dispatch_in_doubt" if key == "submit-c" else "dispatch_exists")
        _never_complete(again)
    assert daraja.calls == []


def test_crash_after_http_before_evidence_stays_in_doubt(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash("worker died before recording the outcome")

    monkeypatch.setattr(payment_submission, "_record_outcome", crash)
    with pytest.raises(_Crash):
        _submit(service, prep, key="submit-e")
    monkeypatch.undo()

    assert len(daraja.calls) == 1
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == [
        "dispatch_started"
    ]
    again = _submit(service, prep, key="submit-e")
    assert (again.status, again.dispatched) == ("dispatch_in_doubt", False)
    assert len(daraja.calls) == 1


def test_database_failure_after_dispatch_reports_the_unrecorded_outcome(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def failing(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("UPDATE", {}, Exception("connection lost"))

    monkeypatch.setattr(payment_submission, "_record_outcome", failing)
    result = _submit(service, prep, key="submit-f")
    monkeypatch.undo()

    assert (result.status, result.dispatched) == ("outcome_unrecorded", True)
    assert result.provider_call_may_have_occurred is True
    assert result.provider_checkout_request_id == CHECKOUT_ID  # as returned, not stored
    _never_complete(result)
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == [
        "dispatch_started"
    ]
    assert _submit(service, prep, key="submit-f").status == "dispatch_in_doubt"
    assert len(daraja.calls) == 1


def test_database_failure_before_dispatch_fails_closed(
    prepared: Callable[..., Prepared], daraja: FakeDaraja
) -> None:
    prep = prepared()
    unreachable = create_engine(
        "postgresql+psycopg://ci_test:ci_test@127.0.0.1:1/mpesa_ci_test",
        connect_args={"connect_timeout": 2},
    )
    try:
        broken = _service(sessionmaker(bind=unreachable), daraja)
        _refused(_submit(broken, prep), "storage_unavailable")
        with pytest.raises(Exception, match="unavailable"):
            broken.get_operation(prep.preparation_id)
    finally:
        unreachable.dispose()
    assert daraja.calls == []


def test_boundary_commit_failure_never_calls_the_provider(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def failing(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("UPDATE", {}, Exception("connection lost"))

    monkeypatch.setattr(payment_submission, "_mark_dispatch_started", failing)
    result = _submit(service, prep, key="submit-g")
    monkeypatch.undo()

    assert result.status == "storage_unavailable" and result.dispatched is False
    assert daraja.calls == []
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == ["reserved"]


# --- Provider responses -----------------------------------------------------------------


def test_provider_rejection_is_recorded_and_never_retried(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    daraja.behavior = lambda: StkPushResponse(
        checkout_request_id="",
        merchant_request_id="",
        response_code="1",
        response_description="Rejected",
        status="failed",
        error_category="unknown_error",
    )

    result = _submit(service, prep)

    assert (result.status, result.dispatched) == ("provider_rejected", True)
    _never_complete(result)
    assert result.operation is not None and result.operation.response_code == "1"
    assert result.operation.checkout_request_id is None
    rows = _evidence(engine, prep.attempt_id)
    assert rows[-1]["evidence_type"] == "provider_response_observed"
    assert (rows[-1]["result_code"], rows[-1]["checkout_request_id"]) == ("1", None)
    assert _submit(service, prep).status == "provider_rejected"
    assert len(daraja.calls) == 1


@pytest.mark.parametrize(
    ("raised", "classification", "reason"),
    [
        (DarajaProviderError("timed out", error_category="timeout"), "timeout", "timeout"),
        (
            DarajaProviderError("unreachable", error_category="provider_unavailable"),
            "provider_unavailable",
            "connection_error",
        ),
        (CircuitBreakerOpenError(), "circuit_breaker_open", "connection_error"),
        (RuntimeError("adapter bug"), "unexpected_error", "unexpected_error"),
    ],
    ids=["timeout", "provider-unavailable", "circuit-open", "unexpected"],
)
def test_provider_failures_are_uncertain_never_rejection_or_retry(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    raised: Exception,
    classification: str,
    reason: str,
) -> None:
    prep = prepared()

    def fail() -> StkPushResponse:
        raise raised

    daraja.behavior = fail
    result = _submit(service, prep)

    assert (result.status, result.dispatched) == ("uncertain", True)
    assert result.provider_call_may_have_occurred is True
    _never_complete(result)
    operation = result.operation
    assert operation is not None
    assert (operation.status, operation.failure_classification) == ("uncertain", classification)
    assert operation.checkout_request_id is None and operation.response_code is None
    rows = _evidence(engine, prep.attempt_id)
    assert [(row["evidence_type"], row["uncertainty_reason"]) for row in rows] == [
        ("submission_started", None),
        ("outcome_unknown", reason),
    ]
    assert str(raised) not in repr(result) or not str(raised)
    assert _submit(service, prep).status == "uncertain"
    assert len(daraja.calls) == 1


def test_acceptance_without_correlation_is_uncertain_and_not_manufactured(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    daraja.behavior = lambda: _accepted(checkout=None)

    result = _submit(service, prep)

    assert result.status == "uncertain"
    operation = result.operation
    assert operation is not None
    assert operation.failure_classification == "acknowledgement_without_correlation"
    assert operation.checkout_request_id is None and operation.response_code == "0"
    assert _evidence(engine, prep.attempt_id)[-1]["checkout_request_id"] is None
    assert len(daraja.calls) == 1


# --- Restart and recovery ---------------------------------------------------------------


def test_durable_state_survives_a_restart(
    service: PaymentSubmissionService,
    make_service: Callable[..., PaymentSubmissionService],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
) -> None:
    prep = prepared()
    first = _submit(service, prep, key="submit-restart")

    restarted = make_service(daraja=FakeDaraja())
    assert restarted.get_operation(prep.preparation_id) == first.operation
    assert restarted.get_operation(str(uuid4())) is None
    again = _submit(restarted, prep, key="submit-restart")
    assert (again.status, again.dispatched, again.replayed) == ("acknowledged", False, True)
    assert len(daraja.calls) == 1


def _context(
    session_factory: sessionmaker[Session], claim_id: str
) -> tuple[AttemptCorrelationContext, Any]:
    evidence = PostgresExecutionEvidenceRepository(session_factory)
    attempt = evidence.get_attempt(claim_id)
    assert attempt is not None
    records = evidence.list_evidence(claim_id)
    return AttemptCorrelationContext.from_records(attempt, records), records


def test_uncertain_and_acknowledged_dispatches_feed_existing_recovery(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    session_factory: sessionmaker[Session],
) -> None:
    recovery = RecoveryCaseService(
        evidence=PostgresExecutionEvidenceRepository(session_factory),
        cases=PostgresRecoveryCaseRepository(session_factory, trusted_operator_issuers=TRUSTED),
    )

    # Timeout before any correlation: a recovery case opens, but there is no
    # CheckoutRequestID to investigate with, and none is invented.
    timed_out = prepared()

    def timeout() -> StkPushResponse:
        raise DarajaProviderError("timed out", error_category="timeout")

    daraja.behavior = timeout
    assert _submit(service, timed_out).status == "uncertain"
    opened = recovery.evaluate_and_open(timed_out.claim_id)
    assert opened.case is not None and opened.case.opening_reason == "unresolved_provider_evidence"
    context, records = _context(session_factory, timed_out.claim_id)
    with pytest.raises(AttemptNotQueryableError):
        queryable_checkout_request_id(context, records)

    # An acknowledged dispatch carries the owner-recorded CheckoutRequestID that the
    # existing E2.3 investigation path queries.
    acknowledged = prepared()
    daraja.behavior = _accepted
    assert _submit(service, acknowledged).status == "acknowledged"
    context, records = _context(session_factory, acknowledged.claim_id)
    assert queryable_checkout_request_id(context, records) == CHECKOUT_ID
    assert len(daraja.calls) == 2


# --- External-call boundary -------------------------------------------------------------


def test_no_transaction_or_lock_is_held_during_the_provider_call(
    make_service: Callable[..., PaymentSubmissionService],
    prepared: Callable[..., Prepared],
    engine: Engine,
) -> None:
    prep = prepared()
    observed: dict[str, Any] = {}
    competing: list[SubmissionResult] = []
    probing = FakeDaraja()
    service = make_service(daraja=probing)
    competitor = make_service(daraja=probing)

    def observe_while_in_flight() -> StkPushResponse:
        # Runs inside the single provider call, from connections the service does not use.
        for table, column, value in (
            ("approval_requests", "approval_id", prep.approval_id),
            ("payment_execution_claims", "claim_id", prep.claim_id),
            ("payment_execution_attempts", "attempt_id", prep.attempt_id),
            ("payment_dispatch_operations", "preparation_id", prep.preparation_id),
        ):
            with engine.begin() as connection:
                # NOWAIT fails immediately if the service still holds this row lock.
                connection.execute(
                    text(f"SELECT 1 FROM {table} WHERE {column} = :v FOR UPDATE NOWAIT"),  # noqa: S608
                    {"v": value},
                )
        with engine.connect() as connection:
            observed["operations"] = [
                row["status"] for row in _operations(engine, prep.preparation_id)
            ]
            observed["evidence"] = [
                row["evidence_type"] for row in _evidence(engine, prep.attempt_id)
            ]
            observed["open_transactions"] = connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND pid <> pg_backend_pid()"
                    " AND state LIKE 'idle in transaction%'"
                )
            ).scalar_one()
        # Competing workers, from another engine, can proceed without waiting but can
        # never dispatch while the first call is in flight.
        competing.append(_submit(competitor, prep, key="submit-in-flight"))
        competing.append(_submit(competitor, prep, key="submit-competing-key"))
        return _accepted()

    probing.behavior = observe_while_in_flight
    result = _submit(service, prep, key="submit-in-flight")

    assert (result.status, result.dispatched) == ("acknowledged", True)
    assert observed["operations"] == ["dispatch_started"]
    assert observed["evidence"] == ["submission_started"]
    assert observed["open_transactions"] == 0
    assert [(r.status, r.dispatched, r.provider_call_may_have_occurred) for r in competing] == [
        ("dispatch_in_doubt", False, True),
        ("dispatch_exists", False, True),
    ]
    assert len(probing.calls) == 1


# --- Database guards --------------------------------------------------------------------


def _expect_sqlstate(engine: Engine, sqlstate: str, statement: str, **params: Any) -> None:
    with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate, raised.value


def test_dispatch_operations_enforce_their_state_machine_under_direct_sql(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = prepared()
    operation = _submit(service, done).operation
    assert operation is not None
    op = {"id": operation.operation_id}
    for statement in (
        "UPDATE payment_dispatch_operations SET status = 'uncertain' WHERE operation_id = :id",
        "UPDATE payment_dispatch_operations SET checkout_request_id = 'x' WHERE operation_id = :id",
        "DELETE FROM payment_dispatch_operations WHERE operation_id = :id",
    ):
        _expect_sqlstate(engine, RESTRICT_VIOLATION, statement, **op)
    _expect_sqlstate(engine, RESTRICT_VIOLATION, "TRUNCATE payment_dispatch_operations")

    # A second operation for the same preparation is refused by the unique key.
    insert = (
        "INSERT INTO payment_dispatch_operations (operation_id, preparation_id, intent_key,"
        " approval_id, payload_hash, claim_id, attempt_id, submission_key, status,"
        " executor_worker, requested_by_issuer, requested_by_subject,"
        " requested_by_authentication_method, requested_by_principal_type, reserved_at)"
        " SELECT :op, preparation_id, :key, approval_id, payload_hash, claim_id,"
        " attempt_id, :submission, :status, :worker, 'issuer', 'subject', 'oidc_jwks',"
        " 'application', clock_timestamp() FROM payment_execution_preparations"
        " WHERE preparation_id = :prep"
    )
    base = {
        "op": str(uuid4()),
        "key": done.intent.intent_key,
        "submission": f"direct-{uuid4()}",
        "status": "reserved",
        "worker": WORKER,
        "prep": done.preparation_id,
    }
    _expect_sqlstate(engine, UNIQUE_VIOLATION, insert, **base)

    fresh = prepared()
    fresh_base = {**base, "key": fresh.intent.intent_key, "prep": fresh.preparation_id}
    _expect_sqlstate(engine, RESTRICT_VIOLATION, insert, **{**fresh_base, "key": "idem-other"})
    _expect_sqlstate(engine, RESTRICT_VIOLATION, insert, **{**fresh_base, "status": "acknowledged"})
    _expect_sqlstate(engine, RESTRICT_VIOLATION, insert, **{**fresh_base, "worker": "intruder"})

    # Reserved cannot skip the boundary, and cannot cross it without submission evidence.
    with engine.begin() as connection:
        connection.execute(text(insert), fresh_base)
    reserved = {"id": fresh_base["op"]}
    _expect_sqlstate(
        engine,
        RESTRICT_VIOLATION,
        "UPDATE payment_dispatch_operations SET status = 'acknowledged',"
        " checkout_request_id = 'x', response_code = '0', finished_at = clock_timestamp()"
        " WHERE operation_id = :id",
        **reserved,
    )
    _expect_sqlstate(
        engine,
        RESTRICT_VIOLATION,
        "UPDATE payment_dispatch_operations SET status = 'dispatch_started',"
        " dispatch_started_at = clock_timestamp() WHERE operation_id = :id",
        **reserved,
    )
    _expect_sqlstate(
        engine,
        RESTRICT_VIOLATION,
        "UPDATE payment_dispatch_operations SET submission_key = 'changed'"
        " WHERE operation_id = :id",
        **reserved,
    )


# --- Boundaries -------------------------------------------------------------------------


def test_submission_is_not_wired_and_production_gates_are_unchanged() -> None:
    container = AppContainer.mock()
    assert not any(
        isinstance(value, PaymentSubmissionService) for value in vars(container).values()
    )
    assert not any("submi" in tool or "dispatch" in tool for tool in CURRENT_MCP_TOOLS)
    from app.main import app

    assert not any(
        "dispatch" in getattr(route, "path", "") or "submission" in getattr(route, "path", "")
        for route in app.routes
    )
    issues = collect_config_issues(Settings(app_env="production"))
    assert APPROVAL_PERSISTENCE_ISSUE in {issue.setting for issue in issues}
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        if path.name == "payment_submission.py":
            continue
        source = path.read_text(encoding="utf-8")
        assert "PaymentSubmissionService" not in source, path
        assert "payment_submission" not in source, path
