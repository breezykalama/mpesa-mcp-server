"""M-Pesa (Daraja) STK Push callback adapter for the durable intake (Slice E3.5c).

The only M-Pesa-specific knowledge the intake needs: how an STK callback is parsed (the
existing strict E3.5a parser, unchanged) and which of its fields are retained.

Retained: ``CheckoutRequestID`` (the correlation reference, scoped to this provider),
``MerchantRequestID``, ``ResultCode`` (verbatim; ``0`` is Daraja's own code, not a
universal success), ``ResultDesc`` and ``MpesaReceiptNumber`` (restricted).

Never retained: the phone number, amount, transaction date, any other
``CallbackMetadata`` item and the raw payload. None of them is needed to correlate an
observation or to append it as evidence.
"""

from __future__ import annotations

from app.callbacks.provider_events import ProviderEvent
from app.payments.provider_evidence import CallbackObservation, parse_stk_callback

MPESA_PROVIDER = "mpesa_daraja"
STK_RESULT_EVENT = "stk_push_result"


class MpesaStkCallbackAdapter:
    """Parse Daraja STK callbacks; rebuild the evidence observation of a retained one."""

    provider = MPESA_PROVIDER

    def parse(self, payload: object) -> ProviderEvent | None:
        observation = parse_stk_callback(payload)
        if observation is None:
            return None
        return ProviderEvent(
            provider=MPESA_PROVIDER,
            event_type=STK_RESULT_EVENT,
            correlation_reference=observation.checkout_request_id,
            secondary_reference=observation.merchant_request_id,
            result_code=observation.result_code,
            result_description=observation.result_description,
            provider_transaction_id=observation.receipt,
        )

    @staticmethod
    def observation(event: ProviderEvent) -> CallbackObservation | None:
        """The callback observation a retained M-Pesa event represents, or ``None``."""

        if (
            event.provider != MPESA_PROVIDER
            or event.event_type != STK_RESULT_EVENT
            or event.result_code is None
            or event.result_description is None
        ):
            return None
        return CallbackObservation(
            checkout_request_id=event.correlation_reference,
            merchant_request_id=event.secondary_reference,
            result_code=event.result_code,
            result_description=event.result_description,
            receipt=event.provider_transaction_id,
        )
