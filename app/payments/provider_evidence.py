"""Governed callback evidence and dispatch verification assessment (Slice E3.5a).

Since E3.5b the recorder is reached only through ``app.callbacks.governed``
(``GovernedCallbackIntake``), which ``POST /callbacks/mpesa/stk`` uses for a callback
that belongs to exactly one governed dispatch. ``assess_dispatch_verification`` is still
referenced by nothing outside this module and its tests. Nothing here calls a provider,
changes a dispatch operation or resends anything.

**Correlation authority.** A governed payment is tied to provider evidence only through
identifiers the system itself persisted:

* ``approval_id`` -> admission ``intent_key`` -> preparation -> execution claim and
  attempt -> the single ``payment_dispatch_operations`` row (E3.2);
* that row's ``checkout_request_id`` and ``merchant_request_id``, recorded by the claim
  owner from the provider's initiation response (and only when well formed).

An STK callback is correlated by its ``CheckoutRequestID`` alone, through the
``payment_checkout_ownership`` registry (migration 0017): the database registers one
immutable owner per identifier, across legacy transactions and governed dispatches, in
the same statement that persists it. The registration is read *inside* the transaction
that appends the evidence, so the owner cannot change between the check and the write.
No registration is ``unmatched`` (the observation stays unattached and unresolved); a
registration to anything but a governed dispatch carrying the identifier is
``ambiguous`` (attached to nothing). Phone number, amount, timestamps and
``correlation_id`` are never used to correlate. A ``MerchantRequestID`` that differs
from the dispatch's is recorded but reported (``recorded_conflicting``, or
``conflicting_duplicate`` on a replay) and makes the assessment conflicting; it never
contributes to clean corroboration.

**Trust boundary.** An STK callback is an *unauthenticated observation*: the optional
shared secret and the source verifier authenticate the immediate sender (for example a
reverse proxy), not Safaricom, and Daraja STK callbacks carry no provider signature in
this integration. A callback is therefore recorded as ``unverified`` evidence that needs
corroboration; its structure proves nothing.

**Evidence.** Observations are appended through the existing E2.1 evidence repository
under the attempt row lock, with the existing callback replay key as the observation
key: an identical duplicate is idempotent and a different result is a separate row that
stays visible. A different body under an already-recorded key (``conflicting_duplicate``)
never rewrites the earlier row; it is appended as its own observation under a derived
``callback_conflict:`` key (a digest of the replay key and every observed field), so the
contradiction is durable, an identical conflict is idempotent and a materially
different one stays distinguishable.

**Verification assessment.** ``assess_dispatch_verification`` reads the dispatch and the
E2.3b cross-source assessment of its evidence and maps them to explicit categories.
Evidence is always assessed before the dispatch status, so no status hides an
observation: a preserved replay conflict, or any reported customer outcome on a
dispatch that never prompted a customer (``reserved``, ``refused`` or
``provider_rejected``), is ``conflicting_evidence`` with investigation required. A
provider acknowledgement is ``awaiting_customer_outcome``, never success. A result is
``provider_outcome_corroborated`` only when a correlated callback *and* an independent,
correlated STK Push Query (our own authenticated request) report the same outcome with
no conflict or uncertainty. A reported outcome alongside any uncertainty (for example an
unresolved STK Push Query) is ``verification_required`` with investigation required; the
reported outcome stays visible but is never corroborated. Even then nothing is verified:
there is no settlement authority in this integration, so ``verified``,
``completion_established`` and ``settlement_established`` are always ``False`` and
nothing is ever safe to resend.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.callbacks.replay import callback_replay_key
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.execution_evidence import (
    ConflictingEvidenceError,
    EvidenceOutcome,
    ExecutionEvidenceError,
    ExecutionEvidenceRecord,
    PostgresExecutionEvidenceRepository,
)
from app.payments.outcome_policy import RESULT_REPORTING_SOURCES, assess_financial_outcome
from app.payments.provider_verification import CALLBACK_SOURCE, STK_PUSH_QUERY_SOURCE
from app.storage.database import SessionFactory
from app.storage.models import PaymentCheckoutOwnershipModel, PaymentDispatchOperationModel

logger = logging.getLogger(__name__)

PROVIDER_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
"""Shape of a Daraja CheckoutRequestID / MerchantRequestID / receipt (as in E3.2)."""
MAX_RESULT_DESCRIPTION = 255
MAX_RESULT_CODE = 32
CALLBACK_CONFLICT_PREFIX = "callback_conflict:"
"""Observation-key prefix of a preserved conflicting callback replay (never a replay key)."""
REPLAY_CONFLICT_REASON = "callback_replay_conflict"
DISPATCH_STATUS_CONFLICT_REASON = "customer_outcome_contradicts_dispatch_status"
UNDISPATCHED_STATUSES = frozenset({"reserved", "refused", "provider_rejected"})
"""Dispatch statuses under which no customer was prompted, so no outcome can exist."""
GOVERNED_OWNER = "governed_dispatch"
"""``payment_checkout_ownership.owner_type`` of a governed dispatch operation."""

CallbackStatus = Literal[
    "recorded",
    "recorded_conflicting",
    "duplicate",
    "conflicting_duplicate",
    "invalid_payload",
    "unmatched",
    "ambiguous",
    "storage_unavailable",
]
VerificationCategory = Literal[
    "no_dispatch",
    "not_dispatched",
    "provider_rejected_request",
    "delivery_uncertain",
    "awaiting_customer_outcome",
    "callback_observed_unverified",
    "provider_query_observed",
    "provider_outcome_corroborated",
    "conflicting_evidence",
    "verification_required",
    "assessment_unavailable",
]
ReportedOutcome = Literal["success", "failure"]


@dataclass(frozen=True)
class CallbackObservation:
    """A structurally valid STK callback. Not authenticated and not verified."""

    checkout_request_id: str
    merchant_request_id: str | None
    result_code: str
    result_description: str
    receipt: str | None


@dataclass(frozen=True)
class CallbackEvidenceResult:
    """Outcome of offering one callback to governed evidence."""

    status: CallbackStatus
    approval_id: str | None = None
    evidence_id: str | None = None
    created: bool = False


@dataclass(frozen=True)
class _Owned:
    """An evidence append made under the identifier's verified governed owner."""

    approval_id: str
    merchant_request_id: str | None
    outcome: EvidenceOutcome


class _NotOwned(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(self, status: CallbackStatus) -> None:
        super().__init__(status)
        self.status: CallbackStatus = status


@dataclass(frozen=True)
class DispatchVerification:
    """Read-only verification assessment of one governed payment's dispatch."""

    approval_id: str
    category: VerificationCategory
    dispatch_status: str | None
    reported_outcome: ReportedOutcome | None
    reporting_sources: tuple[str, ...]
    conflict_reasons: tuple[str, ...]
    uncertainty_reasons: tuple[str, ...]
    investigation_required: bool
    verified: Literal[False] = False
    completion_established: Literal[False] = False
    settlement_established: Literal[False] = False
    resubmission_safe: Literal[False] = False


def parse_stk_callback(payload: object) -> CallbackObservation | None:
    """Return the callback's fields if it is structurally valid, else ``None``.

    Strict: identifiers must have the Daraja shape, ``ResultCode`` must be an integer
    and ``ResultDesc`` a bounded string, and a success (``0``) must carry an
    ``MpesaReceiptNumber``. Nothing is coerced or invented.
    """

    if not isinstance(payload, dict):
        return None
    body = payload.get("Body")
    callback = body.get("stkCallback") if isinstance(body, dict) else None
    if not isinstance(callback, dict):
        return None
    checkout = callback.get("CheckoutRequestID")
    merchant = callback.get("MerchantRequestID")
    code = callback.get("ResultCode")
    description = callback.get("ResultDesc")
    if not _identifier(checkout):
        return None
    if merchant is not None and not _identifier(merchant):
        return None
    if not isinstance(code, int) or isinstance(code, bool):
        return None
    if not isinstance(description, str) or not 0 < len(description) <= MAX_RESULT_DESCRIPTION:
        return None
    receipt = _metadata_receipt(callback)
    if receipt is False:
        return None
    if code == 0 and receipt is None:
        return None
    result_code = str(code)
    if len(result_code) > MAX_RESULT_CODE:
        return None
    return CallbackObservation(
        checkout_request_id=str(checkout),
        merchant_request_id=None if merchant is None else str(merchant),
        result_code=result_code,
        result_description=description,
        receipt=receipt,
    )


class GovernedCallbackEvidence:
    """Correlate STK callbacks to governed dispatches and append them as evidence."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory
        self._evidence = PostgresExecutionEvidenceRepository(session_factory)

    def record(self, payload: dict[str, Any]) -> CallbackEvidenceResult:
        """Record ``payload`` on its dispatch's attempt, or say why it was not."""

        observation = parse_stk_callback(payload)
        if observation is None:
            return self._log(CallbackEvidenceResult("invalid_payload"))
        return self.record_observation(observation)

    def record_observation(
        self,
        observation: CallbackObservation,
        *,
        authorize: Callable[[Session, str], None] | None = None,
    ) -> CallbackEvidenceResult:
        """Record an already-parsed callback (a live delivery or a retained one, E3.5c).

        The observation key is the callback replay key of its fields, identical to the
        key of a direct delivery, so a retained callback correlated later and a
        redelivery of the same callback are one observation.

        ``authorize(session, operation_id)`` (E3.5c operator correlation) runs inside the
        evidence transaction, after the registered owner is locked and verified and
        before anything is appended; whatever it raises propagates and nothing is
        written.
        """

        replay_key = callback_replay_key(
            checkout_request_id=observation.checkout_request_id,
            result_code=observation.result_code,
            receipt=observation.receipt or "",
        )
        try:
            owned = self._observe(replay_key, observation, authorize)
        except _NotOwned as refused:
            return self._log(CallbackEvidenceResult(refused.status))
        except ConflictingEvidenceError:
            return self._record_conflict(replay_key, observation, authorize)
        except ExecutionEvidenceError:
            return self._log(CallbackEvidenceResult("invalid_payload"))
        except InfrastructureUnavailableError:
            return self._log(CallbackEvidenceResult("storage_unavailable"))
        conflicting = (
            observation.merchant_request_id is not None
            and owned.merchant_request_id is not None
            and observation.merchant_request_id != owned.merchant_request_id
        )
        if not owned.outcome.created:
            status: CallbackStatus = "duplicate"
        else:
            status = "recorded_conflicting" if conflicting else "recorded"
        return self._log(
            CallbackEvidenceResult(
                status,
                approval_id=owned.approval_id,
                evidence_id=owned.outcome.evidence.evidence_id,
                created=owned.outcome.created,
            )
        )

    def _observe(
        self,
        observation_key: str,
        observation: CallbackObservation,
        authorize: Callable[[Session, str], None] | None = None,
    ) -> _Owned:
        """Verify the registered owner and append, in one transaction.

        The registration row is share-locked and is immutable anyway, so the owner seen
        here is the owner when the evidence commits. Raises ``_NotOwned`` (nothing is
        written) unless the identifier belongs to a governed dispatch carrying it.
        """

        identifier = observation.checkout_request_id

        def append(session: Session) -> _Owned:
            owner = session.scalars(
                select(PaymentCheckoutOwnershipModel)
                .where(PaymentCheckoutOwnershipModel.checkout_request_id == identifier)
                .with_for_update(key_share=True)
            ).one_or_none()
            if owner is None:
                raise _NotOwned("unmatched")
            if owner.owner_type != GOVERNED_OWNER:
                raise _NotOwned("ambiguous")
            operation = session.get(PaymentDispatchOperationModel, owner.owner_id)
            if operation is None or operation.checkout_request_id != identifier:
                # Unreachable while the 0017 triggers hold; fail closed regardless.
                raise _NotOwned("ambiguous")
            if authorize is not None:
                authorize(session, operation.operation_id)
            outcome = self._evidence.record_provider_observation_within(
                session,
                operation.attempt_id,
                source=CALLBACK_SOURCE,
                observation_key=observation_key,
                result_code=observation.result_code,
                result_description=observation.result_description,
                checkout_request_id=identifier,
                merchant_request_id=observation.merchant_request_id,
                provider_transaction_id=observation.receipt,
            )
            return _Owned(operation.approval_id, operation.merchant_request_id, outcome)

        return self._evidence.write_locked(append)

    def _record_conflict(
        self,
        replay_key: str,
        observation: CallbackObservation,
        authorize: Callable[[Session, str], None] | None = None,
    ) -> CallbackEvidenceResult:
        """Append a replay that contradicts the original under its own derived key.

        The original observation is never touched. The derived key is a digest of the
        replay key and every observed field, so an identical conflict is idempotent
        (same key, same content), a materially different one gets its own row, and
        concurrent writers are serialized by the attempt row lock.
        """

        key = conflict_observation_key(replay_key, observation)
        try:
            owned = self._observe(key, observation, authorize)
        except _NotOwned as refused:
            return self._log(CallbackEvidenceResult(refused.status))
        except ExecutionEvidenceError:
            # Unreachable for a content-derived key; never report a conflict as stored.
            return self._log(CallbackEvidenceResult("invalid_payload"))
        except InfrastructureUnavailableError:
            return self._log(CallbackEvidenceResult("storage_unavailable"))
        return self._log(
            CallbackEvidenceResult(
                "conflicting_duplicate",
                approval_id=owned.approval_id,
                evidence_id=owned.outcome.evidence.evidence_id,
                created=owned.outcome.created,
            )
        )

    @staticmethod
    def _log(result: CallbackEvidenceResult) -> CallbackEvidenceResult:
        logger.info(
            "Governed callback evidence.",
            extra={
                "event_type": "governed_callback_evidence",
                "status": result.status,
                "approval_id": result.approval_id,
            },
        )
        return result


def assess_dispatch_verification(
    session_factory: SessionFactory, approval_id: str
) -> DispatchVerification:
    """Assess one governed payment from persisted evidence. Read-only; never authorizes."""

    try:
        with session_factory() as session:
            operation = session.scalars(
                select(PaymentDispatchOperationModel).where(
                    PaymentDispatchOperationModel.approval_id == approval_id
                )
            ).one_or_none()
        if operation is None:
            return _verification(approval_id, "no_dispatch", None)
        repository = PostgresExecutionEvidenceRepository(session_factory)
        attempt = repository.get_attempt(operation.claim_id)
        evidence = repository.list_evidence(operation.claim_id)
    except (SQLAlchemyError, InfrastructureUnavailableError):
        return _verification(approval_id, "assessment_unavailable", None, investigate=True)

    status = operation.status
    if attempt is None:  # pragma: no cover - a dispatch always has its attempt
        if status in {"reserved", "refused"}:
            return _verification(approval_id, "not_dispatched", status)
        return _verification(approval_id, "verification_required", status, investigate=True)

    # Evidence is always assessed first: no dispatch status can hide an observation.
    assessed = assess_financial_outcome(attempt, evidence)
    sources = tuple(sorted({result.source for result in assessed.reported_results}))
    conflicts = list(assessed.conflict_reasons)
    if any(_is_replay_conflict(record) for record in evidence):
        conflicts.append(REPLAY_CONFLICT_REASON)
    if status in UNDISPATCHED_STATUSES and assessed.reported_results:
        # No customer was prompted, so any reported customer outcome (success or
        # failure) is inconsistent, never a confirmation of the rejection.
        conflicts.append(DISPATCH_STATUS_CONFLICT_REASON)
    common = {
        "dispatch_status": status,
        "reporting_sources": sources,
        "conflict_reasons": tuple(dict.fromkeys(conflicts)),
        "uncertainty_reasons": assessed.uncertainty_reasons,
    }
    if conflicts or assessed.outcome == "conflicting_provider_evidence":
        return DispatchVerification(
            approval_id=approval_id,
            category="conflicting_evidence",
            reported_outcome=None,
            investigation_required=True,
            **common,  # type: ignore[arg-type]
        )
    if status in UNDISPATCHED_STATUSES:
        # Without any callback or query observation the dispatch-side fact stands;
        # any such observation, even an unresolved one, needs investigation.
        if any(record.evidence_source in RESULT_REPORTING_SOURCES for record in evidence):
            return DispatchVerification(
                approval_id=approval_id,
                category="verification_required",
                reported_outcome=None,
                investigation_required=True,
                **common,  # type: ignore[arg-type]
            )
        status_category: VerificationCategory = (
            "provider_rejected_request" if status == "provider_rejected" else "not_dispatched"
        )
        return _verification(approval_id, status_category, status)
    if assessed.outcome in {
        "provider_reported_success_unverified",
        "provider_reported_failure_unverified",
    }:
        reported: ReportedOutcome = (
            "success" if assessed.outcome == "provider_reported_success_unverified" else "failure"
        )
        category: VerificationCategory
        if assessed.uncertainty_reasons:
            # Unresolved evidence (for example an inconclusive STK Push Query) stays
            # visible: agreeing reports never erase it or count as corroboration.
            return DispatchVerification(
                approval_id=approval_id,
                category="verification_required",
                reported_outcome=reported,
                investigation_required=True,
                **common,  # type: ignore[arg-type]
            )
        if {CALLBACK_SOURCE, STK_PUSH_QUERY_SOURCE} <= set(sources):
            category = "provider_outcome_corroborated"
        elif STK_PUSH_QUERY_SOURCE in sources:
            category = "provider_query_observed"
        else:
            category = "callback_observed_unverified"
        return DispatchVerification(
            approval_id=approval_id,
            category=category,
            reported_outcome=reported,
            investigation_required=assessed.investigation_required,
            **common,  # type: ignore[arg-type]
        )
    if status in {"dispatch_started", "uncertain"}:
        return DispatchVerification(
            approval_id=approval_id,
            category="delivery_uncertain",
            reported_outcome=None,
            investigation_required=True,
            **common,  # type: ignore[arg-type]
        )
    if assessed.outcome == "no_financial_result_reported":
        return DispatchVerification(
            approval_id=approval_id,
            category="awaiting_customer_outcome",
            reported_outcome=None,
            investigation_required=False,
            **common,  # type: ignore[arg-type]
        )
    return DispatchVerification(
        approval_id=approval_id,
        category="verification_required",
        reported_outcome=None,
        investigation_required=True,
        **common,  # type: ignore[arg-type]
    )


def _verification(
    approval_id: str,
    category: VerificationCategory,
    dispatch_status: str | None,
    *,
    investigate: bool = False,
) -> DispatchVerification:
    return DispatchVerification(
        approval_id=approval_id,
        category=category,
        dispatch_status=dispatch_status,
        reported_outcome=None,
        reporting_sources=(),
        conflict_reasons=(),
        uncertainty_reasons=(),
        investigation_required=investigate,
    )


def conflict_observation_key(replay_key: str, observation: CallbackObservation) -> str:
    """Deterministic key for a replay that conflicts with ``replay_key``'s observation."""

    canonical = json.dumps(
        [
            replay_key,
            observation.checkout_request_id,
            observation.merchant_request_id,
            observation.result_code,
            observation.result_description,
            observation.receipt,
        ],
        separators=(",", ":"),
    )
    return CALLBACK_CONFLICT_PREFIX + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_replay_conflict(record: ExecutionEvidenceRecord) -> bool:
    return record.evidence_source == CALLBACK_SOURCE and record.observation_key.startswith(
        f"{CALLBACK_SOURCE}:{CALLBACK_CONFLICT_PREFIX}"
    )


def _identifier(value: object) -> bool:
    return isinstance(value, str) and PROVIDER_IDENTIFIER.fullmatch(value) is not None


def _metadata_receipt(callback: dict[str, Any]) -> str | None | Literal[False]:
    """The ``MpesaReceiptNumber`` if present and well formed; ``False`` if malformed."""

    metadata = callback.get("CallbackMetadata")
    if metadata is None:
        return None
    items = metadata.get("Item") if isinstance(metadata, dict) else None
    if not isinstance(items, list):
        return False
    receipts = [
        item.get("Value")
        for item in items
        if isinstance(item, dict) and item.get("Name") == "MpesaReceiptNumber"
    ]
    if not receipts:
        return None
    receipt = receipts[0]
    if len(receipts) > 1 or not isinstance(receipt, str) or not _identifier(receipt):
        return False
    return receipt
