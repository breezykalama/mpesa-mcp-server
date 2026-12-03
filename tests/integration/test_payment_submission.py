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
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.auth.execution_identity import (
    ExecutionAuthenticator,
    ExecutionPrincipal,
    VerifiedExecutionIdentity,
    execution_owner_id,
)
from app.auth.oidc import OperatorIdentity
from app.bootstrap.container import AppContainer
from app.config import Settings
from app.config_validation import APPROVAL_PERSISTENCE_ISSUE, collect_config_issues
from app.daraja.client import (
    CircuitBreakerOpenError,
    DarajaProviderError,
    RealDarajaClient,
    StkPushResponse,
)
from app.payments import payment_submission
from app.payments.account_scope import AccountScopeMismatchError, IntegrationAccountScope
from app.payments.execution_claims import PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_preparation import (
    PaymentExecutionPreparationService,
    PaymentIntent,
)
from app.payments.payment_admission import MCP_AGENT
from app.payments.payment_submission import PaymentSubmissionService, SubmissionResult
from app.payments.provider_verification import AttemptCorrelationContext
from app.payments.providers import DarajaPaymentProvider, PaymentInitiationResponse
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
from tests.account_scope_fixtures import SANDBOX_SCOPE, TEST_ACCOUNT_SCOPE
from tests.identity_fixtures import (
    VERIFIED_TEST_ISSUER,
    application_principal,
    static_token_identity,
    verified_human,
)
from tests.integration.postgres_support import decide_owned_or_historically, link_verified_admission
from tests.unit.test_execution_identity import (
    EXECUTOR,
    execution_token,
    make_execution_authenticator,
)
from tests.unit.test_oidc_jwks_provider import ISSUER as EXECUTION_ISSUER

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
OTHER_ISSUER = "https://login.example.test/other-tenant/v2.0"
EXECUTOR_SUBJECT = EXECUTOR
SECOND_EXECUTOR = "svc-payment-executor-2"
AUTHENTICATOR = make_execution_authenticator(
    execution_allowed_subjects=f"{EXECUTOR},{SECOND_EXECUTOR}"
)
WORKER = execution_owner_id(ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR))
"""The claim owner bound to the authenticated executor (E3.4a)."""
SECOND_WORKER = execution_owner_id(
    ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=SECOND_EXECUTOR)
)
"""Execution authority for these tests: a real ``ExecutionAuthenticator`` over a mock JWKS."""
RESTRICT_VIOLATION = "23001"
UNIQUE_VIOLATION = "23505"
POLICY_SNAPSHOT: dict[str, Any] = {
    "required_reviewers": 1,
    "decision_authority": "verified_human_oidc",
    "minimum_reviewer_role": "approver",
}
CHECKOUT_PREFIX = "ws_CO_e32_"
CHECKOUT_ID = f"{CHECKOUT_PREFIX}checkout"
MERCHANT_ID = "e32-merchant-request"


@pytest.fixture(autouse=True)
def _fresh_checkout_id() -> Iterator[None]:
    """Give each test its own ``CHECKOUT_ID``, as Daraja issues each identifier once.

    Since migration 0017 the database refuses a second owner for an identifier, and the
    module shares one schema, so a constant would make every later dispatch a collision.
    A private patcher, so a test's own ``monkeypatch.undo()`` keeps the identifier.
    """

    patcher = pytest.MonkeyPatch()
    patcher.setitem(globals(), "CHECKOUT_ID", f"{CHECKOUT_PREFIX}{uuid4().hex}")
    yield
    patcher.undo()


class _Crash(BaseException):
    """Simulates a process dying (not an ordinary, catchable error)."""


def _executor(
    authenticator: ExecutionAuthenticator = AUTHENTICATOR, *, subject: str = EXECUTOR
) -> VerifiedExecutionIdentity:
    """An execution identity minted from a signed execution-service token."""

    result = authenticator.authenticate(execution_token(subject=subject))
    assert result.identity is not None, result
    return result.identity


def _forged_operator_executor(**overrides: Any) -> OperatorIdentity:
    """What the pre-E3.3c service accepted: a caller-built application identity."""

    values: dict[str, Any] = {
        "subject": EXECUTOR_SUBJECT,
        "display_name": "Payment Execution Service",
        "roles": ["viewer"],
        "authentication_method": "oidc_jwks",
        "principal_type": "application",
        "issuer": EXECUTION_ISSUER,
    }
    values.update(overrides)
    return OperatorIdentity(**values)


def _accepted(checkout: str | None = "current") -> StkPushResponse:
    checkout = CHECKOUT_ID if checkout == "current" else checkout
    return StkPushResponse(
        checkout_request_id=checkout or "",
        merchant_request_id=MERCHANT_ID,
        response_code="0",
        response_description="Success. Request accepted for processing",
        raw_response={
            "CheckoutRequestID": checkout or "",
            "MerchantRequestID": MERCHANT_ID,
            "ResponseCode": "0",
        },
    )


class FakeDaraja:
    """Records every STK Push call; never touches a network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str]] = []
        self.behavior: Callable[[], StkPushResponse] = _accepted
        self.gate: threading.Event | None = None
        self._lock = threading.Lock()
        self.account_scope: IntegrationAccountScope | None = TEST_ACCOUNT_SCOPE
        """The account this fake reports and builds requests from (E3.6b.3a)."""
        self.received_scopes: list[IntegrationAccountScope | None] = []

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        return self.account_scope

    def initiate_stk_push(
        self,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        *,
        account_scope: IntegrationAccountScope | None = None,
    ) -> StkPushResponse:
        # Like the real client: a scoped request whose account differs from the one this
        # client would use is refused before anything is "sent" (recorded).
        if account_scope is not None and account_scope != self.account_scope:
            raise AccountScopeMismatchError()
        with self._lock:
            self.received_scopes.append(account_scope)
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
    authenticator: ExecutionAuthenticator | None = AUTHENTICATOR,
) -> PaymentSubmissionService:
    return PaymentSubmissionService(
        session_factory,
        worker_id=worker_id,
        provider=DarajaPaymentProvider(daraja),
        execution_authenticator=authenticator,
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
        "account_scope": TEST_ACCOUNT_SCOPE,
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
    link_verified_admission(approvals._session_factory, approval_id)  # noqa: SLF001
    # A second approval for an already admitted intent has no owner (issue #48): it is
    # approved as before #48, so the dispatch guards can be shown to refuse it.
    decide_owned_or_historically(approvals, approval_id, verified_human(f"approver-{uuid4()}"))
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
    executor: Any = None,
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
        EXECUTION_ISSUER,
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


def _foreign_identity() -> VerifiedExecutionIdentity:
    """A genuine identity, minted by a different authenticator instance."""

    return _executor(make_execution_authenticator())


def _tampered_identity() -> VerifiedExecutionIdentity:
    genuine = _executor()
    forged = object.__new__(VerifiedExecutionIdentity)
    for name in VerifiedExecutionIdentity.__slots__:
        object.__setattr__(forged, name, object.__getattribute__(genuine, name))
    object.__setattr__(forged, "subject", "svc-some-other-application")
    return forged


@pytest.mark.parametrize(
    "executor",
    [
        lambda: verified_human("human-approver"),
        lambda: application_principal(EXECUTOR_SUBJECT),
        lambda: _forged_operator_executor(),
        lambda: _forged_operator_executor(issuer=OTHER_ISSUER),
        lambda: _forged_operator_executor(principal_type="human"),
        lambda: static_token_identity(),
        lambda: MCP_AGENT,
        lambda: None,
        lambda: EXECUTOR_SUBJECT,
        lambda: execution_token(),
        _foreign_identity,
        _tampered_identity,
    ],
    ids=[
        "human-approver",
        "application-operator-identity",
        "caller-built-executor",
        "caller-built-untrusted-issuer",
        "caller-built-human",
        "static-token",
        "mcp-agent",
        "none",
        "bare-subject",
        "raw-token-not-authenticated",
        "identity-from-another-authenticator",
        "tampered-identity",
    ],
)
def test_only_the_authenticated_execution_service_can_dispatch(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    executor: Callable[[], Any],
) -> None:
    prep = prepared()

    # The claim token is genuine: possessing it never establishes execution authority.
    result = service.submit(
        prep.preparation_id,
        claim_token=prep.token,
        submission_key=f"submit-{prep.preparation_id}",
        executor=executor(),
    )
    _refused(result, "execution_not_authorized")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []
    # The same preparation is still dispatchable by the authenticated service.
    assert _submit(service, prep).status == "acknowledged"


def test_an_unconfigured_execution_authority_refuses_everything(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    unavailable = make_execution_authenticator(execution_allowed_subjects="")
    assert unavailable.available is False
    for authenticator in (None, unavailable):
        closed = _service(session_factory, daraja, authenticator=authenticator)
        _refused(_submit(closed, prep), "execution_not_authorized")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_an_expired_execution_identity_cannot_dispatch(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    now = [time.time()]
    authenticator = make_execution_authenticator(clock=lambda: now[0])
    identity = _executor(authenticator)
    prep = prepared()
    now[0] = identity.expires_at + 1

    result = _submit(
        _service(session_factory, daraja, authenticator=authenticator), prep, executor=identity
    )

    _refused(result, "execution_not_authorized")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_authenticated_executor_cannot_use_another_workers_claim(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
) -> None:
    prep = prepared()
    other_worker = _service(session_factory, daraja, worker_id=SECOND_WORKER)

    # A different authenticated executor, correctly bound to its own owner ID, still
    # cannot use a claim owned by the first executor.
    result = _submit(other_worker, prep, executor=_executor(subject=SECOND_EXECUTOR))
    _refused(result, "claim_not_owned")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


@pytest.mark.parametrize(
    ("worker_id", "subject"),
    [
        ("arbitrary-worker", EXECUTOR),
        (SECOND_WORKER, EXECUTOR),
        (WORKER, SECOND_EXECUTOR),
    ],
    ids=["unbound-worker-id", "other-executors-owner-id", "impersonated-owner-id"],
)
def test_worker_id_must_be_the_owner_bound_to_the_authenticated_executor(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    daraja: FakeDaraja,
    engine: Engine,
    worker_id: str,
    subject: str,
) -> None:
    prep = prepared()
    unbound = _service(session_factory, daraja, worker_id=worker_id)

    result = _submit(unbound, prep, executor=_executor(subject=subject))

    _refused(result, "execution_not_authorized")
    assert daraja.calls == [] and _operations(engine, prep.preparation_id) == []


def test_owner_id_is_deterministic_per_principal_and_distinct_across_principals() -> None:
    first = ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR)

    assert execution_owner_id(first) == WORKER
    assert (
        execution_owner_id(ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR)) == WORKER
    )
    assert WORKER != SECOND_WORKER
    assert WORKER != execution_owner_id(
        ExecutionPrincipal(issuer="https://other.example.test", subject=EXECUTOR)
    )
    assert len(WORKER) <= 255 and EXECUTOR not in WORKER


def test_storage_outage_never_authorizes_or_dispatches(
    prepared: Callable[..., Prepared], daraja: FakeDaraja
) -> None:
    prep = prepared()

    def unavailable() -> Any:
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    broken = PaymentSubmissionService(
        unavailable,
        worker_id=WORKER,
        provider=DarajaPaymentProvider(daraja),
        execution_authenticator=AUTHENTICATOR,
    )

    result = _submit(broken, prep)

    assert result.status == "storage_unavailable" and result.dispatched is False
    assert daraja.calls == []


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
    other = _service(session_factory, daraja, worker_id=SECOND_WORKER)

    _refused(_submit(other, prep, executor=_executor(subject=SECOND_EXECUTOR)), "claim_not_owned")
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
        account_scope=TEST_ACCOUNT_SCOPE,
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


# --- Provider response integrity (PR #19) ----------------------------------------------

_ABSENT = object()
UNCORRELATED = "acknowledgement_without_correlation"


def _real_daraja_service(
    session_factory: sessionmaker[Session], body: dict[str, object], calls: list[str]
) -> PaymentSubmissionService:
    """The real ``RealDarajaClient`` behind the real adapter, over a mocked transport."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        if request.url.path == "/mpesa/stkpush/v1/processrequest":
            calls.append("stk_push")
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    settings = Settings(
        app_env="development",
        daraja_mode="sandbox",
        daraja_consumer_key="consumer-key",
        daraja_consumer_secret="consumer-secret",
        daraja_passkey="passkey",
        daraja_shortcode="174379",
        daraja_callback_url="https://example.test/callback",
        daraja_retry_backoff_seconds=0,
    )
    client = RealDarajaClient(
        settings=settings, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    return PaymentSubmissionService(
        session_factory,
        worker_id=WORKER,
        provider=DarajaPaymentProvider(client),
        execution_authenticator=AUTHENTICATOR,
    )


def _body(**fields: object) -> dict[str, object]:
    body: dict[str, object] = {
        "MerchantRequestID": MERCHANT_ID,
        "CheckoutRequestID": CHECKOUT_ID,
        "ResponseCode": "0",
        "ResponseDescription": "Success. Request accepted for processing",
    }
    for name, value in fields.items():
        if value is _ABSENT:
            body.pop(name)
        else:
            body[name] = value
    return body


def _no_fabricated_text(engine: Engine, result: SubmissionResult, attempt_id: str) -> None:
    operation = result.operation
    assert operation is not None
    stored = [
        operation.checkout_request_id,
        operation.merchant_request_id,
        operation.response_code,
        *(
            row[name]
            for row in _evidence(engine, attempt_id)
            for name in ("checkout_request_id", "merchant_request_id", "result_code")
        ),
    ]
    assert not {"None", "null", "True", "False"} & {value for value in stored if value}


@pytest.mark.parametrize(
    ("fields", "status", "checkout", "code", "classification"),
    [
        ({}, "acknowledged", "current", "0", None),
        ({"ResponseCode": 0}, "acknowledged", "current", "0", None),
        ({"MerchantRequestID": None}, "acknowledged", "current", "0", None),
        ({"CheckoutRequestID": None}, "uncertain", None, "0", UNCORRELATED),
        ({"CheckoutRequestID": _ABSENT}, "uncertain", None, "0", UNCORRELATED),
        ({"CheckoutRequestID": ""}, "uncertain", None, "0", UNCORRELATED),
        ({"CheckoutRequestID": 12345}, "uncertain", None, "0", UNCORRELATED),
        ({"ResponseCode": None}, "uncertain", None, None, "malformed_provider_response"),
        ({"ResponseCode": _ABSENT}, "uncertain", None, None, "malformed_provider_response"),
        ({"ResponseCode": "abc"}, "uncertain", None, None, "malformed_provider_response"),
        ({"ResponseCode": True}, "uncertain", None, None, "malformed_provider_response"),
        ({"ResponseCode": "1", "CheckoutRequestID": None}, "provider_rejected", None, "1", None),
        ({"ResponseCode": 1}, "provider_rejected", "current", "1", None),
    ],
    ids=[
        "acknowledged",
        "integer-code",
        "null-merchant",
        "null-checkout",
        "missing-checkout",
        "empty-checkout",
        "integer-checkout",
        "null-code",
        "missing-code",
        "text-code",
        "boolean-code",
        "explicit-rejection",
        "integer-rejection",
    ],
)
def test_real_client_responses_are_classified_without_coercion(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    fields: dict[str, object],
    status: str,
    checkout: str | None,
    code: str | None,
    classification: str | None,
) -> None:
    prep = prepared(_intent(account_scope=SANDBOX_SCOPE))  # the real client's account
    calls: list[str] = []
    service = _real_daraja_service(session_factory, _body(**fields), calls)

    result = _submit(service, prep)

    assert (result.status, result.dispatched) == (status, True), result
    _never_complete(result)
    operation = result.operation
    assert operation is not None
    expected = CHECKOUT_ID if checkout == "current" else checkout
    assert (operation.checkout_request_id, operation.response_code) == (expected, code)
    assert operation.failure_classification == classification
    if fields.get("MerchantRequestID", MERCHANT_ID) is None:
        assert operation.merchant_request_id is None
    _no_fabricated_text(engine, result, prep.attempt_id)
    # Nothing is ever resent, whatever the classification.
    assert _submit(service, prep).dispatched is False
    assert calls == ["stk_push"]


def _adapter_returning(response: PaymentInitiationResponse) -> Any:
    class Adapter:
        calls = 0

        def integration_account_scope(self) -> IntegrationAccountScope:
            return TEST_ACCOUNT_SCOPE

        def initiate_payment(self, **_kwargs: object) -> PaymentInitiationResponse:
            Adapter.calls += 1
            return response

        def check_transaction_status(self, transaction_reference: str) -> Any:
            raise AssertionError("not used")

    return Adapter()


@pytest.mark.parametrize(
    ("response", "classification"),
    [
        # An adapter that coerced JSON null into text, contradicted by the raw response.
        (
            PaymentInitiationResponse(
                checkout_request_id="None",
                merchant_request_id="None",
                provider_transaction_id="None",
                response_code="0",
                response_description="Success",
                raw_response={
                    "CheckoutRequestID": None,
                    "MerchantRequestID": None,
                    "ResponseCode": "0",
                },
            ),
            "provider_response_inconsistent",
        ),
        (
            PaymentInitiationResponse(
                checkout_request_id=CHECKOUT_ID,
                merchant_request_id=MERCHANT_ID,
                response_code="None",
                response_description="",
                raw_response={
                    "CheckoutRequestID": CHECKOUT_ID,
                    "MerchantRequestID": MERCHANT_ID,
                    "ResponseCode": None,
                },
            ),
            "malformed_provider_response",
        ),
        # No raw response: the code's format alone decides, and "None" is not a code.
        (
            PaymentInitiationResponse(
                checkout_request_id=CHECKOUT_ID,
                merchant_request_id=MERCHANT_ID,
                response_code="None",
                response_description="",
            ),
            "malformed_provider_response",
        ),
        (
            PaymentInitiationResponse(
                checkout_request_id="ws CO with spaces",
                merchant_request_id=MERCHANT_ID,
                response_code="0",
                response_description="",
            ),
            "malformed_provider_response",
        ),
        (
            PaymentInitiationResponse(
                checkout_request_id=CHECKOUT_ID,
                merchant_request_id=MERCHANT_ID,
                response_code="0",
                response_description="",
                raw_response={
                    "CheckoutRequestID": "ws_CO_a_different_one",
                    "MerchantRequestID": MERCHANT_ID,
                    "ResponseCode": "0",
                },
            ),
            "provider_response_inconsistent",
        ),
        (
            PaymentInitiationResponse(
                checkout_request_id=CHECKOUT_ID,
                merchant_request_id=MERCHANT_ID,
                response_code="0",
                response_description="",
                raw_response={
                    "CheckoutRequestID": CHECKOUT_ID,
                    "MerchantRequestID": MERCHANT_ID,
                    "ResponseCode": True,
                },
            ),
            "provider_response_inconsistent",
        ),
    ],
    ids=[
        "coerced-null-ids",
        "coerced-null-code",
        "text-code-without-raw",
        "malformed-checkout",
        "raw-checkout-differs",
        "raw-boolean-code",
    ],
)
def test_submission_service_rejects_unsafe_adapter_values(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    response: PaymentInitiationResponse,
    classification: str,
) -> None:
    prep = prepared()
    adapter = _adapter_returning(response)
    service = PaymentSubmissionService(
        session_factory,
        worker_id=WORKER,
        provider=adapter,
        execution_authenticator=AUTHENTICATOR,
    )

    result = _submit(service, prep)

    assert (result.status, result.dispatched) == ("uncertain", True), result
    operation = result.operation
    assert operation is not None
    assert operation.failure_classification == classification
    assert operation.checkout_request_id is None and operation.merchant_request_id is None
    assert operation.response_code is None
    rows = _evidence(engine, prep.attempt_id)
    assert [row["evidence_type"] for row in rows] == ["submission_started", "outcome_unknown"]
    _no_fabricated_text(engine, result, prep.attempt_id)
    assert adapter.calls == 1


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
        " requested_by_authentication_method, requested_by_principal_type, reserved_at,"
        " account_scope_version, account_provider, account_rail, account_environment,"
        " account_integration_id, account_collection_id, account_transaction_type,"
        " account_scope_hash)"
        " SELECT :op, preparation_id, :key, approval_id, payload_hash, claim_id,"
        " attempt_id, :submission, :status, :worker, 'issuer', 'subject', 'oidc_jwks',"
        " 'application', clock_timestamp(), :version, :provider, :rail, :environment,"
        " :integration, :collection, :transaction_type, :scope_hash"
        " FROM payment_execution_preparations WHERE preparation_id = :prep"
    )
    # Since migration 0021 a reservation must carry a complete account scope, so these
    # direct inserts supply a valid one and still exercise exactly the 0015 rules.
    base = {
        "op": str(uuid4()),
        "key": done.intent.intent_key,
        "submission": f"direct-{uuid4()}",
        "status": "reserved",
        "worker": WORKER,
        "prep": done.preparation_id,
        "version": TEST_ACCOUNT_SCOPE.scope_version,
        "provider": TEST_ACCOUNT_SCOPE.provider,
        "rail": TEST_ACCOUNT_SCOPE.rail,
        "environment": TEST_ACCOUNT_SCOPE.environment,
        "integration": TEST_ACCOUNT_SCOPE.integration_account,
        "collection": TEST_ACCOUNT_SCOPE.collection_account,
        "transaction_type": TEST_ACCOUNT_SCOPE.transaction_type,
        "scope_hash": TEST_ACCOUNT_SCOPE.scope_hash,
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


CHECK_VIOLATION = "23514"


def _in_doubt_operation(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """A committed ``dispatch_started`` operation with its own submission evidence."""

    prep = prepared()

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash("stop after the boundary")

    with monkeypatch.context() as patch:
        patch.setattr(PaymentSubmissionService, "_call_provider", crash)
        with pytest.raises(_Crash):
            _submit(service, prep)
    operation = service.get_operation(prep.preparation_id)
    assert operation is not None and operation.status == "dispatch_started"
    return {"id": operation.operation_id, "evidence": operation.submission_evidence_id}


def _expect_both_layers(engine: Engine, statement: str, params: dict[str, Any]) -> None:
    """The trigger refuses the write, and so does the CHECK constraint on its own."""

    _expect_sqlstate(engine, RESTRICT_VIOLATION, statement, **params)
    with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
        connection.execute(
            text(
                "ALTER TABLE payment_dispatch_operations"
                " DISABLE TRIGGER trg_payment_dispatch_operations_guard"
            )
        )
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == CHECK_VIOLATION, raised.value
    with engine.connect() as connection:  # the failed transaction rolled the DISABLE back
        enabled = connection.execute(
            text(
                "SELECT tgenabled FROM pg_trigger"
                " WHERE tgname = 'trg_payment_dispatch_operations_guard'"
            )
        ).scalar_one()
    assert enabled == "O"


FINISH = (
    "UPDATE payment_dispatch_operations SET status = :status, finished_at = {finished},"
    " outcome_evidence_id = {evidence}, checkout_request_id = {checkout},"
    " response_code = {code}, failure_classification = {classification}"
    " WHERE operation_id = :id"
)


@pytest.mark.parametrize(
    ("status", "columns"),
    [
        ("acknowledged", {"code": "NULL"}),
        ("acknowledged", {"checkout": "NULL"}),
        ("acknowledged", {"finished": "NULL"}),
        ("acknowledged", {"evidence": "NULL"}),
        ("acknowledged", {"code": "'1'"}),
        ("provider_rejected", {"code": "NULL"}),
        ("provider_rejected", {"code": "'0'"}),
        ("provider_rejected", {"evidence": "NULL"}),
        ("uncertain", {"classification": "NULL"}),
        ("uncertain", {"finished": "NULL"}),
    ],
    ids=[
        "acknowledged-null-code",
        "acknowledged-null-checkout",
        "acknowledged-null-finished",
        "acknowledged-null-evidence",
        "acknowledged-non-zero-code",
        "rejected-null-code",
        "rejected-zero-code",
        "rejected-null-evidence",
        "uncertain-null-classification",
        "uncertain-null-finished",
    ],
)
def test_terminal_states_cannot_be_reached_with_null_or_inconsistent_values(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    columns: dict[str, str],
) -> None:
    op = _in_doubt_operation(service, prepared, monkeypatch)
    values = {
        "finished": "clock_timestamp()",
        "evidence": ":evidence",
        "checkout": "'ws_CO_direct'",
        "code": "'0'" if status == "acknowledged" else "'1'",
        "classification": "'timeout'" if status == "uncertain" else "NULL",
        **columns,
    }
    statement = FINISH.format(**values)

    _expect_both_layers(engine, statement, {"status": status, **op})
    assert _operations_by_id(engine, op["id"])["status"] == "dispatch_started"


def _operations_by_id(engine: Engine, operation_id: str) -> dict[str, Any]:
    with engine.connect() as connection:
        return dict(
            connection.execute(
                text("SELECT * FROM payment_dispatch_operations WHERE operation_id = :id"),
                {"id": operation_id},
            )
            .mappings()
            .one()
        )


def test_boundary_and_refusal_states_cannot_be_reached_with_null_values(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash("stop after reserving")

    with monkeypatch.context() as patch:
        patch.setattr(payment_submission, "_mark_dispatch_started", crash)
        with pytest.raises(_Crash):
            _submit(service, prep)
    reserved = service.get_operation(prep.preparation_id)
    assert reserved is not None and reserved.status == "reserved"
    params = {"id": reserved.operation_id}

    _expect_both_layers(
        engine,
        "UPDATE payment_dispatch_operations SET status = 'refused',"
        " finished_at = clock_timestamp(), failure_classification = NULL"
        " WHERE operation_id = :id",
        params,
    )
    _expect_both_layers(
        engine,
        "UPDATE payment_dispatch_operations SET status = 'refused', finished_at = NULL,"
        " failure_classification = 'payload_integrity_failure' WHERE operation_id = :id",
        params,
    )
    # Valid direct transitions remain valid.
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE payment_dispatch_operations SET status = 'refused',"
                " finished_at = clock_timestamp(),"
                " failure_classification = 'payload_integrity_failure'"
                " WHERE operation_id = :id"
            ),
            params,
        )
    assert _operations_by_id(engine, reserved.operation_id)["status"] == "refused"


def test_valid_terminal_transition_is_still_accepted_under_direct_sql(
    service: PaymentSubmissionService,
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for status, code, classification in (
        ("acknowledged", "'0'", "NULL"),
        ("provider_rejected", "'1'", "NULL"),
        ("uncertain", "NULL", "'timeout'"),
    ):
        op = _in_doubt_operation(service, prepared, monkeypatch)
        statement = FINISH.format(
            finished="clock_timestamp()",
            evidence=":evidence",
            checkout="'ws_CO_direct'" if status == "acknowledged" else "NULL",
            code=code,
            classification=classification,
        )
        with engine.begin() as connection:
            connection.execute(text(statement), {"status": status, **op})
        assert _operations_by_id(engine, op["id"])["status"] == status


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
    # E3.4b.2: only the inactive handoff uses submission, and nothing wires the handoff
    # (see tests/unit/test_provider_entry_points.py).
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        if path.name in {"payment_submission.py", "execution_handoff.py"}:
            continue
        source = path.read_text(encoding="utf-8")
        assert "PaymentSubmissionService" not in source, path
        assert "payment_submission" not in source, path
