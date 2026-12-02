"""Unit tests for the financial-outcome assessment policy (Slice E2.3b).

The policy is pure: evidence records are built directly, no database or provider.
"""

from __future__ import annotations

import ast
import dataclasses
import itertools
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.main import app
from app.payments.execution_evidence import ExecutionAttemptRecord, ExecutionEvidenceRecord
from app.payments.outcome_policy import (
    FinancialOutcomeAssessment,
    assess_financial_outcome,
)
from app.policy.tool_policy import AGENT_FORBIDDEN_TOOLS, CURRENT_MCP_TOOLS

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BASE = datetime(2026, 11, 29, tzinfo=UTC)
CHECKOUT = "ws_CO_191220191020363925"
MERCHANT = "29115-34620561-1"
RECEIPT = "NLJ7RT61SV"
ATTEMPT = ExecutionAttemptRecord(
    attempt_id="attempt-1",
    claim_id="claim-1",
    approval_id="approval-1",
    payload_hash="a" * 64,
    provider="daraja",
    rail="mpesa",
    idempotency_key="idem-1",
    recorded_by="worker-1",
    correlation_id=None,
    recorded_at=BASE,
)


class Evidence:
    """Builds evidence records for ATTEMPT with increasing sequences."""

    def __init__(self, attempt: ExecutionAttemptRecord = ATTEMPT) -> None:
        self.attempt = attempt
        self.sequence = 0

    def _record(self, **values: Any) -> ExecutionEvidenceRecord:
        self.sequence += 1
        base: dict[str, Any] = {
            "evidence_id": f"evidence-{self.sequence}",
            "attempt_id": self.attempt.attempt_id,
            "claim_id": self.attempt.claim_id,
            "approval_id": self.attempt.approval_id,
            "payload_hash": self.attempt.payload_hash,
            "sequence": self.sequence,
            "verification_level": "unverified",
            "uncertainty_reason": None,
            "result_code": None,
            "result_description": None,
            "checkout_request_id": None,
            "merchant_request_id": None,
            "provider_transaction_id": None,
            "recorded_at": BASE + timedelta(seconds=self.sequence),
            "provider_diagnostics": None,
        }
        base.update(values)
        return ExecutionEvidenceRecord(**base)

    def submitted(self) -> ExecutionEvidenceRecord:
        return self._record(
            evidence_type="submission_started",
            evidence_source="execution_worker",
            observation_key="submission_started",
        )

    def unknown(self, reason: str = "timeout") -> ExecutionEvidenceRecord:
        return self._record(
            evidence_type="outcome_unknown",
            evidence_source="execution_worker",
            observation_key="outcome_unknown",
            uncertainty_reason=reason,
        )

    def initiation(self, code: str = "0", **values: Any) -> ExecutionEvidenceRecord:
        fields = {
            "checkout_request_id": CHECKOUT,
            "merchant_request_id": MERCHANT,
            "provider_transaction_id": CHECKOUT,
        }
        fields.update(values)
        return self._record(
            evidence_type="provider_response_observed",
            evidence_source="provider_initiation_response",
            observation_key=f"provider_initiation_response:i-{self.sequence + 1}",
            result_code=code,
            **fields,
        )

    def callback(self, code: str = "0", **values: Any) -> ExecutionEvidenceRecord:
        fields = {
            "checkout_request_id": CHECKOUT,
            "merchant_request_id": MERCHANT,
            "provider_transaction_id": RECEIPT if code == "0" else None,
        }
        fields.update(values)
        return self._record(
            evidence_type="provider_response_observed",
            evidence_source="provider_callback",
            observation_key=f"provider_callback:cb-{self.sequence + 1}",
            result_code=code,
            **fields,
        )

    def query(self, code: str = "0", **values: Any) -> ExecutionEvidenceRecord:
        fields = {"checkout_request_id": CHECKOUT, "merchant_request_id": MERCHANT}
        fields.update(values)
        return self._record(
            evidence_type="provider_response_observed",
            evidence_source="provider_stk_push_query",
            observation_key=f"provider_stk_push_query:q-{self.sequence + 1}",
            result_code=code,
            provider_diagnostics={"classification": "correlated_provider_result"},
            **fields,
        )

    def unresolved_query(
        self, transport: str = "timeout", *, diagnostics: Any = None
    ) -> ExecutionEvidenceRecord:
        return self._record(
            evidence_type="provider_query_unresolved",
            evidence_source="provider_stk_push_query",
            observation_key=f"provider_stk_push_query:q-{self.sequence + 1}",
            provider_diagnostics=(
                {"classification": "unresolved", "transport": transport}
                if diagnostics is None
                else diagnostics
            ),
        )


def _assess(
    *records: ExecutionEvidenceRecord, attempt: ExecutionAttemptRecord = ATTEMPT
) -> FinancialOutcomeAssessment:
    return assess_financial_outcome(attempt, records)


def _never_verified(result: FinancialOutcomeAssessment) -> None:
    assert result.verification_eligible is False
    assert result.verification_status == "verification_unavailable"
    assert result.verified_outcome is None
    assert "no_authoritative_completion_source" in result.verification_reasons
    assert result.completion_established is False
    assert result.settlement_confirmed is False


def _base() -> tuple[Evidence, list[ExecutionEvidenceRecord]]:
    e = Evidence()
    return e, [e.submitted(), e.initiation()]


# --- Single-source outcomes ---------------------------------------------------------------


def test_no_evidence_reports_no_financial_result() -> None:
    result = _assess()

    assert result.outcome == "no_financial_result_reported"
    assert result.investigation_required is False
    assert (result.attempt_id, result.claim_id) == ("attempt-1", "claim-1")
    assert (result.provider, result.rail) == ("daraja", "mpesa")
    _never_verified(result)


def test_accepted_initiation_is_not_a_financial_result() -> None:
    _, records = _base()

    result = _assess(*records)

    assert result.outcome == "no_financial_result_reported"
    assert result.reported_results == ()
    assert result.correlation_status == "correlated"
    # Submission started without any provider result: the payment may have happened.
    assert result.investigation_required is True
    assert "submission_without_provider_result" in result.uncertainty_reasons
    roles = {ref.evidence_id: ref.role for ref in result.evidence}
    assert roles["evidence-2"] == "acknowledgment"
    _never_verified(result)


@pytest.mark.parametrize(
    ("source", "code", "outcome"),
    [
        ("query", "0", "provider_reported_success_unverified"),
        ("query", "1032", "provider_reported_failure_unverified"),
        ("callback", "0", "provider_reported_success_unverified"),
        ("callback", "1032", "provider_reported_failure_unverified"),
    ],
)
def test_single_provider_report_is_unverified(source: str, code: str, outcome: str) -> None:
    e, records = _base()
    record = getattr(e, source)(code)

    result = _assess(*records, record)

    assert result.outcome == outcome
    assert result.investigation_required is False
    assert [(r.evidence_id, r.result_code) for r in result.reported_results] == [
        (record.evidence_id, code)
    ]
    assert result.reported_results[0].source == record.evidence_source
    _never_verified(result)


def test_callback_and_query_agreeing_are_not_independent_authority() -> None:
    e, records = _base()

    result = _assess(*records, e.callback("0"), e.query("0"))

    assert result.outcome == "provider_reported_success_unverified"
    assert {r.source for r in result.reported_results} == {
        "provider_callback",
        "provider_stk_push_query",
    }
    assert "agreeing_sources_are_not_independent_authority" in result.notes
    _never_verified(result)


@pytest.mark.parametrize(
    ("callback_code", "query_code", "reason"),
    [
        ("0", "1032", "provider_success_and_failure_reported"),
        ("1032", "0", "provider_success_and_failure_reported"),
        ("1032", "1037", "callback_query_result_code_mismatch"),
    ],
)
def test_callback_and_query_disagreeing_require_investigation(
    callback_code: str, query_code: str, reason: str
) -> None:
    e, records = _base()
    callback, query = e.callback(callback_code), e.query(query_code)

    result = _assess(*records, callback, query)

    assert result.outcome == "conflicting_provider_evidence"
    assert result.investigation_required is True
    assert reason in result.conflict_reasons
    referenced = {ref.evidence_id for ref in result.evidence if ref.role == "conflict"}
    assert {callback.evidence_id, query.evidence_id} <= referenced
    _never_verified(result)


def test_two_queries_with_different_results_conflict() -> None:
    e, records = _base()

    result = _assess(*records, e.query("1037"), e.query("0"))

    assert result.outcome == "conflicting_provider_evidence"
    assert "provider_success_and_failure_reported" in result.conflict_reasons


# --- Uncertainty ---------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["timeout", "connection_error", "http_error", "oauth_failed"])
def test_unresolved_queries_and_unknown_outcomes_stay_unresolved(transport: str) -> None:
    e, records = _base()

    result = _assess(*records, e.unknown(), e.unresolved_query(transport))

    assert result.outcome == "unresolved_provider_evidence"
    assert result.investigation_required is True
    assert {"worker_outcome_unknown", "provider_query_unresolved"} <= set(
        result.uncertainty_reasons
    )
    _never_verified(result)


def test_unresolved_query_beside_a_report_keeps_the_report_but_records_uncertainty() -> None:
    e, records = _base()

    result = _assess(*records, e.unresolved_query(), e.query("0"))

    assert result.outcome == "provider_reported_success_unverified"
    assert "provider_query_unresolved" in result.uncertainty_reasons


def test_unrecognized_result_code_is_unresolved() -> None:
    e, records = _base()

    result = _assess(*records, e.callback("abc", provider_transaction_id=None))

    assert result.outcome == "unresolved_provider_evidence"
    assert "unrecognized_provider_result_code" in result.uncertainty_reasons
    assert result.reported_results == ()


# --- Identity and binding ------------------------------------------------------------------


def test_mismatched_checkout_request_id_cannot_contribute() -> None:
    e, records = _base()

    result = _assess(*records, e.callback("0", checkout_request_id="ws_CO_other"))

    assert result.outcome == "conflicting_provider_evidence"
    assert result.reported_results == ()
    assert result.investigation_required is True


def test_conflicting_merchant_request_id_conflicts() -> None:
    e, records = _base()

    result = _assess(*records, e.query("0", merchant_request_id="mr-other"))

    assert result.outcome == "conflicting_provider_evidence"
    assert "merchant_request_id_mismatch" in result.conflict_reasons
    assert result.reported_results == ()


def test_conflicting_initiation_checkout_ids_conflict() -> None:
    e, records = _base()

    result = _assess(
        *records,
        e.initiation(checkout_request_id="ws_CO_second", provider_transaction_id="ws_CO_second"),
        e.query("0"),
    )

    assert result.outcome == "conflicting_provider_evidence"
    assert "attempt_initiation_identifiers_conflict" in result.conflict_reasons


def test_missing_initiation_identifiers_leave_results_unresolved() -> None:
    e = Evidence()

    result = _assess(e.submitted(), e.callback("0"))

    assert result.outcome == "unresolved_provider_evidence"
    assert result.reported_results == ()
    assert "attempt_initiation_identifiers_unknown" in result.uncertainty_reasons


def test_foreign_evidence_never_contributes() -> None:
    e, records = _base()
    other = ATTEMPT.model_copy(update={"attempt_id": "attempt-2", "claim_id": "claim-2"})
    foreign = Evidence(other)
    foreign.sequence = 10
    stray = foreign.callback("0")

    result = _assess(*records, stray)

    assert result.outcome == "conflicting_provider_evidence"
    assert "foreign_attempt_evidence" in result.conflict_reasons
    assert result.reported_results == ()
    assert any(
        ref.evidence_id == stray.evidence_id and ref.role == "conflict" for ref in result.evidence
    )


@pytest.mark.parametrize("field", ["provider", "rail"])
def test_unsupported_provider_or_rail_conflicts(field: str) -> None:
    attempt = ATTEMPT.model_copy(update={field: "other"})
    e = Evidence(attempt)

    result = _assess(e.submitted(), e.initiation(), e.query("0"), attempt=attempt)

    assert result.outcome == "conflicting_provider_evidence"
    assert "unsupported_provider_or_rail" in result.conflict_reasons
    assert result.reported_results == ()
    assert result.investigation_required is True


# --- Finding A: bound but uncorrelated contradictory evidence ------------------------------


def _every_order(records: list[ExecutionEvidenceRecord]) -> FinancialOutcomeAssessment:
    results = {
        assess_financial_outcome(ATTEMPT, list(order) + list(order[:1]))
        for order in itertools.permutations(records)
    }
    assert len(results) == 1
    return next(iter(results))


@pytest.mark.parametrize(("callback_code", "query_code"), [("1032", "0"), ("0", "1032")])
def test_bound_missing_id_callback_contradicts_a_correlated_query(
    callback_code: str, query_code: str
) -> None:
    e, records = _base()
    callback = e.callback(callback_code, checkout_request_id=None, provider_transaction_id=None)
    query = e.query(query_code)

    result = _every_order([*records, callback, query])

    assert result.outcome == "conflicting_provider_evidence"
    assert result.investigation_required is True
    assert "contradicting_uncorrelated_provider_report" in result.conflict_reasons
    assert [r.evidence_id for r in result.reported_results] == [query.evidence_id]
    roles = {ref.evidence_id: ref.role for ref in result.evidence}
    assert roles[callback.evidence_id] == "conflict"
    _never_verified(result)


def test_bound_missing_id_query_alone_cannot_establish_an_outcome() -> None:
    e, records = _base()

    result = _assess(*records, e.query("0", checkout_request_id=None))

    assert result.outcome == "unresolved_provider_evidence"
    assert result.reported_results == ()


def test_agreeing_uncorrelated_evidence_does_not_block_a_clean_result() -> None:
    e, records = _base()
    callback = e.callback("0", checkout_request_id=None, provider_transaction_id=None)

    result = _every_order([*records, callback, e.query("0")])

    assert result.outcome == "provider_reported_success_unverified"
    assert result.conflict_reasons == ()
    assert len(result.reported_results) == 1


# --- Finding B: unresolved query diagnostics -------------------------------------------------


def _diagnostics(**values: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "classification": "unresolved",
        "transport": "completed",
        "request_acceptance": "accepted",
        "provider_result": "not_reported",
        "identity_matches": True,
        "result_code": None,
        "reasons": [],
    }
    base.update(values)
    return base


def test_recorded_query_correlation_conflict_is_a_conflict() -> None:
    e, records = _base()
    unresolved = e.unresolved_query(
        diagnostics=_diagnostics(
            provider_result="reported_success",
            result_code="0",
            correlation={"status": "conflicting", "reasons": ["merchant_request_id_mismatch"]},
        )
    )

    result = _every_order([*records, e.callback("0"), unresolved])

    assert result.outcome == "conflicting_provider_evidence"
    assert {"recorded_query_correlation_conflict", "merchant_request_id_mismatch"} <= set(
        result.conflict_reasons
    )
    assert result.investigation_required is True
    assert all(r.evidence_id != unresolved.evidence_id for r in result.reported_results)
    roles = {ref.evidence_id: ref.role for ref in result.evidence}
    assert roles[unresolved.evidence_id] == "conflict"


def test_unstoreable_contradictory_query_code_conflicts() -> None:
    e, records = _base()
    unresolved = e.unresolved_query(
        diagnostics=_diagnostics(
            provider_result="reported_failure",
            result_code="1032",
            reasons=["structured_field_invalid"],
        )
    )

    result = _every_order([*records, e.callback("0"), unresolved])

    assert result.outcome == "conflicting_provider_evidence"
    assert "contradicting_uncorrelated_provider_report" in result.conflict_reasons


@pytest.mark.parametrize(
    "diagnostics",
    [
        _diagnostics(provider_result="reported_success", result_code="0"),
        _diagnostics(provider_result="reported_failure", result_code="1032"),
    ],
    ids=["success", "failure"],
)
def test_diagnostic_only_result_never_becomes_an_outcome(diagnostics: dict[str, Any]) -> None:
    e, records = _base()

    result = _assess(*records, e.unresolved_query(diagnostics=diagnostics))

    assert result.outcome == "unresolved_provider_evidence"
    assert result.reported_results == ()
    assert result.investigation_required is True
    assert "provider_query_unresolved" in result.uncertainty_reasons


@pytest.mark.parametrize(
    "diagnostics",
    [
        None,
        [],
        "not-a-document",
        {"correlation": "garbage", "provider_result": 7, "result_code": ["0"]},
        {"provider_result": "reported_success", "result_code": "abc"},
        {"provider_result": "reported_success", "result_code": "0", "identity_matches": False},
        _diagnostics(transport="timeout"),
        _diagnostics(transport="http_error", request_acceptance="rejected"),
    ],
    ids=[
        "absent",
        "list",
        "string",
        "malformed",
        "unrecognized-code",
        "identity-mismatch",
        "timeout",
        "http-error",
    ],
)
def test_unusable_or_inconclusive_diagnostics_stay_uncertain(diagnostics: Any) -> None:
    e, records = _base()
    # Non-object diagnostics cannot be stored (JSONB object CHECK) or validated; build
    # them without validation to prove legacy or malformed data never raises.
    unresolved = e.unresolved_query(diagnostics={}).model_copy(
        update={"provider_diagnostics": diagnostics}
    )

    alone = _assess(*records, unresolved)
    with_report = _every_order([*records, unresolved, e.query("0")])

    assert alone.outcome == "unresolved_provider_evidence"
    assert alone.reported_results == ()
    assert with_report.outcome == "provider_reported_success_unverified"
    assert "provider_query_unresolved" in with_report.uncertainty_reasons


# --- Finding C: rejected initiation followed by success -----------------------------------


@pytest.mark.parametrize("source", ["callback", "query"])
def test_success_after_rejected_initiation_conflicts(source: str) -> None:
    e = Evidence()
    records = [e.submitted(), e.initiation("1")]
    report = getattr(e, source)("0")

    result = _every_order([*records, report])

    assert result.outcome == "conflicting_provider_evidence"
    assert result.investigation_required is True
    assert result.conflict_reasons  # callback: E2.2a rule; query: the new rule
    if source == "query":
        assert "reported_success_after_rejected_initiation" in result.conflict_reasons


def test_missing_initiation_code_is_not_a_rejection() -> None:
    e = Evidence()

    result = _assess(e.submitted(), e.initiation(None), e.query("0"))  # type: ignore[arg-type]

    assert result.outcome == "provider_reported_success_unverified"
    assert "reported_success_after_rejected_initiation" not in result.conflict_reasons


def test_accepted_initiation_with_a_valid_report_is_unchanged() -> None:
    e, records = _base()

    result = _assess(*records, e.query("1037"))

    assert result.outcome == "provider_reported_failure_unverified"
    assert result.conflict_reasons == ()


def test_rejected_initiation_alone_is_not_a_failed_payment() -> None:
    e = Evidence()

    result = _assess(e.submitted(), e.initiation("1"))

    assert result.outcome == "no_financial_result_reported"
    assert result.reported_results == ()
    assert "initiation_rejected" in result.notes
    assert result.investigation_required is True


def test_conflicts_always_require_investigation() -> None:
    e, records = _base()
    scenarios = [
        [*records, e.callback("0"), e.query("1032")],
        [
            *records,
            e.callback("1032", checkout_request_id=None, provider_transaction_id=None),
            e.query("0"),
        ],
        [e.submitted(), e.initiation("1"), e.query("0")],
    ]
    for scenario in scenarios:
        result = assess_financial_outcome(ATTEMPT, scenario)
        assert result.outcome == "conflicting_provider_evidence"
        assert result.investigation_required is True


# --- Determinism ---------------------------------------------------------------------------


def test_ordering_and_duplicates_do_not_change_the_assessment() -> None:
    e, records = _base()
    records += [e.callback("0"), e.unresolved_query(), e.query("1032"), e.unknown()]

    results = {
        assess_financial_outcome(ATTEMPT, list(order) + list(order[:2]))
        for order in itertools.islice(itertools.permutations(records), 0, None, 37)
    }
    shuffled = records[:]
    random.Random(7).shuffle(shuffled)
    results.add(assess_financial_outcome(ATTEMPT, shuffled))

    assert len(results) == 1
    result = next(iter(results))
    assert result.outcome == "conflicting_provider_evidence"
    assert [ref.sequence for ref in result.evidence] == sorted(
        ref.sequence for ref in result.evidence
    )
    assert len({ref.evidence_id for ref in result.evidence}) == len(result.evidence)


def test_assessment_model_has_no_ambiguous_success_flag() -> None:
    names = {f.name for f in dataclasses.fields(FinancialOutcomeAssessment)}
    assert not names & {"success", "succeeded", "paid", "is_paid", "verified", "completed"}


# --- Isolation -----------------------------------------------------------------------------


def test_policy_is_pure_and_not_wired_anywhere() -> None:
    source = REPOSITORY_ROOT / "app" / "payments" / "outcome_policy.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imported <= {
        "__future__",
        "collections.abc",
        "dataclasses",
        "typing",
        "app.payments.execution_evidence",
        "app.payments.provider_verification",
    }
    tool_names = {*CURRENT_MCP_TOOLS, *AGENT_FORBIDDEN_TOOLS}
    assert not any("outcome" in name or "verif" in name for name in tool_names)
    assert not any("outcome" in getattr(route, "path", "") for route in app.routes)
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        # E2.3c.1: the internal, unwired recovery-case service reads the assessment.
        # E3.5a: the internal, unwired dispatch verification assessment also reads it.
        if path.name in {
            "outcome_policy.py",
            "recovery_cases.py",
            "recovery_operations.py",
            "provider_evidence.py",
        }:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "app.payments.outcome_policy", path
            elif isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                assert name not in {"assess_financial_outcome", "assess_claim_outcome"}, path


def test_agreeing_reports_never_hide_an_unresolved_query() -> None:
    """Issue #30 (E2.3b side): a deliberate recovery-case policy boundary.

    E2.3b decides only when a recovery case opens. Agreeing reported results keep their
    reported (never verified) outcome and do not require investigation merely because
    an earlier query was inconclusive: evidence is append-only, so a historical timeout
    would otherwise force a permanent case. The uncertainty stays visible, and this is
    not proof that the evidence is verified. E3.5a and E3.6a treat the same evidence
    conservatively (``verification_required`` / ``reconciliation_required``).
    """

    e, records = _base()
    unresolved = e.unresolved_query()

    result = _every_order([*records, e.callback("0"), e.query("0"), unresolved])

    assert result.outcome == "provider_reported_success_unverified"
    assert result.investigation_required is False
    assert result.correlation_status == "correlated"
    assert "provider_query_unresolved" in result.uncertainty_reasons
    assert {r.source for r in result.reported_results} == {
        "provider_callback",
        "provider_stk_push_query",
    }
    assert "agreeing_sources_are_not_independent_authority" in result.notes
    roles = {ref.evidence_id: ref.role for ref in result.evidence}
    assert roles[unresolved.evidence_id] == "uncertainty"
    _never_verified(result)
