"""Controlled, single-dispatch provider submission of prepared payments (Slice E3.2).

``PaymentSubmissionService.submit`` sends one E3.1-prepared payment to the provider at
most once, through the existing ``PaymentProviderProtocol`` adapter
(``DarajaPaymentProvider`` in practice):

1. The caller must be the trusted internal execution service. Since E3.3c the only
   accepted proof is a ``VerifiedExecutionIdentity`` that the service's own
   ``ExecutionAuthenticator`` minted from a verified OIDC JWKS token (app-only, execution
   audience and role, allowlisted subject) and still verifies. Caller-built identity
   objects are refused, and (E3.4a) the service's ``worker_id`` must be the claim
   owner derived from that identity (``execution_owner_id``). Humans approve payments;
   they cannot dispatch them. A claim token alone is never permission to dispatch.
2. In one locked transaction: load the persisted preparation, lock its claim, require
   this worker to own the claim and the presented token to match it, re-verify the
   attempt, the approval and the canonical payload against the preparation, then
   reserve the single ``payment_dispatch_operations`` row (``reserved``). Commit.
3. In a second locked transaction: re-verify, write ``submission_started`` evidence and
   move the operation to ``dispatch_started``. Commit. This is the external-call
   boundary; from here the provider may have received the request.
4. With no transaction open and no lock held, call the provider once, with the request
   built only from the immutable approved payload. The caller supplies no amount,
   destination or provider identifier.
5. In a third transaction, record the observation as E2.1 evidence (unverified) and
   move the operation to ``acknowledged``, ``provider_rejected`` or ``uncertain``.

Safety rules:

* An operation that reached ``dispatch_started`` is never dispatched again, whatever
  happens next (crash before or after HTTP, a timeout, a database failure). Replays
  report it and call nothing. A ``reserved`` operation never crossed the boundary, so
  only the same submission key can continue it; any other key is refused.
* A provider timeout or transport failure is ``uncertain``, never a rejection and never
  retry eligibility. A ``CheckoutRequestID`` is recorded only when the provider returned
  one; none is ever manufactured.
* Since E3.5b a recorded ``CheckoutRequestID`` is registered in
  ``payment_checkout_ownership`` by the database in the same transaction. If the
  provider returns one that another payment already owns, ownership is never
  transferred: the operation becomes ``uncertain`` (``provider_identifier_collision``)
  with the provider's response kept as evidence *without* the colliding identifier, so
  nothing correlates or queries this payment by another payment's identifier. It is not
  treated as a failure, and nothing is retried.
* No result establishes completion, settlement or safe resubmission. Claims are never
  released, taken over or reassigned. Nothing is scheduled or retried.
* Since E3.6b.3a every reservation is bound to the adapter's ``IntegrationAccountScope``
  (the provider account the payment is sent through), read before reserving and stored
  with the reservation; migration 0021 makes it immutable. Without a scope, or with one
  for another provider or rail than the attempt's, nothing is reserved. The scope gates
  only reserving and continuing a ``reserved`` operation: an authorized replay of one
  that crossed the boundary (or was refused) reports its durable state whatever account
  the adapter reports now, and calls nothing. Before the
  boundary the adapter's current scope must equal the reserved one, or nothing is
  written or sent; a reservation can then continue only with its own submission key and
  the same account. The reserved scope is passed to the adapter, which refuses before
  any provider contact if its request would use another account; past the boundary that
  refusal is recorded as ``uncertain`` and never resent. Account identifiers are never
  logged or put in a refusal reason.
* Since E3.6b.3b the account must also be the one the human approved: the approval
  payload (v2) embeds it under the same digest. A new reservation, the continuation of a
  ``reserved`` one and the boundary all require the adapter's scope (and the reserved
  scope) to equal the approved one (``integration_account_not_approved``); a legacy v1
  approval covers no account and never authorizes new execution
  (``approval_account_unbound``). Nothing is written or sent on refusal. Crossed
  operations are still replayed from their durable record before any of this.
* Nothing in the application container, HTTP routes or MCP tools builds or calls this
  service, and governed execution stays unavailable (``GOVERNED_EXECUTION_ENABLED`` is refused).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.postgres_repository import (
    STORAGE_UNAVAILABLE_MESSAGE,
    UNIQUE_VIOLATION_SQLSTATE,
    ApprovalIntegrityError,
    _begin_locked_transaction,
    _verify_payload_integrity,
)
from app.auth.execution_identity import (
    ExecutionAuthenticator,
    ExecutionPrincipal,
    VerifiedExecutionIdentity,
    execution_owner_id,
)
from app.daraja.client import (
    CircuitBreakerOpenError,
    DarajaProviderError,
    provider_identifier,
    stk_push_response_code,
)
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.account_scope import (
    AccountScopeMismatchError,
    IntegrationAccountScope,
    stored_account_scope,
)
from app.payments.execution_claims import (
    EXECUTABLE_PAYMENT_ACTIONS,
    MAX_WORKER_ID_LENGTH,
)
from app.payments.execution_evidence import (
    ClaimOwnershipError,
    EvidenceOutcome,
    PostgresExecutionEvidenceRepository,
    ProviderObservationSource,
    UncertaintyReason,
    _verify_claim_token,
)
from app.payments.execution_preparation import PaymentIntent, _resolve_intent
from app.payments.providers import PaymentInitiationResponse, PaymentProviderProtocol
from app.storage.database import SessionFactory
from app.storage.models import (
    ApprovalRequestModel,
    PaymentDispatchOperationModel,
    PaymentExecutionAttemptModel,
    PaymentExecutionClaimModel,
    PaymentExecutionEvidenceModel,
    PaymentExecutionPreparationModel,
)

EXECUTION_PRINCIPAL_TYPE = "application"
EXECUTION_AUTHENTICATION_METHOD = "oidc_jwks"
ACCEPTED_RESPONSE_CODE = "0"
CHECKOUT_COLLISION = "provider_identifier_collision"
OWNERSHIP_CONSTRAINT = "pk_payment_checkout_ownership"
INITIATION_SOURCE: ProviderObservationSource = "provider_initiation_response"
SUBMISSION_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
RESPONSE_CODE_PATTERN = re.compile(r"^[0-9]{1,32}$")
PROVIDER_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
"""Shape of a Daraja CheckoutRequestID / MerchantRequestID (e.g. ``ws_CO_...``)."""
SUBMISSION_KEY_CONSTRAINT = "uq_payment_dispatch_operations_submission_key"
MAX_RESULT_CODE_LENGTH = 32
MAX_IDENTIFIER_LENGTH = 128
MAX_DESCRIPTION_LENGTH = 255
CROSSED_BOUNDARY: frozenset[str] = frozenset(
    {"dispatch_started", "acknowledged", "provider_rejected", "uncertain"}
)

DispatchStatus = Literal[
    "reserved", "dispatch_started", "acknowledged", "provider_rejected", "uncertain", "refused"
]
SubmissionStatus = Literal[
    "acknowledged",
    "provider_rejected",
    "uncertain",
    "outcome_unrecorded",
    "dispatch_in_doubt",
    "dispatch_exists",
    "refused_before_dispatch",
    "execution_not_authorized",
    "invalid_submission_key",
    "submission_key_in_use",
    "preparation_not_found",
    "claim_not_owned",
    "claim_token_invalid",
    "preparation_binding_invalid",
    "payload_integrity_failure",
    "intent_not_resolvable",
    "attempt_has_prior_evidence",
    "integration_account_unavailable",
    "integration_account_inconsistent",
    "integration_account_mismatch",
    "integration_account_not_approved",
    "approval_account_unbound",
    "storage_unavailable",
]

REASONS: dict[str, str] = {
    "acknowledged": "Provider accepted the request; the payment outcome is not established.",
    "provider_rejected": "Provider reported that it did not accept the request.",
    "uncertain": "The provider call may have reached the provider; the outcome is unknown.",
    "outcome_unrecorded": "The provider was called but its outcome could not be recorded.",
    "dispatch_in_doubt": "Dispatch already crossed the provider boundary; it is never resent.",
    "dispatch_exists": "This payment already has a dispatch operation.",
    "refused_before_dispatch": "Dispatch was refused before any provider call.",
    "execution_not_authorized": "Caller is not the authorized payment execution service.",
    "invalid_submission_key": "Submission key is missing or malformed.",
    "submission_key_in_use": "Submission key is already used by another payment.",
    "preparation_not_found": "Payment preparation was not found.",
    "claim_not_owned": "This worker does not own the execution claim.",
    "claim_token_invalid": "Claim token does not match the execution claim.",
    "preparation_binding_invalid": "Preparation, claim, attempt or approval do not match.",
    "payload_integrity_failure": "Approved payment payload failed its integrity check.",
    "intent_not_resolvable": "Approved payload does not describe exactly one payment intent.",
    "attempt_has_prior_evidence": "Execution attempt already has evidence; it is never resent.",
    "integration_account_unavailable": "The payment provider reports no account scope; "
    "nothing was reserved or sent.",
    "integration_account_inconsistent": "The provider account scope is not for this "
    "payment's provider and rail; nothing was reserved or sent.",
    "integration_account_mismatch": "The provider account differs from the account this "
    "dispatch was reserved for; nothing was sent.",
    "integration_account_not_approved": "The provider account is not the account the human "
    "approval covers; nothing was reserved or sent.",
    "approval_account_unbound": "The approval covers no provider account (a legacy "
    "approval); it never authorizes new execution and nothing was sent.",
    "storage_unavailable": "Execution storage is unavailable; nothing was sent by this call.",
}


class DispatchOperationRecord(BaseModel):
    """Read-only view of a dispatch operation. Never includes the claim token.

    ``account_scope`` is the provider account the reservation is bound to, or ``None``
    for a reservation from before migration 0021, whose account is unknown and is never
    inferred from current configuration.
    """

    model_config = ConfigDict(frozen=True, arbitrary_types_allowed=True)

    operation_id: str
    preparation_id: str
    intent_key: str
    approval_id: str
    payload_hash: str
    claim_id: str
    attempt_id: str
    submission_key: str
    status: DispatchStatus
    executor_worker: str
    requested_by_issuer: str
    requested_by_subject: str
    requested_by_authentication_method: str
    requested_by_principal_type: str
    reserved_at: datetime
    dispatch_started_at: datetime | None
    finished_at: datetime | None
    submission_evidence_id: str | None
    outcome_evidence_id: str | None
    checkout_request_id: str | None
    merchant_request_id: str | None
    response_code: str | None
    failure_classification: str | None
    account_scope: IntegrationAccountScope | None = None


@dataclass(frozen=True)
class SubmissionResult:
    """Structured dispatch result. Never claims completion, settlement or safe resend.

    ``dispatched`` is true only when *this call* invoked the provider.
    ``provider_call_may_have_occurred`` is true once any call crossed the boundary.
    ``provider_checkout_request_id`` is set only for ``outcome_unrecorded`` and for an
    identifier collision: the value the provider returned but that could not be stored
    on this payment.
    """

    status: SubmissionStatus
    reason: str
    dispatched: bool
    provider_call_may_have_occurred: bool
    replayed: bool = False
    operation: DispatchOperationRecord | None = None
    provider_checkout_request_id: str | None = None
    completion_established: Literal[False] = False
    settlement_established: Literal[False] = False
    resubmission_safe: Literal[False] = False


@dataclass(frozen=True)
class _Context:
    preparation: PaymentExecutionPreparationModel
    intent: PaymentIntent
    attempt_provider: str
    attempt_rail: str


@dataclass(frozen=True)
class _Started:
    context: _Context
    account_scope: IntegrationAccountScope


@dataclass(frozen=True)
class _ProviderOutcome:
    """What the single provider call returned, classified conservatively."""

    status: Literal["acknowledged", "provider_rejected", "uncertain"]
    response_code: str | None = None
    response_description: str | None = None
    checkout_request_id: str | None = None
    merchant_request_id: str | None = None
    failure_classification: str | None = None
    uncertainty_reason: UncertaintyReason | None = None
    """Set when no provider response was observed (``outcome_unknown`` evidence)."""


class _Invalid(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(self, status: SubmissionStatus, *, terminal: bool = False) -> None:
        super().__init__(status)
        self.status: SubmissionStatus = status
        self.terminal = terminal


class _Stop(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(self, result: SubmissionResult) -> None:
        super().__init__(result.status)
        self.result = result


class PaymentSubmissionService:
    """Dispatch prepared payments at most once, as the trusted execution service."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        worker_id: str,
        provider: PaymentProviderProtocol,
        execution_authenticator: ExecutionAuthenticator | None,
    ) -> None:
        """Create the service for ``worker_id``, set by trusted internal wiring.

        ``worker_id`` must own the claims it dispatches. Execution authority is granted
        only to identities that ``execution_authenticator`` minted and still verifies.
        Without an authenticator, or with one that is not fully configured, every
        dispatch is refused (fail closed).
        """

        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if worker_id != worker_id.strip() or len(worker_id) > MAX_WORKER_ID_LENGTH:
            raise ValueError("worker_id must be trimmed and at most 255 characters")
        self._session_factory = session_factory
        self._worker_id = worker_id
        self._provider = provider
        self._attempts = PostgresExecutionEvidenceRepository(session_factory)
        self._authenticator = execution_authenticator

    def submit(
        self,
        preparation_id: str,
        *,
        claim_token: str,
        submission_key: str,
        executor: VerifiedExecutionIdentity,
    ) -> SubmissionResult:
        """Dispatch the prepared payment at most once, or refuse or report its state."""

        principal = self._authorize(executor)
        if principal is None:
            return _result("execution_not_authorized")
        # E3.4a: this service may act only as the claim owner bound to the authenticated
        # executor, so no executor can borrow another principal's worker identity.
        if self._worker_id != execution_owner_id(principal):
            return _result("execution_not_authorized")
        if not isinstance(submission_key, str) or not SUBMISSION_KEY_PATTERN.fullmatch(
            submission_key
        ):
            return _result("invalid_submission_key")
        if not isinstance(claim_token, str):
            return _result("claim_token_invalid")
        # The account the adapter will send through. Reading it never contacts the
        # provider. It is required only to reserve or to continue a ``reserved``
        # operation (``_reserve``), never to report one that already crossed the
        # boundary: that is replayed from its durable record whatever the adapter reports.
        account_scope = self._adapter_scope()

        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                operation = self._reserve(
                    session, preparation_id, claim_token, submission_key, principal, account_scope
                )
        except _Stop as stop:
            return stop.result
        except IntegrityError as exc:
            if _constraint_name(exc) == SUBMISSION_KEY_CONSTRAINT:
                return _result("submission_key_in_use")
            return _result("storage_unavailable")
        except SQLAlchemyError:
            return _result("storage_unavailable")

        if operation.status != "reserved":
            return _replay(operation)
        return self._dispatch(preparation_id, operation.operation_id, claim_token)

    def get_operation(self, preparation_id: str) -> DispatchOperationRecord | None:
        """Return the dispatch operation for ``preparation_id``, or ``None``."""

        try:
            with self._session_factory() as session:
                model = session.scalars(
                    select(PaymentDispatchOperationModel).where(
                        PaymentDispatchOperationModel.preparation_id == preparation_id
                    )
                ).one_or_none()
                return None if model is None else _to_record(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    # --- Phases -------------------------------------------------------------------------

    def _reserve(
        self,
        session: Session,
        preparation_id: str,
        claim_token: str,
        submission_key: str,
        principal: ExecutionPrincipal,
        account_scope: IntegrationAccountScope | None,
    ) -> DispatchOperationRecord:
        try:
            context = self._validate(session, preparation_id, claim_token)
        except _Invalid as invalid:
            raise _Stop(_result(invalid.status)) from None

        existing = _lock_operation(session, preparation_id)
        if existing is not None:
            record = _to_record(existing)
            if existing.submission_key != submission_key:
                raise _Stop(
                    _result(
                        "dispatch_exists",
                        operation=record,
                        may_have_occurred=existing.status in CROSSED_BOUNDARY,
                    )
                )
            if existing.status != "reserved":
                # Crossed the boundary (or refused): replayed from the durable record,
                # whatever account the adapter reports now. Nothing is sent.
                return record
            if account_scope is None:
                raise _Stop(_result("integration_account_unavailable", operation=record))
            if record.account_scope != account_scope:
                # Never replaced: only the reserved account may continue it.
                raise _Stop(_result("integration_account_mismatch", operation=record))
            refusal = _approved_account_refusal(context.intent.account_scope, record.account_scope)
            if refusal is not None:
                raise _Stop(_result(refusal, operation=record))
            return record
        if account_scope is None:
            raise _Stop(_result("integration_account_unavailable"))
        refusal = _approved_account_refusal(context.intent.account_scope, account_scope)
        if refusal is not None:
            raise _Stop(_result(refusal))
        if (account_scope.provider, account_scope.rail) != (
            context.attempt_provider,
            context.attempt_rail,
        ):
            # Never corrected silently: the adapter is not for this payment's provider.
            raise _Stop(_result("integration_account_inconsistent"))
        if _has_evidence(session, context.preparation.attempt_id):
            raise _Stop(_result("attempt_has_prior_evidence"))
        return _insert_operation(
            session,
            preparation=context.preparation,
            submission_key=submission_key,
            executor_worker=self._worker_id,
            principal=principal,
            account_scope=account_scope,
        )

    def _dispatch(
        self, preparation_id: str, operation_id: str, claim_token: str
    ) -> SubmissionResult:
        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                started = self._cross_boundary(session, preparation_id, operation_id, claim_token)
        except _Stop as stop:  # nothing was written
            return stop.result
        except SQLAlchemyError:
            # Not known to be committed, so the provider is not called. If the commit did
            # land, the operation is dispatch_started and every replay reports it in doubt.
            return _result("storage_unavailable")
        if isinstance(started, SubmissionResult):  # committed refusal (nothing sent)
            return started

        # Boundary committed; no transaction is open and no lock is held from here.
        outcome = self._call_provider(started.context.intent, started.account_scope)
        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                record, collided = _record_outcome(
                    session,
                    self._attempts,
                    operation_id=operation_id,
                    attempt_id=started.context.preparation.attempt_id,
                    claim_token=claim_token,
                    outcome=outcome,
                )
        except Exception:  # noqa: BLE001 - the outcome stays in doubt, never success
            return SubmissionResult(
                status="outcome_unrecorded",
                reason=REASONS["outcome_unrecorded"],
                dispatched=True,
                provider_call_may_have_occurred=True,
                provider_checkout_request_id=outcome.checkout_request_id,
            )
        if collided:
            return SubmissionResult(
                status="uncertain",
                reason=REASONS["uncertain"],
                dispatched=True,
                provider_call_may_have_occurred=True,
                operation=record,
                provider_checkout_request_id=outcome.checkout_request_id,
            )
        return SubmissionResult(
            status=outcome.status,
            reason=REASONS[outcome.status],
            dispatched=True,
            provider_call_may_have_occurred=True,
            operation=record,
        )

    def _cross_boundary(
        self, session: Session, preparation_id: str, operation_id: str, claim_token: str
    ) -> _Started | SubmissionResult:
        refusal: _Invalid | None = None
        try:
            context = self._validate(session, preparation_id, claim_token)
        except _Invalid as invalid:
            if not invalid.terminal:
                raise _Stop(_result(invalid.status)) from None
            refusal = invalid

        operation = _lock_operation(session, preparation_id)
        if operation is None or operation.operation_id != operation_id:  # pragma: no cover
            raise _Stop(_result("storage_unavailable"))
        if operation.status != "reserved":
            # A concurrent worker crossed (or refused) first.
            raise _Stop(_replay(_to_record(operation)))
        if refusal is None and _has_evidence(session, operation.attempt_id):
            refusal = _Invalid("attempt_has_prior_evidence", terminal=True)
        if refusal is not None:
            # Returned, not raised, so the terminal refusal is committed.
            _mark_refused(session, operation, refusal.status)
            return _result(
                "refused_before_dispatch", operation=_to_record(_reload(session, operation))
            )

        # The adapter's account now, under the operation lock, must be the reserved one.
        # A reservation without a scope (from before migration 0021) never crosses.
        reserved = _to_record(operation)
        current = self._adapter_scope()
        if current is None and reserved.account_scope is not None:
            raise _Stop(_result("integration_account_unavailable", operation=reserved))
        if current is None or reserved.account_scope is None or current != reserved.account_scope:
            raise _Stop(_result("integration_account_mismatch", operation=reserved))
        account_refusal = _approved_account_refusal(
            context.intent.account_scope, reserved.account_scope
        )
        if account_refusal is not None:
            raise _Stop(_result(account_refusal, operation=reserved))

        evidence = self._attempts.record_submission_started_within(
            session, operation.attempt_id, claim_token=claim_token
        )
        _mark_dispatch_started(session, operation, evidence.evidence.evidence_id)
        return _Started(context=context, account_scope=reserved.account_scope)

    def _call_provider(
        self, intent: PaymentIntent, account_scope: IntegrationAccountScope
    ) -> _ProviderOutcome:
        """Call the provider exactly once and classify what happened (never raises).

        The reserved account scope goes with the request; the adapter refuses before any
        provider contact if it would send through another account. That refusal is
        still past the boundary, so it is recorded as uncertain and never resent.
        """

        try:
            response = self._provider.initiate_payment(
                phone_number=intent.phone_number,
                amount=intent.amount,
                account_reference=intent.account_reference,
                description=intent.description,
                account_scope=account_scope,
            )
        except AccountScopeMismatchError:
            return _uncertain("integration_account_mismatch", "unexpected_error")
        except CircuitBreakerOpenError:
            return _uncertain("circuit_breaker_open", "connection_error")
        except DarajaProviderError as exc:
            if exc.error_category == "timeout":
                return _uncertain("timeout", "timeout")
            if exc.error_category == "provider_unavailable":
                return _uncertain("provider_unavailable", "connection_error")
            return _uncertain("provider_error", "unexpected_error")
        except Exception:  # noqa: BLE001 - any failure after the boundary is uncertainty
            return _uncertain("unexpected_error", "unexpected_error")
        return _classify_response(response)

    # --- Validation and authority -------------------------------------------------------

    def _adapter_scope(self) -> IntegrationAccountScope | None:
        """The adapter's account scope if it is a genuine scope; otherwise ``None``."""

        try:
            report = getattr(self._provider, "integration_account_scope", None)
            scope = report() if callable(report) else None
        except Exception:  # noqa: BLE001 - an adapter that cannot say has no scope
            return None
        return scope if isinstance(scope, IntegrationAccountScope) else None

    def _authorize(self, executor: object) -> ExecutionPrincipal | None:
        # Only an identity minted (and still verified) by this service's authenticator
        # counts. Caller-built OperatorIdentity objects, MCP_AGENT, bare subjects and
        # claim tokens never do.
        if self._authenticator is None:
            return None
        return self._authenticator.verify(executor)

    def _validate(self, session: Session, preparation_id: str, claim_token: str) -> _Context:
        preparation = session.get(PaymentExecutionPreparationModel, preparation_id)
        if preparation is None:
            raise _Invalid("preparation_not_found")
        claim = session.scalars(
            select(PaymentExecutionClaimModel)
            .where(PaymentExecutionClaimModel.claim_id == preparation.claim_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        if claim is None or (claim.approval_id, claim.payload_hash) != (
            preparation.approval_id,
            preparation.payload_hash,
        ):
            raise _Invalid("preparation_binding_invalid", terminal=True)
        if claim.claimed_by != self._worker_id:
            raise _Invalid("claim_not_owned")
        try:
            _verify_claim_token(claim, claim_token)
        except ClaimOwnershipError:
            raise _Invalid("claim_token_invalid") from None

        attempt = session.get(PaymentExecutionAttemptModel, preparation.attempt_id)
        if attempt is None or (
            attempt.claim_id,
            attempt.approval_id,
            attempt.payload_hash,
            attempt.idempotency_key,
        ) != (
            preparation.claim_id,
            preparation.approval_id,
            preparation.payload_hash,
            preparation.intent_key,
        ):
            raise _Invalid("preparation_binding_invalid", terminal=True)

        approval = session.get(ApprovalRequestModel, preparation.approval_id)
        if (
            approval is None
            or approval.payload_hash != preparation.payload_hash
            or approval.status != "approved"
            or approval.action not in EXECUTABLE_PAYMENT_ACTIONS
        ):
            raise _Invalid("preparation_binding_invalid", terminal=True)
        try:
            _verify_payload_integrity(approval)
        except ApprovalIntegrityError:
            raise _Invalid("payload_integrity_failure", terminal=True) from None
        intent = _resolve_intent(approval.payment_payload)
        if intent is None:
            raise _Invalid("intent_not_resolvable", terminal=True)
        if (intent.intent_key, intent.amount, intent.currency, intent.payload_hash()) != (
            preparation.intent_key,
            preparation.amount,
            preparation.currency,
            preparation.payload_hash,
        ):
            raise _Invalid("preparation_binding_invalid", terminal=True)
        return _Context(
            preparation=preparation,
            intent=intent,
            attempt_provider=attempt.provider,
            attempt_rail=attempt.rail,
        )


# --- Persistence helpers ----------------------------------------------------------------


def _insert_operation(
    session: Session,
    *,
    preparation: PaymentExecutionPreparationModel,
    submission_key: str,
    executor_worker: str,
    principal: ExecutionPrincipal,
    account_scope: IntegrationAccountScope,
) -> DispatchOperationRecord:
    operation_id = str(uuid4())
    session.add(
        PaymentDispatchOperationModel(
            operation_id=operation_id,
            preparation_id=preparation.preparation_id,
            intent_key=preparation.intent_key,
            approval_id=preparation.approval_id,
            payload_hash=preparation.payload_hash,
            claim_id=preparation.claim_id,
            attempt_id=preparation.attempt_id,
            submission_key=submission_key,
            status="reserved",
            executor_worker=executor_worker,
            requested_by_issuer=principal.issuer,
            requested_by_subject=principal.subject,
            requested_by_authentication_method=EXECUTION_AUTHENTICATION_METHOD,
            requested_by_principal_type=EXECUTION_PRINCIPAL_TYPE,
            reserved_at=func.clock_timestamp(),
            account_scope_version=account_scope.scope_version,
            account_provider=account_scope.provider,
            account_rail=account_scope.rail,
            account_environment=account_scope.environment,
            account_integration_id=account_scope.integration_account,
            account_collection_id=account_scope.collection_account,
            account_transaction_type=account_scope.transaction_type,
            account_scope_hash=account_scope.scope_hash,
        )
    )
    session.flush()
    created = session.scalars(
        select(PaymentDispatchOperationModel)
        .where(PaymentDispatchOperationModel.operation_id == operation_id)
        .execution_options(populate_existing=True)
    ).one()
    return _to_record(created)


def _mark_dispatch_started(
    session: Session, operation: PaymentDispatchOperationModel, submission_evidence_id: str
) -> None:
    operation.status = "dispatch_started"
    operation.dispatch_started_at = func.clock_timestamp()
    operation.submission_evidence_id = submission_evidence_id
    session.flush()


def _mark_refused(
    session: Session, operation: PaymentDispatchOperationModel, classification: str
) -> None:
    operation.status = "refused"
    operation.finished_at = func.clock_timestamp()
    operation.failure_classification = classification
    session.flush()


def _record_outcome(
    session: Session,
    attempts: PostgresExecutionEvidenceRepository,
    *,
    operation_id: str,
    attempt_id: str,
    claim_token: str,
    outcome: _ProviderOutcome,
) -> tuple[DispatchOperationRecord, bool]:
    """Append the observation as evidence and finish the operation, atomically.

    Returns the finished operation and whether the provider's ``CheckoutRequestID`` was
    already owned by another payment (an identifier collision).
    """

    operation = session.scalars(
        select(PaymentDispatchOperationModel)
        .where(PaymentDispatchOperationModel.operation_id == operation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()
    if operation.status != "dispatch_started":  # pragma: no cover - single boundary owner
        raise RuntimeError("Dispatch operation is not awaiting its outcome.")

    if outcome.uncertainty_reason is not None:
        evidence = attempts.record_outcome_unknown_within(
            session,
            attempt_id,
            claim_token=claim_token,
            reason=outcome.uncertainty_reason,
        )
        return _finish(session, operation, outcome, evidence), False
    try:
        # A savepoint: the database registers the identifier's owner when the operation
        # is flushed, and a collision must leave this transaction usable.
        with session.begin_nested():
            evidence = _observe_initiation(
                session, attempts, operation_id, attempt_id, claim_token, outcome
            )
            return _finish(session, operation, outcome, evidence), False
    except IntegrityError as exc:
        if not _is_ownership_collision(exc):
            raise
    # Another payment owns this identifier. Never transfer it, never attach this
    # response to that payment and never treat it as a failure: keep the response
    # without the identifier and leave the outcome uncertain for investigation.
    collision = _ProviderOutcome(
        status="uncertain",
        response_code=outcome.response_code,
        response_description=outcome.response_description,
        merchant_request_id=outcome.merchant_request_id,
        failure_classification=CHECKOUT_COLLISION,
    )
    evidence = _observe_initiation(
        session, attempts, operation_id, attempt_id, claim_token, collision
    )
    return _finish(session, operation, collision, evidence), True


def _observe_initiation(
    session: Session,
    attempts: PostgresExecutionEvidenceRepository,
    operation_id: str,
    attempt_id: str,
    claim_token: str,
    outcome: _ProviderOutcome,
) -> EvidenceOutcome:
    assert outcome.response_code is not None
    return attempts.record_provider_observation_within(
        session,
        attempt_id,
        source=INITIATION_SOURCE,
        observation_key=operation_id,
        result_code=outcome.response_code,
        result_description=outcome.response_description,
        checkout_request_id=outcome.checkout_request_id,
        merchant_request_id=outcome.merchant_request_id,
        claim_token=claim_token,
    )


def _is_ownership_collision(exc: IntegrityError) -> bool:
    diag = getattr(exc.orig, "diag", None)
    return getattr(diag, "constraint_name", None) == OWNERSHIP_CONSTRAINT


def _finish(
    session: Session,
    operation: PaymentDispatchOperationModel,
    outcome: _ProviderOutcome,
    evidence: EvidenceOutcome,
) -> DispatchOperationRecord:
    operation.status = outcome.status
    operation.finished_at = func.clock_timestamp()
    operation.outcome_evidence_id = evidence.evidence.evidence_id
    operation.checkout_request_id = outcome.checkout_request_id
    operation.merchant_request_id = outcome.merchant_request_id
    operation.response_code = outcome.response_code
    operation.failure_classification = outcome.failure_classification
    session.flush()
    return _to_record(_reload(session, operation))


def _lock_operation(session: Session, preparation_id: str) -> PaymentDispatchOperationModel | None:
    return session.scalars(
        select(PaymentDispatchOperationModel)
        .where(PaymentDispatchOperationModel.preparation_id == preparation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def _reload(
    session: Session, operation: PaymentDispatchOperationModel
) -> PaymentDispatchOperationModel:
    return session.scalars(
        select(PaymentDispatchOperationModel)
        .where(PaymentDispatchOperationModel.operation_id == operation.operation_id)
        .execution_options(populate_existing=True)
    ).one()


def _has_evidence(session: Session, attempt_id: str) -> bool:
    return (
        session.scalar(
            select(PaymentExecutionEvidenceModel.evidence_id)
            .where(PaymentExecutionEvidenceModel.attempt_id == attempt_id)
            .limit(1)
        )
        is not None
    )


# --- Classification and results ---------------------------------------------------------


def _classify_response(response: PaymentInitiationResponse) -> _ProviderOutcome:
    """Classify an initiation response exactly as reported; nothing is inferred.

    Defensive even against the adapter: the response code must be digits and each
    correlation identifier must have the provider's identifier shape, otherwise the
    outcome is ``malformed_provider_response``. When the adapter kept the provider's
    raw response, its original values (with their JSON types) must agree with the
    adapter's fields, otherwise the outcome is ``provider_response_inconsistent``; this
    catches an adapter that turned JSON null into text such as ``"None"``. Either way
    the outcome is uncertain, nothing from the response is stored as correlation, and it
    is never a rejection. Descriptive text never affects the classification.
    """

    code = _clean(response.response_code)
    checkout = _clean(response.checkout_request_id)
    merchant = _clean(response.merchant_request_id)
    if code is None or not RESPONSE_CODE_PATTERN.fullmatch(code):
        return _uncertain("malformed_provider_response", "unexpected_error")
    if any(
        value is not None and not PROVIDER_IDENTIFIER_PATTERN.fullmatch(value)
        for value in (checkout, merchant)
    ):
        return _uncertain("malformed_provider_response", "unexpected_error")
    if response.raw_response is not None and not _agrees_with_raw(
        response.raw_response, code=code, checkout=checkout, merchant=merchant
    ):
        return _uncertain("provider_response_inconsistent", "unexpected_error")

    description = _clean(response.response_description)
    if description is not None and len(description) > MAX_DESCRIPTION_LENGTH:
        description = description[:MAX_DESCRIPTION_LENGTH]
    if code != ACCEPTED_RESPONSE_CODE:
        return _ProviderOutcome(
            status="provider_rejected",
            response_code=code,
            response_description=description,
            checkout_request_id=checkout,
            merchant_request_id=merchant,
        )
    if checkout is None:
        return _ProviderOutcome(
            status="uncertain",
            response_code=code,
            response_description=description,
            merchant_request_id=merchant,
            failure_classification="acknowledgement_without_correlation",
        )
    return _ProviderOutcome(
        status="acknowledged",
        response_code=code,
        response_description=description,
        checkout_request_id=checkout,
        merchant_request_id=merchant,
    )


def _agrees_with_raw(
    raw: dict[str, object], *, code: str, checkout: str | None, merchant: str | None
) -> bool:
    """Whether the provider's original JSON values match the adapter's fields."""

    return (
        stk_push_response_code(raw.get("ResponseCode")) == code
        and (provider_identifier(raw.get("CheckoutRequestID")) or None) == checkout
        and (provider_identifier(raw.get("MerchantRequestID")) or None) == merchant
    )


def _approved_account_refusal(
    approved: IntegrationAccountScope | None, scope: IntegrationAccountScope
) -> SubmissionStatus | None:
    """Why ``scope`` may not be used under this approval, or ``None`` if it may.

    The approval's own payload (v2) carries the approved account; a v1 approval covers
    none and never authorizes new execution. Never consulted to replay a crossed
    operation.
    """

    if approved is None:
        return "approval_account_unbound"
    if scope != approved:
        return "integration_account_not_approved"
    return None


def _uncertain(classification: str, reason: UncertaintyReason) -> _ProviderOutcome:
    return _ProviderOutcome(
        status="uncertain", failure_classification=classification, uncertainty_reason=reason
    )


def _clean(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _result(
    status: SubmissionStatus,
    *,
    operation: DispatchOperationRecord | None = None,
    may_have_occurred: bool = False,
) -> SubmissionResult:
    return SubmissionResult(
        status=status,
        reason=REASONS[status],
        dispatched=False,
        provider_call_may_have_occurred=may_have_occurred,
        operation=operation,
    )


def _replay(operation: DispatchOperationRecord) -> SubmissionResult:
    status: SubmissionStatus
    if operation.status == "dispatch_started":
        status = "dispatch_in_doubt"
    elif operation.status == "refused":
        status = "refused_before_dispatch"
    elif operation.status in ("acknowledged", "provider_rejected", "uncertain"):
        status = operation.status
    else:  # pragma: no cover - reserved operations are continued, not replayed
        status = "dispatch_exists"
    return SubmissionResult(
        status=status,
        reason=REASONS[status],
        dispatched=False,
        provider_call_may_have_occurred=operation.status in CROSSED_BOUNDARY,
        replayed=True,
        operation=operation,
    )


def _to_record(model: PaymentDispatchOperationModel) -> DispatchOperationRecord:
    return DispatchOperationRecord(
        operation_id=model.operation_id,
        preparation_id=model.preparation_id,
        intent_key=model.intent_key,
        approval_id=model.approval_id,
        payload_hash=model.payload_hash,
        claim_id=model.claim_id,
        attempt_id=model.attempt_id,
        submission_key=model.submission_key,
        status=model.status,  # type: ignore[arg-type]
        executor_worker=model.executor_worker,
        requested_by_issuer=model.requested_by_issuer,
        requested_by_subject=model.requested_by_subject,
        requested_by_authentication_method=model.requested_by_authentication_method,
        requested_by_principal_type=model.requested_by_principal_type,
        reserved_at=model.reserved_at.astimezone(UTC),
        dispatch_started_at=_utc(model.dispatch_started_at),
        finished_at=_utc(model.finished_at),
        submission_evidence_id=model.submission_evidence_id,
        outcome_evidence_id=model.outcome_evidence_id,
        checkout_request_id=model.checkout_request_id,
        merchant_request_id=model.merchant_request_id,
        response_code=model.response_code,
        failure_classification=model.failure_classification,
        account_scope=stored_account_scope(model),
    )


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


def _constraint_name(exc: IntegrityError) -> str | None:
    if getattr(exc.orig, "sqlstate", None) != UNIQUE_VIOLATION_SQLSTATE:
        return None
    name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return name if isinstance(name, str) else None


__all__ = [
    "DispatchOperationRecord",
    "PaymentSubmissionService",
    "SubmissionResult",
    "SubmissionStatus",
]
