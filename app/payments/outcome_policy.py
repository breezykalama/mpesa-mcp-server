"""Deterministic financial-outcome assessment for an execution attempt (Slice E2.3b).

Pure and internal: it reads durable E2.1 evidence (including E2.3a STK query evidence)
and returns a structured assessment. It never writes, never calls a provider, never
initiates or retries a payment, and is not wired into any route, MCP tool, worker or
startup path.

It reuses the E2.2a contracts for everything identifier-related:
``AttemptCorrelationContext.from_records`` (owner-recorded initiation identifiers only),
``observation_from_evidence``, ``correlate_observation`` and
``assess_attempt_correlation`` (binding, provider/rail, CheckoutRequestID,
MerchantRequestID, settlement-receipt and per-source result-code consistency). On top of
that it adds the one rule E2.2a does not have: provider-reported results are compared
**across** sources (callback versus STK Push Query, and query versus query).

Outcome statuses keep *reported* and *verified* apart:

* ``no_financial_result_reported`` - no provider has reported a payment result (an
  accepted STK initiation is only an acknowledgment);
* ``provider_reported_success_unverified`` / ``provider_reported_failure_unverified``
  - correlated, mutually consistent provider reports, never verified;
* ``unresolved_provider_evidence`` - uncertain, incomplete or uncorrelatable evidence;
* ``conflicting_provider_evidence`` - contradictory evidence; investigation required.

There is no authoritative completion source in this integration (callbacks are not
provider-authenticated, STK queries are unverified provider reports, and no source
carries confirmed settlement). Verification is therefore always unavailable:
``verification_eligible`` is ``False``, ``verified_outcome`` is ``None`` and completion
and settlement are never established. Enabling verification requires a separately
reviewed authority policy.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from app.payments.execution_evidence import (
    ExecutionAttemptRecord,
    ExecutionEvidenceRecord,
    PostgresExecutionEvidenceRepository,
)
from app.payments.provider_verification import (
    CALLBACK_SOURCE,
    CONFLICT_REASONS,
    INITIATION_SOURCE,
    SOURCE_CAPABILITIES,
    STK_PUSH_QUERY_SOURCE,
    AttemptBinding,
    AttemptCorrelationContext,
    AttemptCorrelationStatus,
    ProviderIdentity,
    VerificationSource,
    assess_attempt_correlation,
    correlate_observation,
    observation_from_evidence,
)

FinancialOutcomeStatus = Literal[
    "no_financial_result_reported",
    "provider_reported_success_unverified",
    "provider_reported_failure_unverified",
    "unresolved_provider_evidence",
    "conflicting_provider_evidence",
]
VerificationStatus = Literal["verification_unavailable"]
ReportedClassification = Literal["reported_success", "reported_failure"]
EvidenceRole = Literal["reported_result", "acknowledgment", "uncertainty", "conflict", "context"]

SUPPORTED_IDENTITY = ProviderIdentity()
RESULT_REPORTING_SOURCES: frozenset[str] = frozenset({CALLBACK_SOURCE, STK_PUSH_QUERY_SOURCE})
"""Sources that report a payment result. Initiation and status-query responses do not."""
REPORTED_SUCCESS_CODE = "0"
NO_AUTHORITY_REASON = "no_authoritative_completion_source"


@dataclass(frozen=True)
class ReportedResult:
    """One correlated provider report of a payment result. Never verified."""

    evidence_id: str
    sequence: int
    source: VerificationSource
    result_code: str
    classification: ReportedClassification


@dataclass(frozen=True)
class EvidenceReference:
    """Audit reference to a durable evidence row and the part it played."""

    evidence_id: str
    sequence: int
    evidence_type: str
    evidence_source: str
    observation_key: str
    role: EvidenceRole


@dataclass(frozen=True)
class FinancialOutcomeAssessment:
    """Deterministic, structured financial-outcome assessment for one attempt."""

    attempt_id: str
    claim_id: str
    approval_id: str
    provider: str
    rail: str
    correlation_status: AttemptCorrelationStatus
    outcome: FinancialOutcomeStatus
    reported_results: tuple[ReportedResult, ...]
    conflict_reasons: tuple[str, ...]
    uncertainty_reasons: tuple[str, ...]
    notes: tuple[str, ...]
    evidence: tuple[EvidenceReference, ...]
    investigation_required: bool
    verification_status: VerificationStatus
    verification_reasons: tuple[str, ...]
    verification_eligible: Literal[False] = False
    verified_outcome: None = None
    completion_established: Literal[False] = False
    settlement_confirmed: Literal[False] = False


def assess_financial_outcome(
    attempt: ExecutionAttemptRecord,
    evidence: Iterable[ExecutionEvidenceRecord],
) -> FinancialOutcomeAssessment:
    """Assess ``attempt`` from its durable evidence; same evidence, same assessment.

    Input order and repeated records do not matter: records are de-duplicated by
    ``evidence_id`` and processed in recording ``sequence`` order. Evidence bound to a
    different attempt is reported as a conflict and never contributes.
    """

    binding = AttemptBinding(
        attempt_id=attempt.attempt_id,
        claim_id=attempt.claim_id,
        approval_id=attempt.approval_id,
        payload_hash=attempt.payload_hash,
    )
    identity = ProviderIdentity(provider=attempt.provider, rail=attempt.rail)
    unique: dict[str, ExecutionEvidenceRecord] = {}
    for record in evidence:
        unique.setdefault(record.evidence_id, record)
    records = sorted(unique.values(), key=lambda r: (r.sequence, r.evidence_id))

    roles: dict[str, EvidenceRole] = {}
    conflicts: set[str] = set()
    uncertain: set[str] = set()
    notes: set[str] = set()

    own: list[ExecutionEvidenceRecord] = []
    for record in records:
        if _binding_of(record) != binding:
            conflicts.add("foreign_attempt_evidence")
            roles[record.evidence_id] = "conflict"
        else:
            own.append(record)

    supported = identity == SUPPORTED_IDENTITY
    if not supported:
        conflicts.add("unsupported_provider_or_rail")

    context = AttemptCorrelationContext.from_records(attempt, own)
    observations = [
        (record, observation_from_evidence(record, identity=identity))
        for record in own
        if record.evidence_type == "provider_response_observed"
    ]
    correlation = assess_attempt_correlation(context, [o for _, o in observations])
    conflicts.update(r for r in correlation.reasons if r in CONFLICT_REASONS)
    uncertain.update(
        r for r in correlation.reasons if r not in CONFLICT_REASONS and r != "no_observations"
    )

    reported: list[ReportedResult] = []
    # Contradiction-only evidence: provider-reported codes from this attempt's evidence
    # that cannot be attributed by identifier (or exist only in stored diagnostics).
    # They can make an assessment conflicting but never establish an outcome.
    contradictions: list[tuple[str, str]] = []
    rejected_initiation = False
    for record, observation in observations:
        outcome = correlate_observation(observation, [context])
        if outcome.status != "correlated" or not supported:
            roles[record.evidence_id] = (
                "uncertainty" if outcome.status == "uncorrelated" and supported else "conflict"
            )
            if (
                supported
                and record.evidence_source in RESULT_REPORTING_SOURCES
                and _classify(record.result_code) is not None
            ):
                assert record.result_code is not None
                contradictions.append((record.evidence_id, record.result_code))
            continue
        if record.evidence_source not in RESULT_REPORTING_SOURCES:
            if record.evidence_source == INITIATION_SOURCE:
                roles[record.evidence_id] = "acknowledgment"
                # Only an explicit, non-"0" initiation code is a rejection.
                if record.result_code is not None and record.result_code != REPORTED_SUCCESS_CODE:
                    rejected_initiation = True
            else:
                roles[record.evidence_id] = "context"
            continue
        classification = _classify(record.result_code)
        if classification is None:
            uncertain.add("unrecognized_provider_result_code")
            roles[record.evidence_id] = "uncertainty"
            continue
        assert record.result_code is not None
        reported.append(
            ReportedResult(
                evidence_id=record.evidence_id,
                sequence=record.sequence,
                source=observation.source,
                result_code=record.result_code,
                classification=classification,
            )
        )
        roles[record.evidence_id] = "reported_result"

    for record in own:
        if record.evidence_type == "outcome_unknown":
            uncertain.add("worker_outcome_unknown")
            roles[record.evidence_id] = "uncertainty"
        elif record.evidence_type == "provider_query_unresolved":
            uncertain.add("provider_query_unresolved")
            roles[record.evidence_id] = "uncertainty"
            if supported:
                recorded_conflicts, code = _unresolved_query_signals(record.provider_diagnostics)
                if recorded_conflicts:
                    conflicts.update(recorded_conflicts)
                    roles[record.evidence_id] = "conflict"
                if code is not None:
                    contradictions.append((record.evidence_id, code))
        elif record.evidence_id not in roles:
            roles[record.evidence_id] = "context"

    # Cross-source comparison: never pick the latest, never treat agreement as authority.
    cross = _cross_source_conflicts(reported)
    if cross:
        conflicts.update(cross)
        for result in reported:
            roles[result.evidence_id] = "conflict"
    elif len({result.source for result in reported}) > 1:
        notes.add("agreeing_sources_are_not_independent_authority")

    # Contradiction-only codes must agree with every correlated report and each other.
    all_codes = {r.result_code for r in reported} | {code for _, code in contradictions}
    if contradictions and len(all_codes) > 1:
        conflicts.add("contradicting_uncorrelated_provider_report")
        if len({_classify(code) for code in all_codes}) > 1:
            conflicts.add("provider_success_and_failure_reported")
        for evidence_id, _ in contradictions:
            roles[evidence_id] = "conflict"
        for result in reported:
            roles[result.evidence_id] = "conflict"

    # A reported success after an explicitly rejected initiation is contradictory (the
    # callback form is already E2.2a's callback_after_rejected_initiation).
    if rejected_initiation:
        notes.add("initiation_rejected")
        success_ids = [r.evidence_id for r in reported if r.classification == "reported_success"]
        success_ids += [eid for eid, code in contradictions if code == REPORTED_SUCCESS_CODE]
        if success_ids:
            conflicts.add("reported_success_after_rejected_initiation")
            for evidence_id in success_ids:
                roles[evidence_id] = "conflict"

    submitted = any(r.evidence_type == "submission_started" for r in own)
    status: FinancialOutcomeStatus
    if conflicts:
        status = "conflicting_provider_evidence"
    elif reported:
        status = (
            "provider_reported_success_unverified"
            if reported[0].classification == "reported_success"
            else "provider_reported_failure_unverified"
        )
    elif uncertain:
        status = "unresolved_provider_evidence"
    else:
        status = "no_financial_result_reported"

    if submitted and not reported:
        # The payment may have been sent; absence of a result is not evidence of none.
        uncertain.add("submission_without_provider_result")
    investigation = status in ("conflicting_provider_evidence", "unresolved_provider_evidence") or (
        submitted and not reported
    )

    verification_reasons = {NO_AUTHORITY_REASON}
    for result in reported:
        verification_reasons.update(SOURCE_CAPABILITIES[result.source].ineligibility)
    references = tuple(
        EvidenceReference(
            evidence_id=r.evidence_id,
            sequence=r.sequence,
            evidence_type=r.evidence_type,
            evidence_source=r.evidence_source,
            observation_key=r.observation_key,
            role=roles[r.evidence_id],
        )
        for r in records
    )
    return FinancialOutcomeAssessment(
        attempt_id=attempt.attempt_id,
        claim_id=attempt.claim_id,
        approval_id=attempt.approval_id,
        provider=attempt.provider,
        rail=attempt.rail,
        correlation_status="conflicting" if conflicts else correlation.status,
        outcome=status,
        reported_results=tuple(reported),
        conflict_reasons=tuple(sorted(conflicts)),
        uncertainty_reasons=tuple(sorted(uncertain)),
        notes=tuple(sorted(notes)),
        evidence=references,
        investigation_required=investigation,
        verification_status="verification_unavailable",
        verification_reasons=tuple(sorted(verification_reasons)),
    )


def assess_claim_outcome(
    repository: PostgresExecutionEvidenceRepository,
    claim_id: str,
) -> FinancialOutcomeAssessment | None:
    """Read a claim's attempt and evidence and assess it; ``None`` if no attempt exists.

    Read-only. Evidence is append-only, so a concurrent append can only add evidence;
    the same durable evidence always yields the same assessment.
    """

    attempt = repository.get_attempt(claim_id)
    if attempt is None:
        return None
    return assess_financial_outcome(attempt, repository.list_evidence(claim_id))


def _classify(code: str | None) -> ReportedClassification | None:
    if code is None or not code.isascii() or not code.isdigit():
        return None
    return "reported_success" if code == REPORTED_SUCCESS_CODE else "reported_failure"


def _unresolved_query_signals(diagnostics: object) -> tuple[set[str], str | None]:
    """Conflicts and a contradiction-only code recorded in unresolved query diagnostics.

    Read conservatively: anything missing, malformed or of the wrong type is ignored
    (the row stays plain uncertainty). A recorded E2.2a correlation conflict becomes a
    conflict. A provider-reported result code counts only when the stored interpreter
    outcome says the query was accepted, matched the queried identifier and carried an
    all-digit code; it is used for contradiction detection only, never as an outcome.
    """

    if not isinstance(diagnostics, dict):
        return set(), None
    conflicts: set[str] = set()
    correlation = diagnostics.get("correlation")
    if isinstance(correlation, dict) and correlation.get("status") in ("conflicting", "ambiguous"):
        conflicts.add("recorded_query_correlation_conflict")
        reasons = correlation.get("reasons")
        if isinstance(reasons, list):
            conflicts.update(r for r in reasons if isinstance(r, str) and r in CONFLICT_REASONS)
    code = diagnostics.get("result_code")
    reported = (
        diagnostics.get("provider_result") in ("reported_success", "reported_failure")
        and diagnostics.get("identity_matches") is True
        and isinstance(code, str)
        and _classify(code) is not None
    )
    return conflicts, code if reported and isinstance(code, str) else None


def _cross_source_conflicts(reported: list[ReportedResult]) -> set[str]:
    reasons: set[str] = set()
    if len({r.classification for r in reported}) > 1:
        reasons.add("provider_success_and_failure_reported")
    if len({r.result_code for r in reported}) > 1:
        reasons.add("conflicting_reported_result_codes")
    callback_codes = {r.result_code for r in reported if r.source == CALLBACK_SOURCE}
    query_codes = {r.result_code for r in reported if r.source == STK_PUSH_QUERY_SOURCE}
    if callback_codes and query_codes and callback_codes != query_codes:
        reasons.add("callback_query_result_code_mismatch")
    return reasons


def _binding_of(record: ExecutionEvidenceRecord) -> AttemptBinding:
    return AttemptBinding(
        attempt_id=record.attempt_id,
        claim_id=record.claim_id,
        approval_id=record.approval_id,
        payload_hash=record.payload_hash,
    )
