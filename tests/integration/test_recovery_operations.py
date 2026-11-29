"""PostgreSQL tests for operator-authorized recovery investigation (Slice E2.3c.2).

Daraja is mocked with a counting fake STK query client; no payment is initiated. These
tests prove authorization, the reserve-before-dispatch boundary, at-most-once dispatch
per operation key, uncertain-state handling for provider and database failures and
crashes, the database guards on operations, migration safety, and that nothing changes
payment outcomes, claims or case status. Fixtures live in
``tests/integration/conftest.py``; tests skip unless ``MPESA_TEST_POSTGRES_URL`` points
at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import ast
import inspect as pyinspect
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.approvals.reviewer import ReviewerNotEligibleError
from app.config import get_settings
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.daraja.stk_push_query import (
    StkPushQueryResult,
    interpret_stk_push_query_response,
    transport_failure,
)
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments import recovery_operations
from app.payments.execution_claims import ClaimOutcome, PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.providers import DarajaPaymentProvider
from app.payments.recovery_cases import (
    PostgresRecoveryCaseRepository,
    RecoveryCaseNotFoundError,
    RecoveryCaseService,
    RecoveryCaseTransitionError,
)
from app.payments.recovery_operations import (
    InvalidRecoveryOperationError,
    InvestigationCooldownError,
    PostgresRecoveryOperationRepository,
    RecoveryInvestigationService,
    RecoveryOperationNotFoundError,
)
from app.payments.stk_query_evidence import AttemptNotQueryableError, StkQueryEvidenceService
from app.services.payment_service import PaymentService
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import (
    VERIFIED_TEST_ISSUER,
    application_principal,
    development_identity,
    static_token_identity,
    verified_human,
)
from tests.integration.postgres_support import alembic_config

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
PREVIOUS_REVISION = "0012_payment_recovery_cases"
CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
RESTRICT_VIOLATION = "23001"
OPERATOR = verified_human("investigator-1")
OTHER_ISSUER = "https://other-organization.example.test/v2.0"
PAYLOAD: dict[str, Any] = {
    "phone_number": "254700000000",
    "amount": 75_000,
    "account_reference": "INV-E23C2",
    "description": "Supplier settlement",
    "idempotency_key": "idem-e23c2",
}


@pytest.fixture(autouse=True)
def no_payment_initiation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def forbidden(name: str) -> Callable[..., Any]:
        def _call(*_args: object, **_kwargs: object) -> Any:
            calls.append(name)
            raise AssertionError(f"payment path must not be called: {name}")

        return _call

    for owner, attribute in (
        (DarajaPaymentProvider, "initiate_payment"),
        (MockDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "query_stk_push_status"),
        (PaymentService, "execute_approved_payment"),
        (PaymentService, "initiate_stk_push"),
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


class CountingClient:
    """Thread-safe fake STK query client that records every dispatch."""

    def __init__(self, respond: Callable[[str], StkPushQueryResult]) -> None:
        self.calls: list[str] = []
        self._lock = threading.Lock()
        self._respond = respond

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        with self._lock:
            self.calls.append(checkout_request_id)
        return self._respond(checkout_request_id)


def _reply(code: str) -> Callable[[str], StkPushQueryResult]:
    def respond(checkout: str) -> StkPushQueryResult:
        payload = {
            "ResponseCode": "0",
            "CheckoutRequestID": checkout,
            "MerchantRequestID": f"mr-{checkout}",
            "ResultCode": code,
        }
        return interpret_stk_push_query_response(checkout, http_status=200, payload=payload)

    return respond


def _build(sessions: sessionmaker[Session], client: Any, *, cooldown: float = 0) -> dict[str, Any]:
    evidence = PostgresExecutionEvidenceRepository(sessions)
    cases = PostgresRecoveryCaseRepository(sessions, trusted_operator_issuers=TRUSTED)
    operations = PostgresRecoveryOperationRepository(
        sessions, trusted_operator_issuers=TRUSTED, investigation_cooldown_seconds=cooldown
    )
    approvals = PostgresApprovalRepository(
        sessions, trusted_reviewer_issuers=TRUSTED | {OTHER_ISSUER}
    )
    return {
        "approvals": approvals,
        "claims": PostgresExecutionClaimRepository(sessions, worker_id="worker-e23c2"),
        "evidence": evidence,
        "cases": cases,
        "operations": operations,
        "opener": RecoveryCaseService(evidence, cases),
        "client": client,
        "service": RecoveryInvestigationService(
            approvals=approvals,
            evidence=evidence,
            cases=cases,
            operations=operations,
            status_queries=StkQueryEvidenceService(evidence, client),
            trusted_operator_issuers=TRUSTED,
        ),
    }


@pytest.fixture
def client() -> CountingClient:
    return CountingClient(_reply("1032"))


@pytest.fixture
def stores(session_factory: sessionmaker[Session], client: CountingClient) -> dict[str, Any]:
    return _build(session_factory, client)


@pytest.fixture
def make_stores(
    postgres_url: str,
) -> Iterator[Callable[[CountingClient], dict[str, Any]]]:
    engines: list[Engine] = []

    def factory(shared_client: CountingClient) -> dict[str, Any]:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return _build(
            sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False),
            shared_client,
        )

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _attempt(
    stores: dict[str, Any], *, initiation: bool = True, approver_issuer: str | None = None
) -> tuple[ClaimOutcome, str]:
    approvals, claims, evidence = stores["approvals"], stores["claims"], stores["evidence"]
    checkout = f"ws_CO_{uuid4().hex[:16]}"
    with approvals._session_factory() as session:  # noqa: SLF001 - database clock
        now = session.execute(text("SELECT clock_timestamp()")).scalar_one()
    record = approvals.create(
        action="initiate_stk_push",
        payload=PAYLOAD,
        reason="High-value payment requires approval",
        created_at=now - timedelta(hours=1),
        expires_at=now + timedelta(minutes=30),
        required_reviewers=1,
        policy_version="approval-policy/v1",
        policy_snapshot={"required_reviewers": 1},
    )
    approval_id = record.approval.approval_id
    approvals.record_decision(
        approval_id,
        reviewer=verified_human(
            f"approver-{uuid4()}", issuer=approver_issuer or VERIFIED_TEST_ISSUER
        ),
        decision="approve",
    )
    claim = claims.claim_execution(approval_id)
    owner = claim.claim_token
    attempt = evidence.record_attempt(claim.claim.claim_id, claim_token=owner)
    evidence.record_submission_started(attempt.attempt_id, claim_token=owner)
    if initiation:
        evidence.record_provider_observation(
            attempt.attempt_id,
            source="provider_initiation_response",
            observation_key="initiation",
            result_code="0",
            checkout_request_id=checkout,
            merchant_request_id=f"mr-{checkout}",
            provider_transaction_id=checkout,
            claim_token=owner,
        )
    return claim, checkout


def _open_case(
    stores: dict[str, Any], *, initiation: bool = True, approver_issuer: str | None = None
) -> tuple[ClaimOutcome, str, str]:
    claim, checkout = _attempt(stores, initiation=initiation, approver_issuer=approver_issuer)
    result = stores["opener"].evaluate_and_open(claim.claim.claim_id)
    assert result.case is not None
    return claim, checkout, result.case.case_id


def _state(engine: Engine) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            tuple(tuple(row) for row in connection.execute(text(query)))
            for query in (
                "SELECT * FROM approval_requests ORDER BY approval_id",
                "SELECT * FROM approval_decisions ORDER BY decision_id",
                "SELECT * FROM payment_execution_claims ORDER BY claim_id",
                "SELECT * FROM payment_execution_attempts ORDER BY attempt_id",
                "SELECT * FROM payment_recovery_cases ORDER BY case_id",
                "SELECT * FROM payment_recovery_case_events ORDER BY event_id",
            )
        )


def _operation_count(engine: Engine, case_id: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM payment_recovery_operations WHERE case_id = :c"),
                {"c": case_id},
            ).scalar_one()
        )


# --- Inspection ------------------------------------------------------------------------------


def test_inspection_distinguishes_opening_and_current_assessments(
    stores: dict[str, Any], engine: Engine
) -> None:
    claim, checkout, case_id = _open_case(stores)
    evidence = stores["evidence"]
    attempt = evidence.get_attempt(claim.claim.claim_id)
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_callback",
        observation_key="callback-late",
        result_code="0",
        checkout_request_id=checkout,
        merchant_request_id=f"mr-{checkout}",
        provider_transaction_id="RCPTE23C2",
    )
    before = _state(engine)

    inspection = stores["service"].inspect_case(case_id, operator=OPERATOR)

    assert inspection.opening_assessment["outcome"] == "no_financial_result_reported"
    assert inspection.current_assessment.outcome == "provider_reported_success_unverified"
    assert (
        inspection.current_assessment_snapshot["outcome"] == inspection.current_assessment.outcome
    )
    assert inspection.assessment_changed is True
    assert inspection.case.status == "open" and inspection.case.version == 1
    assert [e.event_type for e in inspection.events] == ["opened"]
    assert inspection.operations == ()
    assert inspection.completion_established is False
    assert _state(engine) == before  # inspection never modifies anything
    assert stores["client"].calls == []


# --- Authorized investigation ----------------------------------------------------------------


def test_authorized_investigation_queries_once_and_records_evidence(
    stores: dict[str, Any], engine: Engine, postgres_url: str
) -> None:
    claim, checkout, case_id = _open_case(stores)
    before_case = stores["cases"].get_case(case_id)

    result = stores["service"].request_status_investigation(
        case_id, operator=OPERATOR, operation_key="inv-1"
    )

    assert stores["client"].calls == [checkout]  # only the attempt's own identifier
    operation = result.operation
    assert result.dispatched_now is True
    assert (operation.status, operation.dispatched) == ("recorded", True)
    assert operation.requested_by_subject == "investigator-1"
    assert operation.requested_by_issuer == VERIFIED_TEST_ISSUER
    assert operation.requested_by_authentication_method == "oidc_jwks"
    assert operation.evidence_id is not None and operation.finished_at is not None
    assert operation.result is not None
    assert operation.result["query"]["provider_result"] == "reported_failure"
    assert operation.result["assessment"]["outcome"] == "provider_reported_failure_unverified"
    assert operation.result["completion_established"] is False
    assert result.assessment.outcome == "provider_reported_failure_unverified"
    assert result.assessment.verification_eligible is False
    assert result.completion_established is False
    # The case is not closed, changed or advanced because evidence arrived.
    assert stores["cases"].get_case(case_id) == before_case

    fresh_engine = create_engine(postgres_url)
    try:
        fresh = _build(sessionmaker(bind=fresh_engine), CountingClient(_reply("0")))
        stored = fresh["operations"].get_operation(operation.operation_id)
        assert stored == operation
        evidence_ids = {
            r.evidence_id for r in fresh["evidence"].list_evidence(claim.claim.claim_id)
        }
        assert operation.evidence_id in evidence_ids
    finally:
        fresh_engine.dispose()


def test_operator_cannot_supply_a_checkout_request_id() -> None:
    parameters = set(
        pyinspect.signature(RecoveryInvestigationService.request_status_investigation).parameters
    )
    assert parameters == {"self", "case_id", "operator", "operation_key"}


@pytest.mark.parametrize(
    "identity",
    [
        application_principal(),
        static_token_identity(),
        development_identity(),
        verified_human("viewer", roles=["viewer"]),
        verified_human("other", issuer="https://untrusted.example.test/v2.0"),
    ],
    ids=["application", "static-token", "development", "viewer-role", "untrusted-issuer"],
)
def test_unauthorized_operators_cannot_inspect_or_investigate(
    stores: dict[str, Any], engine: Engine, identity: Any
) -> None:
    _, _, case_id = _open_case(stores)

    with pytest.raises(ReviewerNotEligibleError):
        stores["service"].inspect_case(case_id, operator=identity)
    with pytest.raises(ReviewerNotEligibleError):
        stores["service"].request_status_investigation(
            case_id, operator=identity, operation_key="forged"
        )
    with pytest.raises(ReviewerNotEligibleError):
        stores["operations"].reserve(case_id, operator=identity, operation_key="forged")
    assert stores["client"].calls == []
    assert _operation_count(engine, case_id) == 0


def test_closed_unknown_and_unqueryable_cases_are_refused(
    stores: dict[str, Any], engine: Engine
) -> None:
    _, _, closed_id = _open_case(stores)
    stores["cases"].close_case(
        closed_id, operator=OPERATOR, decision="investigation_complete", rationale="Done."
    )
    _, _, unqueryable_id = _open_case(stores, initiation=False)

    with pytest.raises(RecoveryCaseTransitionError):
        stores["service"].request_status_investigation(
            closed_id, operator=OPERATOR, operation_key="k"
        )
    with pytest.raises(RecoveryCaseNotFoundError):
        stores["service"].request_status_investigation(
            str(uuid4()), operator=OPERATOR, operation_key="k"
        )
    with pytest.raises(AttemptNotQueryableError):
        stores["service"].request_status_investigation(
            unqueryable_id, operator=OPERATOR, operation_key="k"
        )
    with pytest.raises(RecoveryCaseTransitionError):
        stores["operations"].reserve(closed_id, operator=OPERATOR, operation_key="direct")
    _, _, open_id = _open_case(stores)
    for bad in ("", " k", "k" * 129, "a\x00b"):
        with pytest.raises(InvalidRecoveryOperationError):
            stores["operations"].reserve(open_id, operator=OPERATOR, operation_key=bad)
    assert _operation_count(engine, open_id) == 0
    assert stores["client"].calls == []
    assert _operation_count(engine, closed_id) == 0
    assert _operation_count(engine, unqueryable_id) == 0
    # Inspection of a closed case is still allowed (read-only).
    assert stores["service"].inspect_case(closed_id, operator=OPERATOR).case.status == "closed"


# --- Idempotency and concurrency ------------------------------------------------------------


def test_repeated_operation_key_never_redispatches(stores: dict[str, Any], engine: Engine) -> None:
    _, _, case_id = _open_case(stores)
    service = stores["service"]

    first = service.request_status_investigation(case_id, operator=OPERATOR, operation_key="k")
    again = service.request_status_investigation(case_id, operator=OPERATOR, operation_key="k")
    new = service.request_status_investigation(case_id, operator=OPERATOR, operation_key="k2")

    assert len(stores["client"].calls) == 2
    assert again.dispatched_now is False and again.operation == first.operation
    assert new.dispatched_now is True and new.operation.operation_id != first.operation.operation_id
    assert _operation_count(engine, case_id) == 2


def test_concurrent_same_key_requests_dispatch_once(
    stores: dict[str, Any],
    make_stores: Callable[[CountingClient], dict[str, Any]],
    engine: Engine,
) -> None:
    _, _, case_id = _open_case(stores)
    shared = CountingClient(_reply("0"))
    workers = [make_stores(shared)["service"] for _ in range(6)]
    results: list[Any] = [None] * len(workers)
    barrier = threading.Barrier(len(workers))

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = workers[index].request_status_investigation(
                case_id, operator=OPERATOR, operation_key="same"
            )
        except BaseException as exc:  # noqa: BLE001 - collected for assertions
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(workers))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert not any(isinstance(r, BaseException) for r in results), results
    assert len(shared.calls) == 1
    assert sum(r.dispatched_now for r in results) == 1
    assert len({r.operation.operation_id for r in results}) == 1
    assert _operation_count(engine, case_id) == 1


# --- Uncertain outcomes and failures --------------------------------------------------------


def test_provider_timeout_is_recorded_as_unresolved_evidence(
    session_factory: sessionmaker[Session],
) -> None:
    timeout = CountingClient(lambda c: transport_failure(c, "timeout"))
    stores = _build(session_factory, timeout)
    _, _, case_id = _open_case(stores)

    result = stores["service"].request_status_investigation(
        case_id, operator=OPERATOR, operation_key="timeout"
    )

    assert len(timeout.calls) == 1
    assert result.operation.status == "recorded"
    assert result.operation.result is not None
    assert result.operation.result["query"]["transport"] == "timeout"
    assert result.operation.result["evidence_type"] == "provider_query_unresolved"
    assert result.assessment.outcome == "unresolved_provider_evidence"
    assert result.assessment.investigation_required is True


def test_database_failure_before_dispatch_sends_nothing(
    stores: dict[str, Any], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, case_id = _open_case(stores)

    def unavailable(*_args: object, **_kwargs: object) -> Any:
        raise InfrastructureUnavailableError("Approval storage is unavailable.")

    monkeypatch.setattr(stores["operations"], "reserve", unavailable)
    with pytest.raises(InfrastructureUnavailableError):
        stores["service"].request_status_investigation(
            case_id, operator=OPERATOR, operation_key="k"
        )
    assert stores["client"].calls == []
    assert _operation_count(engine, case_id) == 0


def test_database_failure_after_dispatch_leaves_an_explicit_unfinished_operation(
    stores: dict[str, Any], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim, _, case_id = _open_case(stores)
    real_finish = stores["operations"].finish

    def unavailable(*_args: object, **_kwargs: object) -> Any:
        raise InfrastructureUnavailableError("Approval storage is unavailable.")

    with monkeypatch.context() as patch:
        patch.setattr(stores["operations"], "finish", unavailable)
        with pytest.raises(InfrastructureUnavailableError):
            stores["service"].request_status_investigation(
                case_id, operator=OPERATOR, operation_key="k"
            )

    (operation,) = stores["operations"].list_operations(case_id)
    assert operation.status == "requested" and operation.unfinished is True
    assert len(stores["client"].calls) == 1
    stk_rows = [
        r
        for r in stores["evidence"].list_evidence(claim.claim.claim_id)
        if r.observation_key
        == f"provider_stk_push_query:recovery-operation:{operation.operation_id}"
    ]
    assert len(stk_rows) == 1  # the query's evidence is durable even though finishing failed
    # The unfinished operation is never taken over or redispatched...
    again = stores["service"].request_status_investigation(
        case_id, operator=OPERATOR, operation_key="k"
    )
    assert again.dispatched_now is False and again.operation.unfinished is True
    assert len(stores["client"].calls) == 1
    # ...and the inspection reports it as unfinished.
    inspection = stores["service"].inspect_case(case_id, operator=OPERATOR)
    assert [o.status for o in inspection.operations] == ["requested"]
    del real_finish


def test_evidence_recording_failure_is_uncertain(
    stores: dict[str, Any], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, case_id = _open_case(stores)

    def unavailable(*_args: object, **_kwargs: object) -> Any:
        raise InfrastructureUnavailableError("Approval storage is unavailable.")

    monkeypatch.setattr(stores["evidence"], "record_stk_query_evidence", unavailable)
    result = stores["service"].request_status_investigation(
        case_id, operator=OPERATOR, operation_key="k"
    )

    assert len(stores["client"].calls) == 1
    operation = result.operation
    assert (operation.status, operation.dispatched, operation.failure_reason) == (
        "uncertain",
        None,
        "evidence_recording_unavailable",
    )
    assert operation.evidence_id is None


def test_unexpected_provider_error_is_recorded_then_raised(
    session_factory: sessionmaker[Session],
) -> None:
    def explode(_checkout: str) -> StkPushQueryResult:
        raise RuntimeError("provider client crashed")

    exploding = CountingClient(explode)
    stores = _build(session_factory, exploding)
    _, _, case_id = _open_case(stores)

    with pytest.raises(RuntimeError, match="provider client crashed"):
        stores["service"].request_status_investigation(
            case_id, operator=OPERATOR, operation_key="k"
        )
    (operation,) = stores["operations"].list_operations(case_id)
    assert (operation.status, operation.failure_reason) == ("uncertain", "unexpected_error")


def test_crash_after_reservation_is_never_taken_over(
    stores: dict[str, Any], engine: Engine
) -> None:
    _, _, case_id = _open_case(stores)
    crashed = stores["operations"].reserve(case_id, operator=OPERATOR, operation_key="crashed")
    assert crashed.created is True and crashed.operation.unfinished is True

    retried = stores["service"].request_status_investigation(
        case_id, operator=OPERATOR, operation_key="crashed"
    )
    assert retried.dispatched_now is False
    assert retried.operation.operation_id == crashed.operation.operation_id
    assert stores["client"].calls == []

    fresh = stores["service"].request_status_investigation(
        case_id, operator=OPERATOR, operation_key="new-authorized"
    )
    assert fresh.dispatched_now is True and len(stores["client"].calls) == 1
    statuses = {o.operation_key: o.status for o in stores["operations"].list_operations(case_id)}
    assert statuses == {"crashed": "requested", "new-authorized": "recorded"}


def test_reservation_is_atomic(
    stores: dict[str, Any], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, case_id = _open_case(stores)

    def fail(_model: object) -> Any:
        raise RuntimeError("simulated crash inside the reservation transaction")

    with monkeypatch.context() as patch:
        patch.setattr(recovery_operations, "_to_operation", fail)
        with pytest.raises(RuntimeError, match="simulated crash"):
            stores["operations"].reserve(case_id, operator=OPERATOR, operation_key="k")
    assert _operation_count(engine, case_id) == 0
    assert stores["client"].calls == []


def test_investigation_never_changes_financial_state(
    stores: dict[str, Any], engine: Engine, no_payment_initiation: list[str]
) -> None:
    _, _, case_id = _open_case(stores)
    before = _state(engine)

    stores["service"].request_status_investigation(case_id, operator=OPERATOR, operation_key="k")

    assert _state(engine) == before  # approvals, claims, attempts, cases and case events
    assert no_payment_initiation == []


# --- Organizational scope (E2.3c.3) ---------------------------------------------------------


def test_case_approved_by_another_issuer_is_out_of_scope(
    stores: dict[str, Any], engine: Engine
) -> None:
    _, _, foreign_id = _open_case(stores, approver_issuer=OTHER_ISSUER)
    _, _, own_id = _open_case(stores)
    service = stores["service"]
    own_operation = service.request_status_investigation(
        own_id, operator=OPERATOR, operation_key="own"
    ).operation

    for call in (
        lambda: service.inspect_case(foreign_id, operator=OPERATOR),
        lambda: service.request_status_investigation(
            foreign_id, operator=OPERATOR, operation_key="k"
        ),
        lambda: service.get_investigation(
            foreign_id, own_operation.operation_id, operator=OPERATOR
        ),
    ):
        with pytest.raises(RecoveryCaseNotFoundError) as refused:
            call()
        assert str(refused.value) == "Recovery case not found."  # same as unknown
    assert _operation_count(engine, foreign_id) == 0
    assert stores["client"].calls != [] and len(stores["client"].calls) == 1


def test_get_investigation_is_scoped_to_its_case(stores: dict[str, Any]) -> None:
    _, _, case_a = _open_case(stores)
    _, _, case_b = _open_case(stores)
    service = stores["service"]
    operation = service.request_status_investigation(
        case_a, operator=OPERATOR, operation_key="k"
    ).operation

    assert service.get_investigation(case_a, operation.operation_id, operator=OPERATOR) == (
        stores["operations"].get_operation(operation.operation_id)
    )
    for case_id, operation_id in ((case_b, operation.operation_id), (case_a, str(uuid4()))):
        with pytest.raises(RecoveryOperationNotFoundError):
            service.get_investigation(case_id, operation_id, operator=OPERATOR)


# --- Cooldown (E2.3c.3) -----------------------------------------------------------------------


def test_cooldown_refuses_new_keys_but_replays_existing(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    stores = _build(session_factory, CountingClient(_reply("0")), cooldown=300)
    _, _, case_id = _open_case(stores)
    service = stores["service"]

    first = service.request_status_investigation(case_id, operator=OPERATOR, operation_key="a")
    replay = service.request_status_investigation(case_id, operator=OPERATOR, operation_key="a")
    with pytest.raises(InvestigationCooldownError) as cooling:
        service.request_status_investigation(case_id, operator=OPERATOR, operation_key="b")
    with pytest.raises(InvestigationCooldownError):
        service.request_status_investigation(
            case_id, operator=verified_human("investigator-2"), operation_key="c"
        )

    assert first.dispatched_now is True and replay.dispatched_now is False
    assert replay.operation == first.operation
    assert 1 <= cooling.value.retry_after_seconds <= 300
    assert len(stores["client"].calls) == 1
    assert _operation_count(engine, case_id) == 1


def _backdated_operation(engine: Engine, case_id: str, seconds_ago: int) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO payment_recovery_operations (operation_id, case_id, attempt_id,"
                " claim_id, operation_key, operation_type, status, requested_by_issuer,"
                " requested_by_subject, requested_by_authentication_method, requested_at)"
                " SELECT :id, case_id, attempt_id, claim_id, :key, 'provider_status_query',"
                " 'requested', 'iss', 'sub', 'oidc_jwks',"
                " clock_timestamp() - make_interval(secs => :ago)"
                " FROM payment_recovery_cases WHERE case_id = :case"
            ),
            {"id": str(uuid4()), "key": f"old-{seconds_ago}", "ago": seconds_ago, "case": case_id},
        )


def test_cooldown_expiry_uses_the_database_clock(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    stores = _build(session_factory, CountingClient(_reply("0")), cooldown=300)
    _, _, recent_case = _open_case(stores)
    _, _, expired_case = _open_case(stores)
    _backdated_operation(engine, recent_case, 10)
    _backdated_operation(engine, expired_case, 301)
    service = stores["service"]

    with pytest.raises(InvestigationCooldownError) as cooling:
        service.request_status_investigation(recent_case, operator=OPERATOR, operation_key="new")
    allowed = service.request_status_investigation(
        expired_case, operator=OPERATOR, operation_key="new"
    )

    assert 285 <= cooling.value.retry_after_seconds <= 290
    assert allowed.dispatched_now is True
    assert len(stores["client"].calls) == 1


def test_cooldown_holds_across_concurrent_workers_with_different_keys(
    stores: dict[str, Any],
    postgres_url: str,
    engine: Engine,
) -> None:
    _, _, case_id = _open_case(stores)
    shared = CountingClient(_reply("0"))
    engines = [create_engine(postgres_url, pool_size=2) for _ in range(6)]
    workers = [
        _build(sessionmaker(bind=e, autoflush=False, expire_on_commit=False), shared, cooldown=300)[
            "service"
        ]
        for e in engines
    ]
    results: list[Any] = [None] * len(workers)
    barrier = threading.Barrier(len(workers))

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = workers[index].request_status_investigation(
                case_id, operator=OPERATOR, operation_key=f"key-{index}"
            )
        except BaseException as exc:  # noqa: BLE001 - collected for assertions
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(workers))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    finally:
        for e in engines:
            e.dispose()

    dispatched = [r for r in results if not isinstance(r, BaseException)]
    assert len(dispatched) == 1, results
    assert all(isinstance(r, InvestigationCooldownError) for r in results if r not in dispatched)
    assert len(shared.calls) == 1
    assert _operation_count(engine, case_id) == 1


def test_negative_cooldown_is_rejected(session_factory: sessionmaker[Session]) -> None:
    for bad in (-1, True):
        with pytest.raises(ValueError, match="cooldown"):
            PostgresRecoveryOperationRepository(
                session_factory,
                investigation_cooldown_seconds=bad,
            )


# --- Database guards and migration ------------------------------------------------------------


def _assert_rejected(sqlstate: str, engine: Engine, statement: str, **params: Any) -> None:
    with pytest.raises(IntegrityError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate


def test_database_guards_recovery_operations(stores: dict[str, Any], engine: Engine) -> None:
    _, _, case_id = _open_case(stores)
    _, _, other_case = _open_case(stores)
    pending = stores["operations"].reserve(case_id, operator=OPERATOR, operation_key="p").operation
    done = (
        stores["service"]
        .request_status_investigation(case_id, operator=OPERATOR, operation_key="d")
        .operation
    )

    insert = (
        "INSERT INTO payment_recovery_operations (operation_id, case_id, attempt_id, claim_id,"
        " operation_key, operation_type, status, requested_by_issuer, requested_by_subject,"
        " requested_by_authentication_method)"
        " SELECT :id, :case, attempt_id, claim_id, :key, 'provider_status_query', :status,"
        " 'iss', 'sub', 'oidc_jwks' FROM payment_recovery_cases WHERE case_id = :source"
    )
    _assert_rejected(
        RESTRICT_VIOLATION,
        engine,
        insert,
        id=str(uuid4()),
        case=case_id,
        key="x",
        status="recorded",
        source=case_id,
    )
    _assert_rejected(  # attempt/claim of a different case
        RESTRICT_VIOLATION,
        engine,
        insert,
        id=str(uuid4()),
        case=case_id,
        key="y",
        status="requested",
        source=other_case,
    )
    _assert_rejected(
        UNIQUE_VIOLATION,
        engine,
        insert,
        id=str(uuid4()),
        case=case_id,
        key="p",
        status="requested",
        source=case_id,
    )
    _assert_rejected(  # terminal state without evidence
        CHECK_VIOLATION,
        engine,
        "UPDATE payment_recovery_operations SET status = 'recorded', dispatched = TRUE,"
        " finished_at = clock_timestamp(), result = '{}' WHERE operation_id = :id",
        id=pending.operation_id,
    )
    for statement in (
        "UPDATE payment_recovery_operations SET failure_reason = 'x' WHERE operation_id = :id",
        "DELETE FROM payment_recovery_operations WHERE operation_id = :id",
    ):
        _assert_rejected(RESTRICT_VIOLATION, engine, statement, id=done.operation_id)
    _assert_rejected(
        RESTRICT_VIOLATION,
        engine,
        "UPDATE payment_recovery_operations SET status = 'uncertain', failure_reason = 'x',"
        " finished_at = clock_timestamp(), operation_key = 'changed' WHERE operation_id = :id",
        id=pending.operation_id,
    )
    _assert_rejected(RESTRICT_VIOLATION, engine, "TRUNCATE payment_recovery_operations")


def test_migration_round_trip(
    postgres_url: str, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = alembic_config(postgres_url, monkeypatch)
    try:
        command.downgrade(config, PREVIOUS_REVISION)
        assert "payment_recovery_operations" not in inspect(engine).get_table_names()
        assert "payment_recovery_cases" in inspect(engine).get_table_names()
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text(
                        "SELECT proname FROM pg_proc"
                        " WHERE proname = 'payment_recovery_operations_guard'"
                    )
                ).all()
                == []
            )
    finally:
        command.upgrade(config, "head")
        get_settings.cache_clear()
    assert "payment_recovery_operations" in inspect(engine).get_table_names()


def test_sqlite_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'operations.sqlite'}"
    config = alembic_config(database_url, monkeypatch)
    sqlite_engine = create_engine(database_url)
    try:
        command.upgrade(config, "head")
        assert "payment_recovery_operations" in inspect(sqlite_engine).get_table_names()
        command.downgrade(config, PREVIOUS_REVISION)
        assert "payment_recovery_operations" not in inspect(sqlite_engine).get_table_names()
        command.upgrade(config, "head")
    finally:
        sqlite_engine.dispose()
        get_settings.cache_clear()


def test_recovery_operations_are_not_wired_anywhere() -> None:
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        # E2.3c.3: the authenticated recovery API (container wiring and its routes).
        if path.name in {"recovery_operations.py", "container.py", "recovery_routes.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "app.payments.recovery_operations", path
            elif isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                assert name not in {
                    "RecoveryInvestigationService",
                    "PostgresRecoveryOperationRepository",
                    "request_status_investigation",
                }, path
