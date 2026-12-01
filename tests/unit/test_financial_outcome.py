"""Unit tests for the provider-neutral financial outcome authority contract (E3.6a).

These exercise ``assess_interpretation`` directly. A fictional second provider shows that
the shared assessment holds no M-Pesa assumption: it never reads result codes, and a
provider's own interpreter decides what its evidence reports.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass

import pytest
from app.payments.financial_outcome import (
    AUTHORITY_STAGES,
    MPESA_CAPABILITIES,
    EvidenceSourceProfile,
    FinancialAuthorityAssessment,
    PaymentFacts,
    ProviderCapabilities,
    ProviderInterpretation,
    assess_interpretation,
)


def _notice(source: str, provenance: str) -> EvidenceSourceProfile:
    """An unsigned notification whose sender, not the provider, is authenticated."""

    return EvidenceSourceProfile(
        source, "asynchronous_notification", "sender_authenticated_not_provider", provenance, True
    )


FACTS = PaymentFacts(approval_id="approval-1", intent_recorded=True, authorized=True)
CALLBACK = "provider_callback"
QUERY = "provider_stk_push_query"

# A fictional hosted-checkout provider: an unsigned notification and an authenticated
# status query that report from the same records, plus a separately sourced statement.
OTHER = ProviderCapabilities(
    provider="example_checkout",
    rail="card",
    sources=(
        _notice("ipn", "example_records"),
        EvidenceSourceProfile(
            "status_api",
            "status_query",
            "provider_response_to_authenticated_request",
            "example_records",
            True,
        ),
        EvidenceSourceProfile(
            "bank_statement", "financial_record", "provider_signed", "acquirer_ledger", True
        ),
    ),
    reconciliation_source="bank_statement",
    completion_authority="bank_statement",
    settlement_authority="bank_statement",
    unavailable_capabilities=(),
)


@dataclass(frozen=True)
class ExampleInterpreter:
    """The fictional provider's own result vocabulary. ``"0"`` means nothing to it."""

    capabilities: ProviderCapabilities = OTHER

    def read(self, status_by_source: dict[str, str]) -> ProviderInterpretation:
        outcomes = {
            source: {"COMPLETED": "success", "FAILED": "failure"}.get(status)
            for source, status in status_by_source.items()
        }
        if any(outcome is None for outcome in outcomes.values()):
            return ProviderInterpretation(
                "requires_review",
                "acknowledged",
                uncertainty_reasons=("unrecognized_provider_status",),
            )
        if len(set(outcomes.values())) > 1:
            return ProviderInterpretation(
                "conflicting_evidence", "acknowledged", conflict_reasons=("sources_disagree",)
            )
        outcome = next(iter(outcomes.values()))
        return ProviderInterpretation(
            "outcome_reported",
            "acknowledged",
            reported_outcome=outcome,  # type: ignore[arg-type]
            reporting_sources=tuple(status_by_source),
        )


def _never_final(assessment: FinancialAuthorityAssessment) -> None:
    assert assessment.verified is False
    assert assessment.completion_established is False
    assert assessment.settlement_established is False
    assert assessment.resubmission_safe is False
    for stage in (
        "financial_movement_reconciled",
        "financial_completion_established",
        "settlement_established",
    ):
        assert assessment.stage(stage).state != "established"


def _reported(*sources: str, outcome: str = "success") -> ProviderInterpretation:
    return ProviderInterpretation(
        "outcome_reported",
        "acknowledged",
        reported_outcome=outcome,  # type: ignore[arg-type]
        reporting_sources=sources,
    )


def test_ladder_lists_every_stage_in_order() -> None:
    assessment = assess_interpretation(
        FACTS,
        MPESA_CAPABILITIES,
        ProviderInterpretation("awaiting_customer_outcome", "acknowledged"),
    )
    assert tuple(s.stage for s in assessment.stages) == AUTHORITY_STAGES
    assert assessment.status == "customer_outcome_pending"
    assert [s.state for s in assessment.stages] == [
        "established",
        "established",
        "established",
        "established",
        "not_established",
        "not_established",
        "unsupported",
        "unsupported",
        "unsupported",
    ]
    _never_final(assessment)


def test_mpesa_agreement_is_corroboration_from_shared_provenance_not_independence() -> None:
    assessment = assess_interpretation(FACTS, MPESA_CAPABILITIES, _reported(CALLBACK, QUERY))

    assert assessment.status == "provider_observations_corroborated"
    assert assessment.independence == "shared_provider_provenance"
    assert "agreeing_sources_share_provider_provenance" in assessment.notes
    assert assessment.stage("provider_outcome_corroborated").state == "established"
    assert assessment.stage("settlement_established").reasons == ("no_settlement_authority",)
    _never_final(assessment)


def test_a_single_source_is_never_corroboration() -> None:
    for source in (CALLBACK, QUERY):
        assessment = assess_interpretation(FACTS, MPESA_CAPABILITIES, _reported(source))
        assert assessment.status == "customer_success_reported_unverified"
        assert assessment.independence == "single_source"
        _never_final(assessment)
    failure = assess_interpretation(
        FACTS, MPESA_CAPABILITIES, _reported(CALLBACK, outcome="failure")
    )
    assert failure.status == "customer_failure_reported_unverified"


def test_uncertainty_blocks_corroboration_and_requires_investigation() -> None:
    interpretation = ProviderInterpretation(
        "outcome_reported",
        "acknowledged",
        reported_outcome="success",
        reporting_sources=(CALLBACK, QUERY),
        uncertainty_reasons=("provider_query_unresolved",),
    )
    assessment = assess_interpretation(FACTS, MPESA_CAPABILITIES, interpretation)

    assert assessment.status == "customer_success_reported_unverified"
    assert assessment.stage("provider_outcome_corroborated").state == "not_established"
    assert assessment.investigation_required is True


def test_undeclared_source_such_as_a_fabricated_settlement_report_is_a_conflict() -> None:
    for sources in (
        ("mpesa_settlement_report",),
        (CALLBACK, "bank_statement"),
        ("provider_initiation_response",),
    ):
        assessment = assess_interpretation(FACTS, MPESA_CAPABILITIES, _reported(*sources))
        assert assessment.status == "conflicting_evidence"
        assert "undeclared_evidence_source" in assessment.conflict_reasons
        assert assessment.reported_outcome is None
        assert assessment.stage("customer_outcome_reported").state == "contradicted"
        _never_final(assessment)


def test_declared_settlement_authority_is_still_not_established_without_records() -> None:
    assessment = assess_interpretation(
        FACTS, OTHER, _reported("ipn", "status_api", "bank_statement")
    )

    assert assessment.status == "provider_observations_corroborated"
    assert assessment.independence == "independent_provenance"
    for stage in (
        "financial_movement_reconciled",
        "financial_completion_established",
        "settlement_established",
    ):
        assert assessment.stage(stage).state == "not_established"
        assert assessment.stage(stage).reasons == (
            "authoritative_reconciliation_evidence_not_implemented",
        )
    _never_final(assessment)


def test_two_unauthenticated_reports_never_corroborate() -> None:
    capabilities = ProviderCapabilities(
        provider="example_checkout",
        rail="card",
        sources=(
            _notice("ipn", "r1"),
            _notice("webhook", "r2"),
        ),
        reconciliation_source=None,
        completion_authority=None,
        settlement_authority=None,
        unavailable_capabilities=(),
    )
    assessment = assess_interpretation(FACTS, capabilities, _reported("ipn", "webhook"))
    assert assessment.status == "customer_success_reported_unverified"


def test_mpesa_result_codes_are_not_assumed_for_another_provider() -> None:
    interpreter = ExampleInterpreter()

    # M-Pesa's success code means nothing to this provider: it needs review.
    unknown = assess_interpretation(FACTS, OTHER, interpreter.read({"ipn": "0"}))
    assert unknown.status == "reconciliation_required"
    assert unknown.reported_outcome is None

    completed = assess_interpretation(FACTS, OTHER, interpreter.read({"ipn": "COMPLETED"}))
    assert (completed.status, completed.reported_outcome) == (
        "customer_success_reported_unverified",
        "success",
    )
    disagree = assess_interpretation(
        FACTS, OTHER, interpreter.read({"ipn": "COMPLETED", "status_api": "FAILED"})
    )
    assert disagree.status == "conflicting_evidence"
    _never_final(completed)


def test_unknown_provider_has_no_authority_at_all() -> None:
    assessment = assess_interpretation(
        FACTS,
        None,
        ProviderInterpretation(
            "requires_review", "uncertain", uncertainty_reasons=("no_provider_interpreter",)
        ),
    )
    assert assessment.status == "reconciliation_required"
    assert assessment.provider is None
    assert assessment.unavailable_capabilities == ("no_provider_interpreter",)
    for stage in AUTHORITY_STAGES[6:]:
        assert assessment.stage(stage).state == "unsupported"


def test_pending_retained_observation_prevents_any_conclusion() -> None:
    interpretation = ProviderInterpretation(
        "outcome_reported",
        "acknowledged",
        reported_outcome="success",
        reporting_sources=(CALLBACK, QUERY),
        pending_observations=1,
    )
    assessment = assess_interpretation(FACTS, MPESA_CAPABILITIES, interpretation)

    assert assessment.status == "reconciliation_required"
    assert "retained_callback_pending_attribution" in assessment.uncertainty_reasons
    assert assessment.stage("provider_outcome_corroborated").state == "not_established"
    assert assessment.investigation_required is True


def test_unavailable_assessment_reports_nothing_and_marks_stages_uncertain() -> None:
    assessment = assess_interpretation(
        FACTS, MPESA_CAPABILITIES, ProviderInterpretation("unavailable", "uncertain")
    )
    assert assessment.status == "assessment_unavailable"
    assert assessment.reported_outcome is None
    assert {assessment.stage(s).state for s in AUTHORITY_STAGES[2:6]} == {"uncertain"}
    assert assessment.investigation_required is True


def test_missing_evidence_is_not_failure_and_unknown_delivery_stays_unknown() -> None:
    uncertain = assess_interpretation(
        FACTS, MPESA_CAPABILITIES, ProviderInterpretation("delivery_uncertain", "uncertain")
    )
    assert uncertain.status == "delivery_uncertain"
    assert uncertain.reported_outcome is None
    assert uncertain.stage("provider_request_submitted").state == "uncertain"
    assert uncertain.investigation_required is True

    none = assess_interpretation(FACTS, None, ProviderInterpretation("no_dispatch", "none"))
    assert none.status == "insufficient_evidence"
    assert none.stage("provider_request_submitted").state == "not_established"


def test_unauthorized_payment_with_provider_evidence_is_conflicting() -> None:
    facts = PaymentFacts(approval_id="approval-1", intent_recorded=True, authorized=False)
    assessment = assess_interpretation(facts, MPESA_CAPABILITIES, _reported(CALLBACK))
    assert assessment.status == "conflicting_evidence"
    assert "payment_not_authorized" in assessment.conflict_reasons


@pytest.mark.parametrize(
    "capabilities", [MPESA_CAPABILITIES, OTHER, None], ids=["mpesa", "other", "none"]
)
def test_no_combination_of_evidence_establishes_completion_or_settlement(
    capabilities: ProviderCapabilities | None,
) -> None:
    classifications = (
        "no_dispatch",
        "not_dispatched",
        "provider_rejected_request",
        "delivery_uncertain",
        "awaiting_customer_outcome",
        "outcome_reported",
        "conflicting_evidence",
        "requires_review",
        "unavailable",
    )
    dispatch_states = (
        "none",
        "not_submitted",
        "submitted",
        "acknowledged",
        "rejected",
        "uncertain",
    )
    source_sets = ((), (CALLBACK,), (CALLBACK, QUERY), ("ipn", "status_api", "bank_statement"))
    for classification, dispatch, outcome, sources, pending in itertools.product(
        classifications, dispatch_states, ("success", "failure", None), source_sets, (0, 1)
    ):
        assessment = assess_interpretation(
            FACTS,
            capabilities,
            ProviderInterpretation(
                classification,  # type: ignore[arg-type]
                dispatch,  # type: ignore[arg-type]
                reported_outcome=outcome,  # type: ignore[arg-type]
                reporting_sources=sources,
                pending_observations=pending,
            ),
        )
        _never_final(assessment)
        if assessment.status == "conflicting_evidence":
            assert assessment.reported_outcome is None
