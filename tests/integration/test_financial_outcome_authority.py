"""PostgreSQL tests for the financial outcome authority assessment (Slice E3.6a).

Governed dispatches come from the inactive E3.4b.2 handoff with a fake Daraja client;
callbacks, retained intake rows and STK Push Query results are controlled fixtures
recorded through the existing E3.5a, E3.5c and E2.3a APIs. Nothing reaches a network,
and nothing is ever resent, retried or finalized.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.reviewer import ReviewerNotEligibleError
from app.callbacks.intake import CallbackCorrelationService, ProviderCallbackIntakeRepository
from app.callbacks.mpesa_adapter import MpesaStkCallbackAdapter
from app.daraja.client import DarajaProviderError, StkPushResponse
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments import financial_outcome
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository, StkQueryEvidence
from app.payments.financial_outcome import (
    FinancialAuthorityAssessment,
    FinancialOutcomeAuthorityService,
    MpesaOutcomeInterpreter,
)
from app.payments.provider_evidence import GovernedCallbackEvidence, assess_dispatch_verification
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, application_principal, verified_human
from tests.integration.test_callback_intake import ISSUER_B, TRUSTED, _dispatched_by
from tests.integration.test_execution_handoff import MERCHANT_ID, FakeDaraja, _approved
from tests.integration.test_provider_evidence import (
    CURRENT,
    _callback,
    _dispatched,
    _failure,
    _query,
    _rejected_with_checkout,
)

OPERATOR = verified_human("finance-operator", issuer=VERIFIED_TEST_ISSUER)
TABLES = (
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_evidence",
    "payment_dispatch_operations",
    "payment_checkout_ownership",
    "provider_callback_intake",
    "provider_callback_correlations",
    "payment_recovery_cases",
    "approval_requests",
    "approval_decisions",
    "transactions",
)


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


@pytest.fixture
def recorder(session_factory: sessionmaker[Session]) -> GovernedCallbackEvidence:
    return GovernedCallbackEvidence(session_factory)


@pytest.fixture
def service(session_factory: sessionmaker[Session]) -> FinancialOutcomeAuthorityService:
    return FinancialOutcomeAuthorityService(session_factory, trusted_operator_issuers=TRUSTED)


def _assess(
    service: FinancialOutcomeAuthorityService, approval_id: str, operator: Any = OPERATOR
) -> FinancialAuthorityAssessment:
    assessment = service.assess(approval_id, operator=operator)
    assert assessment is not None
    return assessment


def _never_final(assessment: FinancialAuthorityAssessment) -> None:
    assert assessment.verified is False
    assert assessment.completion_established is False
    assert assessment.settlement_established is False
    assert assessment.resubmission_safe is False
    for stage in ("financial_movement_reconciled", "financial_completion_established"):
        assert assessment.stage(stage).state != "established"
    assert assessment.stage("settlement_established").state != "established"


def _retain(callback: dict[str, Any], session_factory: sessionmaker[Session]) -> str:
    event = MpesaStkCallbackAdapter().parse(callback)
    assert event is not None
    result = ProviderCallbackIntakeRepository(session_factory).retain(
        event, reason="evidence_unavailable", source_verification="verified"
    )
    assert result.intake_id is not None
    return result.intake_id


def _query_unresolved(session_factory: sessionmaker[Session], approval_id: str) -> None:
    with session_factory() as session:
        attempt_id = session.execute(
            text("SELECT attempt_id FROM payment_dispatch_operations WHERE approval_id = :id"),
            {"id": approval_id},
        ).scalar_one()
    PostgresExecutionEvidenceRepository(session_factory).record_stk_query_evidence(
        attempt_id,
        query_key=f"query-unresolved-{uuid4().hex}",
        requested_checkout_request_id=CURRENT["checkout"],
        evidence=StkQueryEvidence(
            evidence_type="provider_query_unresolved", diagnostics={"source": "test"}
        ),
    )


def _counts(engine: Engine) -> dict[str, int]:
    with engine.connect() as connection:
        return {
            table: connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()
            for table in TABLES
        }


# --- Reported, acknowledged and pending outcomes ----------------------------------------------


def test_acknowledgement_without_callback_is_pending_never_success(
    service: FinancialOutcomeAuthorityService,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    assessment = _assess(service, _dispatched(session_factory, daraja))

    assert assessment.status == "customer_outcome_pending"
    assert (assessment.provider, assessment.rail) == ("daraja", "mpesa")
    assert assessment.reported_outcome is None
    assert assessment.stage("provider_request_acknowledged").state == "established"
    assert assessment.stage("customer_outcome_reported").state == "not_established"
    assert assessment.investigation_required is False
    _never_final(assessment)


@pytest.mark.parametrize(
    ("callback", "status", "outcome"),
    [
        (_callback, "customer_success_reported_unverified", "success"),
        (_failure, "customer_failure_reported_unverified", "failure"),
    ],
    ids=["success", "failure"],
)
def test_callback_alone_is_a_reported_outcome_from_a_single_source(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    callback: Any,
    status: str,
    outcome: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(callback()).status == "recorded"

    assessment = _assess(service, approval_id)

    assert (assessment.status, assessment.reported_outcome) == (status, outcome)
    assert assessment.reporting_sources == ("provider_callback",)
    assert assessment.independence == "single_source"
    assert assessment.stage("provider_outcome_corroborated").state == "not_established"
    _never_final(assessment)


def test_query_alone_is_a_reported_success_without_a_receipt(
    service: FinancialOutcomeAuthorityService,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    _query(session_factory, approval_id, "0")

    assessment = _assess(service, approval_id)

    assert (assessment.status, assessment.reported_outcome) == (
        "customer_success_reported_unverified",
        "success",
    )
    assert assessment.reporting_sources == ("provider_stk_push_query",)
    _never_final(assessment)


def test_query_and_callback_agreement_is_corroboration_not_independence_or_settlement(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")

    assessment = _assess(service, approval_id)

    assert assessment.status == "provider_observations_corroborated"
    assert assessment.independence == "shared_provider_provenance"
    assert "agreeing_sources_share_provider_provenance" in assessment.notes
    assert assessment.stage("provider_outcome_corroborated").state == "established"
    assert assessment.stage("settlement_established").state == "unsupported"
    assert assessment.stage("financial_completion_established").reasons == (
        "no_completion_authority",
    )
    assert "no_settlement_report_integration" in assessment.unavailable_capabilities
    _never_final(assessment)


def test_query_contradicting_a_callback_is_conflicting(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "1032")

    assessment = _assess(service, approval_id)

    assert assessment.status == "conflicting_evidence"
    assert assessment.reported_outcome is None
    assert assessment.stage("customer_outcome_reported").state == "contradicted"
    assert assessment.investigation_required is True
    _never_final(assessment)


def test_unresolved_query_blocks_corroboration_of_agreeing_reports(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")
    _query_unresolved(session_factory, approval_id)

    assessment = _assess(service, approval_id)

    # Issue #30: the unresolved query keeps the payment under review; the reported
    # outcome stays visible but is never corroborated or treated as settled.
    assert assessment.status == "reconciliation_required"
    assert assessment.reported_outcome == "success"
    assert "provider_query_unresolved" in assessment.uncertainty_reasons
    assert assessment.stage("customer_outcome_reported").state == "established"
    assert assessment.stage("provider_outcome_corroborated").state == "not_established"
    assert assessment.investigation_required is True
    _never_final(assessment)


@pytest.mark.parametrize("report", ["callback", "query", "none"])
def test_unresolved_query_keeps_every_report_under_review(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    report: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    if report == "callback":
        assert recorder.record(_callback()).status == "recorded"
    elif report == "query":
        _query(session_factory, approval_id, "0")
    _query_unresolved(session_factory, approval_id)

    assessment = _assess(service, approval_id)

    assert assessment.status == "reconciliation_required"
    assert assessment.reported_outcome == (None if report == "none" else "success")
    assert assessment.investigation_required is True
    assert assessment.stage("provider_outcome_corroborated").state == "not_established"
    _never_final(assessment)


def test_attributing_a_retained_callback_never_erases_an_unresolved_query(
    service: FinancialOutcomeAuthorityService,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    _query(session_factory, approval_id, "0")
    _query_unresolved(session_factory, approval_id)
    intake_id = _retain(_callback(), session_factory)
    assert _assess(service, approval_id).pending_observations == 1

    result = CallbackCorrelationService(
        session_factory, trusted_operator_issuers=TRUSTED
    ).correlate(intake_id, operator=OPERATOR)
    assert result.outcome == "correlated"

    attributed = _assess(service, approval_id)
    assert attributed.pending_observations == 0
    assert attributed.status == "reconciliation_required"
    assert attributed.stage("provider_outcome_corroborated").state == "not_established"
    assert "provider_query_unresolved" in attributed.uncertainty_reasons
    _never_final(attributed)


# --- Rejections, uncertainty and conflicts ----------------------------------------------------


def test_rejected_request_followed_by_reported_success_requires_investigation(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    CURRENT["checkout"] = f"ws_CO_{uuid4().hex}"
    approval_id = _dispatched(
        session_factory, daraja, behavior=_rejected_with_checkout, checkout=CURRENT["checkout"]
    )
    rejected = _assess(service, approval_id)
    assert rejected.status == "provider_rejected_request"
    assert rejected.stage("provider_request_acknowledged").reasons == ("provider_rejected_request",)

    assert recorder.record(_callback()).status == "recorded"
    assessment = _assess(service, approval_id)

    assert assessment.status == "conflicting_evidence"
    assert "customer_outcome_contradicts_dispatch_status" in assessment.conflict_reasons
    assert assessment.investigation_required is True
    _never_final(assessment)


def test_delivery_uncertain_payment_stays_unknown(
    service: FinancialOutcomeAuthorityService,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    def timeout() -> StkPushResponse:
        raise DarajaProviderError("timed out", error_category="timeout")

    assessment = _assess(service, _dispatched(session_factory, daraja, behavior=timeout))

    assert assessment.status == "delivery_uncertain"
    assert assessment.stage("provider_request_submitted").state == "uncertain"
    assert assessment.stage("provider_request_acknowledged").state == "uncertain"
    assert assessment.reported_outcome is None
    assert assessment.investigation_required is True


def test_conflicting_replay_evidence_is_conflicting(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    assert recorder.record(_callback(description="Different text")).status == (
        "conflicting_duplicate"
    )

    assessment = _assess(service, approval_id)

    assert assessment.status == "conflicting_evidence"
    assert "callback_replay_conflict" in assessment.conflict_reasons
    _never_final(assessment)


def test_duplicate_provider_observations_count_once(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    once = _assess(service, approval_id)
    assert recorder.record(_callback()).status == "duplicate"

    assert _assess(service, approval_id) == once
    assert once.status == "customer_success_reported_unverified"


def test_success_callback_missing_its_receipt_is_neither_evidence_nor_retained(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    payload = _callback(receipt=None)

    assert recorder.record(payload).status == "invalid_payload"
    assert MpesaStkCallbackAdapter().parse(payload) is None
    assessment = _assess(service, approval_id)
    assert assessment.status == "customer_outcome_pending"
    assert assessment.pending_observations == 0


def test_provider_reference_collision_stays_with_the_first_owner(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    shared = f"ws_CO_{uuid4().hex}"
    first = _dispatched(session_factory, daraja, checkout=shared)
    second = _dispatched(session_factory, daraja, checkout=shared)
    assert recorder.record(_callback(checkout=shared)).status == "recorded"
    _retain(_callback(checkout=shared, description="Late redelivery"), session_factory)

    collided = _assess(service, second)
    owner = _assess(service, first)

    assert collided.status == "delivery_uncertain"
    assert (collided.reported_outcome, collided.pending_observations) == (None, 0)
    assert owner.pending_observations == 1
    assert owner.status == "reconciliation_required"


# --- Late retained callbacks ------------------------------------------------------------------


def test_late_retained_callback_requires_reconciliation_until_attributed(
    service: FinancialOutcomeAuthorityService,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    intake_id = _retain(_callback(), session_factory)

    # E3.5a alone cannot see the retained callback and still reports a pending outcome.
    assert assess_dispatch_verification(session_factory, approval_id).category == (
        "awaiting_customer_outcome"
    )
    pending = _assess(service, approval_id)
    assert pending.status == "reconciliation_required"
    assert pending.pending_observations == 1
    assert "retained_callback_pending_attribution" in pending.uncertainty_reasons
    assert pending.stage("customer_outcome_reported").state == "uncertain"
    assert pending.investigation_required is True

    result = CallbackCorrelationService(
        session_factory, trusted_operator_issuers=TRUSTED
    ).correlate(intake_id, operator=OPERATOR)
    assert result.outcome == "correlated"

    attributed = _assess(service, approval_id)
    assert attributed.pending_observations == 0
    assert attributed.status == "customer_success_reported_unverified"
    _never_final(attributed)


# --- Fake settlement and finalization ---------------------------------------------------------


def test_fake_settlement_wording_and_receipts_never_establish_settlement(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    claimed = "Settled to merchant bank account; funds received"
    assert recorder.record(_callback(description=claimed)).status == "recorded"
    _query(session_factory, approval_id, "0")

    assessment = _assess(service, approval_id)

    assert assessment.status == "provider_observations_corroborated"
    assert assessment.stage("settlement_established").state == "unsupported"
    assert assessment.stage("financial_movement_reconciled").state == "unsupported"
    _never_final(assessment)


def test_interpreter_reporting_an_undeclared_settlement_source_is_conflicting(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)

    class Forged(MpesaOutcomeInterpreter):
        def interpret(self, *args: Any) -> financial_outcome.ProviderInterpretation:
            honest = super().interpret(*args)
            return financial_outcome.ProviderInterpretation(
                "outcome_reported",
                honest.dispatch_state,
                reported_outcome="success",
                reporting_sources=("mpesa_settlement_report",),
            )

    service = FinancialOutcomeAuthorityService(
        session_factory, trusted_operator_issuers=TRUSTED, interpreters=(Forged(),)
    )
    assessment = _assess(service, approval_id)

    assert assessment.status == "conflicting_evidence"
    assert "undeclared_evidence_source" in assessment.conflict_reasons
    _never_final(assessment)


def test_assessment_never_finalizes_retries_or_calls_a_provider(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")
    calls = list(daraja.calls)
    before = _counts(engine)
    with engine.connect() as connection:
        dispatch = connection.execute(
            text("SELECT * FROM payment_dispatch_operations WHERE approval_id = :id"),
            {"id": approval_id},
        ).one()

    for _ in range(3):
        _never_final(_assess(service, approval_id))

    assert daraja.calls == calls
    assert _counts(engine) == before
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT * FROM payment_dispatch_operations WHERE approval_id = :id"),
                {"id": approval_id},
            ).one()
            == dispatch
        )


def test_module_imports_no_dispatch_path_and_is_wired_nowhere() -> None:
    source = Path(financial_outcome.__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    forbidden = (
        "app.payments.payment_submission",
        "app.payments.execution_handoff",
        "app.payments.execution_worker",
        "app.payments.stk_query_evidence",
        "app.payments.providers",
        "app.daraja",
        "app.services",
    )
    assert not any(name.startswith(forbidden) for name in imported), imported
    assert called.isdisjoint(
        {"submit", "initiate_payment", "initiate_stk_push", "query_stk_push", "query_and_record"}
    )
    repository = Path(financial_outcome.__file__ or "").resolve().parents[2]
    for path in (repository / "app").rglob("*.py"):
        if path.name != "financial_outcome.py":
            assert "payments.financial_outcome" not in path.read_text(encoding="utf-8"), path


# --- Authorization ----------------------------------------------------------------------------


def test_other_issuer_cannot_see_a_payment_and_learns_nothing(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched_by(session_factory, daraja, ISSUER_B, f"ws_CO_{uuid4().hex}")
    service = FinancialOutcomeAuthorityService(session_factory, trusted_operator_issuers=TRUSTED)

    other = verified_human("operator-a", issuer=VERIFIED_TEST_ISSUER)
    assert service.assess(approval_id, operator=other) is None
    assert service.assess(str(uuid4()), operator=other) is None
    own = service.assess(approval_id, operator=verified_human("operator-b", issuer=ISSUER_B))
    assert own is not None
    assert own.status == "customer_outcome_pending"


@pytest.mark.parametrize(
    "operator",
    [
        application_principal(),
        verified_human("untrusted", issuer="https://login.example.test/untrusted/v2.0"),
    ],
    ids=["application-or-agent", "untrusted-issuer"],
)
def test_agents_applications_and_untrusted_issuers_are_refused(
    service: FinancialOutcomeAuthorityService,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    operator: Any,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    with pytest.raises(ReviewerNotEligibleError):
        service.assess(approval_id, operator=operator)


def test_payment_without_dispatch_has_insufficient_evidence(
    service: FinancialOutcomeAuthorityService, session_factory: sessionmaker[Session]
) -> None:
    assessment = _assess(service, _approved(session_factory))

    assert assessment.status == "insufficient_evidence"
    assert assessment.provider is None
    assert assessment.stage("payment_authorized").state == "established"
    assert assessment.stage("provider_request_submitted").reasons == ("no_dispatch",)


# --- Restart and outages ----------------------------------------------------------------------


def test_assessment_is_identical_after_a_restart(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _retain(_callback(description="Retained redelivery"), session_factory)
    before = _assess(service, approval_id)

    fresh = create_engine(postgres_url)
    try:
        restarted = FinancialOutcomeAuthorityService(
            sessionmaker(bind=fresh, expire_on_commit=False), trusted_operator_issuers=TRUSTED
        )
        assert _assess(restarted, approval_id) == before
    finally:
        fresh.dispose()


def _unavailable(*_args: Any, **_kwargs: Any) -> Any:
    raise OperationalError("SELECT 1", {}, Exception("password=hunter2 host down"))


def test_storage_outage_before_scope_is_known_fails_closed() -> None:
    service = FinancialOutcomeAuthorityService(_unavailable, trusted_operator_issuers=TRUSTED)
    with pytest.raises(InfrastructureUnavailableError) as raised:
        service.assess(str(uuid4()), operator=OPERATOR)
    assert "hunter2" not in str(raised.value)


def test_storage_outage_after_scope_is_assessment_unavailable(
    session_factory: sessionmaker[Session], daraja: FakeDaraja, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    evidence_down = FinancialOutcomeAuthorityService(
        session_factory,
        trusted_operator_issuers=TRUSTED,
        interpreters=(
            MpesaOutcomeInterpreter(lambda _sf, a: assess_dispatch_verification(_unavailable, a)),
        ),
    )
    assessment = _assess(evidence_down, approval_id)
    assert assessment.status == "assessment_unavailable"
    assert assessment.reported_outcome is None
    _never_final(assessment)

    def intake_down(*_args: Any) -> int:
        raise InfrastructureUnavailableError("intake down")

    monkeypatch.setattr(financial_outcome, "pending_retained_callbacks", intake_down)
    service = FinancialOutcomeAuthorityService(session_factory, trusted_operator_issuers=TRUSTED)
    assert _assess(service, approval_id).status == "assessment_unavailable"


def test_merchant_mismatch_never_corroborates(
    service: FinancialOutcomeAuthorityService,
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback(merchant=f"{MERCHANT_ID}-other")).status == (
        "recorded_conflicting"
    )
    _query(session_factory, approval_id, "0")

    assert _assess(service, approval_id).status == "conflicting_evidence"
