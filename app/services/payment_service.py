"""Retired legacy payment entry point (E3.3b).

``PaymentService`` used to submit STK pushes directly: immediately at or below
``MAX_STK_AMOUNT``, and after an in-memory approval reached quorum above it. Both paths
bypassed durable human authorization and have been removed. The service now holds no
payment provider, transaction repository or approval service, so it cannot submit a
payment, replay an idempotency key into a submission, or turn in-memory approval state
into a provider call.

``initiate_stk_push`` is kept as an explicit, fail-closed refusal for any caller that
still holds the service. Governed payments go through durable admission and the durable
human approval workflow, and are not executed by any entry point yet.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

logger = logging.getLogger(__name__)

PAYMENT_INITIATION_UNAVAILABLE_STATUS = "payment_initiation_unavailable"
LEGACY_PAYMENT_INITIATION_RETIRED_REASON = (
    "Direct payment initiation is retired. Payments require durable admission and"
    " durable human approval, and no entry point executes them yet. No payment was"
    " initiated and no approval was created."
)


class PaymentResponse(BaseModel):
    """Structured payment service response."""

    status: str
    allowed: bool
    reason: str
    requires_approval: bool = False
    approval_id: str | None = None
    transaction_id: str | None = None
    checkout_request_id: str | None = None
    merchant_request_id: str | None = None
    idempotency_key: str | None = None
    response_code: str | None = None
    response_description: str | None = None


class PaymentService:
    """Contained legacy payment entry point: it never reaches a payment provider."""

    def initiate_stk_push(
        self,
        *,
        phone_number: str | None,
        amount: int | None,
        account_reference: str,
        description: str,
        idempotency_key: str | None = None,
        request_origin: str = "unspecified",
    ) -> PaymentResponse:
        """Refuse every request, whatever its amount, key or origin. Never submits.

        Nothing is read or written: no provider call, no transaction, no in-memory or
        durable approval, and no idempotency lookup that could replay a submission.
        """

        del phone_number, amount, account_reference, description, idempotency_key
        logger.info(
            "Legacy payment initiation refused.",
            extra={
                "event_type": "legacy_payment_initiation_refused",
                "status": PAYMENT_INITIATION_UNAVAILABLE_STATUS,
                "request_origin": request_origin,
            },
        )
        return PaymentResponse(
            status=PAYMENT_INITIATION_UNAVAILABLE_STATUS,
            allowed=False,
            reason=LEGACY_PAYMENT_INITIATION_RETIRED_REASON,
            requires_approval=True,
        )
