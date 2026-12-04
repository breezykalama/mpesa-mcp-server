"""PostgreSQL tests for the inactive controlled-submission handoff (E3.4b.2).

One trusted execution context: an authenticator-verified execution identity prepares an
admitted, human-approved payment (E3.4a) and hands the one-time claim token straight to
the existing controlled submission (E3.2). The provider is a fake Daraja client; nothing
reaches a network. Every assertion that matters is checked against persisted records.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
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
from app.daraja.client import DarajaProviderError, StkPushResponse
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments import execution_handoff, payment_submission
from app.payments.account_scope import AccountScopeMismatchError, IntegrationAccountScope
from app.payments.execution_handoff import ControlledExecutionHandoff, HandoffOutcome
from app.payments.execution_orchestration import PaymentExecutionOrchestrator
from app.payments.execution_preparation import PaymentExecutionPreparationService
from app.payments.payment_admission import (
    MCP_AGENT,
    PaymentAdmissionRequest,
    PaymentAdmissionService,
)
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import DarajaPaymentProvider
from app.safety.policy import PaymentPolicy
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import TEST_ACCOUNT_SCOPE, ScopedDaraja
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, application_principal, verified_human
from tests.integration.postgres_support import decide_owned_or_historically
from tests.unit.test_execution_identity import (
    EXECUTOR,
    execution_token,
    make_execution_authenticator,
)
from tests.unit.test_oidc_jwks_provider import ISSUER as EXECUTION_ISSUER

TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
SECOND_EXECUTOR = "svc-payment-executor-2"
AUTHENTICATOR = make_execution_authenticator(
    execution_allowed_subjects=f"{EXECUTOR},{SECOND_EXECUTOR}"
)
OWNER = execution_owner_id(ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR))
CHECKOUT_PREFIX = "ws_CO_e34b2_"
CHECKOUT_ID = f"{CHECKOUT_PREFIX}checkout"
MERCHANT_ID = "e34b2-merchant-request"
HIGH_RISK_THRESHOLD = 50_000


class _Crash(BaseException):
    """Simulates the process dying (not an ordinary, catchable error)."""


def _accepted(checkout: str = "current") -> StkPushResponse:
    checkout = CHECKOUT_ID if checkout == "current" else checkout
    return StkPushResponse(
        checkout_request_id=checkout,
        merchant_request_id=MERCHANT_ID,
        response_code="0",
        response_description="Success. Request accepted for processing",
        raw_response={
            "CheckoutRequestID": checkout,
            "MerchantRequestID": MERCHANT_ID,
            "ResponseCode": "0",
        },
    )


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


class FakeDaraja:
    """Records every STK Push request; never touches a network."""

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
        raise AssertionError("the handoff never queries transaction status")


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


def _settings() -> Settings:
    return Settings(
        approval_expiry_minutes=30,
        approval_required_reviewers=1,
        high_risk_approval_required_reviewers=2,
        high_risk_amount_threshold=HIGH_RISK_THRESHOLD,
        max_stk_amount=10_000,
    )


def _handoff(
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    *,
    authenticator: ExecutionAuthenticator | None = AUTHENTICATOR,
) -> ControlledExecutionHandoff:
    return ControlledExecutionHandoff(
        session_factory,
        execution_authenticator=authenticator,
        trusted_reviewer_issuers=TRUSTED,
        provider=DarajaPaymentProvider(daraja),
    )


@pytest.fixture
def handoff(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> ControlledExecutionHandoff:
    return _handoff(session_factory, daraja)


@pytest.fixture
def make_session_factory(postgres_url: str) -> Iterator[Callable[[], sessionmaker[Session]]]:
    engines: list[Engine] = []

    def factory() -> sessionmaker[Session]:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)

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
    requester_issuers: frozenset[str] = TRUSTED,
) -> str:
    """Admit a payment; its requester's issuer owns the approval request (issue #48)."""

    admitted = PaymentAdmissionService(
        session_factory,
        approval_store=DurableApprovalStore.from_settings(_settings(), session_factory),
        policy=PaymentPolicy(max_stk_amount=10_000),
        trusted_requester_issuers=requester_issuers,
        payment_provider=DarajaPaymentProvider(ScopedDaraja()),
    ).admit(
        PaymentAdmissionRequest(
            phone_number="254700000036",
            amount=amount,
            account_reference="INV-E34B2",
            description="Supplier settlement",
            idempotency_key=f"e34b2-{uuid4()}",
        ),
        requester=requester if requester is not None else verified_human("alice"),
    )
    assert admitted.approval_id is not None, admitted
    return admitted.approval_id


def _decisions(session_factory: sessionmaker[Session]) -> DurableApprovalDecisionService:
    return DurableApprovalDecisionService(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
    )


def _approved(
    session_factory: sessionmaker[Session],
    *,
    requester: Any = None,
    amount: int = 4_500,
    approvers: tuple[str, ...] = ("bob",),
) -> str:
    approval_id = _admit(session_factory, requester=requester, amount=amount)
    for approver in approvers:
        decide_owned_or_historically(
            _decisions(session_factory)._repository,
            approval_id,
            verified_human(approver),
            "approve",
        )
    return approval_id


def _key() -> str:
    return f"submit-{uuid4()}"


def _counts(engine: Engine, approval_id: str) -> dict[str, int]:
    tables = (
        "payment_execution_claims",
        "payment_execution_attempts",
        "payment_execution_preparations",
        "payment_dispatch_operations",
        "payment_execution_evidence",
    )
    with engine.connect() as connection:
        return {
            table: int(
                connection.execute(
                    text(f"SELECT count(*) FROM {table} WHERE approval_id = :id"),  # noqa: S608
                    {"id": approval_id},
                ).scalar_one()
            )
            for table in tables
        }


def _nothing_executed(engine: Engine, approval_id: str) -> None:
    assert set(_counts(engine, approval_id).values()) == {0}


def _operation(engine: Engine, approval_id: str) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = (
            connection.execute(
                text(
                    "SELECT status, executor_worker, requested_by_subject, checkout_request_id,"
                    " merchant_request_id, response_code, failure_classification"
                    " FROM payment_dispatch_operations WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
            .mappings()
            .one_or_none()
        )
    return None if row is None else dict(row)


def _evidence(engine: Engine, approval_id: str) -> list[tuple[str, str, str | None]]:
    with engine.connect() as connection:
        return [
            (row[0], row[1], row[2])
            for row in connection.execute(
                text(
                    "SELECT evidence_type, verification_level, uncertainty_reason"
                    " FROM payment_execution_evidence WHERE approval_id = :id ORDER BY sequence"
                ),
                {"id": approval_id},
            )
        ]


def _never_settled(outcome: HandoffOutcome) -> None:
    assert outcome.completion_established is False
    assert outcome.settlement_established is False
    assert outcome.resubmission_safe is False


# --- End-to-end proof (fake provider, persisted evidence) ------------------------------------


def test_verified_chain_prepares_and_submits_exactly_once(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    # 1-2. A verified requester's admitted intent, approved by two distinct humans.
    approval_id = _approved(
        session_factory, amount=HIGH_RISK_THRESHOLD + 1, approvers=("bob", "carol")
    )
    first_dispatch = _key()

    # 3-5. One trusted execution context prepares and submits.
    outcome = handoff.execute(
        approval_id,
        executor=_executor(),
        submission_key=first_dispatch,
        correlation_id="corr-e34b2",
    )

    assert (outcome.category, outcome.preparation_status, outcome.submission_status) == (
        "provider_acknowledged",
        "ready",
        "acknowledged",
    )
    assert outcome.dispatch_status == "acknowledged"
    assert outcome.provider_call_attempted is True
    assert outcome.operator_intervention_required is False
    _never_settled(outcome)
    # 4. One claim (and its one token), one attempt, one preparation.
    counts = _counts(engine, approval_id)
    assert counts["payment_execution_claims"] == 1
    assert counts["payment_execution_attempts"] == 1
    assert counts["payment_execution_preparations"] == 1
    # 6. The durable dispatch reservation, made by the same execution identity.
    operation = _operation(engine, approval_id)
    assert operation is not None
    assert (
        operation["status"],
        operation["executor_worker"],
        operation["requested_by_subject"],
    ) == (
        "acknowledged",
        OWNER,
        EXECUTOR,
    )
    assert (operation["checkout_request_id"], operation["response_code"]) == (CHECKOUT_ID, "0")
    # 7. The provider received exactly one request, built from the approved payload.
    assert daraja.calls == [
        ("254700000036", HIGH_RISK_THRESHOLD + 1, "INV-E34B2", "Supplier settlement")
    ]
    # 8. The response is recorded as unverified provider evidence after submission_started.
    assert _evidence(engine, approval_id) == [
        ("submission_started", "unverified", None),
        ("provider_response_observed", "unverified", None),
    ]

    # 9. A duplicate invocation (any key, either identity) never calls the provider again.
    for identity, key in (
        (_executor(), first_dispatch),
        (_executor(subject=SECOND_EXECUTOR), _key()),
    ):
        again = handoff.execute(approval_id, executor=identity, submission_key=key)
        assert again.preparation_status == "already_prepared"
        assert again.provider_call_attempted is False
        assert again.dispatch_status == "acknowledged"
    assert len(daraja.calls) == 1
    assert _counts(engine, approval_id) == counts


def test_uncertain_delivery_is_never_resent(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _approved(session_factory)

    def timeout() -> StkPushResponse:
        raise DarajaProviderError("timed out", error_category="timeout")

    daraja.behavior = timeout

    outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.category, outcome.dispatch_status) == ("delivery_uncertain", "uncertain")
    assert outcome.operator_intervention_required is True
    _never_settled(outcome)
    assert _evidence(engine, approval_id) == [
        ("submission_started", "unverified", None),
        ("outcome_unknown", "unverified", "timeout"),
    ]
    daraja.behavior = _accepted
    for _ in range(3):
        again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())
        assert (again.category, again.provider_call_attempted) == ("delivery_uncertain", False)
    assert len(daraja.calls) == 1


@pytest.mark.parametrize(
    "response",
    [
        StkPushResponse(
            checkout_request_id="",
            merchant_request_id=MERCHANT_ID,
            response_code="0",
            response_description="Accepted without an identifier",
            raw_response={"MerchantRequestID": MERCHANT_ID, "ResponseCode": "0"},
        ),
        StkPushResponse(
            checkout_request_id="not a valid id!",
            merchant_request_id=MERCHANT_ID,
            response_code="0",
            response_description="Malformed identifier",
            raw_response={"CheckoutRequestID": "not a valid id!", "ResponseCode": "0"},
        ),
    ],
    ids=["missing-checkout-id", "malformed-checkout-id"],
)
def test_ambiguous_provider_responses_are_uncertain_not_acknowledged(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    response: StkPushResponse,
) -> None:
    approval_id = _approved(session_factory)
    daraja.behavior = lambda: response

    outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert outcome.category == "delivery_uncertain"
    operation = _operation(engine, approval_id)
    assert operation is not None and operation["status"] == "uncertain"
    assert operation["checkout_request_id"] is None  # never invented
    assert len(daraja.calls) == 1


# --- Authorization and eligibility ----------------------------------------------------------


def _tampered_identity() -> VerifiedExecutionIdentity:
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
        lambda: execution_token(),
        lambda: ExecutionPrincipal(issuer=EXECUTION_ISSUER, subject=EXECUTOR),
        lambda: _executor(make_execution_authenticator()),
        _tampered_identity,
    ],
    ids=[
        "none",
        "mcp-agent",
        "human",
        "app-operator",
        "raw-token",
        "raw-principal",
        "foreign-identity",
        "tampered",
    ],
)
def test_forged_or_foreign_identities_execute_nothing(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    executor: Callable[[], Any],
) -> None:
    approval_id = _approved(session_factory)

    outcome = handoff.execute(approval_id, executor=executor(), submission_key=_key())

    assert outcome.category == "not_authorized"
    _nothing_executed(engine, approval_id)
    assert daraja.calls == []


def test_unconfigured_execution_authority_executes_nothing(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    approval_id = _approved(session_factory)
    for authenticator in (None, make_execution_authenticator(execution_allowed_subjects="")):
        outcome = _handoff(session_factory, daraja, authenticator=authenticator).execute(
            approval_id, executor=_executor(), submission_key=_key()
        )
        assert outcome.category == "execution_unavailable"
    _nothing_executed(engine, approval_id)
    assert daraja.calls == []


@pytest.mark.parametrize("key", ["", "has spaces", "x" * 129, None, 7])
def test_invalid_submission_key_is_refused_before_preparation(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    key: Any,
) -> None:
    # Refused up front: preparing first would strand the one-time token.
    approval_id = _approved(session_factory)

    outcome = handoff.execute(approval_id, executor=_executor(), submission_key=key)

    assert outcome.category == "invalid_request"
    _nothing_executed(engine, approval_id)
    assert daraja.calls == []


def _force_deadline_passed(engine: Engine, approval_id: str) -> None:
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


def _tamper_amount(engine: Engine, approval_id: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET payment_payload ="
                    " jsonb_set(payment_payload, '{amount}', '1') WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )


def _standalone_approval(session_factory: sessionmaker[Session]) -> str:
    store = DurableApprovalStore.from_settings(_settings(), session_factory)
    record = store.create_approval_request(
        action="initiate_stk_push",
        payload={
            "idempotency_key": f"legacy-{uuid4()}",
            "phone_number": "254700000036",
            "amount": 4_500,
            "account_reference": "INV-E34B2",
            "description": "No admission",
        },
        reason="Created without admission",
        request_origin="operator:human",
    )
    approval_id = record.approval.approval_id
    decide_owned_or_historically(
        _decisions(session_factory)._repository, approval_id, verified_human("bob"), "approve"
    )
    return approval_id


@pytest.mark.parametrize(
    ("setup", "status"),
    [
        ("missing", "approval_not_found"),
        ("pending", "approval_pending"),
        ("partial-quorum", "approval_pending"),
        ("rejected", "approval_rejected"),
        ("expired", "approval_expired"),
        ("no-admission", "admission_not_found"),
        ("mcp-requester", "requester_unverified"),
        ("self-approval", "requester_self_approval"),
        ("tampered", "approval_integrity_failure"),
    ],
)
def test_ineligible_payments_are_never_prepared_or_dispatched(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
    setup: str,
    status: str,
) -> None:
    if setup == "missing":
        approval_id = str(uuid4())
    elif setup == "pending":
        approval_id = _admit(session_factory)
    elif setup == "partial-quorum":
        approval_id = _approved(session_factory, amount=HIGH_RISK_THRESHOLD + 1)
    elif setup == "rejected":
        approval_id = _admit(session_factory)
        decide_owned_or_historically(
            _decisions(session_factory)._repository, approval_id, verified_human("bob"), "reject"
        )
    elif setup == "expired":
        approval_id = _approved(session_factory)
        _force_deadline_passed(engine, approval_id)
    elif setup == "no-admission":
        approval_id = _standalone_approval(session_factory)
    elif setup == "mcp-requester":
        approval_id = _approved(session_factory, requester=MCP_AGENT)
    elif setup == "self-approval":
        approval_id = _admit(session_factory, requester=verified_human("alice"))
        with monkeypatch.context() as patched:
            patched.setattr(postgres_repository, "_is_payment_requester", lambda *_a: False)
            decide_owned_or_historically(
                _decisions(session_factory)._repository,
                approval_id,
                verified_human("alice"),
                "approve",
            )
    else:
        approval_id = _approved(session_factory)
        _tamper_amount(engine, approval_id)

    outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.preparation_status, outcome.provider_call_attempted) == (status, False)
    assert outcome.category in {"not_eligible", "preparation_failed"}
    _nothing_executed(engine, approval_id)
    assert daraja.calls == []


# --- Crash, identity expiry and storage failures --------------------------------------------


def test_identity_expiring_after_preparation_stops_before_submission(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    calls = [0]
    start = datetime.now(UTC).timestamp()
    holder: list[VerifiedExecutionIdentity] = []

    def clock() -> float:
        # Valid for the handoff's own check and for preparation; expired afterwards.
        calls[0] += 1
        return start if calls[0] <= 2 else float(holder[0].expires_at)

    authenticator = make_execution_authenticator(clock=clock)
    holder.append(_executor(authenticator))
    approval_id = _approved(session_factory)

    outcome = _handoff(session_factory, daraja, authenticator=authenticator).execute(
        approval_id, executor=holder[0], submission_key=_key()
    )

    assert (outcome.category, outcome.preparation_status) == ("prepared_not_dispatched", "ready")
    assert outcome.operator_intervention_required is True
    assert outcome.submission_status is None and outcome.provider_call_attempted is False
    counts = _counts(engine, approval_id)
    assert (counts["payment_execution_preparations"], counts["payment_dispatch_operations"]) == (
        1,
        0,
    )
    assert daraja.calls == []


def test_crash_after_preparation_never_yields_a_second_token(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def die(*_args: Any, **_kwargs: Any) -> Any:
        raise _Crash

    with monkeypatch.context() as patched:
        patched.setattr(PaymentSubmissionService, "submit", die)
        with pytest.raises(_Crash):
            handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    assert _counts(engine, approval_id)["payment_execution_preparations"] == 1

    again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (again.category, again.preparation_status) == (
        "prepared_not_dispatched",
        "already_prepared",
    )
    assert again.operator_intervention_required is True
    counts = _counts(engine, approval_id)
    assert (counts["payment_execution_claims"], counts["payment_dispatch_operations"]) == (1, 0)
    assert daraja.calls == []


def test_crash_before_preparation_commits_leaves_nothing(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        patched.setattr(
            "app.payments.execution_evidence.PostgresExecutionEvidenceRepository.record_attempt_within",
            failing,
        )
        outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.category, outcome.preparation_status) == (
        "storage_unavailable",
        "storage_unavailable",
    )
    _nothing_executed(engine, approval_id)
    # Nothing committed, so a later handoff prepares and submits exactly once.
    assert handoff.execute(approval_id, executor=_executor(), submission_key=_key()).category == (
        "provider_acknowledged"
    )
    assert len(daraja.calls) == 1


def test_crash_after_reservation_before_provider_io_is_never_dispatched(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def die(*_args: Any, **_kwargs: Any) -> Any:
        raise _Crash

    with monkeypatch.context() as patched:
        patched.setattr(PaymentSubmissionService, "_dispatch", die)
        with pytest.raises(_Crash):
            handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    operation = _operation(engine, approval_id)
    assert operation is not None and operation["status"] == "reserved"

    again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    # The token was lost with the process: the reserved operation stays as it is.
    assert (again.category, again.dispatch_status) == ("dispatch_reserved", "reserved")
    assert again.operator_intervention_required is True
    assert daraja.calls == []


def test_provider_acknowledgement_then_crash_is_never_resent(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def die(*_args: Any, **_kwargs: Any) -> Any:
        # The provider accepted the request; the process dies before recording it.
        raise _Crash

    with monkeypatch.context() as patched:
        patched.setattr(payment_submission, "_record_outcome", die)
        with pytest.raises(_Crash):
            handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    assert len(daraja.calls) == 1
    operation = _operation(engine, approval_id)
    assert operation is not None and operation["status"] == "dispatch_started"

    again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    # Acknowledged but unrecorded is still unknown: reported, never resent.
    assert (again.category, again.dispatch_status) == (
        "provider_call_attempted",
        "dispatch_started",
    )
    assert again.operator_intervention_required is True and again.provider_call_attempted is False
    assert len(daraja.calls) == 1


def test_storage_outage_before_preparation_fails_closed(daraja: FakeDaraja) -> None:
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    outcome = _handoff(unavailable, daraja).execute(  # type: ignore[arg-type]
        str(uuid4()), executor=_executor(), submission_key=_key()
    )

    assert outcome.category == "storage_unavailable"
    assert daraja.calls == []


def test_storage_outage_at_reservation_never_dispatches(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        patched.setattr(PaymentSubmissionService, "_reserve", failing)
        outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.preparation_status, outcome.submission_status) == (
        "ready",
        "storage_unavailable",
    )
    assert outcome.category == "prepared_not_dispatched"
    assert outcome.operator_intervention_required is True
    counts = _counts(engine, approval_id)
    assert (counts["payment_execution_preparations"], counts["payment_dispatch_operations"]) == (
        1,
        0,
    )
    assert daraja.calls == []


# --- Concurrency ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "subjects",
    [(EXECUTOR,) * 6, (EXECUTOR, SECOND_EXECUTOR) * 3],
    ids=["shared-identity", "two-identities"],
)
def test_concurrent_handoffs_dispatch_exactly_once(
    make_session_factory: Callable[[], sessionmaker[Session]],
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    subjects: tuple[str, ...],
) -> None:
    approval_id = _approved(session_factory)
    handoffs = [_handoff(make_session_factory(), daraja) for _ in subjects]
    identities = [_executor(subject=subject) for subject in subjects]
    barrier = threading.Barrier(len(handoffs))
    results: list[Any] = [None] * len(handoffs)

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = handoffs[index].execute(
                approval_id, executor=identities[index], submission_key=_key()
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(handoffs))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(isinstance(result, HandoffOutcome) for result in results), results
    assert sum(result.provider_call_attempted for result in results) == 1
    assert [r.preparation_status for r in results].count("ready") == 1
    assert len(daraja.calls) == 1
    counts = _counts(engine, approval_id)
    assert (
        counts["payment_execution_claims"],
        counts["payment_execution_preparations"],
        counts["payment_dispatch_operations"],
    ) == (1, 1, 1)


def test_cross_approval_intent_collision_is_refused(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _approved(session_factory)
    assert handoff.execute(approval_id, executor=_executor(), submission_key=_key()).category == (
        "provider_acknowledged"
    )
    # A second approval cannot bind the same intent: admission forbids it, and a
    # standalone approval for the same payload has no admission at all.
    other = _standalone_approval(session_factory)

    outcome = handoff.execute(other, executor=_executor(), submission_key=_key())

    assert outcome.preparation_status == "admission_not_found"
    _nothing_executed(engine, other)
    assert len(daraja.calls) == 1


# --- Token confidentiality and observability --------------------------------------------------


def test_claim_token_goes_only_to_submission(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    issued: list[str] = []
    received: list[str] = []
    original_prepare = PaymentExecutionPreparationService.prepare
    original_submit = PaymentSubmissionService.submit

    def capture_prepare(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = original_prepare(self, *args, **kwargs)
        if result.claim_token:
            issued.append(result.claim_token)
        return result

    def capture_submit(self: Any, preparation_id: str, **kwargs: Any) -> Any:
        received.append(kwargs["claim_token"])
        return original_submit(self, preparation_id, **kwargs)

    monkeypatch.setattr(PaymentExecutionPreparationService, "prepare", capture_prepare)
    monkeypatch.setattr(PaymentSubmissionService, "submit", capture_submit)
    with caplog.at_level(logging.DEBUG):
        outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert outcome.category == "provider_acknowledged"
    assert len(issued) == 1 and received == issued  # handed over once, unchanged
    token = issued[0]
    assert token not in repr(outcome) and token not in str(outcome)
    assert not any(token in str(value) for value in vars(outcome).values())
    assert token not in caplog.text
    assert "254700000036" not in caplog.text
    [record] = [r for r in caplog.records if getattr(r, "event_type", "") == "execution_handoff"]
    assert record.outcome == "provider_acknowledged"  # type: ignore[attr-defined]


# --- Isolation ---------------------------------------------------------------------------------


def test_handoff_reaches_the_provider_only_through_controlled_submission() -> None:
    import ast
    from pathlib import Path

    source = Path(execution_handoff.__file__ or "").read_text(encoding="utf-8")
    called = {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "initiate_payment" not in called and "initiate_stk_push" not in called
    assert "submit" in called and "prepare" in called


def test_production_gate_is_unchanged() -> None:
    issues = collect_config_issues(Settings(app_env="production"))

    assert APPROVAL_PERSISTENCE_ISSUE in {issue.setting for issue in issues}


# --- Dispatch certainty under storage failures (PR #25 review) -------------------------------
# A dispatch record that cannot be read is not evidence that nothing was dispatched.


def _lookups_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise InfrastructureUnavailableError("Execution storage is unavailable.")

    monkeypatch.setattr(PaymentSubmissionService, "get_operation", unavailable)


def test_outcome_unrecorded_with_failed_lookup_is_uncertain_not_undispatched(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        # The provider accepts; recording its outcome fails, and so does the lookup.
        patched.setattr(payment_submission, "_record_outcome", failing)
        _lookups_fail(patched)
        outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.category, outcome.submission_status) == (
        "delivery_uncertain",
        "outcome_unrecorded",
    )
    assert outcome.dispatch_status == "unknown"
    assert outcome.provider_call_attempted is True
    assert outcome.operator_intervention_required is True
    _never_settled(outcome)
    assert len(daraja.calls) == 1

    again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    assert (again.category, again.dispatch_status) == (
        "provider_call_attempted",
        "dispatch_started",
    )
    assert again.provider_call_attempted is False
    assert len(daraja.calls) == 1


def test_in_process_dispatch_evidence_wins_over_a_missing_record(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inconsistent evidence: submission reports a provider call, but no dispatch record
    # exists. That is never reported as a definite negative.
    approval_id = _approved(session_factory)

    def claimed_dispatch(self: Any, *_args: Any, **_kwargs: Any) -> Any:
        return payment_submission.SubmissionResult(
            status="acknowledged",
            reason="",
            dispatched=True,
            provider_call_may_have_occurred=True,
        )

    monkeypatch.setattr(PaymentSubmissionService, "submit", claimed_dispatch)

    outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert outcome.category == "delivery_uncertain"
    assert outcome.dispatch_status == "none"  # looked up: no record, yet contact reported
    assert outcome.operator_intervention_required is True


def test_acknowledged_payment_with_failed_dispatch_lookup_is_never_reported_undispatched(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    first = handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    assert first.category == "provider_acknowledged"

    with monkeypatch.context() as patched:
        _lookups_fail(patched)
        again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (again.category, again.preparation_status) == ("storage_unavailable", "already_prepared")
    assert again.dispatch_status == "unknown"
    assert again.operator_intervention_required is True
    assert again.provider_call_attempted is False
    assert len(daraja.calls) == 1


def test_failed_preparation_lookup_on_repeat_returns_a_structured_outcome(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    approval_id = _approved(session_factory)
    first = handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    assert first.category == "provider_acknowledged"

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise InfrastructureUnavailableError("secret-internal-detail")

    with monkeypatch.context() as patched, caplog.at_level(logging.DEBUG):
        patched.setattr(PaymentExecutionOrchestrator, "get_preparation", unavailable)
        again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (again.category, again.preparation_status) == ("storage_unavailable", "already_prepared")
    assert again.dispatch_status == "unknown"
    assert again.operator_intervention_required is True
    assert again.provider_call_attempted is False
    assert "secret-internal-detail" not in caplog.text
    assert "secret-internal" not in repr(again)
    assert len(daraja.calls) == 1


def test_already_prepared_without_a_preparation_record_is_not_undispatched(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    first = handoff.execute(approval_id, executor=_executor(), submission_key=_key())
    assert first.category == "provider_acknowledged"

    with monkeypatch.context() as patched:
        patched.setattr(PaymentExecutionOrchestrator, "get_preparation", lambda *_a, **_k: None)
        again = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert again.category != "prepared_not_dispatched"
    assert again.dispatch_status == "unknown"
    assert again.operator_intervention_required is True
    assert len(daraja.calls) == 1


def test_confirmed_absence_after_a_storage_refusal_is_not_dispatched(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Submission reports no provider contact and the lookup confirms there is no
    # dispatch record: only then is "prepared_not_dispatched" reported.
    approval_id = _approved(session_factory)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        patched.setattr(PaymentSubmissionService, "_reserve", failing)
        outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.category, outcome.dispatch_status) == ("prepared_not_dispatched", "none")
    assert outcome.provider_call_attempted is False


def test_no_contact_but_unknown_record_is_storage_unavailable(
    handoff: ControlledExecutionHandoff,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This call made no provider contact, but whether a dispatch record exists is unknown.
    approval_id = _approved(session_factory)

    def failing(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        patched.setattr(PaymentSubmissionService, "_reserve", failing)
        _lookups_fail(patched)
        outcome = handoff.execute(approval_id, executor=_executor(), submission_key=_key())

    assert (outcome.category, outcome.dispatch_status) == ("storage_unavailable", "unknown")
    assert outcome.provider_call_attempted is False
    assert outcome.operator_intervention_required is True
    assert daraja.calls == []
