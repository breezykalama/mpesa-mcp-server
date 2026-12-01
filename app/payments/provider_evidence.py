"""Governed callback evidence and dispatch verification assessment (Slice E3.5a).

Internal and inactive: nothing in the application container, HTTP routes, MCP tools,
workers or startup hooks builds or calls this module. It never calls a provider,
never changes a dispatch operation and never resends anything.

**Correlation authority.** A governed payment is tied to provider evidence only through
identifiers the system itself persisted:

* ``approval_id`` -> admission ``intent_key`` -> preparation -> execution claim and
  attempt -> the single ``payment_dispatch_operations`` row (E3.2);
* that row's ``checkout_request_id`` and ``merchant_request_id``, recorded by the claim
  owner from the provider's initiation response (and only when well formed).

An STK callback is correlated by its ``CheckoutRequestID`` alone, and only when exactly
one dispatch operation recorded that identifier. Zero matches is ``unmatched`` (the
observation stays unattached and unresolved); more than one is ``ambiguous`` (attached
to nothing). Phone number, amount, timestamps and ``correlation_id`` are never used to
correlate. A ``MerchantRequestID`` that differs from the dispatch's is recorded but
reported (``recorded_conflicting``) and makes the assessment conflicting.

**Trust boundary.** An STK callback is an *unauthenticated observation*: the optional
shared secret and the source verifier authenticate the immediate sender (for example a
reverse proxy), not Safaricom, and Daraja STK callbacks carry no provider signature in
this integration. A callback is therefore recorded as ``unverified`` evidence that needs
corroboration; its structure proves nothing.

**Evidence.** Observations are appended through the existing E2.1 evidence repository
under the attempt row lock, with the existing callback replay key as the observation
key: an identical duplicate is idempotent, a different body under the same key is
refused (``conflicting_duplicate``) and never rewrites the earlier row, and a different
result is a separate row that stays visible.

**Verification assessment.** ``assess_dispatch_verification`` reads the dispatch and the
E2.3b cross-source assessment of its evidence and maps them to explicit categories. A
provider acknowledgement is ``awaiting_customer_outcome``, never success. A result is
``provider_outcome_corroborated`` only when a correlated callback *and* an independent,
correlated STK Push Query (our own authenticated request) report the same outcome with
no conflict or uncertainty. Even then nothing is verified: there is no settlement
authority in this integration, so ``verified``, ``completion_established`` and
``settlement_established`` are always ``False`` and nothing is ever safe to resend.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.callbacks.replay import build_callback_replay_key
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.execution_evidence import (
    ConflictingEvidenceError,
    ExecutionEvidenceError,
    PostgresExecutionEvidenceRepository,
)
from app.payments.outcome_policy import assess_financial_outcome
from app.payments.provider_verification import CALLBACK_SOURCE, STK_PUSH_QUERY_SOURCE
from app.storage.database import SessionFactory
from app.storage.models import PaymentDispatchOperationModel

logger = logging.getLogger(__name__)

PROVIDER_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
"""Shape of a Daraja CheckoutRequestID / MerchantRequestID / receipt (as in E3.2)."""
MAX_RESULT_DESCRIPTION = 255
MAX_RESULT_CODE = 32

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
        try:
            with self._session_factory() as session:
                matches = session.scalars(
                    select(PaymentDispatchOperationModel)
                    .where(
                        PaymentDispatchOperationModel.checkout_request_id
                        == observation.checkout_request_id
                    )
                    .limit(2)
                ).all()
        except SQLAlchemyError:
            return self._log(CallbackEvidenceResult("storage_unavailable"))
        if not matches:
            return self._log(CallbackEvidenceResult("unmatched"))
        if len(matches) > 1:
            return self._log(CallbackEvidenceResult("ambiguous"))
        operation = matches[0]
        conflicting = (
            observation.merchant_request_id is not None
            and operation.merchant_request_id is not None
            and observation.merchant_request_id != operation.merchant_request_id
        )
        try:
            outcome = self._evidence.record_provider_observation(
                operation.attempt_id,
                source=CALLBACK_SOURCE,
                observation_key=build_callback_replay_key(payload),
                result_code=observation.result_code,
                result_description=observation.result_description,
                checkout_request_id=observation.checkout_request_id,
                merchant_request_id=observation.merchant_request_id,
                provider_transaction_id=observation.receipt,
            )
        except ConflictingEvidenceError:
            return self._log(
                CallbackEvidenceResult("conflicting_duplicate", approval_id=operation.approval_id)
            )
        except ExecutionEvidenceError:
            return self._log(CallbackEvidenceResult("invalid_payload"))
        except InfrastructureUnavailableError:
            return self._log(CallbackEvidenceResult("storage_unavailable"))
        if not outcome.created:
            status: CallbackStatus = "duplicate"
        else:
            status = "recorded_conflicting" if conflicting else "recorded"
        return self._log(
            CallbackEvidenceResult(
                status,
                approval_id=operation.approval_id,
                evidence_id=outcome.evidence.evidence_id,
                created=outcome.created,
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
    if status in {"reserved", "refused"}:
        return _verification(approval_id, "not_dispatched", status)
    if status == "provider_rejected":
        return _verification(approval_id, "provider_rejected_request", status)
    if attempt is None:  # pragma: no cover - a dispatch always has its attempt
        return _verification(approval_id, "verification_required", status, investigate=True)

    assessed = assess_financial_outcome(attempt, evidence)
    sources = tuple(sorted({result.source for result in assessed.reported_results}))
    common = {
        "dispatch_status": status,
        "reporting_sources": sources,
        "conflict_reasons": assessed.conflict_reasons,
        "uncertainty_reasons": assessed.uncertainty_reasons,
    }
    if assessed.outcome == "conflicting_provider_evidence":
        return DispatchVerification(
            approval_id=approval_id,
            category="conflicting_evidence",
            reported_outcome=None,
            investigation_required=True,
            **common,  # type: ignore[arg-type]
        )
    if assessed.outcome in {
        "provider_reported_success_unverified",
        "provider_reported_failure_unverified",
    }:
        reported: ReportedOutcome = (
            "success" if assessed.outcome == "provider_reported_success_unverified" else "failure"
        )
        category: VerificationCategory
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
