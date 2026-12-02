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
are only checked on records already linked by a provider-scoped reference. A record's
scope, reference and coverage must all belong to the payment's provider before any
source authority is consulted, and each fact is evidenced only by a source that
declares that fact.

**Trust boundary.** Source profiles (``authority``, ``proves``) and record ``integrity``
are supplied by the caller. They are assertions, not verification, which is acceptable
only because nothing calls this module. Before any caller exists, a reviewed slice must
put a code-owned source registry, integrity verified from the source itself and a
financial-controller role in front of it.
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
    settlement_account: str | None = None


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
PROVIDER_INCONSISTENT = "record_provider_inconsistent_with_payment"
FACT_NOT_DECLARED = "source_does_not_declare_this_financial_fact"
NO_CUSTOMER_PAYMENT = "no_customer_payment_evidence"
DUPLICATE_SETTLEMENT = "multiple_settlements_for_one_payment"
SETTLEMENT_NOT_COVERED = "settlement_does_not_cover_payment"
BATCH_UNALLOCATED = "batch_settlement_not_allocated"
SETTLEMENT_DESTINATION_UNKNOWN = "settlement_destination_account_not_expected"
SETTLEMENT_DESTINATION_MISMATCH = "settlement_destination_account_mismatch"
SETTLEMENT_AMOUNT_UNALLOCATED = "settlement_amount_not_allocated_to_payment"


def assess_reconciliation(
    payment: ExpectedPayment,
    records: tuple[FinancialRecord, ...],
    sources: tuple[ReconciliationSourceProfile, ...],
    context: VerificationContext,
) -> ReconciliationAssessment:
    """Match observed financial records to one governed payment, conservatively.

    Pure. The caller supplies already-loaded, issuer-scoped data; ``context.issuer``
    must equal ``payment.issuer`` or nothing about the payment is disclosed.

    The order matters, and every step fails closed:

    1. Record identity is checked across *all* supplied records before filtering by
       payment. A conflicting version filed under another reference therefore still
       blocks a candidate for this payment. A conflict none of whose versions concern
       this payment is not this payment's exception.
    2. A record's scope, reference and every ``covers`` entry must belong to the
       payment's provider before any source authority is looked up.
    3. Each financial fact is evidenced only by a source that declares that fact.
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
    provider = payment.scope.provider
    wanted = frozenset(payment.references)
    profiles = _profiles(sources)
    exception = False

    # 1. Source-record identity, scoped by provider and source, across every record.
    versions: dict[tuple[str, str, str], list[FinancialRecord]] = {}
    for record in records:
        bucket = versions.setdefault((record.scope.provider, record.source, record.record_id), [])
        if record not in bucket:
            bucket.append(record)  # an identical redelivery is the same record

    linked: list[FinancialRecord] = []
    for bucket in versions.values():
        if not any(_relates(r, wanted) for r in bucket):
            if any(_collides(r, wanted) for r in bucket):
                _add(reasons, CROSS_PROVIDER_REFERENCE)
            continue
        if len(bucket) > 1:
            _add(reasons, CONFLICTING_RECORD)
            exception = True
            continue
        linked.append(bucket[0])

    if not linked and not exception:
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

    # 2. Provider consistency, then declared source, integrity and authority.
    unverified = False
    usable: list[tuple[FinancialRecord, ReconciliationSourceProfile]] = []
    for record in linked:
        scoped = (record.reference, *record.covers)
        if record.scope.provider != provider or any(r.provider != provider for r in scoped):
            _add(reasons, PROVIDER_INCONSISTENT)
            exception = True
            continue
        profile = profiles.get((provider, record.source))
        if profile is None:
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
        usable.append((record, profile))

    credits = [(r, p) for r, p in usable if r.entry_type == "credit"]
    reversals = [r for r, _ in usable if r.entry_type in ("reversal", "refund")]
    settlements = [(r, p) for r, p in usable if r.entry_type == "settlement"]

    # 3. Payment-level checks on every linked credit, reversal and refund.
    for record, _ in usable:
        if record.entry_type != "settlement" and record.scope != payment.scope:
            _add(reasons, INTEGRATION_MISMATCH)
            exception = True
    for record, _ in credits:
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

    # 4. Each fact only from a source that declares it.
    if reversals:
        customer: FactState = "contradicted"
        credit: FactState = "contradicted"
    elif exception:
        customer = credit = "contradicted" if credits else "not_evidenced"
    else:
        customer = _fact(credits, "customer_payment", unverified)
        credit = _fact(credits, "collection_credit", unverified)
        if credits and "candidate" not in (customer, credit):
            _add(reasons, FACT_NOT_DECLARED)
        if customer != "candidate":
            _add(reasons, NO_CUSTOMER_PAYMENT)
        if credit != "candidate":
            _add(reasons, NO_CREDIT)
        if payment.reported_outcome == "success" and "candidate" not in (customer, credit):
            _add(reasons, REPORTED_SUCCESS_NO_CREDIT)

    # 5. Settlement, only with explicit coverage and never more than a candidate.
    settlement: FactState = "not_evidenced"
    if settlements:
        states = [_settlement_state(r, p, payment, wanted, credit, reasons) for r, p in settlements]
        if "contradicted" in states:
            exception = True
            settlement = "contradicted"
        elif len(states) > 1:
            _add(reasons, DUPLICATE_SETTLEMENT)
            exception = True
            settlement = "contradicted"
        else:
            settlement = states[0]
    elif credit == "candidate":
        _add(reasons, NO_SETTLEMENT)

    if exception:
        decision = "exception"
    elif "candidate" in (customer, credit):
        decision = "candidate_match"
        _add(reasons, AUTHORITY_POLICY_MISSING)
    elif unverified:
        decision = "source_unverified"
    else:
        decision = "unmatched"

    matched = tuple(sorted({r.record_id for r, _ in usable}))
    return _result(payment, context, decision, reasons, customer, credit, settlement, matched)


def _profiles(
    sources: tuple[ReconciliationSourceProfile, ...],
) -> dict[tuple[str, str], ReconciliationSourceProfile]:
    """Index profiles by ``(provider, source)``. A source declared twice with different
    terms is ambiguous and dropped, so its records are treated as undeclared."""

    seen: dict[tuple[str, str], ReconciliationSourceProfile] = {}
    ambiguous: set[tuple[str, str]] = set()
    for profile in sources:
        key = (profile.provider, profile.source)
        if key in seen and seen[key] != profile:
            ambiguous.add(key)
        seen.setdefault(key, profile)
    return {key: profile for key, profile in seen.items() if key not in ambiguous}


def _relates(record: FinancialRecord, wanted: frozenset[ProviderReference]) -> bool:
    """Whether a record concerns the payment.

    Credits, reversals and refunds link only by their own reference. A settlement links
    by the payments it ``covers``, or by its own reference (then flagged as uncovered).
    """

    if record.reference in wanted:
        return True
    return record.entry_type == "settlement" and not wanted.isdisjoint(record.covers)


def _collides(record: FinancialRecord, wanted: frozenset[ProviderReference]) -> bool:
    scoped = (record.reference, *record.covers)
    return any(
        w.value == r.value and (w.provider, w.kind) != (r.provider, r.kind)
        for w in wanted
        for r in scoped
    )


def _fact(
    credits: list[tuple[FinancialRecord, ReconciliationSourceProfile]],
    fact: FinancialFact,
    unverified: bool,
) -> FactState:
    if any(fact in profile.proves for _, profile in credits):
        return "candidate"
    return "unverified" if unverified else "not_evidenced"


def _settlement_state(
    record: FinancialRecord,
    profile: ReconciliationSourceProfile,
    payment: ExpectedPayment,
    wanted: frozenset[ProviderReference],
    credit: FactState,
    reasons: list[str],
) -> FactState:
    """One settlement record against the payment. Never more than a candidate.

    Allocation rules for batch or net-of-fee settlements do not exist yet, so only an
    explicit one-to-one settlement of exactly the expected amount can be a candidate.
    """

    if record.scope != payment.scope:
        _add(reasons, INTEGRATION_MISMATCH)
        return "contradicted"
    if wanted.isdisjoint(record.covers):
        _add(reasons, SETTLEMENT_NOT_COVERED)
        return "unverified"
    if any(c not in wanted for c in record.covers):
        _add(reasons, BATCH_UNALLOCATED)
        return "unverified"
    if "merchant_settlement" not in profile.proves:
        _add(reasons, SETTLEMENT_UNAUTHORITATIVE)
        return "unverified"
    if credit != "candidate":
        _add(reasons, SETTLEMENT_WITHOUT_CREDIT)
        return "unverified"
    if payment.settlement_account is None:
        _add(reasons, SETTLEMENT_DESTINATION_UNKNOWN)
        return "unverified"
    if record.payee_account != payment.settlement_account:
        _add(reasons, SETTLEMENT_DESTINATION_MISMATCH)
        return "contradicted"
    if record.amount != payment.expected:
        _add(reasons, SETTLEMENT_AMOUNT_UNALLOCATED)
        return "unverified"
    return "candidate"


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
