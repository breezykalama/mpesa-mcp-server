"""Authenticated operator API for governed payment admission (MVP activation E2).

``POST /api/v1/operator/payments`` admits one payment request through the container's
``PaymentAdmissionService``. It creates the durable, account-bound approval request that
a different verified human must decide. It never prepares, claims, dispatches or sends a
payment, and it does not depend on ``GOVERNED_EXECUTION_ENABLED``.

* **Requester.** The requester comes only from the server-side ``require_approver``
  dependency, and must be a verified human (``oidc_jwks`` with a delegated scope) from a
  trusted issuer. Static-token, development, disabled-auth, application and unknown
  principals are refused with ``403``. The request body can't name a requester, issuer,
  role or approval state. The role model has no separate requester permission (only
  ``viewer``, ``approver`` and ``admin``), so requesting a payment needs ``approver``,
  the lowest role with payment authority. Separation still holds: the requester can
  never approve its own request (``requester_self_approval``). A dedicated requester
  role is a future role-model decision, not part of this route.
* **Phone number.** It must be the canonical M-Pesa STK Push form ``2547XXXXXXXX`` or
  ``2541XXXXXXXX``, exactly as given (``app/payments/phone_numbers.py``). Other forms are
  refused with ``422``, never converted. ``PaymentIntent`` enforces this, so direct
  service callers, the payload hash, replays and execution use the same value.
* **Account.** The body holds exactly ``phone_number``, ``amount`` (a JSON integer),
  ``account_reference`` and ``description``; any other field, including any account,
  shortcode, environment or scope field, is refused with ``422``. The approved account
  comes only from the trusted payment adapter, read by the admission service.
* **Idempotency.** An ``Idempotency-Key`` header is required. The service scopes it to
  the requester's verified ``(issuer, subject)``. An identical replay returns the existing
  approval (``200``, ``created: false``); a different payload under the same key is a
  conflict (``409``). A replay whose approval is closed is reported as closed (``409``)
  and never reopened.
* **Limits.** Admissions are rate limited per verified requester with the existing
  ``RATE_LIMIT_MAX_STK_PUSH`` / ``RATE_LIMIT_WINDOW_SECONDS`` settings.
* **Responses and logs.** These carry only codes, identifiers and hashes, never the phone
  number, the request body, tokens or exception text.

Without ``STORAGE_MODE=postgres`` there is no admission service, and the route returns
``503`` (fail closed: there is no in-memory fallback).
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Header, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictInt, StrictStr, ValidationError

from app.auth.security import OperatorPrincipal, require_approver
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.observability.tracing import get_correlation_id
from app.payments.execution_preparation import MAX_INTENT_KEY_LENGTH
from app.payments.payment_admission import (
    MAX_CORRELATION_ID_LENGTH,
    AdmissionResult,
    PaymentAdmissionRequest,
)

router = APIRouter(prefix="/api/v1/operator/payments", tags=["payment-admission"])
logger = logging.getLogger(__name__)

PAYMENT_EXECUTION_NOT_PERFORMED: Final = "not_performed"
IDEMPOTENCY_KEY = re.compile(rf"^[A-Za-z0-9._:\-]{{1,{MAX_INTENT_KEY_LENGTH}}}$")
RATE_LIMIT_KEY_PREFIX: Final = "payment_admission"
# 422; the status-module name differs across Starlette releases.
UNPROCESSABLE_CONTENT: Final = 422

# Admission outcome -> HTTP status. Every service status is mapped explicitly.
_STATUS_CODES: Final[dict[str, int]] = {
    "approval_required": status.HTTP_201_CREATED,
    "existing_approval": status.HTTP_200_OK,
    "approval_closed": status.HTTP_409_CONFLICT,
    "intent_conflict": status.HTTP_409_CONFLICT,
    "policy_blocked": UNPROCESSABLE_CONTENT,
    "invalid_request": UNPROCESSABLE_CONTENT,
    "requester_not_authorized": status.HTTP_403_FORBIDDEN,
    "account_scope_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "account_scope_unsupported": status.HTTP_503_SERVICE_UNAVAILABLE,
    "storage_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
}
_ADMITTED: Final = frozenset({"approval_required", "existing_approval"})


class PaymentAdmissionBody(BaseModel):
    """The payment to admit. Nothing about the requester or the account is accepted."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    phone_number: StrictStr
    amount: StrictInt
    account_reference: StrictStr
    description: StrictStr


Operator = Annotated[OperatorPrincipal, Depends(require_approver)]
Container = Annotated[AppContainer, Depends(get_app_container)]


@router.post(
    "",
    response_model=None,
    status_code=status.HTTP_201_CREATED,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": PaymentAdmissionBody.model_json_schema()}},
        }
    },
)
async def admit_payment(
    request: Request,
    operator: Operator,
    container: Container,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Admit a payment for durable human approval. Never executes a payment."""

    service = container.payment_admission
    if service is None:
        return _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "payment_admission_unavailable",
            "Payment admission requires STORAGE_MODE=postgres.",
        )
    if not operator.is_verified_human:
        _log_refused(operator, "requester_not_authorized")
        return _error(
            status.HTTP_403_FORBIDDEN,
            "requester_not_authorized",
            "Payment requests require a verified human operator from a trusted issuer.",
        )
    limited = await run_in_threadpool(_rate_limited, container, operator)
    if limited is not None:
        _log_refused(operator, "rate_limited")
        return limited
    if idempotency_key is None or not IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        _log_refused(operator, "invalid_idempotency_key")
        return _error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_idempotency_key",
            "An Idempotency-Key header of 1 to "
            f"{MAX_INTENT_KEY_LENGTH} characters [A-Za-z0-9._:-] is required.",
        )
    try:
        body = PaymentAdmissionBody.model_validate_json(await request.body())
    except ValidationError:
        # The validation error is never returned: it would echo the submitted values.
        _log_refused(operator, "invalid_request")
        return _error(
            UNPROCESSABLE_CONTENT,
            "invalid_request",
            "The request body must be a JSON object with exactly phone_number, amount "
            "(an integer), account_reference and description.",
        )

    result = await run_in_threadpool(
        service.admit,
        PaymentAdmissionRequest(
            phone_number=body.phone_number,
            amount=body.amount,
            account_reference=body.account_reference,
            description=body.description,
            idempotency_key=idempotency_key,
        ),
        requester=operator,
        correlation_id=_storable_correlation_id(),
    )
    return _response(result, operator)


def _rate_limited(container: AppContainer, operator: OperatorPrincipal) -> JSONResponse | None:
    settings = container.settings
    if not settings.rate_limit_enabled:
        return None
    # The verified identity is hashed so the limiter key never holds raw identifiers.
    identity = hashlib.sha256(f"{operator.issuer}\x00{operator.subject}".encode()).hexdigest()
    decision = container.rate_limiter.allow(
        key=f"{RATE_LIMIT_KEY_PREFIX}:{identity}",
        limit=settings.rate_limit_max_stk_push,
        window_seconds=settings.rate_limit_window_seconds,
    )
    if decision.allowed:
        return None
    response = _error(
        status.HTTP_429_TOO_MANY_REQUESTS,
        "rate_limited",
        "Too many payment requests; try again later.",
    )
    response.headers["Retry-After"] = str(max(decision.reset_after_seconds, 1))
    return response


def _storable_correlation_id() -> str | None:
    """The request's correlation ID when it can be stored exactly; otherwise none.

    A caller-supplied correlation header is never truncated or altered. One that cannot
    be stored as given is not attached to the approval, so it can't block a payment
    request.
    """

    value = get_correlation_id()
    if value is None or len(value) > MAX_CORRELATION_ID_LENGTH or "\x00" in value:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def _response(result: AdmissionResult, operator: OperatorPrincipal) -> JSONResponse:
    status_code = _STATUS_CODES.get(result.status, status.HTTP_503_SERVICE_UNAVAILABLE)
    if result.status in _ADMITTED:
        logger.info(
            "Payment admitted for durable approval.",
            extra={
                "event_type": "payment_admission_admitted",
                "status": result.status,
                "approval_id": result.approval_id,
                "approval_created": result.created,
                "operator_id": operator.operator_id,
            },
        )
        return JSONResponse(status_code=status_code, content=_admitted_body(result))

    _log_refused(operator, result.status, approval_id=result.approval_id)
    content: dict[str, Any] = {"status": result.status, "allowed": False, "reason": result.reason}
    if result.status == "approval_closed":
        content.update(
            approval_id=result.approval_id,
            approval_status=result.approval_status,
            created=False,
        )
    if result.status == "policy_blocked":
        content["policy_status"] = result.policy_status
    content["payment_execution"] = PAYMENT_EXECUTION_NOT_PERFORMED
    return JSONResponse(status_code=status_code, content=content)


def _admitted_body(result: AdmissionResult) -> dict[str, Any]:
    return {
        "status": result.status,
        "admitted": True,
        "created": result.created,
        "approval_id": result.approval_id,
        "approval_status": result.approval_status,
        "intent_key": result.intent_key,
        "payload_hash": result.payload_hash,
        "policy_status": result.policy_status,
        "requires_human_approval": True,
        "execution_eligible": False,
        "provider_called": False,
        "payment_execution": PAYMENT_EXECUTION_NOT_PERFORMED,
        "reason": result.reason,
    }


def _log_refused(
    operator: OperatorPrincipal, reason: str, *, approval_id: str | None = None
) -> None:
    logger.warning(
        "Payment admission refused.",
        extra={
            "event_type": "payment_admission_refused",
            "status": reason,
            "approval_id": approval_id,
            "operator_id": operator.operator_id,
        },
    )


def _error(status_code: int, code: str, reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "status": code,
            "allowed": False,
            "reason": reason,
            "payment_execution": PAYMENT_EXECUTION_NOT_PERFORMED,
        },
    )


__all__ = ["PaymentAdmissionBody", "router"]
