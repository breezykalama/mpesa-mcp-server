"""PostgreSQL tests: assessing financial outcomes from durable evidence (Slice E2.3b).

Evidence is written through the existing E1/E2.1/E2.3a repositories and services (with
a mocked STK query client) and assessed through independent sessions. The assessment
is read-only: these tests prove no row changes, no payment is initiated or retried, and
the same durable evidence yields the same assessment across engines and processes.
Fixtures live in ``tests/integration/conftest.py``; tests skip unless
``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.daraja.stk_push_query import (
    StkPushQueryResult,
    interpret_stk_push_query_response,
    transport_failure,
)
from app.payments.execution_claims import ClaimOutcome, PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.outcome_policy import assess_claim_outcome
from app.payments.providers import DarajaPaymentProvider
from app.payments.stk_query_evidence import StkQueryEvidenceService
from app.services.payment_service import PaymentService
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, verified_human
from tests.integration.postgres_support import create_owned_approval

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PAYLOAD: dict[str, Any] = {
    "phone_number": "254700000000",
    "amount": 75_000,
    "account_reference": "INV-E23B",
    "description": "Supplier settlement",
    "idempotency_key": "idem-e23b",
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
        (PaymentService, "initiate_stk_push"),
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


class FakeQueryClient:
    def __init__(self, respond: Callable[[str], StkPushQueryResult]) -> None:
        self.calls: list[str] = []
        self._respond = respond

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        self.calls.append(checkout_request_id)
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
def repositories(
    session_factory: sessionmaker[Session],
) -> tuple[
    PostgresApprovalRepository,
    PostgresExecutionClaimRepository,
    PostgresExecutionEvidenceRepository,
]:
    return (
        PostgresApprovalRepository(
            session_factory, trusted_reviewer_issuers=frozenset({VERIFIED_TEST_ISSUER})
        ),
        PostgresExecutionClaimRepository(session_factory, worker_id="worker-e23b"),
        PostgresExecutionEvidenceRepository(session_factory),
    )


def _initiated(repositories: tuple[Any, Any, Any]) -> tuple[ClaimOutcome, str]:
    approvals, claims, evidence = repositories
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


def _callback(evidence: Any, claim: ClaimOutcome, checkout: str, code: str) -> None:
    attempt = evidence.get_attempt(claim.claim.claim_id)
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_callback",
        observation_key=f"callback-{code}",
        result_code=code,
        checkout_request_id=checkout,
        merchant_request_id=f"mr-{checkout}",
        provider_transaction_id="RCPTE23B" if code == "0" else None,
    )


def _snapshot(engine: Engine) -> tuple[Any, ...]:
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


def test_callback_and_query_disagreement_through_independent_session(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    postgres_url: str,
    no_payment_initiation: list[str],
) -> None:
    _, _, evidence = repositories
    claim, checkout = _initiated(repositories)
    _callback(evidence, claim, checkout, "0")
    client = FakeQueryClient(_query_reply("1032"))
    StkQueryEvidenceService(evidence, client).query_and_record(claim.claim.claim_id)
    before = _snapshot(engine)

    fresh_engine = create_engine(postgres_url)
    try:
        fresh = PostgresExecutionEvidenceRepository(sessionmaker(bind=fresh_engine))
        assessment = assess_claim_outcome(fresh, claim.claim.claim_id)
        again = assess_claim_outcome(fresh, claim.claim.claim_id)
    finally:
        fresh_engine.dispose()

    assert assessment is not None
    assert assessment == again
    assert assessment.outcome == "conflicting_provider_evidence"
    assert assessment.investigation_required is True
    assert {"provider_success_and_failure_reported", "callback_query_result_code_mismatch"} <= set(
        assessment.conflict_reasons
    )
    sources = {(r.source, r.result_code) for r in assessment.reported_results}
    assert sources == {("provider_callback", "0"), ("provider_stk_push_query", "1032")}
    assert assessment.verification_eligible is False
    assert assessment.verified_outcome is None
    assert assessment.completion_established is False
    assert assessment.settlement_confirmed is False
    assert _snapshot(engine) == before  # assessment never writes
    assert client.calls == [checkout]
    assert no_payment_initiation == []


@pytest.mark.parametrize(
    ("steps", "outcome", "investigation"),
    [
        ([], "no_financial_result_reported", True),
        ([("query", "0")], "provider_reported_success_unverified", False),
        ([("query", "1037")], "provider_reported_failure_unverified", False),
        ([("callback", "1032")], "provider_reported_failure_unverified", False),
        ([("callback", "0"), ("query", "0")], "provider_reported_success_unverified", False),
        ([("unresolved", "timeout")], "unresolved_provider_evidence", True),
    ],
    ids=[
        "initiation-only",
        "query-success",
        "query-failure",
        "callback-failure",
        "agree",
        "timeout",
    ],
)
def test_durable_outcomes_are_assessed_without_verification(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    steps: list[tuple[str, str]],
    outcome: str,
    investigation: bool,
) -> None:
    _, _, evidence = repositories
    claim, checkout = _initiated(repositories)
    for kind, value in steps:
        if kind == "callback":
            _callback(evidence, claim, checkout, value)
        elif kind == "query":
            StkQueryEvidenceService(
                evidence, FakeQueryClient(_query_reply(value))
            ).query_and_record(claim.claim.claim_id)
        else:
            StkQueryEvidenceService(
                evidence, FakeQueryClient(lambda c: transport_failure(c, "timeout"))
            ).query_and_record(claim.claim.claim_id)
    before = _snapshot(engine)

    assessment = assess_claim_outcome(evidence, claim.claim.claim_id)

    assert assessment is not None
    assert assessment.outcome == outcome
    assert assessment.investigation_required is investigation
    assert assessment.verification_status == "verification_unavailable"
    assert assessment.verification_eligible is False
    assert assessment.completion_established is False
    assert _snapshot(engine) == before


def test_assessment_is_identical_in_a_fresh_process(
    repositories: tuple[Any, Any, Any],
    postgres_url: str,
) -> None:
    _, _, evidence = repositories
    claim, checkout = _initiated(repositories)
    _callback(evidence, claim, checkout, "0")
    StkQueryEvidenceService(evidence, FakeQueryClient(_query_reply("0"))).query_and_record(
        claim.claim.claim_id
    )
    local = assess_claim_outcome(evidence, claim.claim.claim_id)
    assert local is not None

    script = (
        "import sys\n"
        "from sqlalchemy import create_engine\n"
        "from sqlalchemy.orm import sessionmaker\n"
        "from app.payments.execution_evidence import PostgresExecutionEvidenceRepository\n"
        "from app.payments.outcome_policy import assess_claim_outcome\n"
        "engine = create_engine(sys.argv[1])\n"
        "result = assess_claim_outcome(\n"
        "    PostgresExecutionEvidenceRepository(sessionmaker(bind=engine)), sys.argv[2])\n"
        "print(repr(result))\n"
        "engine.dispose()\n"
    )
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-c", script, postgres_url, claim.claim.claim_id],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPOSITORY_ROOT)},
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == repr(local)
    assert local.outcome == "provider_reported_success_unverified"
    assert "agreeing_sources_are_not_independent_authority" in local.notes


def test_stored_query_conflict_diagnostics_reach_the_assessment(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    claim, checkout = _initiated(repositories)
    _callback(evidence, claim, checkout, "0")

    def mismatched_merchant(c: str) -> StkPushQueryResult:
        payload = {
            "ResponseCode": "0",
            "CheckoutRequestID": c,
            "MerchantRequestID": "mr-someone-else",
            "ResultCode": "1032",
        }
        return interpret_stk_push_query_response(c, http_status=200, payload=payload)

    recording = StkQueryEvidenceService(
        evidence, FakeQueryClient(mismatched_merchant)
    ).query_and_record(claim.claim.claim_id)
    assert recording.evidence.evidence_type == "provider_query_unresolved"
    before = _snapshot(engine)

    assessment = assess_claim_outcome(evidence, claim.claim.claim_id)

    assert assessment is not None
    assert assessment.outcome == "conflicting_provider_evidence"
    assert {
        "recorded_query_correlation_conflict",
        "merchant_request_id_mismatch",
        "contradicting_uncorrelated_provider_report",
    } <= set(assessment.conflict_reasons)
    assert [r.source for r in assessment.reported_results] == ["provider_callback"]
    assert assessment.investigation_required is True
    assert assessment.verification_eligible is False
    assert _snapshot(engine) == before


def test_unknown_claim_has_no_assessment(repositories: tuple[Any, Any, Any]) -> None:
    _, _, evidence = repositories

    assert assess_claim_outcome(evidence, str(uuid4())) is None
