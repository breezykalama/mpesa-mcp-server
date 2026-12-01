"""Provider-aware financial outcome authority assessment (Slice E3.6a).

Read-only and internal. Nothing here calls a provider, writes to the database, finalizes,
retries or resubmits a payment, and nothing is wired into an HTTP route, MCP tool,
worker, container field or startup path.

**What already exists, and is reused unchanged.**

* E2.2a ``provider_verification``: identifier correlation and what each M-Pesa evidence
  source can establish (``SOURCE_CAPABILITIES``).
* E2.3b ``outcome_policy``: cross-source comparison of correlated provider reports.
* E3.5a ``provider_evidence.assess_dispatch_verification``: the governed dispatch status
  combined with that evidence (rejections, delivery uncertainty, replay conflicts,
  callback/query corroboration).
* E3.5c ``callbacks.intake``: callbacks retained before they could be attributed.
* ``approvals.issuer_scope.approved_by_issuer``: the verified-human issuer boundary that
  recovery cases and retained callbacks already use.

**What this slice adds.**

1. An *authority ladder* (``AUTHORITY_STAGES``) that keeps nine facts apart: intent,
   authorization, submission, acknowledgement, a reported customer outcome, provider
   corroboration, reconciliation, financial completion and settlement. Each stage is
   ``established``, ``not_established``, ``uncertain``, ``contradicted`` or
   ``unsupported``, with reasons.
2. A provider-neutral contract: a provider declares its ``ProviderCapabilities`` (which
   evidence sources exist, how each is authenticated, which records it comes from, and
   whether any reconciliation, completion or settlement authority exists), and an
   interpreter turns its own evidence into a ``ProviderInterpretation``. The shared
   ``assess_interpretation`` never reads provider result codes, so M-Pesa's ``"0"`` is
   never assumed for another provider.
3. Callbacks retained in the E3.5c intake for this dispatch but not yet attributed are
   now visible: while any exists, the assessment cannot report a settled-looking
   outcome and is ``reconciliation_required``.
4. ``FinancialOutcomeAuthorityService``: an issuer-scoped read for a verified human
   operator. An unknown payment and another issuer's payment are indistinguishable.

**What can never be established here.** No implemented source is authoritative for
financial completion or settlement (see ``MPESA_CAPABILITIES``). Agreement between an STK
callback and an STK Push Query is *provider corroboration*: both come from the
provider's own operational records, so they are never labelled independent. Financial
completion and settlement are not representable as established outcomes: the
assessment's ``completion_established``, ``settlement_established``, ``verified`` and
``resubmission_safe`` are typed ``Literal[False]``. Establishing them requires an
authoritative reconciliation source and a separately reviewed authority policy, and
the stage ladder reports them as ``unsupported`` or ``not_established`` until then.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.approvals.issuer_scope import approved_by_issuer
from app.approvals.reviewer import VerifiedReviewer, normalize_trusted_issuers
from app.auth.oidc import OperatorIdentity
from app.callbacks.mpesa_adapter import MPESA_PROVIDER
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.provider_evidence import (
    GOVERNED_OWNER,
    DispatchVerification,
    assess_dispatch_verification,
)
from app.payments.provider_verification import (
    CALLBACK_SOURCE,
    INITIATION_SOURCE,
    STK_PUSH_QUERY_SOURCE,
)
from app.storage.database import SessionFactory
from app.storage.models import (
    ApprovalRequestModel,
    PaymentCheckoutOwnershipModel,
    PaymentDispatchOperationModel,
    PaymentExecutionAttemptModel,
    ProviderCallbackCorrelationModel,
    ProviderCallbackIntakeModel,
)

STORAGE_UNAVAILABLE = "Financial outcome assessment storage is unavailable."

# --- Shared, provider-neutral vocabulary ----------------------------------------------------

AuthorityStage = Literal[
    "payment_intent_created",
    "payment_authorized",
    "provider_request_submitted",
    "provider_request_acknowledged",
    "customer_outcome_reported",
    "provider_outcome_corroborated",
    "financial_movement_reconciled",
    "financial_completion_established",
    "settlement_established",
]
AUTHORITY_STAGES: tuple[AuthorityStage, ...] = (
    "payment_intent_created",
    "payment_authorized",
    "provider_request_submitted",
    "provider_request_acknowledged",
    "customer_outcome_reported",
    "provider_outcome_corroborated",
    "financial_movement_reconciled",
    "financial_completion_established",
    "settlement_established",
)
StageState = Literal["established", "not_established", "uncertain", "contradicted", "unsupported"]

FinancialOutcomeStatus = Literal[
    "insufficient_evidence",
    "not_dispatched",
    "provider_rejected_request",
    "delivery_uncertain",
    "customer_outcome_pending",
    "customer_success_reported_unverified",
    "customer_failure_reported_unverified",
    "provider_observations_corroborated",
    "conflicting_evidence",
    "reconciliation_required",
    "assessment_unavailable",
]
"""Assessment statuses. There is deliberately no "completion verified" or "settlement
verified" status: no implemented source can support either (see the module docstring)."""

SourceKind = Literal[
    "request_acknowledgement",
    "asynchronous_notification",
    "status_query",
    "financial_record",
]
TrustLevel = Literal[
    "provider_response_to_authenticated_request",
    "sender_authenticated_not_provider",
    "provider_signed",
]
Independence = Literal["single_source", "shared_provider_provenance", "independent_provenance"]
DispatchState = Literal[
    "none", "not_submitted", "submitted", "acknowledged", "rejected", "uncertain"
]
InterpretedClassification = Literal[
    "no_dispatch",
    "not_dispatched",
    "provider_rejected_request",
    "delivery_uncertain",
    "awaiting_customer_outcome",
    "outcome_reported",
    "conflicting_evidence",
    "requires_review",
    "unavailable",
]
ReportedOutcome = Literal["success", "failure"]

UNDECLARED_SOURCE_REASON = "undeclared_evidence_source"
PENDING_RETAINED_REASON = "retained_callback_pending_attribution"
NO_INTERPRETER_REASON = "no_provider_interpreter"
UNAUTHORIZED_PAYMENT_REASON = "payment_not_authorized"
DISPATCH_BINDING_REASON = "dispatch_binding_mismatch"
SHARED_PROVENANCE_NOTE = "agreeing_sources_share_provider_provenance"
AUTHORITY_NOT_IMPLEMENTED = "authoritative_reconciliation_evidence_not_implemented"


@dataclass(frozen=True)
class EvidenceSourceProfile:
    """What one provider evidence source is, where it comes from and how far it reaches.

    ``provenance`` names the underlying records the source reports from. Two sources with
    the same provenance can agree without being independent.
    """

    source: str
    kind: SourceKind
    trust: TrustLevel
    provenance: str
    reports_customer_outcome: bool


@dataclass(frozen=True)
class ProviderCapabilities:
    """A provider's declared evidence sources and financial authorities.

    ``None`` for an authority means the provider integration has none: that stage is
    ``unsupported``, never inferred from another source. Declaring an authority does not
    establish anything by itself; this slice implements no reconciliation evidence, so a
    declared authority is still ``not_established``.
    """

    provider: str
    rail: str
    sources: tuple[EvidenceSourceProfile, ...]
    reconciliation_source: str | None
    completion_authority: str | None
    settlement_authority: str | None
    unavailable_capabilities: tuple[str, ...]

    def profile(self, source: str) -> EvidenceSourceProfile | None:
        return next((p for p in self.sources if p.source == source), None)


@dataclass(frozen=True)
class ProviderInterpretation:
    """A provider interpreter's reading of one payment's evidence, in shared terms.

    The interpreter owns every provider-specific rule (result codes, identifiers, replay
    keys). ``reporting_sources`` are source names from the provider's capabilities.
    """

    classification: InterpretedClassification
    dispatch_state: DispatchState
    reported_outcome: ReportedOutcome | None = None
    reporting_sources: tuple[str, ...] = ()
    conflict_reasons: tuple[str, ...] = ()
    uncertainty_reasons: tuple[str, ...] = ()
    pending_observations: int = 0
    investigation_required: bool = False


@dataclass(frozen=True)
class StageAssessment:
    stage: AuthorityStage
    state: StageState
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class FinancialAuthorityAssessment:
    """Read-only financial outcome assessment of one payment. Never a finalization."""

    approval_id: str
    provider: str | None
    rail: str | None
    status: FinancialOutcomeStatus
    reported_outcome: ReportedOutcome | None
    reporting_sources: tuple[str, ...]
    independence: Independence | None
    stages: tuple[StageAssessment, ...]
    conflict_reasons: tuple[str, ...]
    uncertainty_reasons: tuple[str, ...]
    notes: tuple[str, ...]
    pending_observations: int
    unavailable_capabilities: tuple[str, ...]
    investigation_required: bool
    verified: Literal[False] = False
    completion_established: Literal[False] = False
    settlement_established: Literal[False] = False
    resubmission_safe: Literal[False] = False

    def stage(self, stage: AuthorityStage) -> StageAssessment:
        return next(s for s in self.stages if s.stage == stage)


@dataclass(frozen=True)
class PaymentFacts:
    """Facts the shared assessment needs that no provider supplies."""

    approval_id: str
    intent_recorded: bool
    authorized: bool


# --- Shared assessment ----------------------------------------------------------------------


def assess_interpretation(
    facts: PaymentFacts,
    capabilities: ProviderCapabilities | None,
    interpretation: ProviderInterpretation,
) -> FinancialAuthorityAssessment:
    """Map a provider interpretation onto the shared status and authority ladder.

    Pure and deterministic. It never inspects provider result codes. A reporting source
    the provider never declared is a conflict, so a fabricated "settlement report" or any
    other unknown source cannot raise an outcome. Corroboration needs two different
    declared outcome-reporting sources, at least one of them a provider response to our
    own authenticated request, with no conflict and no uncertainty.
    """

    conflicts = list(interpretation.conflict_reasons)
    uncertain = list(interpretation.uncertainty_reasons)
    notes: list[str] = []
    profiles: list[EvidenceSourceProfile] = []
    for source in interpretation.reporting_sources:
        profile = capabilities.profile(source) if capabilities is not None else None
        if profile is None or not profile.reports_customer_outcome:
            conflicts.append(UNDECLARED_SOURCE_REASON)
        else:
            profiles.append(profile)
    if interpretation.pending_observations:
        uncertain.append(PENDING_RETAINED_REASON)
    if not facts.authorized and interpretation.dispatch_state != "none":
        conflicts.append(UNAUTHORIZED_PAYMENT_REASON)

    reported = interpretation.reported_outcome
    has_conflict = bool(conflicts) or interpretation.classification == "conflicting_evidence"
    corroborated = (
        reported is not None
        and not has_conflict
        and not uncertain
        and interpretation.classification == "outcome_reported"
        and len({p.source for p in profiles}) >= 2
        and any(p.trust != "sender_authenticated_not_provider" for p in profiles)
    )
    independence: Independence | None = None
    if reported is not None and profiles and not has_conflict:
        if len({p.source for p in profiles}) < 2:
            independence = "single_source"
        elif len({p.provenance for p in profiles}) == 1:
            independence = "shared_provider_provenance"
            notes.append(SHARED_PROVENANCE_NOTE)
        else:
            independence = "independent_provenance"

    status = _status(interpretation, has_conflict=has_conflict, corroborated=corroborated)
    if status == "assessment_unavailable" or has_conflict:
        reported = None
        independence = None
    investigation = interpretation.investigation_required or status in {
        "conflicting_evidence",
        "reconciliation_required",
        "delivery_uncertain",
        "assessment_unavailable",
    }
    if reported is not None and uncertain:
        investigation = True

    return FinancialAuthorityAssessment(
        approval_id=facts.approval_id,
        provider=capabilities.provider if capabilities is not None else None,
        rail=capabilities.rail if capabilities is not None else None,
        status=status,
        reported_outcome=reported,
        reporting_sources=tuple(sorted(set(interpretation.reporting_sources))),
        independence=independence,
        stages=_stages(
            facts,
            capabilities,
            interpretation,
            status=status,
            has_conflict=has_conflict,
            corroborated=corroborated,
        ),
        conflict_reasons=tuple(dict.fromkeys(conflicts)),
        uncertainty_reasons=tuple(dict.fromkeys(uncertain)),
        notes=tuple(notes),
        pending_observations=interpretation.pending_observations,
        unavailable_capabilities=(
            capabilities.unavailable_capabilities
            if capabilities is not None
            else (NO_INTERPRETER_REASON,)
        ),
        investigation_required=investigation,
    )


def _status(
    interpretation: ProviderInterpretation, *, has_conflict: bool, corroborated: bool
) -> FinancialOutcomeStatus:
    classification = interpretation.classification
    if classification == "unavailable":
        return "assessment_unavailable"
    if has_conflict:
        return "conflicting_evidence"
    if classification == "no_dispatch":
        return "insufficient_evidence"
    if interpretation.pending_observations or classification == "requires_review":
        # Unattributed provider evidence exists for this payment: nothing is concluded.
        return "reconciliation_required"
    if classification == "outcome_reported":
        if corroborated:
            return "provider_observations_corroborated"
        if interpretation.reported_outcome == "success":
            return "customer_success_reported_unverified"
        if interpretation.reported_outcome == "failure":
            return "customer_failure_reported_unverified"
        return "reconciliation_required"
    simple: dict[InterpretedClassification, FinancialOutcomeStatus] = {
        "not_dispatched": "not_dispatched",
        "provider_rejected_request": "provider_rejected_request",
        "delivery_uncertain": "delivery_uncertain",
        "awaiting_customer_outcome": "customer_outcome_pending",
    }
    return simple.get(classification, "reconciliation_required")


def _stages(
    facts: PaymentFacts,
    capabilities: ProviderCapabilities | None,
    interpretation: ProviderInterpretation,
    *,
    status: FinancialOutcomeStatus,
    has_conflict: bool,
    corroborated: bool,
) -> tuple[StageAssessment, ...]:
    unavailable = status == "assessment_unavailable"
    dispatch = interpretation.dispatch_state

    def ladder(state: StageState, *reasons: str) -> tuple[StageState, tuple[str, ...]]:
        return (
            ("uncertain", ("assessment_unavailable",))
            if unavailable and state != "unsupported"
            else (state, reasons)
        )

    submitted: dict[DispatchState, tuple[StageState, tuple[str, ...]]] = {
        "none": ("not_established", ("no_dispatch",)),
        "not_submitted": ("not_established", ("request_not_submitted",)),
        "submitted": ("uncertain", ("delivery_unknown",)),
        "uncertain": ("uncertain", ("delivery_unknown",)),
        "acknowledged": ("established", ()),
        "rejected": ("established", ()),
    }
    acknowledged: dict[DispatchState, tuple[StageState, tuple[str, ...]]] = {
        "none": ("not_established", ("no_dispatch",)),
        "not_submitted": ("not_established", ("request_not_submitted",)),
        "submitted": ("uncertain", ("delivery_unknown",)),
        "uncertain": ("uncertain", ("delivery_unknown",)),
        "acknowledged": ("established", ()),
        "rejected": ("not_established", ("provider_rejected_request",)),
    }
    if has_conflict:
        reported_stage: tuple[StageState, tuple[str, ...]] = ("contradicted", ("conflicting",))
        corroborated_stage: tuple[StageState, tuple[str, ...]] = ("contradicted", ("conflicting",))
    else:
        if interpretation.reported_outcome is not None:
            reported_stage = ("established", ())
        elif interpretation.pending_observations:
            reported_stage = ("uncertain", (PENDING_RETAINED_REASON,))
        else:
            reported_stage = ("not_established", ("no_reported_outcome",))
        corroborated_stage = (
            ("established", ())
            if corroborated
            else ("not_established", ("no_corroborating_provider_source",))
        )

    def authority(declared: str | None, missing: str) -> tuple[StageState, tuple[str, ...]]:
        if capabilities is None:
            return ("unsupported", (NO_INTERPRETER_REASON,))
        if declared is None:
            return ("unsupported", (missing,))
        return ("not_established", (AUTHORITY_NOT_IMPLEMENTED,))

    states: dict[AuthorityStage, tuple[StageState, tuple[str, ...]]] = {
        "payment_intent_created": (
            ("established", ()) if facts.intent_recorded else ("not_established", ())
        ),
        "payment_authorized": (
            ("established", ())
            if facts.authorized
            else ("not_established", (UNAUTHORIZED_PAYMENT_REASON,))
        ),
        "provider_request_submitted": submitted[dispatch],
        "provider_request_acknowledged": acknowledged[dispatch],
        "customer_outcome_reported": reported_stage,
        "provider_outcome_corroborated": corroborated_stage,
        "financial_movement_reconciled": authority(
            capabilities.reconciliation_source if capabilities else None,
            "no_reconciliation_source",
        ),
        "financial_completion_established": authority(
            capabilities.completion_authority if capabilities else None,
            "no_completion_authority",
        ),
        "settlement_established": authority(
            capabilities.settlement_authority if capabilities else None,
            "no_settlement_authority",
        ),
    }
    result: list[StageAssessment] = []
    for stage in AUTHORITY_STAGES:
        state, reasons = states[stage]
        if stage not in ("payment_intent_created", "payment_authorized"):
            state, reasons = ladder(state, *reasons)
        result.append(StageAssessment(stage, state, reasons))
    return tuple(result)


# --- M-Pesa (Daraja STK Push) ----------------------------------------------------------------

MPESA_OPERATIONAL_RECORDS = "mpesa_daraja_operational_records"

MPESA_CAPABILITIES = ProviderCapabilities(
    provider="daraja",
    rail="mpesa",
    sources=(
        EvidenceSourceProfile(
            source=INITIATION_SOURCE,
            kind="request_acknowledgement",
            trust="provider_response_to_authenticated_request",
            provenance=MPESA_OPERATIONAL_RECORDS,
            reports_customer_outcome=False,
        ),
        EvidenceSourceProfile(
            source=CALLBACK_SOURCE,
            kind="asynchronous_notification",
            trust="sender_authenticated_not_provider",
            provenance=MPESA_OPERATIONAL_RECORDS,
            reports_customer_outcome=True,
        ),
        EvidenceSourceProfile(
            source=STK_PUSH_QUERY_SOURCE,
            kind="status_query",
            trust="provider_response_to_authenticated_request",
            provenance=MPESA_OPERATIONAL_RECORDS,
            reports_customer_outcome=True,
        ),
    ),
    reconciliation_source=None,
    completion_authority=None,
    settlement_authority=None,
    unavailable_capabilities=(
        "stk_callback_not_provider_signed",
        "transaction_status_result_not_ingested",
        "no_statement_or_pull_transactions_integration",
        "no_settlement_report_integration",
    ),
)
"""What the current M-Pesa integration can and cannot establish.

The STK callback and the STK Push Query both report from Daraja's own operational
records, so their agreement is ``shared_provider_provenance``. The Transaction Status
API's synchronous response only acknowledges the query (its result goes to an
un-ingested ``ResultURL``), and no statement, pull-transactions or settlement report is
integrated. No documented Daraja guarantee is assumed to make any of them authoritative.
"""

_DISPATCH_STATES: dict[str, DispatchState] = {
    "reserved": "not_submitted",
    "refused": "not_submitted",
    "dispatch_started": "submitted",
    "acknowledged": "acknowledged",
    "provider_rejected": "rejected",
    "uncertain": "uncertain",
}
_CLASSIFICATIONS: dict[str, InterpretedClassification] = {
    "no_dispatch": "no_dispatch",
    "not_dispatched": "not_dispatched",
    "provider_rejected_request": "provider_rejected_request",
    "delivery_uncertain": "delivery_uncertain",
    "awaiting_customer_outcome": "awaiting_customer_outcome",
    "callback_observed_unverified": "outcome_reported",
    "provider_query_observed": "outcome_reported",
    "provider_outcome_corroborated": "outcome_reported",
    "conflicting_evidence": "conflicting_evidence",
    "verification_required": "requires_review",
    "assessment_unavailable": "unavailable",
}


class ProviderOutcomeInterpreter(Protocol):
    """Turns one provider's persisted evidence for a payment into shared terms."""

    capabilities: ProviderCapabilities

    def interpret(
        self, session_factory: SessionFactory, approval_id: str, operation_id: str | None
    ) -> ProviderInterpretation: ...


class MpesaOutcomeInterpreter:
    """M-Pesa interpretation built on the E3.5a dispatch assessment, plus retained callbacks."""

    capabilities = MPESA_CAPABILITIES

    def __init__(
        self,
        dispatch_assessment: Callable[
            [SessionFactory, str], DispatchVerification
        ] = assess_dispatch_verification,
    ) -> None:
        self._dispatch_assessment = dispatch_assessment

    def interpret(
        self, session_factory: SessionFactory, approval_id: str, operation_id: str | None
    ) -> ProviderInterpretation:
        # Retained callbacks are read *before* the evidence: a callback attributed in
        # between is then seen both as pending and as evidence (conservative), never as
        # neither.
        try:
            pending = (
                pending_retained_callbacks(session_factory, operation_id)
                if operation_id is not None
                else 0
            )
        except InfrastructureUnavailableError:
            return ProviderInterpretation("unavailable", "uncertain", investigation_required=True)
        verification = self._dispatch_assessment(session_factory, approval_id)
        return ProviderInterpretation(
            classification=_CLASSIFICATIONS[verification.category],
            dispatch_state=(
                _DISPATCH_STATES.get(verification.dispatch_status, "uncertain")
                if verification.dispatch_status is not None
                else ("uncertain" if verification.category == "assessment_unavailable" else "none")
            ),
            reported_outcome=verification.reported_outcome,
            reporting_sources=verification.reporting_sources,
            conflict_reasons=verification.conflict_reasons,
            uncertainty_reasons=_relevant_uncertainty(verification),
            pending_observations=pending,
            investigation_required=verification.investigation_required,
        )


def _relevant_uncertainty(verification: DispatchVerification) -> tuple[str, ...]:
    # E2.3b always notes that a submitted payment has no result yet; that is the normal
    # "pending" state, not uncertainty about evidence that exists.
    return tuple(
        r for r in verification.uncertainty_reasons if r != "submission_without_provider_result"
    )


def pending_retained_callbacks(session_factory: SessionFactory, operation_id: str) -> int:
    """Retained M-Pesa callbacks registered to ``operation_id`` that are not yet attributed.

    Counts only; no retained field (and never the restricted receipt) leaves this query.
    """

    attributed = (
        select(ProviderCallbackCorrelationModel.intake_id)
        .where(
            ProviderCallbackCorrelationModel.intake_id == ProviderCallbackIntakeModel.intake_id,
            ProviderCallbackCorrelationModel.outcome == "correlated",
        )
        .exists()
    )
    try:
        with session_factory() as session:
            return int(
                session.scalar(
                    select(func.count())
                    .select_from(ProviderCallbackIntakeModel)
                    .join(
                        PaymentCheckoutOwnershipModel,
                        and_(
                            PaymentCheckoutOwnershipModel.checkout_request_id
                            == ProviderCallbackIntakeModel.provider_reference,
                            PaymentCheckoutOwnershipModel.owner_type == GOVERNED_OWNER,
                            PaymentCheckoutOwnershipModel.owner_id == operation_id,
                        ),
                    )
                    .where(ProviderCallbackIntakeModel.provider == MPESA_PROVIDER, ~attributed)
                )
                or 0
            )
    except SQLAlchemyError as exc:
        raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc


# --- Issuer-scoped read ----------------------------------------------------------------------


@dataclass(frozen=True)
class _ScopedPayment:
    approval_id: str
    approval_status: str
    payload_hash: str
    operation_id: str | None
    dispatch_payload_hash: str | None
    provider: str | None
    rail: str | None


@dataclass
class FinancialOutcomeAuthorityService:
    """Issuer-scoped, read-only financial outcome assessment for a verified human.

    Internal: no route, MCP tool, container field or worker builds it. The operator must
    pass the existing ``VerifiedReviewer`` rules (OIDC-JWKS human, approver role, trusted
    issuer); application principals and MCP agents are refused. A payment is visible only
    if a verified human of the operator's own issuer approved it (the recovery-case and
    retained-callback rule). Unknown and out-of-scope payments both return ``None``.
    """

    session_factory: SessionFactory
    trusted_operator_issuers: Iterable[str] = ()
    interpreters: tuple[ProviderOutcomeInterpreter, ...] = field(
        default_factory=lambda: (MpesaOutcomeInterpreter(),)
    )

    def assess(
        self, approval_id: str, *, operator: OperatorIdentity
    ) -> FinancialAuthorityAssessment | None:
        actor = VerifiedReviewer.from_identity(
            operator, trusted_issuers=normalize_trusted_issuers(set(self.trusted_operator_issuers))
        )
        payment = self._in_scope(approval_id, actor.issuer)
        if payment is None:
            return None
        facts = PaymentFacts(
            approval_id=payment.approval_id,
            intent_recorded=True,
            authorized=payment.approval_status == "approved",
        )
        if payment.operation_id is None:
            return assess_interpretation(facts, None, ProviderInterpretation("no_dispatch", "none"))
        interpreter = next(
            (
                i
                for i in self.interpreters
                if (i.capabilities.provider, i.capabilities.rail)
                == (payment.provider, payment.rail)
            ),
            None,
        )
        if interpreter is None:
            # Never fall back to another provider's semantics.
            return assess_interpretation(
                facts,
                None,
                ProviderInterpretation(
                    "requires_review",
                    "uncertain",
                    uncertainty_reasons=(NO_INTERPRETER_REASON,),
                    investigation_required=True,
                ),
            )
        if payment.dispatch_payload_hash != payment.payload_hash:
            return assess_interpretation(
                facts,
                interpreter.capabilities,
                ProviderInterpretation(
                    "conflicting_evidence",
                    "uncertain",
                    conflict_reasons=(DISPATCH_BINDING_REASON,),
                    investigation_required=True,
                ),
            )
        interpretation = interpreter.interpret(
            self.session_factory, payment.approval_id, payment.operation_id
        )
        return assess_interpretation(facts, interpreter.capabilities, interpretation)

    def _in_scope(self, approval_id: str, issuer: str) -> _ScopedPayment | None:
        """Existence and issuer scope decided by one statement (as ``get_case_in_scope``).

        Unknown and out-of-scope payments both stop at the first statement with no other
        lookup. Only an in-scope payment's dispatch and attempt are read afterwards.
        """

        try:
            with self.session_factory() as session:
                approval = session.scalars(
                    select(ApprovalRequestModel).where(
                        ApprovalRequestModel.approval_id == approval_id,
                        approved_by_issuer(
                            ApprovalRequestModel.approval_id,
                            ApprovalRequestModel.payload_hash,
                            issuer,
                        ),
                    )
                ).one_or_none()
                if approval is None:
                    return None
                operation = session.scalars(
                    select(PaymentDispatchOperationModel).where(
                        PaymentDispatchOperationModel.approval_id == approval.approval_id
                    )
                ).one_or_none()
                attempt = (
                    session.get(PaymentExecutionAttemptModel, operation.attempt_id)
                    if operation is not None
                    else None
                )
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc
        return _ScopedPayment(
            approval_id=approval.approval_id,
            approval_status=approval.status,
            payload_hash=approval.payload_hash,
            operation_id=operation.operation_id if operation is not None else None,
            dispatch_payload_hash=operation.payload_hash if operation is not None else None,
            provider=attempt.provider if attempt is not None else None,
            rail=attempt.rail if attempt is not None else None,
        )
