"""Provider-independent reconciliation evidence contract (Slice E3.6b.1).

Pure and internal: no database, no provider or Daraja call, no route, MCP tool,
worker, container field or startup path builds or imports this module. It finalizes
nothing, retries nothing and persists nothing.

**Why it exists.** E3.6a (``financial_outcome``) keeps *reported* customer outcomes,
*corroboration* and *reconciliation* apart, and reports reconciliation, completion and
settlement as ``unsupported`` for M-Pesa because no authoritative financial source is
integrated. Before any such source is integrated, this module fixes what a financial
record must carry and the matching rules it must pass, so that a future source (an
M-Pesa statement or transaction feed, a Pesapal settlement report, a bank statement)
can be assessed without re-deciding those rules per provider.

**Three financial facts are kept apart**, because they are different events with
different evidence:

* ``customer_payment``: the payer was debited for this payment.
* ``collection_credit``: the provider credited the intended collection account (for
  M-Pesa, the business shortcode) with this payment.
* ``merchant_settlement``: funds were transferred from the collection account to the
  merchant's bank account. Settlement can be batched and is never implied by a credit.

**What a match can mean.** The best outcome is ``candidate_match``: every matching rule
passed against a source whose declared authority is a financial record. It is *not*
financial completion or settlement. ``completion_established``,
``settlement_established`` and ``finalized`` are typed ``Literal[False]``; establishing
them requires an integrated, documented source and an authority policy with a distinct
financial-controller role, neither of which exists yet.

**Provider scoping.** Every identifier is a ``ProviderReference`` of ``(provider,
kind, value)``. Identical values from different providers, or of different kinds
(an M-Pesa ``CheckoutRequestID`` versus an ``MpesaReceiptNumber``), never match. Nothing
treats a ``CheckoutRequestID`` as a universal identifier, and nothing assumes a
settlement event from one provider means the same as a collection event from another.

Matching never uses amount, phone number or time proximity to *find* a record; those
are only checked on records already linked by a provider-scoped reference.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

FinancialFact = Literal["customer_payment", "collection_credit", "merchant_settlement"]
SourceType = Literal[
    "asynchronous_notification",
    "status_query",
    "transaction_status_result",
    "transaction_feed",
    "organization_statement",
    "settlement_report",
    "bank_statement",
]
SourceAuthority = Literal["unverified", "provider_operational", "financial_record"]
"""``unverified``: no reliable documentation of the source's guarantees.
``provider_operational``: the provider's own operational status records (reported or
corroborated outcomes, never a financial record). ``financial_record``: a documented
ledger, statement or settlement record. Declaring it does not finalize anything."""

EntryType = Literal["credit", "reversal", "refund", "settlement"]
Integrity = Literal["intact", "unverifiable", "corrupt"]
FactState = Literal["not_evidenced", "unverified", "candidate", "contradicted"]
Decision = Literal[
    "refused",
    "no_financial_source",
    "source_unverified",
    "unmatched",
    "exception",
    "candidate_match",
]


@dataclass(frozen=True)
class ProviderScope:
    """A provider integration and the account it collects into.

    ``integration_account`` is provider-defined (an M-Pesa business shortcode, a
    Pesapal merchant account). It is only comparable within the same provider.
    """

    provider: str
    rail: str
    integration_account: str


@dataclass(frozen=True)
class ProviderReference:
    """A provider-scoped identifier. ``kind`` is a provider-defined namespace."""

    provider: str
    kind: str
    value: str


@dataclass(frozen=True)
class Money:
    """An exact amount. Never compared across currencies."""

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not self.amount.is_finite() or self.amount < 0:
            raise ValueError("amount must be a finite, non-negative decimal")
        if len(self.currency) != 3 or not self.currency.isalpha() or not self.currency.isupper():
            raise ValueError("currency must be a three-letter upper-case code")


@dataclass(frozen=True)
class ReconciliationSourceProfile:
    """What one reconciliation source is and which financial facts it can evidence.

    ``implemented`` is whether this repository ingests it. ``proves`` lists the facts the
    source's *documented* guarantees cover; an ``unverified`` source evidences nothing.
    """

    provider: str
    source: str
    source_type: SourceType
    authority: SourceAuthority
    provenance: str
    proves: frozenset[FinancialFact]
    implemented: bool
    limitations: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExpectedPayment:
    """The governed payment a reconciliation is about, from durable local records."""

    issuer: str
    approval_id: str
    dispatch_id: str
    scope: ProviderScope
    payee_account: str
    expected: Money
    references: tuple[ProviderReference, ...]
    reported_outcome: Literal["success", "failure"] | None = None


@dataclass(frozen=True)
class FinancialRecord:
    """One record observed from a reconciliation source. Synthetic until integrated.

    ``record_id`` is the source's own record identity (provider scoped by ``source``).
    ``reference`` links it to a payment; ``covers`` lists the payment references a
    settlement or batch record includes.
    """

    record_id: str
    source: str
    scope: ProviderScope
    entry_type: EntryType
    reference: ProviderReference
    amount: Money
    payee_account: str
    integrity: Integrity
    observed_at: datetime
    covers: tuple[ProviderReference, ...] = ()


@dataclass(frozen=True)
class VerificationContext:
    """Who asked for the assessment, and when. Recorded, never trusted for scope."""

    issuer: str
    subject: str
    verified_at: datetime


@dataclass(frozen=True)
class ReconciliationAssessment:
    """A read-only reconciliation assessment. Never a finalization."""

    approval_id: str | None
    decision: Decision
    reasons: tuple[str, ...]
    customer_payment: FactState
    collection_credit: FactState
    merchant_settlement: FactState
    matched_record_ids: tuple[str, ...]
    verified_by: tuple[str, str] | None
    verified_at: datetime | None
    completion_established: Literal[False] = False
    settlement_established: Literal[False] = False
    finalized: Literal[False] = False


# --- Reasons ----------------------------------------------------------------------------

CROSS_ISSUER = "payment_not_in_actor_scope"
NO_SOURCE = "no_financial_record"
REPORTED_SUCCESS_NO_CREDIT = "reported_success_without_financial_record"
CROSS_PROVIDER_REFERENCE = "reference_from_another_provider_ignored"
UNDECLARED_SOURCE = "undeclared_reconciliation_source"
UNVERIFIED_SOURCE = "reconciliation_source_unverified"
OPERATIONAL_ONLY = "source_is_provider_operational_not_financial"
CORRUPT_RECORD = "corrupt_financial_record"
UNVERIFIABLE_RECORD = "financial_record_integrity_unverifiable"
CONFLICTING_RECORD = "conflicting_content_for_one_record_id"
INTEGRATION_MISMATCH = "integration_account_mismatch"
PAYEE_MISMATCH = "payee_account_mismatch"
CURRENCY_MISMATCH = "currency_mismatch"
AMOUNT_MISMATCH = "amount_mismatch"
DUPLICATE_CREDIT = "duplicate_financial_credit"
REVERSED = "credit_reversed_or_refunded"
REPORTED_FAILURE_WITH_CREDIT = "reported_failure_but_credit_observed"
NO_CREDIT = "no_matching_collection_credit"
NO_SETTLEMENT = "no_settlement_evidence"
SETTLEMENT_WITHOUT_CREDIT = "settlement_without_matched_credit"
SETTLEMENT_UNAUTHORITATIVE = "settlement_source_does_not_prove_settlement"
AUTHORITY_POLICY_MISSING = "financial_authority_policy_not_established"


def assess_reconciliation(
    payment: ExpectedPayment,
    records: tuple[FinancialRecord, ...],
    sources: tuple[ReconciliationSourceProfile, ...],
    context: VerificationContext,
) -> ReconciliationAssessment:
    """Match observed financial records to one governed payment, conservatively.

    Pure. The caller supplies already-loaded, issuer-scoped data; ``context.issuer``
    must equal ``payment.issuer`` or nothing about the payment is disclosed.
    """

    if context.issuer != payment.issuer:
        return ReconciliationAssessment(
            approval_id=None,
            decision="refused",
            reasons=(CROSS_ISSUER,),
            customer_payment="not_evidenced",
            collection_credit="not_evidenced",
            merchant_settlement="not_evidenced",
            matched_record_ids=(),
            verified_by=None,
            verified_at=None,
        )

    reasons: list[str] = []
    profiles = {(p.provider, p.source): p for p in sources}
    wanted = set(payment.references)
    provider = payment.scope.provider

    linked: list[FinancialRecord] = []
    for record in records:
        if record.reference in wanted or wanted.intersection(record.covers):
            linked.append(record)
        elif any(
            r.value == record.reference.value and r.provider != record.reference.provider
            for r in wanted
        ):
            _add(reasons, CROSS_PROVIDER_REFERENCE)

    if not linked:
        if payment.reported_outcome == "success":
            _add(reasons, REPORTED_SUCCESS_NO_CREDIT)
        decision: Decision = "no_financial_source" if not records else "unmatched"
        _add(reasons, NO_SOURCE if not records else NO_CREDIT)
        return _result(
            payment,
            context,
            decision,
            reasons,
            "not_evidenced",
            "not_evidenced",
            "not_evidenced",
            (),
        )

    exception = False
    unverified = False
    by_id: dict[tuple[str, str], FinancialRecord] = {}
    usable: list[FinancialRecord] = []
    for record in linked:
        key = (record.source, record.record_id)
        previous = by_id.get(key)
        if previous is not None:
            if previous != record:
                _add(reasons, CONFLICTING_RECORD)
                exception = True
            continue  # an identical redelivery is the same record
        by_id[key] = record

        profile = profiles.get((record.reference.provider, record.source))
        if profile is None or record.scope.provider != provider:
            _add(reasons, UNDECLARED_SOURCE)
            exception = True
            continue
        if record.integrity == "corrupt":
            _add(reasons, CORRUPT_RECORD)
            exception = True
            continue
        if record.integrity == "unverifiable":
            _add(reasons, UNVERIFIABLE_RECORD)
            unverified = True
            continue
        if profile.authority == "unverified":
            _add(reasons, UNVERIFIED_SOURCE)
            unverified = True
            continue
        if profile.authority == "provider_operational":
            _add(reasons, OPERATIONAL_ONLY)
            unverified = True
            continue
        usable.append(record)

    credits = [r for r in usable if r.entry_type == "credit" and r.reference in wanted]
    reversals = [r for r in usable if r.entry_type in ("reversal", "refund")]
    settlements = [r for r in usable if r.entry_type == "settlement"]

    for record in credits:
        if record.scope != payment.scope:
            _add(reasons, INTEGRATION_MISMATCH)
            exception = True
        if record.payee_account != payment.payee_account:
            _add(reasons, PAYEE_MISMATCH)
            exception = True
        if record.amount.currency != payment.expected.currency:
            _add(reasons, CURRENCY_MISMATCH)
            exception = True
        elif record.amount.amount != payment.expected.amount:
            _add(reasons, AMOUNT_MISMATCH)
            exception = True
    if len(credits) > 1:
        _add(reasons, DUPLICATE_CREDIT)
        exception = True
    if reversals:
        _add(reasons, REVERSED)
        exception = True
    if credits and payment.reported_outcome == "failure":
        _add(reasons, REPORTED_FAILURE_WITH_CREDIT)
        exception = True

    credit_profile_proves = bool(credits) and all(
        "collection_credit" in profiles[(r.reference.provider, r.source)].proves for r in credits
    )
    if reversals:
        customer: FactState = "contradicted"
        credit: FactState = "contradicted"
    elif exception:
        customer = credit = "contradicted" if credits else "not_evidenced"
    elif credits and credit_profile_proves:
        customer = credit = "candidate"
    elif unverified:
        customer = credit = "unverified"
    else:
        customer = credit = "not_evidenced"
        _add(reasons, NO_CREDIT)
        if payment.reported_outcome == "success":
            _add(reasons, REPORTED_SUCCESS_NO_CREDIT)

    settlement: FactState = "not_evidenced"
    if any(s.scope != payment.scope for s in settlements):
        _add(reasons, INTEGRATION_MISMATCH)
        exception = True
        settlements = []
        settlement = "contradicted"
    if settlements:
        proving = [
            s
            for s in settlements
            if "merchant_settlement" in profiles[(s.reference.provider, s.source)].proves
        ]
        if credit != "candidate":
            _add(reasons, SETTLEMENT_WITHOUT_CREDIT)
            settlement = "unverified"
        elif not proving:
            _add(reasons, SETTLEMENT_UNAUTHORITATIVE)
            settlement = "unverified"
        else:
            settlement = "candidate"
    elif credit == "candidate" and settlement == "not_evidenced":
        _add(reasons, NO_SETTLEMENT)

    if exception:
        decision = "exception"
    elif credit == "candidate":
        decision = "candidate_match"
        _add(reasons, AUTHORITY_POLICY_MISSING)
    elif unverified:
        decision = "source_unverified"
    else:
        decision = "unmatched"

    matched = tuple(sorted(r.record_id for r in usable))
    return _result(payment, context, decision, reasons, customer, credit, settlement, matched)


def _add(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def _result(
    payment: ExpectedPayment,
    context: VerificationContext,
    decision: Decision,
    reasons: list[str],
    customer: FactState,
    credit: FactState,
    settlement: FactState,
    matched: tuple[str, ...],
) -> ReconciliationAssessment:
    return ReconciliationAssessment(
        approval_id=payment.approval_id,
        decision=decision,
        reasons=tuple(reasons),
        customer_payment=customer,
        collection_credit=credit,
        merchant_settlement=settlement,
        matched_record_ids=matched,
        verified_by=(context.issuer, context.subject),
        verified_at=context.verified_at,
    )


# --- M-Pesa (Daraja) source register ----------------------------------------------------

MPESA_PROVIDER = "daraja"
MPESA_OPERATIONAL_RECORDS = "mpesa_daraja_operational_records"

MPESA_RECONCILIATION_SOURCES: tuple[ReconciliationSourceProfile, ...] = (
    ReconciliationSourceProfile(
        provider=MPESA_PROVIDER,
        source="stk_callback",
        source_type="asynchronous_notification",
        authority="provider_operational",
        provenance=MPESA_OPERATIONAL_RECORDS,
        proves=frozenset(),
        implemented=True,
        limitations=("not_provider_signed", "reports_outcome_not_ledger_entry"),
    ),
    ReconciliationSourceProfile(
        provider=MPESA_PROVIDER,
        source="stk_push_query",
        source_type="status_query",
        authority="provider_operational",
        provenance=MPESA_OPERATIONAL_RECORDS,
        proves=frozenset(),
        implemented=True,
        limitations=("same_provenance_as_callback", "reports_outcome_not_ledger_entry"),
    ),
    ReconciliationSourceProfile(
        provider=MPESA_PROVIDER,
        source="transaction_status_result",
        source_type="transaction_status_result",
        authority="unverified",
        provenance="mpesa_transaction_status_result_url",
        proves=frozenset(),
        implemented=False,
        limitations=(
            "result_delivered_asynchronously_to_result_url_not_ingested",
            "request_sends_checkout_request_id_as_transaction_id",
            "result_guarantees_undocumented_here",
        ),
    ),
    ReconciliationSourceProfile(
        provider=MPESA_PROVIDER,
        source="organization_statement",
        source_type="organization_statement",
        authority="unverified",
        provenance="mpesa_organization_portal",
        proves=frozenset(),
        implemented=False,
        limitations=("no_documented_api_reviewed", "no_ingestion"),
    ),
    ReconciliationSourceProfile(
        provider=MPESA_PROVIDER,
        source="transaction_feed",
        source_type="transaction_feed",
        authority="unverified",
        provenance="mpesa_transaction_feed",
        proves=frozenset(),
        implemented=False,
        limitations=("availability_and_guarantees_unverified", "no_ingestion"),
    ),
    ReconciliationSourceProfile(
        provider=MPESA_PROVIDER,
        source="settlement_report",
        source_type="settlement_report",
        authority="unverified",
        provenance="mpesa_settlement",
        proves=frozenset(),
        implemented=False,
        limitations=("availability_and_guarantees_unverified", "no_ingestion"),
    ),
)
"""Every M-Pesa reconciliation source this repository knows of, and why none proves a
financial fact yet. Implemented sources are the provider's operational records; the
rest are unverified and not ingested. ``proves`` is empty for all of them, so no M-Pesa
record can produce a ``candidate`` fact until a source is documented, reviewed and
integrated, and this register is changed in a reviewed slice."""
