"""Authenticated operator API for retained provider callbacks (Slice E3.5c).

Routes under ``/api/v1/operator/callback-intake``:

* ``GET /``: retained callbacks not yet correlated (oldest first, at most ``limit``);
* ``POST /{intake_id}/correlations``: one correlation attempt for one retained callback.

Authorization is the recovery-case authorization: the server-side ``require_approver``
dependency, then a verified human (``oidc_jwks``) from a trusted issuer; static-token,
dev-auth, agent and application principals are refused. A retained callback is not yet
attributed to any payment, so it cannot be scoped to the approving issuer the way a
recovery case is; any eligible operator may see it.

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
from app.callbacks.intake import CorrelationResult, IntakeNotFoundError, IntakeRecord
from app.callbacks.routes import get_app_container
from app.infrastructure.health import InfrastructureUnavailableError

router = APIRouter(prefix="/api/v1/operator/callback-intake", tags=["callback-intake"])
logger = logging.getLogger(__name__)

Operator = Annotated[OperatorPrincipal, Depends(require_approver)]
Container = Annotated[AppContainer, Depends(get_app_container)]
MAX_LIST_LIMIT = 100


@router.get("")
def list_retained_callbacks(
    operator: Operator,
    container: Container,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
) -> JSONResponse:
    """List retained callbacks that are not correlated; nothing is modified."""

    service = container.callback_correlations
    if service is None:
        return _unavailable()
    try:
        records = service.list_uncorrelated(operator=operator, limit=limit)
    except Exception as exc:
        return _refusal(exc)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=jsonable_encoder(
            {"retained": [_record(record) for record in records], **_non_executing()}
        ),
    )


@router.post("/{intake_id}/correlations")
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
