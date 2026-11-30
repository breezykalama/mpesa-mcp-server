"""Operator-facing routes for legacy in-memory approval requests.

Listing, reading, rejecting and expiring legacy requests are unchanged. Approving one
is retired (E3.3b): ``POST /approvals/{approval_id}/approve`` used to record an
in-memory approval and then submit the payment to the provider. It now fails closed
with ``410 Gone`` for every authenticated approver, changes no state and never reaches
a payment provider. Durable approvals are decided through ``/durable-approvals``, which
never executes a payment either.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.approvals.models import ApprovalRequest
from app.approvals.service import (
    REVIEWER_NOT_AUTHORIZED_STATUS,
    ApprovalService,
    ApprovalServiceResponse,
)
from app.auth.security import OperatorPrincipal, require_approver
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container

router = APIRouter(prefix="/approvals", tags=["approvals"])
logger = logging.getLogger(__name__)


def get_approval_service(
    container: Annotated[AppContainer, Depends(get_app_container)],
) -> ApprovalService:
    """Return the approval service dependency."""

    return container.approval_service


@router.get("/pending", response_model=None)
def list_pending_approvals(
    approval_service: Annotated[ApprovalService, Depends(get_approval_service)],
    _principal: Annotated[OperatorPrincipal, Depends(require_approver)],
) -> dict[str, list[ApprovalRequest]]:
    """Return all pending approval requests."""

    logger.info(
        "Pending approvals requested.",
        extra={"event_type": "approval_pending_list_requested"},
    )
    return {"approvals": approval_service.list_pending_requests()}


@router.post("/expire-stale", response_model=None)
def expire_stale_approvals(
    approval_service: Annotated[ApprovalService, Depends(get_approval_service)],
    _principal: Annotated[OperatorPrincipal, Depends(require_approver)],
) -> dict[str, int | str]:
    """Expire stale pending approval requests."""

    expired_count = approval_service.expire_stale_approvals()
    logger.info(
        "Stale approvals expired.",
        extra={
            "event_type": "approval_stale_expired",
            "expired_count": expired_count,
        },
    )
    return {"status": "ok", "expired_count": expired_count}


@router.get("/{approval_id}", response_model=None)
def get_approval(
    approval_id: str,
    approval_service: Annotated[ApprovalService, Depends(get_approval_service)],
    _principal: Annotated[OperatorPrincipal, Depends(require_approver)],
) -> ApprovalRequest | JSONResponse:
    """Return approval request details."""

    approval = approval_service.get_approval_request(approval_id)
    if approval is None:
        logger.info(
            "Approval request not found.",
            extra={
                "event_type": "approval_lookup_failed",
                "approval_id": approval_id,
                "status": "not_found",
            },
        )
        return _not_found_response()

    logger.info(
        "Approval request retrieved.",
        extra={
            "event_type": "approval_lookup_succeeded",
            "approval_id": approval_id,
            "status": approval.status,
        },
    )
    return approval


LEGACY_APPROVAL_RETIRED_STATUS = "legacy_approval_retired"
LEGACY_APPROVAL_RETIRED_REASON = (
    "Approving legacy payment requests is retired: it executed payments without durable"
    " human authorization. Nothing was approved and no payment was initiated. Payments"
    " are approved through the durable approval workflow and are not executed by any"
    " entry point yet."
)


@router.post("/{approval_id}/approve", response_model=None)
def approve_payment_request(
    approval_id: str,
    _container: Annotated[AppContainer, Depends(get_app_container)],
    principal: Annotated[OperatorPrincipal, Depends(require_approver)],
) -> JSONResponse:
    """Refuse: legacy approval (and its payment execution) is retired (E3.3b).

    Authentication is still required, and the container dependency keeps the startup
    safety gate in force for this route like every other one. The request is never
    looked up, so the response is identical for every approval ID and reveals nothing;
    no state changes.
    """

    logger.info(
        "Retired legacy approval endpoint refused.",
        extra={
            "event_type": "legacy_approval_retired",
            "approval_id": approval_id[:64],
            "operator_id": principal.operator_id,
            "status": LEGACY_APPROVAL_RETIRED_STATUS,
        },
    )
    return JSONResponse(
        status_code=status.HTTP_410_GONE,
        content={
            "status": LEGACY_APPROVAL_RETIRED_STATUS,
            "allowed": False,
            "reason": LEGACY_APPROVAL_RETIRED_REASON,
            "payment_execution": "not_performed",
        },
    )


@router.post("/{approval_id}/reject", response_model=None)
def reject_payment_request(
    approval_id: str,
    approval_service: Annotated[ApprovalService, Depends(get_approval_service)],
    principal: Annotated[OperatorPrincipal, Depends(require_approver)],
) -> ApprovalServiceResponse | JSONResponse:
    """Reject a pending approval request as the server-authenticated principal."""

    response = approval_service.reject_request(approval_id, reviewer=principal)
    logger.info(
        "Approval reject endpoint completed.",
        extra={
            "event_type": "approval_route_rejected",
            "approval_id": approval_id,
            "status": response.status,
        },
    )
    if response.status == "not_found":
        return _response_with_status(response, status.HTTP_404_NOT_FOUND)
    if response.status == REVIEWER_NOT_AUTHORIZED_STATUS:
        return _response_with_status(response, status.HTTP_403_FORBIDDEN)

    return response


def _not_found_response() -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_404_NOT_FOUND,
        content={
            "status": "not_found",
            "allowed": False,
            "reason": "Approval request was not found.",
        },
    )


def _response_with_status(
    response: ApprovalServiceResponse,
    status_code: int,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=jsonable_encoder(response),
    )
