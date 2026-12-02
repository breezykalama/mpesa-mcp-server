"""E3.6b.1: the provider-independent reconciliation evidence contract.

Every record here is synthetic. ``SYNTHETIC_LEDGER`` is a made-up source declared as a
financial record only to exercise the matching rules; passing these tests says nothing
about whether any real provider reconciliation works.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from app.payments import reconciliation_evidence as rec
from app.payments.reconciliation_evidence import (
    MPESA_RECONCILIATION_SOURCES,
    ExpectedPayment,
    FinancialRecord,
    Money,
    ProviderReference,
    ProviderScope,
    ReconciliationSourceProfile,
    VerificationContext,
    assess_reconciliation,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODULE = REPOSITORY_ROOT / "app" / "payments" / "reconciliation_evidence.py"
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

SCOPE = ProviderScope(provider="daraja", rail="mpesa", integration_account="SYN-174379")
RECEIPT = ProviderReference("daraja", "mpesa_receipt_number", "SYNRCPT001")
CHECKOUT = ProviderReference("daraja", "mpesa_checkout_request_id", "ws_CO_SYN_001")
BATCH = ProviderReference("daraja", "synthetic_settlement_batch", "SYN-BATCH-1")
KES_100 = Money(Decimal("100"), "KES")
KES_100_50 = Money(Decimal("100.50"), "KES")

SYNTHETIC_LEDGER = ReconciliationSourceProfile(
    provider="daraja",
    source="synthetic_ledger",
    source_type="transaction_feed",
    authority="financial_record",
    provenance="synthetic_test_ledger",
    proves=frozenset({"customer_payment", "collection_credit"}),
    implemented=False,
)
SYNTHETIC_SETTLEMENT = ReconciliationSourceProfile(
    provider="daraja",
    source="synthetic_settlement",
    source_type="settlement_report",
    authority="financial_record",
    provenance="synthetic_test_settlement",
    proves=frozenset({"merchant_settlement"}),
    implemented=False,
)
SOURCES = (SYNTHETIC_LEDGER, SYNTHETIC_SETTLEMENT, *MPESA_RECONCILIATION_SOURCES)

PAYMENT = ExpectedPayment(
    issuer="https://issuer.example/a",
    approval_id="approval-1",
    dispatch_id="dispatch-1",
    scope=SCOPE,
    payee_account="SYN-174379",
    expected=KES_100,
    references=(RECEIPT, CHECKOUT),
    reported_outcome="success",
    settlement_account="SYN-BANK-ACCOUNT",
)
CONTEXT = VerificationContext(issuer=PAYMENT.issuer, subject="reviewer-1", verified_at=NOW)


def _credit(**changes: object) -> FinancialRecord:
    record = FinancialRecord(
        record_id="ledger-1",
        source="synthetic_ledger",
        scope=SCOPE,
        entry_type="credit",
        reference=RECEIPT,
        amount=KES_100,
        payee_account="SYN-174379",
        integrity="intact",
        observed_at=NOW,
    )
    return replace(record, **changes)  # type: ignore[arg-type]


def _settlement(**changes: object) -> FinancialRecord:
    record = FinancialRecord(
        record_id="settle-1",
        source="synthetic_settlement",
        scope=SCOPE,
        entry_type="settlement",
        reference=BATCH,
        amount=KES_100,
        payee_account="SYN-BANK-ACCOUNT",
        integrity="intact",
        observed_at=NOW,
        covers=(RECEIPT,),
    )
    return replace(record, **changes)  # type: ignore[arg-type]


def _assess(
    *records: FinancialRecord, payment: ExpectedPayment = PAYMENT
) -> rec.ReconciliationAssessment:
    return assess_reconciliation(payment, records, SOURCES, CONTEXT)


def _never_final(result: rec.ReconciliationAssessment) -> None:
    assert result.completion_established is False
    assert result.settlement_established is False
    assert result.finalized is False


def test_matching_provider_payment_amount_and_currency_is_only_a_candidate() -> None:
    result = _assess(_credit())

    assert result.decision == "candidate_match"
    assert result.customer_payment == "candidate"
    assert result.collection_credit == "candidate"
    assert result.merchant_settlement == "not_evidenced"
    assert rec.NO_SETTLEMENT in result.reasons
    assert rec.AUTHORITY_POLICY_MISSING in result.reasons
    assert result.matched_record_ids == ("ledger-1",)
    assert result.verified_by == (PAYMENT.issuer, "reviewer-1")
    _never_final(result)


def test_cross_provider_reference_collision_never_matches() -> None:
    pesapal = ProviderScope("pesapal", "card", "SYN-174379")
    record = _credit(
        scope=pesapal, reference=ProviderReference("pesapal", "mpesa_receipt_number", "SYNRCPT001")
    )

    result = _assess(record)

    assert result.decision == "unmatched"
    assert rec.CROSS_PROVIDER_REFERENCE in result.reasons
    assert result.collection_credit == "not_evidenced"
    _never_final(result)


def test_reference_of_another_kind_with_the_same_value_never_matches() -> None:
    record = _credit(reference=ProviderReference("daraja", "mpesa_receipt_number", CHECKOUT.value))
    unlinked = replace(PAYMENT, references=(CHECKOUT,))

    result = _assess(record, payment=unlinked)

    assert result.decision == "unmatched"
    assert result.matched_record_ids == ()


def test_checkout_request_id_is_not_a_universal_identifier() -> None:
    pesapal_ref = ProviderReference("pesapal", "order_tracking_id", CHECKOUT.value)
    record = _credit(scope=ProviderScope("pesapal", "card", "X"), reference=pesapal_ref)

    assert _assess(record).decision == "unmatched"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"payee_account": "SYN-999999"}, rec.PAYEE_MISMATCH),
        ({"scope": ProviderScope("daraja", "mpesa", "SYN-OTHER")}, rec.INTEGRATION_MISMATCH),
        ({"amount": Money(Decimal("99"), "KES")}, rec.AMOUNT_MISMATCH),
        ({"amount": Money(Decimal("100.01"), "KES")}, rec.AMOUNT_MISMATCH),
        ({"amount": Money(Decimal("100"), "USD")}, rec.CURRENCY_MISMATCH),
    ],
)
def test_wrong_account_amount_or_currency_is_an_exception(
    changes: dict[str, object], reason: str
) -> None:
    result = _assess(_credit(**changes))

    assert result.decision == "exception"
    assert reason in result.reasons
    assert result.collection_credit == "contradicted"
    _never_final(result)


def test_duplicate_credit_for_one_reference_is_an_exception() -> None:
    result = _assess(_credit(), _credit(record_id="ledger-2"))

    assert result.decision == "exception"
    assert rec.DUPLICATE_CREDIT in result.reasons


def test_identical_redelivery_of_one_record_is_not_a_duplicate() -> None:
    result = _assess(_credit(), _credit())

    assert result.decision == "candidate_match"
    assert result.matched_record_ids == ("ledger-1",)


def test_conflicting_content_under_one_record_id_is_an_exception() -> None:
    result = _assess(_credit(), _credit(amount=Money(Decimal("50"), "KES")))

    assert result.decision == "exception"
    assert rec.CONFLICTING_RECORD in result.reasons


@pytest.mark.parametrize("entry_type", ["reversal", "refund"])
def test_reversal_after_reported_success_contradicts_the_payment(entry_type: str) -> None:
    reversal = _credit(record_id="ledger-2", entry_type=entry_type)

    result = _assess(_credit(), reversal)

    assert result.decision == "exception"
    assert rec.REVERSED in result.reasons
    assert result.customer_payment == "contradicted"
    assert result.collection_credit == "contradicted"
    _never_final(result)


def test_late_reversal_changes_an_earlier_candidate() -> None:
    assert _assess(_credit()).decision == "candidate_match"

    late = _credit(record_id="ledger-9", entry_type="reversal")
    assert _assess(_credit(), late).decision == "exception"


def test_missing_financial_source_with_reported_success() -> None:
    result = _assess()

    assert result.decision == "no_financial_source"
    assert rec.NO_SOURCE in result.reasons
    assert rec.REPORTED_SUCCESS_NO_CREDIT in result.reasons
    assert result.customer_payment == "not_evidenced"
    _never_final(result)


def test_reported_success_with_no_matching_credit() -> None:
    other = _credit(reference=ProviderReference("daraja", "mpesa_receipt_number", "OTHER"))

    result = _assess(other)

    assert result.decision == "unmatched"
    assert rec.REPORTED_SUCCESS_NO_CREDIT in result.reasons
    assert rec.NO_CREDIT in result.reasons


def test_reported_failure_with_an_observed_credit_is_an_exception() -> None:
    result = _assess(_credit(), payment=replace(PAYMENT, reported_outcome="failure"))

    assert result.decision == "exception"
    assert rec.REPORTED_FAILURE_WITH_CREDIT in result.reasons


@pytest.mark.parametrize(
    "source", ["transaction_status_result", "organization_statement", "settlement_report"]
)
def test_unverified_mpesa_sources_evidence_nothing(source: str) -> None:
    result = _assess(_credit(source=source))

    assert result.decision == "source_unverified"
    assert rec.UNVERIFIED_SOURCE in result.reasons
    assert result.collection_credit == "unverified"
    assert result.matched_record_ids == ()
    _never_final(result)


def test_callback_and_query_agreement_is_not_financial_proof() -> None:
    callback = _credit(record_id="cb-1", source="stk_callback")
    query = _credit(record_id="q-1", source="stk_push_query")

    result = _assess(callback, query)

    assert result.decision == "source_unverified"
    assert rec.OPERATIONAL_ONLY in result.reasons
    assert result.customer_payment == "unverified"
    assert result.collection_credit == "unverified"
    _never_final(result)


def test_undeclared_source_is_an_exception() -> None:
    result = _assess(_credit(source="fabricated_bank_feed"))

    assert result.decision == "exception"
    assert rec.UNDECLARED_SOURCE in result.reasons


@pytest.mark.parametrize(
    ("integrity", "decision", "reason"),
    [
        ("corrupt", "exception", rec.CORRUPT_RECORD),
        ("unverifiable", "source_unverified", rec.UNVERIFIABLE_RECORD),
    ],
)
def test_corrupt_or_unverifiable_records_are_not_matched(
    integrity: str, decision: str, reason: str
) -> None:
    result = _assess(_credit(integrity=integrity))

    assert result.decision == decision
    assert reason in result.reasons
    assert result.matched_record_ids == ()


def test_collection_credit_without_settlement_proof() -> None:
    result = _assess(_credit())

    assert result.collection_credit == "candidate"
    assert result.merchant_settlement == "not_evidenced"
    assert result.settlement_established is False


def test_settlement_covering_the_payment_is_a_separate_candidate() -> None:
    result = _assess(_credit(), _settlement())

    assert result.decision == "candidate_match"
    assert result.merchant_settlement == "candidate"
    assert rec.NO_SETTLEMENT not in result.reasons
    _never_final(result)


def test_settlement_without_a_matched_credit_is_not_evidence() -> None:
    result = _assess(_settlement())

    assert result.merchant_settlement == "unverified"
    assert rec.SETTLEMENT_WITHOUT_CREDIT in result.reasons
    assert result.decision != "candidate_match"


def test_a_collection_source_cannot_prove_settlement() -> None:
    misfiled = _settlement(source="synthetic_ledger")

    result = _assess(_credit(), misfiled)

    assert result.merchant_settlement == "unverified"
    assert rec.SETTLEMENT_UNAUTHORITATIVE in result.reasons


def test_settlement_for_another_collection_account_is_an_exception() -> None:
    result = _assess(_credit(), _settlement(scope=ProviderScope("daraja", "mpesa", "SYN-OTHER")))

    assert result.decision == "exception"
    assert result.merchant_settlement == "contradicted"


def test_cross_issuer_request_is_refused_without_disclosure() -> None:
    other = VerificationContext(issuer="https://issuer.example/b", subject="x", verified_at=NOW)

    result = assess_reconciliation(PAYMENT, (_credit(),), SOURCES, other)

    assert result.decision == "refused"
    assert result.approval_id is None
    assert result.matched_record_ids == ()
    assert result.reasons == (rec.CROSS_ISSUER,)
    _never_final(result)


def test_fabricated_records_can_never_finalize() -> None:
    fabricated = [
        _credit(),
        _settlement(),
        _credit(record_id="x", source="fabricated_bank_feed"),
        _credit(record_id="y", entry_type="reversal"),
    ]
    for count in range(len(fabricated) + 1):
        _never_final(_assess(*fabricated[:count]))


def test_money_rejects_inexact_or_malformed_values() -> None:
    with pytest.raises(ValueError):
        Money(Decimal("NaN"), "KES")
    with pytest.raises(ValueError):
        Money(Decimal("-1"), "KES")
    with pytest.raises(ValueError):
        Money(Decimal("1"), "kes")


def test_no_mpesa_source_proves_any_financial_fact_yet() -> None:
    for profile in MPESA_RECONCILIATION_SOURCES:
        assert profile.proves == frozenset(), profile.source
        assert profile.authority != "financial_record", profile.source
        if profile.implemented:
            assert profile.authority == "provider_operational", profile.source
        else:
            assert profile.authority == "unverified", profile.source


def test_module_is_pure_and_unwired() -> None:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    imported |= {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imported <= {"__future__", "dataclasses", "datetime", "decimal", "typing"}

    for directory in ("app", "alembic"):
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            if path == MODULE:
                continue
            source = path.read_text(encoding="utf-8")
            assert "payments.reconciliation_evidence" not in source, path
            assert "import reconciliation_evidence" not in source, path
            assert "assess_reconciliation" not in source, path


# --- PR #34 review regressions (Codex P2 findings) ---------------------------------------


def _with_sources(
    *profiles: ReconciliationSourceProfile,
) -> tuple[ReconciliationSourceProfile, ...]:
    replaced = {(p.provider, p.source) for p in profiles}
    kept = tuple(p for p in SOURCES if (p.provider, p.source) not in replaced)
    return (*profiles, *kept)


def test_p2_collection_only_source_does_not_evidence_customer_payment() -> None:
    sources = _with_sources(replace(SYNTHETIC_LEDGER, proves=frozenset({"collection_credit"})))

    result = assess_reconciliation(PAYMENT, (_credit(),), sources, CONTEXT)

    assert result.collection_credit == "candidate"
    assert result.customer_payment == "not_evidenced"
    _never_final(result)


def test_p2_payment_only_source_evidences_customer_payment_alone() -> None:
    sources = _with_sources(replace(SYNTHETIC_LEDGER, proves=frozenset({"customer_payment"})))

    result = assess_reconciliation(PAYMENT, (_credit(),), sources, CONTEXT)

    assert result.customer_payment == "candidate"
    assert result.collection_credit == "not_evidenced"
    _never_final(result)


def test_p2_settlement_cannot_borrow_authority_from_another_provider() -> None:
    foreign_profile = replace(SYNTHETIC_SETTLEMENT, provider="pesapal")
    foreign = _settlement(reference=ProviderReference("pesapal", "batch", "foreign-batch"))

    result = assess_reconciliation(
        PAYMENT, (_credit(), foreign), (SYNTHETIC_LEDGER, foreign_profile), CONTEXT
    )

    assert result.merchant_settlement != "candidate"
    assert result.decision == "exception"
    assert rec.PROVIDER_INCONSISTENT in result.reasons
    _never_final(result)


def test_p2_conflicting_version_under_another_reference_blocks_the_candidate() -> None:
    corrected = _credit(reference=ProviderReference("daraja", "mpesa_receipt_number", "OTHER"))

    result = _assess(_credit(), corrected)

    assert result.decision == "exception"
    assert rec.CONFLICTING_RECORD in result.reasons
    assert result.collection_credit != "candidate"


def test_p2_settlement_without_explicit_coverage_is_not_a_candidate() -> None:
    uncovered = _settlement(reference=RECEIPT, covers=(), amount=Money(Decimal("5000"), "KES"))

    result = _assess(_credit(), uncovered)

    assert result.merchant_settlement != "candidate"
    assert rec.SETTLEMENT_NOT_COVERED in result.reasons
    _never_final(result)


# --- Independent financial facts ---------------------------------------------------------


def test_settlement_only_source_evidences_neither_payment_nor_credit() -> None:
    record = _credit(source="synthetic_settlement")

    result = _assess(record)

    assert result.customer_payment == "not_evidenced"
    assert result.collection_credit == "not_evidenced"
    assert rec.FACT_NOT_DECLARED in result.reasons
    assert result.decision == "unmatched"


def test_correctly_declared_multi_capability_source_evidences_both_facts() -> None:
    result = _assess(_credit())

    assert (result.customer_payment, result.collection_credit) == ("candidate", "candidate")
    assert rec.NO_CUSTOMER_PAYMENT not in result.reasons
    assert rec.NO_CREDIT not in result.reasons


def test_payment_only_source_still_flags_missing_collection_credit() -> None:
    sources = _with_sources(replace(SYNTHETIC_LEDGER, proves=frozenset({"customer_payment"})))

    result = assess_reconciliation(PAYMENT, (_credit(),), sources, CONTEXT)

    assert result.decision == "candidate_match"
    assert rec.NO_CREDIT in result.reasons
    assert rec.AUTHORITY_POLICY_MISSING in result.reasons


def test_provider_acknowledgement_is_never_financial_evidence() -> None:
    acknowledgement = _credit(source="stk_initiation")

    result = _assess(acknowledgement)

    assert result.decision == "exception"
    assert "candidate" not in (result.customer_payment, result.collection_credit)


# --- Provider consistency ----------------------------------------------------------------


def test_record_scope_from_another_provider_fails_closed() -> None:
    record = _credit(scope=ProviderScope("pesapal", "card", "SYN-174379"))

    result = _assess(record)

    assert result.decision == "exception"
    assert rec.PROVIDER_INCONSISTENT in result.reasons


def test_settlement_covering_a_foreign_reference_fails_closed() -> None:
    foreign = ProviderReference("pesapal", "order_tracking_id", "SYN-PESAPAL-1")
    settlement = _settlement(covers=(RECEIPT, foreign))

    result = _assess(_credit(), settlement)

    assert result.decision == "exception"
    assert rec.PROVIDER_INCONSISTENT in result.reasons
    assert result.merchant_settlement != "candidate"


def test_pesapal_source_cannot_authorize_an_mpesa_payment() -> None:
    pesapal_ledger = replace(SYNTHETIC_LEDGER, provider="pesapal")
    record = _credit(scope=ProviderScope("pesapal", "card", "SYN-174379"))

    result = assess_reconciliation(PAYMENT, (record,), (pesapal_ledger,), CONTEXT)

    assert result.decision == "exception"
    assert "candidate" not in (result.customer_payment, result.collection_credit)


def test_cross_kind_coverage_collision_does_not_link() -> None:
    other_kind = ProviderReference("daraja", "synthetic_other_kind", RECEIPT.value)

    result = _assess(_credit(), _settlement(covers=(other_kind,)))

    assert rec.CROSS_PROVIDER_REFERENCE in result.reasons
    assert result.merchant_settlement == "not_evidenced"
    assert result.matched_record_ids == ("ledger-1",)


def test_a_source_redeclared_with_other_terms_is_not_trusted() -> None:
    stronger = replace(SYNTHETIC_LEDGER, proves=frozenset({"merchant_settlement"}))
    sources = (*SOURCES, stronger)

    result = assess_reconciliation(PAYMENT, (_credit(),), sources, CONTEXT)

    assert result.decision == "exception"
    assert rec.UNDECLARED_SOURCE in result.reasons


# --- Source-record identity --------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"reference": ProviderReference("daraja", "mpesa_receipt_number", "OTHER")},
        {"amount": KES_100_50},
        {"entry_type": "reversal"},
        {"scope": ProviderScope("daraja", "mpesa", "SYN-OTHER")},
    ],
    ids=["reference", "amount", "entry_type", "integration_account"],
)
def test_one_record_id_with_different_content_is_a_conflict(changes: dict[str, object]) -> None:
    for order in ((_credit(), _credit(**changes)), (_credit(**changes), _credit())):
        result = _assess(*order)

        assert result.decision == "exception"
        assert rec.CONFLICTING_RECORD in result.reasons
        assert result.collection_credit != "candidate"
        _never_final(result)


def test_same_record_id_in_different_source_scopes_is_not_a_conflict() -> None:
    other_source = _credit(source="stk_callback")

    result = _assess(_credit(), other_source)

    assert rec.CONFLICTING_RECORD not in result.reasons
    assert result.decision == "candidate_match"


def test_unrelated_conflict_does_not_contaminate_a_valid_payment() -> None:
    elsewhere = ProviderReference("daraja", "mpesa_receipt_number", "ELSEWHERE")
    unrelated_a = _credit(record_id="ledger-7", reference=elsewhere)
    unrelated_b = _credit(record_id="ledger-7", reference=elsewhere, amount=KES_100_50)

    result = _assess(_credit(), unrelated_a, unrelated_b)

    assert result.decision == "candidate_match"
    assert rec.CONFLICTING_RECORD not in result.reasons
    assert result.matched_record_ids == ("ledger-1",)


# --- Settlement coverage -----------------------------------------------------------------


def test_one_to_one_settlement_with_explicit_coverage_is_only_a_candidate() -> None:
    result = _assess(_credit(), _settlement())

    assert result.merchant_settlement == "candidate"
    assert result.settlement_established is False
    assert result.completion_established is False
    assert result.finalized is False


def test_settlement_covering_another_payment_does_not_match() -> None:
    other = ProviderReference("daraja", "mpesa_receipt_number", "SYNRCPT999")

    result = _assess(_credit(), _settlement(covers=(other,)))

    assert result.merchant_settlement == "not_evidenced"
    assert rec.NO_SETTLEMENT in result.reasons


def test_batch_settlement_is_not_a_one_to_one_settlement() -> None:
    other = ProviderReference("daraja", "mpesa_receipt_number", "SYNRCPT002")
    batch = _settlement(covers=(RECEIPT, other), amount=Money(Decimal("200"), "KES"))

    result = _assess(_credit(), batch)

    assert result.merchant_settlement == "unverified"
    assert rec.BATCH_UNALLOCATED in result.reasons
    _never_final(result)


def test_one_to_one_settlement_of_a_different_amount_is_not_allocated() -> None:
    oversized = _settlement(amount=Money(Decimal("5000"), "KES"))

    result = _assess(_credit(), oversized)

    assert result.merchant_settlement == "unverified"
    assert rec.SETTLEMENT_AMOUNT_UNALLOCATED in result.reasons


def test_settlement_to_another_bank_account_is_an_exception() -> None:
    result = _assess(_credit(), _settlement(payee_account="SYN-OTHER-BANK"))

    assert result.decision == "exception"
    assert rec.SETTLEMENT_DESTINATION_MISMATCH in result.reasons
    assert result.merchant_settlement == "contradicted"


def test_settlement_without_an_expected_destination_is_unverified() -> None:
    payment = replace(PAYMENT, settlement_account=None)

    result = _assess(_credit(), _settlement(), payment=payment)

    assert result.merchant_settlement == "unverified"
    assert rec.SETTLEMENT_DESTINATION_UNKNOWN in result.reasons


def test_two_settlements_for_one_payment_are_an_exception() -> None:
    result = _assess(_credit(), _settlement(), _settlement(record_id="settle-2"))

    assert result.decision == "exception"
    assert rec.DUPLICATE_SETTLEMENT in result.reasons
