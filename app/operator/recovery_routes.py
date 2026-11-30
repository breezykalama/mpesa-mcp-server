"""Authenticated operator API for payment recovery cases (E2.3c.3).

Routes under ``/api/v1/operator/recovery-cases``:

* ``GET /{case_id}``: the case, its opening and current assessments, history and
  operations;
* ``POST /{case_id}/investigations``: one read-only STK Push Query per
  ``Idempotency-Key`` (dispatch-once, database cooldown per case);
* ``GET /{case_id}/investigations/{operation_id}``: one operation of the case.

The operator comes only from the server-side ``require_approver`` dependency and must be
a verified human (``oidc_jwks``) from a trusted issuer; static-token, dev-auth, agent and
application principals are refused. A case is visible only to operators of an issuer
that approved its payment (persisted approval decisions); out-of-scope and unknown cases
receive the same 404. Nothing here closes or reassigns a case, initiates, retries or
completes a payment, or establishes completion or settlement.

Without ``STORAGE_MODE=postgres`` (no durable store) or without a Daraja client that can
query, the routes return 503; there is no in-memory fallback.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Annotated, Any, get_args

from fastapi import APIRouter, Depends, Header, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.approvals.postgres_repository import ApprovalPersistenceError
from app.approvals.reviewer import ReviewerNotEligibleError
from app.auth.security import OperatorPrincipal, require_approver
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.infrastructure.health import InfrastructureUnavailableError
from app.observability.tracing import get_correlation_id
from app.payments.execution_evidence import ExecutionAttemptNotFoundError
from app.payments.recovery_cases import (
    ClosureDecision,
    OpeningReason,
    RecoveryCaseEventRecord,
    RecoveryCaseNotFoundError,
    RecoveryCaseRecord,
    RecoveryCaseTransitionError,
    assessment_snapshot,
)
from app.payments.recovery_operations import (
    MAX_OPERATION_KEY_LENGTH,
    InvalidRecoveryOperationError,
    InvestigationCooldownError,
    RecoveryOperationFinishedError,
    RecoveryOperationNotFoundError,
    RecoveryOperationRecord,
)
from app.payments.stk_query_evidence import AttemptNotQueryableError

router = APIRouter(prefix="/api/v1/operator/recovery-cases", tags=["recovery-cases"])
logger = logging.getLogger(__name__)

PAYMENT_EXECUTION_NOT_PERFORMED = "not_performed"
IDEMPOTENCY_KEY_PATTERN = rf"^[A-Za-z0-9._:\-]{{1,{MAX_OPERATION_KEY_LENGTH}}}$"
NOT_FOUND_REASON = "Recovery case not found."

# Serialization is an explicit allowlist. Free text (notes, closure rationales, display
# names, provider descriptions, exception text) is never returned; stored JSON is re-read
# field by field and only machine codes, identifiers, numbers and booleans survive.
_CODE = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
FAILURE_REASONS = frozenset(
    {"attempt_not_queryable", "evidence_recording_unavailable", "unexpected_error"}
)
_DETAIL_VOCABULARIES: dict[str, frozenset[str]] = {
    "opening_reason": frozenset(get_args(OpeningReason)),
    "closure_decision": frozenset(get_args(ClosureDecision)),
}
_IDENTITY_DETAILS = ("assignee_issuer", "assignee_subject")

Operator = Annotated[OperatorPrincipal, Depends(require_approver)]
Container = Annotated[AppContainer, Depends(get_app_container)]


@router.get("/{case_id}")
def inspect_recovery_case(case_id: str, operator: Operator, container: Container) -> JSONResponse:
    """Inspect one recovery case; nothing is modified."""

    service = container.recovery_investigations
    if service is None:
        return _unavailable()
    try:
        inspection = service.inspect_case(case_id, operator=operator)
    except Exception as exc:
        return _refusal(exc, case_id=case_id)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=jsonable_encoder(
            {
                "case": _case(inspection.case),
                "opening_assessment": _assessment(inspection.opening_assessment),
                "current_assessment": _assessment(inspection.current_assessment_snapshot),
                "assessment_changed": inspection.assessment_changed,
                "history": [_event(event) for event in inspection.events],
                "operations": [_operation(op) for op in inspection.operations],
                **_non_executing(),
            }
        ),
    )


@router.post("/{case_id}/investigations")
def request_recovery_investigation(
    case_id: str,
    operator: Operator,
    container: Container,
    idempotency_key: Annotated[
        str,
        Header(
            alias="Idempotency-Key",
            min_length=1,
            max_length=MAX_OPERATION_KEY_LENGTH,
            pattern=IDEMPOTENCY_KEY_PATTERN,
        ),
    ],
) -> JSONResponse:
    """Run (at most once per key) a read-only STK Push Query for the case's attempt."""

    service = container.recovery_investigations
    if service is None or not container.recovery_status_queries_available:
        return _unavailable()
    try:
        result = service.request_status_investigation(
            case_id, operator=operator, operation_key=idempotency_key
        )
    except Exception as exc:
        return _refusal(exc, case_id=case_id)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if result.dispatched_now else status.HTTP_200_OK,
        content=jsonable_encoder(
            {
                "case_id": case_id,
                "operation": _operation(result.operation),
                "dispatched_now": result.dispatched_now,
                "assessment": _assessment(assessment_snapshot(result.assessment)),
                **_non_executing(),
            }
        ),
    )


@router.get("/{case_id}/investigations/{operation_id}")
def get_recovery_investigation(
    case_id: str, operation_id: str, operator: Operator, container: Container
) -> JSONResponse:
    """Return one investigation of the case; out of scope reads as not found."""

    service = container.recovery_investigations
    if service is None:
        return _unavailable()
    try:
        operation = service.get_investigation(case_id, operation_id, operator=operator)
    except Exception as exc:
        return _refusal(exc, case_id=case_id)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=jsonable_encoder(
            {"case_id": case_id, "operation": _operation(operation), **_non_executing()}
        ),
    )


# --- Serialization: structured, reason codes and references only --------------------------


def _non_executing() -> dict[str, Any]:
    return {
        "payment_execution": PAYMENT_EXECUTION_NOT_PERFORMED,
        "completion_established": False,
        "settlement_confirmed": False,
    }


def _case(case: RecoveryCaseRecord) -> dict[str, Any]:
    return {
        "case_id": case.case_id,
        "status": case.status,
        "opening_reason": case.opening_reason,
        "attempt_id": case.attempt_id,
        "claim_id": case.claim_id,
        "approval_id": case.approval_id,
        "assigned_issuer": case.assigned_issuer,
        "assigned_subject": case.assigned_subject,
        "closure_decision": case.closure_decision,
        "closed_at": case.closed_at,
        "version": case.version,
        "created_at": case.created_at,
        "updated_at": case.updated_at,
    }


def _event(event: RecoveryCaseEventRecord) -> dict[str, Any]:
    return {
        "event_id": event.event_id,
        "sequence": event.sequence,
        "event_type": event.event_type,
        "actor_type": event.actor_type,
        "actor_issuer": event.actor_issuer,
        "actor_subject": event.actor_subject,
        "actor_authentication_method": event.actor_authentication_method,
        "from_status": event.from_status,
        "to_status": event.to_status,
        "has_note": bool(event.note),
        "details": _event_details(event.details),
        "recorded_at": event.recorded_at,
    }


def _event_details(details: Mapping[str, Any] | None) -> dict[str, Any]:
    """Only known structured detail keys; anything else (including nested text) is dropped."""

    safe: dict[str, Any] = {}
    if not isinstance(details, Mapping):
        return safe
    for key, vocabulary in _DETAIL_VOCABULARIES.items():
        value = details.get(key)
        if isinstance(value, str) and value in vocabulary:
            safe[key] = value
    for key in _IDENTITY_DETAILS:
        # Set from the verified operator identity, never from operator-entered text.
        value = details.get(key)
        if isinstance(value, str) and 0 < len(value) <= 512:
            safe[key] = value
    return safe


def _operation(operation: RecoveryOperationRecord) -> dict[str, Any]:
    return {
        "operation_id": operation.operation_id,
        "case_id": operation.case_id,
        "attempt_id": operation.attempt_id,
        "operation_type": operation.operation_type,
        "idempotency_key": _code(operation.operation_key),
        "status": operation.status,
        "requested_by": {
            "issuer": operation.requested_by_issuer,
            "subject": operation.requested_by_subject,
            "authentication_method": operation.requested_by_authentication_method,
        },
        "dispatched": operation.dispatched,
        "evidence_id": operation.evidence_id,
        "failure_reason": _failure_reason(operation.failure_reason),
        "result": _operation_result(operation.result),
        "requested_at": operation.requested_at,
        "finished_at": operation.finished_at,
    }


def _failure_reason(value: str | None) -> str | None:
    if value is None:
        return None
    return value if value in FAILURE_REASONS else "unrecognized"


def _operation_result(result: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(result, Mapping):
        return None
    query = result.get("query")
    query = query if isinstance(query, Mapping) else {}
    return {
        "query": {
            "transport": _code(query.get("transport")),
            "request_acceptance": _code(query.get("request_acceptance")),
            "provider_result": _code(query.get("provider_result")),
            "identity_matches": _flag(query.get("identity_matches")),
            "reasons": _codes(query.get("reasons")),
        },
        "evidence_id": _code(result.get("evidence_id")),
        "evidence_type": _code(result.get("evidence_type")),
        "correlated": _flag(result.get("correlated")),
        "assessment": _assessment(result.get("assessment")),
        "completion_established": False,
        "settlement_confirmed": False,
    }


def _assessment(snapshot: Any) -> dict[str, Any]:
    """Re-read an assessment snapshot (live or stored JSON) through a field allowlist."""

    data = snapshot if isinstance(snapshot, Mapping) else {}
    return {
        "outcome": _code(data.get("outcome")),
        "correlation_status": _code(data.get("correlation_status")),
        "conflict_reasons": _codes(data.get("conflict_reasons")),
        "uncertainty_reasons": _codes(data.get("uncertainty_reasons")),
        "notes": _codes(data.get("notes")),
        "reported_results": [
            {
                "evidence_id": _code(item.get("evidence_id")),
                "sequence": _count(item.get("sequence")),
                "source": _code(item.get("source")),
                "result_code": _code(item.get("result_code")),
                "classification": _code(item.get("classification")),
            }
            for item in _mappings(data.get("reported_results"))
        ],
        "evidence": [
            {
                "evidence_id": _code(item.get("evidence_id")),
                "sequence": _count(item.get("sequence")),
                "evidence_type": _code(item.get("evidence_type")),
                "evidence_source": _code(item.get("evidence_source")),
                "role": _code(item.get("role")),
            }
            for item in _mappings(data.get("evidence"))
        ],
        "evidence_through_sequence": _count(data.get("evidence_through_sequence")),
        "verification_status": _code(data.get("verification_status")),
        "verification_reasons": _codes(data.get("verification_reasons")),
        "completion_established": False,
        "settlement_confirmed": False,
    }


def _code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _codes(values: Any) -> list[str]:
    if not isinstance(values, list | tuple):
        return []
    return [value for value in values if _code(value) is not None]


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _mappings(values: Any) -> list[Mapping[str, Any]]:
    if not isinstance(values, list | tuple):
        return []
    return [value for value in values if isinstance(value, Mapping)]


# --- Errors ---------------------------------------------------------------------------------


def _refusal(exc: Exception, *, case_id: str) -> JSONResponse:
    if isinstance(exc, ReviewerNotEligibleError):
        return _error(
            status.HTTP_403_FORBIDDEN,
            "operator_not_authorized",
            "Recovery operations require a verified human operator from a trusted issuer.",
        )
    if isinstance(
        exc,
        RecoveryCaseNotFoundError | ExecutionAttemptNotFoundError | RecoveryOperationNotFoundError,
    ):
        # Unknown and out-of-scope cases are indistinguishable.
        return _error(status.HTTP_404_NOT_FOUND, "not_found", NOT_FOUND_REASON)
    if isinstance(exc, InvestigationCooldownError):
        response = _error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "investigation_cooldown",
            "A recent investigation of this case is still cooling down.",
        )
        response.headers["Retry-After"] = str(exc.retry_after_seconds)
        return response
    if isinstance(exc, RecoveryCaseTransitionError):
        return _error(status.HTTP_409_CONFLICT, "case_closed", "Recovery case is closed.")
    if isinstance(exc, AttemptNotQueryableError):
        return _error(
            status.HTTP_409_CONFLICT,
            "attempt_not_queryable",
            "The case's attempt has no queryable provider reference.",
        )
    if isinstance(exc, RecoveryOperationFinishedError):
        return _error(
            status.HTTP_409_CONFLICT, "operation_conflict", "Recovery operation state conflict."
        )
    if isinstance(exc, InvalidRecoveryOperationError):
        return _error(
            status.HTTP_400_BAD_REQUEST, "invalid_request", "Recovery operation request is invalid."
        )
    if isinstance(exc, InfrastructureUnavailableError | ApprovalPersistenceError):
        logger.warning(
            "recovery_api_storage_unavailable",
            extra={"case_id": case_id, "correlation_id": get_correlation_id()},
        )
        return _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "recovery_unavailable",
            "Recovery operations are temporarily unavailable.",
        )
    logger.error(
        "recovery_api_unexpected_error",
        extra={
            "case_id": case_id,
            "error_type": type(exc).__name__,
            "correlation_id": get_correlation_id(),
        },
    )
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "recovery_unavailable",
        "Recovery operations are temporarily unavailable.",
    )


def _unavailable() -> JSONResponse:
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "recovery_unavailable",
        "Recovery operations require STORAGE_MODE=postgres and a querying Daraja client.",
    )


def _error(status_code: int, code: str, reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"status": code, "allowed": False, "reason": reason},
    )
