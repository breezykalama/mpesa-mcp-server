"""Authenticated operator API for retained provider callbacks (Slice E3.5c).

Routes under ``/api/v1/operator/callback-intake``:

* ``GET /``: in-scope retained callbacks not yet attributed, oldest first, one page of at
  most ``limit`` (1-100); ``next_cursor`` continues the listing (opaque, keyset);
* ``POST /{intake_id}/attributions``: one attribution (correlation) attempt.

Authorization is the recovery-case authorization: the server-side ``require_approver``
dependency, then a verified human (``oidc_jwks``) from a trusted issuer; static-token,
dev-auth, agent and application principals are refused. Scope is the recovery-case
scope: a retained callback is visible only when its identifier is registered to a
governed payment that a verified human of the operator's own issuer approved. Ownerless,
legacy-owned and other issuers' callbacks are never listed, and unknown and out-of-scope
identifiers both receive the same 404.

Responses are an explicit allowlist: identifiers, provider codes and booleans. The
restricted ``provider_transaction_id`` (the M-Pesa receipt) and the provider's free-text
description are never returned. Correlation appends ``unverified`` evidence to the
registered owner only; nothing here completes, settles, retries, queries, initiates or
resubmits a payment.

Without ``STORAGE_MODE=postgres`` the routes return 503.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.approvals.reviewer import ReviewerNotEligibleError
from app.auth.security import OperatorPrincipal, require_approver
from app.bootstrap.container import AppContainer
from app.callbacks.intake import (
    MAX_PAGE_SIZE,
    CorrelationResult,
    IntakeNotFoundError,
    IntakeRecord,
    InvalidCursorError,
)
from app.callbacks.routes import get_app_container
from app.infrastructure.health import InfrastructureUnavailableError

router = APIRouter(prefix="/api/v1/operator/callback-intake", tags=["callback-intake"])
logger = logging.getLogger(__name__)

Operator = Annotated[OperatorPrincipal, Depends(require_approver)]
Container = Annotated[AppContainer, Depends(get_app_container)]
MAX_CURSOR_LENGTH = 128


@router.get("")
def list_retained_callbacks(
    operator: Operator,
    container: Container,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=MAX_CURSOR_LENGTH)] = None,
) -> JSONResponse:
    """List one page of in-scope, unattributed retained callbacks; nothing is modified."""

    service = container.callback_correlations
    if service is None:
        return _unavailable()
    try:
        page = service.list_uncorrelated(operator=operator, limit=limit, cursor=cursor)
    except Exception as exc:
        return _refusal(exc)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=jsonable_encoder(
            {
                "retained": [_record(record) for record in page.records],
                "next_cursor": page.next_cursor,
                **_non_executing(),
            }
        ),
    )


@router.post("/{intake_id}/attributions")
def correlate_retained_callback(
    intake_id: str, operator: Operator, container: Container
) -> JSONResponse:
    """Correlate one retained callback with its registered owner, if any (idempotent)."""

    service = container.callback_correlations
    if service is None:
        return _unavailable()
    try:
        result = service.correlate(intake_id, operator=operator)
    except Exception as exc:
        return _refusal(exc)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        content=jsonable_encoder({**_correlation(result), **_non_executing()}),
    )


def _record(record: IntakeRecord) -> dict[str, Any]:
    return {
        "intake_id": record.intake_id,
        "provider": record.provider,
        "event_type": record.event_type,
        "provider_reference": record.provider_reference,
        "result_code": record.result_code,
        "intake_reason": record.intake_reason,
        "source_verification": record.source_verification,
        "received_at": record.received_at,
        "correlated": record.correlated,
    }


def _correlation(result: CorrelationResult) -> dict[str, Any]:
    return {
        "intake_id": result.intake_id,
        "outcome": result.outcome,
        "reason": result.reason,
        "owner_type": result.owner_type,
        "evidence_recorded": result.evidence_recorded,
        "created": result.created,
    }


def _non_executing() -> dict[str, Any]:
    return {
        "payment_execution": "not_performed",
        "verified": False,
        "completion_established": False,
        "settlement_established": False,
    }


def _refusal(exc: Exception) -> JSONResponse:
    if isinstance(exc, ReviewerNotEligibleError):
        return _error(
            status.HTTP_403_FORBIDDEN,
            "operator_not_authorized",
            "Callback correlation requires a verified human operator from a trusted issuer.",
        )
    if isinstance(exc, InvalidCursorError):
        return _error(status.HTTP_400_BAD_REQUEST, "invalid_cursor", "Listing cursor is invalid.")
    if isinstance(exc, IntakeNotFoundError):
        return _error(status.HTTP_404_NOT_FOUND, "not_found", "Retained callback not found.")
    if isinstance(exc, InfrastructureUnavailableError):
        logger.warning("callback_intake_api_storage_unavailable")
        return _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "storage_unavailable",
            "Callback intake storage is unavailable.",
        )
    raise exc


def _unavailable() -> JSONResponse:
    return _error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "callback_intake_unavailable",
        "Callback intake requires STORAGE_MODE=postgres.",
    )


def _error(status_code: int, code: str, reason: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"status": code, "allowed": False, "reason": reason},
    )
