"""PostgreSQL tests for durable payment recovery cases (Slice E2.3c.1, migration 0012).

Evidence is created through the existing repositories and services (mocked STK query
client). Cases are opened from the E2.3b assessment and changed only by verified human
approvers. These tests prove the lifecycle, authorization, concurrency and idempotency
rules, the append-only history and database guards, that cases never touch financial
evidence or execution, and that closure never establishes a payment outcome. Fixtures
live in ``tests/integration/conftest.py``; tests skip unless ``MPESA_TEST_POSTGRES_URL``
points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import partial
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
from app.payments import recovery_cases
from app.payments.execution_claims import ClaimOutcome, PostgresExecutionClaimRepository
from app.payments.execution_evidence import (
    ExecutionAttemptNotFoundError,
    PostgresExecutionEvidenceRepository,
)
from app.payments.outcome_policy import assess_claim_outcome
from app.payments.providers import DarajaPaymentProvider
from app.payments.recovery_cases import (
    InvalidRecoveryCaseInputError,
    PostgresRecoveryCaseRepository,
    RecoveryCaseNotFoundError,
    RecoveryCaseResult,
    RecoveryCaseService,
    RecoveryCaseTransitionError,
    StaleRecoveryCaseError,
)
from app.payments.stk_query_evidence import StkQueryEvidenceService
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
from tests.integration.postgres_support import alembic_config, create_owned_approval

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
PREVIOUS_REVISION = "0011_stk_query_evidence"
CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
RESTRICT_VIOLATION = "23001"
OPERATOR = verified_human("recovery-operator-1")
SECOND_OPERATOR = verified_human("recovery-operator-2")
PAYLOAD: dict[str, Any] = {
    "phone_number": "254700000000",
    "amount": 75_000,
    "account_reference": "INV-E23C",
    "description": "Supplier settlement",
    "idempotency_key": "idem-e23c",
}


@pytest.fixture(autouse=True)
def no_payment_or_query(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def forbidden(name: str) -> Callable[..., Any]:
        def _call(*_args: object, **_kwargs: object) -> Any:
            calls.append(name)
            raise AssertionError(f"payment or query path must not be called: {name}")

        return _call

    for owner, attribute in (
        (DarajaPaymentProvider, "initiate_payment"),
        (MockDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "query_stk_push_status"),
        (PaymentService, "initiate_stk_push"),
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


class FakeQueryClient:
    def __init__(self, respond: Callable[[str], StkPushQueryResult]) -> None:
        self._respond = respond

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        return self._respond(checkout_request_id)


def _query_reply(code: str) -> Callable[[str], StkPushQueryResult]:
    def respond(checkout: str) -> StkPushQueryResult:
        payload = {
            "ResponseCode": "0",
            "CheckoutRequestID": checkout,
            "MerchantRequestID": f"mr-{checkout}",
            "ResultCode": code,
        }
        return interpret_stk_push_query_response(checkout, http_status=200, payload=payload)

    return respond


@pytest.fixture
def stores(session_factory: sessionmaker[Session]) -> dict[str, Any]:
    evidence = PostgresExecutionEvidenceRepository(session_factory)
    cases = PostgresRecoveryCaseRepository(session_factory, trusted_operator_issuers=TRUSTED)
    return {
        "approvals": PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED),
        "claims": PostgresExecutionClaimRepository(session_factory, worker_id="worker-e23c"),
        "evidence": evidence,
        "cases": cases,
        "service": RecoveryCaseService(evidence, cases),
    }


@pytest.fixture
def make_service(postgres_url: str) -> Iterator[Callable[[], RecoveryCaseService]]:
    engines: list[Engine] = []

    def factory() -> RecoveryCaseService:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        sessions = sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)
        return RecoveryCaseService(
            PostgresExecutionEvidenceRepository(sessions),
            PostgresRecoveryCaseRepository(sessions, trusted_operator_issuers=TRUSTED),
        )

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _initiated(stores: dict[str, Any]) -> tuple[ClaimOutcome, str]:
    approvals, claims, evidence = stores["approvals"], stores["claims"], stores["evidence"]
    checkout = f"ws_CO_{uuid4().hex[:16]}"
    with approvals._session_factory() as session:  # noqa: SLF001 - database clock
        now = session.execute(text("SELECT clock_timestamp()")).scalar_one()
    record = create_owned_approval(
        approvals,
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
        approval_id, reviewer=verified_human(f"approver-{uuid4()}"), decision="approve"
    )
    claim = claims.claim_execution(approval_id)
    owner = claim.claim_token
    attempt = evidence.record_attempt(claim.claim.claim_id, claim_token=owner)
    evidence.record_submission_started(attempt.attempt_id, claim_token=owner)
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


def _callback(stores: dict[str, Any], claim: ClaimOutcome, checkout: str, code: str) -> None:
    evidence = stores["evidence"]
    attempt = evidence.get_attempt(claim.claim.claim_id)
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_callback",
        observation_key=f"callback-{code}",
        result_code=code,
        checkout_request_id=checkout,
        merchant_request_id=f"mr-{checkout}",
        provider_transaction_id="RCPTE23C" if code == "0" else None,
    )


def _query(
    stores: dict[str, Any], claim: ClaimOutcome, respond: Callable[[str], StkPushQueryResult]
) -> None:
    StkQueryEvidenceService(stores["evidence"], FakeQueryClient(respond)).query_and_record(
        claim.claim.claim_id
    )


def _financial_state(engine: Engine) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            tuple(tuple(row) for row in connection.execute(text(query)))
            for query in (
                "SELECT * FROM approval_requests ORDER BY approval_id",
                "SELECT * FROM approval_decisions ORDER BY decision_id",
                "SELECT * FROM payment_execution_claims ORDER BY claim_id",
                "SELECT * FROM payment_execution_attempts ORDER BY attempt_id",
                "SELECT * FROM payment_execution_evidence ORDER BY evidence_id",
            )
        )


def _case_count(engine: Engine, attempt_id: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM payment_recovery_cases WHERE attempt_id = :a"),
                {"a": attempt_id},
            ).scalar_one()
        )


def _opened(stores: dict[str, Any], engine: Engine) -> tuple[ClaimOutcome, RecoveryCaseResult]:
    claim, checkout = _initiated(stores)
    _callback(stores, claim, checkout, "0")
    _query(stores, claim, _query_reply("1032"))
    result = stores["service"].evaluate_and_open(claim.claim.claim_id)
    assert result.case is not None and result.created is True
    return claim, result


# --- Opening cases from assessments --------------------------------------------------------


def test_missing_outcome_opens_a_case(stores: dict[str, Any], engine: Engine) -> None:
    claim, _ = _initiated(stores)
    before = _financial_state(engine)

    result = stores["service"].evaluate_and_open(claim.claim.claim_id)

    case = result.case
    assert case is not None and result.created is True
    assert (case.status, case.opening_reason) == ("open", "no_financial_result_reported")
    assert case.claim_id == claim.claim.claim_id
    assert case.version == 1 and case.assigned_subject is None
    assert "submission_without_provider_result" in case.opening_assessment["uncertainty_reasons"]
    assert case.opening_assessment["evidence"]
    assert case.opening_assessment["completion_established"] is False
    assert case.completion_established is False and case.settlement_confirmed is False
    events = stores["cases"].list_events(case.case_id)
    assert [(e.event_type, e.actor_type, e.actor_subject) for e in events] == [
        ("opened", "system", None)
    ]
    assert _financial_state(engine) == before


def test_unresolved_provider_evidence_opens_a_case(stores: dict[str, Any]) -> None:
    claim, _ = _initiated(stores)
    _query(stores, claim, lambda c: transport_failure(c, "timeout"))

    result = stores["service"].evaluate_and_open(claim.claim.claim_id)

    assert result.case is not None
    assert result.case.opening_reason == "unresolved_provider_evidence"
    assert "provider_query_unresolved" in result.case.opening_assessment["uncertainty_reasons"]


def test_historical_inconclusive_query_with_agreeing_reports_opens_no_case(
    stores: dict[str, Any], engine: Engine
) -> None:
    """Issue #30: the recovery-case policy boundary for historical query uncertainty.

    An earlier inconclusive query followed by an agreeing callback and query keeps the
    E2.3b reported (never verified) outcome without requiring investigation, so no case
    is attempted, rather than an invalid opening for a reported outcome. E3.5a and E3.6a
    still treat this evidence conservatively.
    """

    claim, checkout = _initiated(stores)
    _query(stores, claim, lambda c: transport_failure(c, "timeout"))
    _callback(stores, claim, checkout, "0")
    _query(stores, claim, _query_reply("0"))
    attempt = stores["evidence"].get_attempt(claim.claim.claim_id)
    assert attempt is not None
    before = _financial_state(engine)

    result = stores["service"].evaluate_and_open(claim.claim.claim_id)

    assert result.assessment.outcome == "provider_reported_success_unverified"
    assert result.assessment.investigation_required is False
    assert "provider_query_unresolved" in result.assessment.uncertainty_reasons
    assert (result.case, result.created, result.closed_case_exists) == (None, False, False)
    assert result.assessment.completion_established is False
    assert result.assessment.settlement_confirmed is False
    assert _case_count(engine, attempt.attempt_id) == 0
    assert _financial_state(engine) == before


def test_case_opened_by_an_inconclusive_query_is_kept_when_reports_arrive(
    stores: dict[str, Any], engine: Engine
) -> None:
    claim, checkout = _initiated(stores)
    _query(stores, claim, lambda c: transport_failure(c, "timeout"))
    opened = stores["service"].evaluate_and_open(claim.claim.claim_id)
    assert opened.case is not None and opened.created is True

    _callback(stores, claim, checkout, "0")
    _query(stores, claim, _query_reply("0"))
    later = stores["service"].evaluate_and_open(claim.claim.claim_id)

    # The existing case is reported unchanged; it is never closed, reopened or rewritten.
    assert later.created is False
    assert later.case == opened.case
    assert later.assessment.investigation_required is False
    assert _case_count(engine, opened.case.attempt_id) == 1


def test_conflicting_callback_and_query_open_a_case_preserving_both(
    stores: dict[str, Any], engine: Engine
) -> None:
    _, result = _opened(stores, engine)

    case = result.case
    assert case is not None
    assert case.opening_reason == "conflicting_provider_evidence"
    snapshot = case.opening_assessment
    assert "callback_query_result_code_mismatch" in snapshot["conflict_reasons"]
    assert {(r["source"], r["result_code"]) for r in snapshot["reported_results"]} == {
        ("provider_callback", "0"),
        ("provider_stk_push_query", "1032"),
    }


@pytest.mark.parametrize("code", ["0", "1032"])
def test_provider_reported_unverified_outcome_opens_no_case(
    stores: dict[str, Any], engine: Engine, code: str
) -> None:
    claim, _ = _initiated(stores)
    _query(stores, claim, _query_reply(code))

    result = stores["service"].evaluate_and_open(claim.claim.claim_id)

    assert result.case is None and result.created is False
    assert result.assessment.investigation_required is False
    assert result.assessment.verification_eligible is False
    attempt = stores["evidence"].get_attempt(claim.claim.claim_id)
    assert _case_count(engine, attempt.attempt_id) == 0


def test_repeated_processing_is_idempotent(stores: dict[str, Any], engine: Engine) -> None:
    claim, first = _opened(stores, engine)

    again = stores["service"].evaluate_and_open(claim.claim.claim_id)

    assert again.created is False
    assert again.case == first.case
    assert first.case is not None
    assert len(stores["cases"].list_events(first.case.case_id)) == 1
    assert _case_count(engine, first.case.attempt_id) == 1


def test_concurrent_creation_produces_one_case(
    stores: dict[str, Any],
    engine: Engine,
    make_service: Callable[[], RecoveryCaseService],
) -> None:
    claim, checkout = _initiated(stores)
    _callback(stores, claim, checkout, "0")
    _query(stores, claim, _query_reply("1032"))
    services = [make_service() for _ in range(8)]
    results: list[Any] = [None] * len(services)
    barrier = threading.Barrier(len(services))

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = services[index].evaluate_and_open(claim.claim.claim_id)
        except BaseException as exc:  # noqa: BLE001 - collected for assertions
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(services))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert all(isinstance(r, RecoveryCaseResult) for r in results), results
    assert sum(r.created for r in results) == 1
    assert len({r.case.case_id for r in results}) == 1
    case_id = results[0].case.case_id
    assert _case_count(engine, results[0].case.attempt_id) == 1
    assert len(stores["cases"].list_events(case_id)) == 1


def test_closed_case_flag_after_late_consistent_evidence(
    stores: dict[str, Any], engine: Engine
) -> None:
    claim, checkout = _initiated(stores)
    service, cases = stores["service"], stores["cases"]
    opened = service.evaluate_and_open(claim.claim.claim_id)  # missing payment result
    assert opened.case is not None and opened.created is True
    assert opened.closed_case_exists is False  # active case
    closed = cases.close_case(
        opened.case.case_id,
        operator=OPERATOR,
        decision="investigation_complete",
        rationale="Awaiting no further action.",
    )
    still_uncertain = service.evaluate_and_open(claim.claim.claim_id)
    assert still_uncertain.case == closed
    assert still_uncertain.closed_case_exists is True  # closed, investigation still required

    _callback(stores, claim, checkout, "0")  # late, consistent provider evidence
    events_before = cases.list_events(closed.case_id)

    late = service.evaluate_and_open(claim.claim.claim_id)

    assert late.assessment.investigation_required is False
    assert late.case == closed
    assert late.created is False
    assert late.closed_case_exists is True  # flag no longer depends on the assessment
    assert cases.list_events(closed.case_id) == events_before
    assert _case_count(engine, closed.attempt_id) == 1


def test_closed_case_flag_is_false_without_a_closed_case(stores: dict[str, Any]) -> None:
    clean, _ = _initiated(stores)
    _query(stores, clean, _query_reply("0"))
    none = stores["service"].evaluate_and_open(clean.claim.claim_id)
    assert none.case is None and none.closed_case_exists is False

    active_claim, checkout = _initiated(stores)
    first = stores["service"].evaluate_and_open(active_claim.claim.claim_id)
    _callback(stores, active_claim, checkout, "0")  # assessment becomes clean
    active = stores["service"].evaluate_and_open(active_claim.claim.claim_id)
    assert active.assessment.investigation_required is False
    assert active.case == first.case and active.case is not None
    assert active.case.status == "open"
    assert active.closed_case_exists is False


def test_unknown_claim_and_unreachable_database_fail_closed(stores: dict[str, Any]) -> None:
    with pytest.raises(ExecutionAttemptNotFoundError):
        stores["service"].evaluate_and_open(str(uuid4()))
    unreachable = create_engine(
        "postgresql+psycopg://nobody:nobody@127.0.0.1:1/unreachable_test",
        connect_args={"connect_timeout": 2},
    )
    try:
        sessions = sessionmaker(bind=unreachable)
        service = RecoveryCaseService(
            PostgresExecutionEvidenceRepository(sessions),
            PostgresRecoveryCaseRepository(sessions, trusted_operator_issuers=TRUSTED),
        )
        with pytest.raises(InfrastructureUnavailableError):
            service.evaluate_and_open(str(uuid4()))
    finally:
        unreachable.dispose()


# --- Operator lifecycle --------------------------------------------------------------------


def test_full_operator_lifecycle_is_audited(stores: dict[str, Any], engine: Engine) -> None:
    claim, result = _opened(stores, engine)
    cases = stores["cases"]
    assert result.case is not None
    case_id = result.case.case_id
    before = _financial_state(engine)
    assessment_before = assess_claim_outcome(stores["evidence"], claim.claim.claim_id)

    assigned = cases.assign_case(case_id, operator=OPERATOR, expected_version=1)
    noted = cases.record_note(case_id, operator=OPERATOR, note="Callback and query disagree.")
    investigating = cases.update_status(case_id, operator=OPERATOR, status="investigating")
    waiting = cases.update_status(
        case_id, operator=OPERATOR, status="awaiting_provider_evidence", note="Asked Safaricom."
    )
    escalated = cases.escalate_case(case_id, operator=SECOND_OPERATOR, note="Needs finance lead.")
    closed = cases.close_case(
        case_id,
        operator=SECOND_OPERATOR,
        decision="referred_externally",
        rationale="Referred to the finance team for statement reconciliation.",
    )

    assert (assigned.assigned_issuer, assigned.assigned_subject) == (
        VERIFIED_TEST_ISSUER,
        "recovery-operator-1",
    )
    assert [c.version for c in (assigned, noted, investigating, waiting, escalated, closed)] == [
        2,
        3,
        4,
        5,
        6,
        7,
    ]
    assert [c.status for c in (investigating, waiting, escalated, closed)] == [
        "investigating",
        "awaiting_provider_evidence",
        "escalated",
        "closed",
    ]
    assert closed.closure_decision == "referred_externally" and closed.closed_at is not None
    assert closed.completion_established is False and closed.settlement_confirmed is False
    events = cases.list_events(case_id)
    assert [e.event_type for e in events] == [
        "opened",
        "assigned",
        "note_recorded",
        "status_changed",
        "status_changed",
        "escalated",
        "closed",
    ]
    assert [e.sequence for e in events] == list(range(1, 8))
    assert [e.actor_subject for e in events[1:]] == [
        "recovery-operator-1",
        "recovery-operator-1",
        "recovery-operator-1",
        "recovery-operator-1",
        "recovery-operator-2",
        "recovery-operator-2",
    ]
    assert all(e.actor_issuer == VERIFIED_TEST_ISSUER for e in events[1:])
    assert all(e.actor_authentication_method == "oidc_jwks" for e in events[1:])
    assert (events[-1].from_status, events[-1].to_status) == ("escalated", "closed")
    assert events[-1].note == "Referred to the finance team for statement reconciliation."

    # Closure changes no financial state and establishes no payment outcome.
    assert _financial_state(engine) == before
    assert assess_claim_outcome(stores["evidence"], claim.claim.claim_id) == assessment_before
    # And a closed case is never reopened (or replaced) automatically.
    again = stores["service"].evaluate_and_open(claim.claim.claim_id)
    assert again.created is False and again.closed_case_exists is True
    assert again.case is not None and again.case.case_id == case_id
    assert _case_count(engine, closed.attempt_id) == 1


def test_assignment_to_another_subject_stays_within_the_operator_issuer(
    stores: dict[str, Any], engine: Engine
) -> None:
    _, result = _opened(stores, engine)
    assert result.case is not None

    assigned = stores["cases"].assign_case(
        result.case.case_id, operator=OPERATOR, assignee_subject="recovery-operator-9"
    )

    assert (assigned.assigned_issuer, assigned.assigned_subject) == (
        VERIFIED_TEST_ISSUER,
        "recovery-operator-9",
    )


def test_invalid_transitions_are_refused(stores: dict[str, Any], engine: Engine) -> None:
    _, result = _opened(stores, engine)
    cases = stores["cases"]
    assert result.case is not None
    case_id = result.case.case_id

    with pytest.raises(RecoveryCaseTransitionError):
        cases.update_status(case_id, operator=OPERATOR, status="closed")
    with pytest.raises(RecoveryCaseTransitionError):
        cases.update_status(case_id, operator=OPERATOR, status="escalated")
    cases.update_status(case_id, operator=OPERATOR, status="investigating")
    with pytest.raises(RecoveryCaseTransitionError):
        cases.update_status(case_id, operator=OPERATOR, status="investigating")
    cases.escalate_case(case_id, operator=OPERATOR, note="Escalating.")
    with pytest.raises(RecoveryCaseTransitionError):
        cases.escalate_case(case_id, operator=OPERATOR, note="Again.")
    with pytest.raises(StaleRecoveryCaseError):
        cases.record_note(case_id, operator=OPERATOR, note="stale", expected_version=1)
    for bad in (
        {"decision": "payment_succeeded", "rationale": "x"},
        {"decision": "investigation_complete", "rationale": "  "},
    ):
        with pytest.raises(InvalidRecoveryCaseInputError):
            cases.close_case(case_id, operator=OPERATOR, **bad)
    for bad_note in ("", "   ", "a" * 4001, "a\x00b"):
        with pytest.raises(InvalidRecoveryCaseInputError):
            cases.record_note(case_id, operator=OPERATOR, note=bad_note)

    cases.close_case(
        case_id, operator=OPERATOR, decision="investigation_complete", rationale="Done."
    )
    version = cases.get_case(case_id).version
    for mutation in (
        partial(cases.assign_case, case_id, operator=OPERATOR),
        partial(cases.record_note, case_id, operator=OPERATOR, note="after close"),
        partial(cases.update_status, case_id, operator=OPERATOR, status="investigating"),
        partial(cases.escalate_case, case_id, operator=OPERATOR, note="after close"),
        partial(
            cases.close_case,
            case_id,
            operator=OPERATOR,
            decision="investigation_complete",
            rationale="again",
        ),
    ):
        with pytest.raises(RecoveryCaseTransitionError):
            mutation()
    assert cases.get_case(case_id).version == version
    with pytest.raises(RecoveryCaseNotFoundError):
        cases.record_note(str(uuid4()), operator=OPERATOR, note="missing")


@pytest.mark.parametrize(
    "identity",
    [
        application_principal(),
        static_token_identity(),
        development_identity(),
        verified_human("viewer-only", roles=["viewer"]),
        verified_human("other-idp", issuer="https://untrusted.example.test/v2.0"),
        verified_human("no-issuer", issuer=None),
    ],
    ids=[
        "application",
        "static-token",
        "development",
        "viewer-role",
        "untrusted-issuer",
        "no-issuer",
    ],
)
def test_unauthorized_operators_cannot_mutate(
    stores: dict[str, Any], engine: Engine, identity: Any
) -> None:
    _, result = _opened(stores, engine)
    cases = stores["cases"]
    assert result.case is not None
    case_id = result.case.case_id

    for mutation in (
        partial(cases.assign_case, case_id, operator=identity),
        partial(cases.record_note, case_id, operator=identity, note="n"),
        partial(cases.update_status, case_id, operator=identity, status="investigating"),
        partial(cases.escalate_case, case_id, operator=identity, note="n"),
        partial(
            cases.close_case,
            case_id,
            operator=identity,
            decision="investigation_complete",
            rationale="r",
        ),
    ):
        with pytest.raises(ReviewerNotEligibleError):
            mutation()
    assert cases.get_case(case_id) == result.case
    assert len(cases.list_events(case_id)) == 1


def test_repository_without_trusted_issuers_refuses_every_mutation(
    stores: dict[str, Any], engine: Engine, session_factory: sessionmaker[Session]
) -> None:
    _, result = _opened(stores, engine)
    assert result.case is not None
    untrusted = PostgresRecoveryCaseRepository(session_factory)

    with pytest.raises(ReviewerNotEligibleError):
        untrusted.record_note(result.case.case_id, operator=OPERATOR, note="n")


def test_concurrent_closures_close_once(
    stores: dict[str, Any], engine: Engine, postgres_url: str
) -> None:
    _, result = _opened(stores, engine)
    assert result.case is not None
    case_id = result.case.case_id
    engines = [create_engine(postgres_url, pool_size=2) for _ in range(6)]
    repos = [
        PostgresRecoveryCaseRepository(
            sessionmaker(bind=e, autoflush=False, expire_on_commit=False),
            trusted_operator_issuers=TRUSTED,
        )
        for e in engines
    ]
    outcomes: list[Any] = [None] * len(repos)
    barrier = threading.Barrier(len(repos))

    def run(index: int) -> None:
        barrier.wait()
        try:
            outcomes[index] = repos[index].close_case(
                case_id, operator=OPERATOR, decision="investigation_complete", rationale=f"r{index}"
            )
        except BaseException as exc:  # noqa: BLE001
            outcomes[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(repos))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    finally:
        for e in engines:
            e.dispose()

    closed = [o for o in outcomes if not isinstance(o, BaseException)]
    assert len(closed) == 1, outcomes
    assert all(isinstance(o, RecoveryCaseTransitionError) for o in outcomes if o not in closed)
    assert [e.event_type for e in stores["cases"].list_events(case_id)].count("closed") == 1


# --- Rollback, persistence and database guards ---------------------------------------------


def test_failure_mid_mutation_rolls_back(
    stores: dict[str, Any], engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim, result = _opened(stores, engine)
    cases = stores["cases"]
    assert result.case is not None

    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("simulated crash after the case update")

    with monkeypatch.context() as patch:
        patch.setattr(recovery_cases, "_append_event", fail)
        with pytest.raises(RuntimeError, match="simulated crash"):
            cases.update_status(result.case.case_id, operator=OPERATOR, status="investigating")
    assert cases.get_case(result.case.case_id) == result.case
    assert len(cases.list_events(result.case.case_id)) == 1

    # Opening is equally atomic: a crash leaves no case behind.
    other, _ = _initiated(stores)
    with monkeypatch.context() as patch:
        patch.setattr(recovery_cases, "_append_event", fail)
        with pytest.raises(RuntimeError, match="simulated crash"):
            stores["service"].evaluate_and_open(other.claim.claim_id)
    attempt = stores["evidence"].get_attempt(other.claim.claim_id)
    assert _case_count(engine, attempt.attempt_id) == 0
    del claim


def test_case_and_history_are_retrievable_from_another_process(
    stores: dict[str, Any], engine: Engine, postgres_url: str
) -> None:
    _, result = _opened(stores, engine)
    assert result.case is not None
    stores["cases"].assign_case(result.case.case_id, operator=OPERATOR)
    script = (
        "import sys\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import sessionmaker\n"
        "from app.payments.recovery_cases import PostgresRecoveryCaseRepository\n"
        "engine = create_engine(sys.argv[1])\n"
        "repo = PostgresRecoveryCaseRepository(sessionmaker(bind=engine))\n"
        "case = repo.get_current_case(sys.argv[2])\n"
        "events = repo.list_events(case.case_id)\n"
        "print(case.case_id, case.status, case.version, case.assigned_subject,"
        " ','.join(e.event_type for e in events))\n"
        "engine.dispose()\n"
    )
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-c", script, postgres_url, result.case.attempt_id],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPOSITORY_ROOT)},
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split() == [
        result.case.case_id,
        "open",
        "2",
        "recovery-operator-1",
        "opened,assigned",
    ]


def _assert_rejected(sqlstate: str, engine: Engine, statement: str, **params: Any) -> None:
    with pytest.raises(IntegrityError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate


def test_database_guards_recovery_cases(stores: dict[str, Any], engine: Engine) -> None:
    _, result = _opened(stores, engine)
    cases = stores["cases"]
    assert result.case is not None
    case_id = result.case.case_id
    event_id = cases.list_events(case_id)[0].event_id

    for statement in (
        "UPDATE payment_recovery_case_events SET note = 'x' WHERE event_id = :id",
        "DELETE FROM payment_recovery_case_events WHERE event_id = :id",
    ):
        _assert_rejected(RESTRICT_VIOLATION, engine, statement, id=event_id)
    for statement in (
        "UPDATE payment_recovery_cases SET opening_reason = 'unresolved_provider_evidence',"
        " version = version + 1 WHERE case_id = :id",
        "UPDATE payment_recovery_cases SET opening_assessment = '{}', version = version + 1"
        " WHERE case_id = :id",
        "UPDATE payment_recovery_cases SET status = 'investigating', version = version + 2"
        " WHERE case_id = :id",
        "DELETE FROM payment_recovery_cases WHERE case_id = :id",
    ):
        _assert_rejected(RESTRICT_VIOLATION, engine, statement, id=case_id)
    _assert_rejected(RESTRICT_VIOLATION, engine, "TRUNCATE payment_recovery_case_events")
    _assert_rejected(RESTRICT_VIOLATION, engine, "TRUNCATE payment_recovery_cases CASCADE")
    _assert_rejected(
        CHECK_VIOLATION,
        engine,
        "INSERT INTO payment_recovery_case_events (event_id, case_id, sequence, event_type,"
        " actor_type) VALUES (:e, :c, 99, 'closed', 'system')",
        e=str(uuid4()),
        c=case_id,
    )
    _assert_rejected(
        CHECK_VIOLATION,
        engine,
        "UPDATE payment_recovery_cases SET status = 'closed', version = version + 1"
        " WHERE case_id = :id",
        id=case_id,
    )
    _assert_rejected(
        UNIQUE_VIOLATION,
        engine,
        "INSERT INTO payment_recovery_cases (case_id, attempt_id, claim_id, approval_id,"
        " payload_hash, status, opening_reason, opening_assessment, version)"
        " SELECT :n, attempt_id, claim_id, approval_id, payload_hash, 'open',"
        " 'unresolved_provider_evidence', '{}', 1 FROM payment_recovery_cases"
        " WHERE case_id = :id",
        n=str(uuid4()),
        id=case_id,
    )

    cases.close_case(case_id, operator=OPERATOR, decision="opened_in_error", rationale="Test.")
    _assert_rejected(
        RESTRICT_VIOLATION,
        engine,
        "UPDATE payment_recovery_cases SET status = 'open', closed_at = NULL,"
        " closure_decision = NULL, version = version + 1 WHERE case_id = :id",
        id=case_id,
    )


# --- Migration -----------------------------------------------------------------------------


def test_migration_round_trip(
    postgres_url: str, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = alembic_config(postgres_url, monkeypatch)
    try:
        command.downgrade(config, PREVIOUS_REVISION)
        tables = set(inspect(engine).get_table_names())
        assert not tables & {"payment_recovery_cases", "payment_recovery_case_events"}
        assert "payment_execution_evidence" in tables
        with engine.connect() as connection:
            remaining = connection.execute(
                text("SELECT proname FROM pg_proc WHERE proname LIKE 'payment_recovery_%'")
            ).all()
        assert remaining == []
    finally:
        command.upgrade(config, "head")
        get_settings.cache_clear()
    assert {"payment_recovery_cases", "payment_recovery_case_events"} <= set(
        inspect(engine).get_table_names()
    )


def test_sqlite_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'recovery.sqlite'}"
    config = alembic_config(database_url, monkeypatch)
    sqlite_engine = create_engine(database_url)
    try:
        command.upgrade(config, "head")
        assert "payment_recovery_cases" in inspect(sqlite_engine).get_table_names()
        command.downgrade(config, PREVIOUS_REVISION)
        assert "payment_recovery_cases" not in inspect(sqlite_engine).get_table_names()
        command.upgrade(config, "head")
        assert "payment_recovery_case_events" in inspect(sqlite_engine).get_table_names()
    finally:
        sqlite_engine.dispose()
        get_settings.cache_clear()


# --- Isolation -----------------------------------------------------------------------------


def test_recovery_cases_are_not_wired_anywhere(no_payment_or_query: list[str]) -> None:
    module = "app.payments.recovery_cases"
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        # E2.3c.2: the internal, unwired investigation service reuses the repository.
        # E2.3c.3: the authenticated recovery API (container wiring and its routes).
        if path.name in {
            "recovery_cases.py",
            "recovery_operations.py",
            "container.py",
            "recovery_routes.py",
        }:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != module, path
            elif isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                assert name not in {
                    "PostgresRecoveryCaseRepository",
                    "RecoveryCaseService",
                    "evaluate_and_open",
                }, path
    assert no_payment_or_query == []
