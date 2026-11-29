"""Map an STK Push Query result into the E2.2a provider-observation model (E2.2b).

Minimal and pure. An observation is produced only when Daraja accepted the query; its
source is ``provider_stk_push_query`` (never a callback), its identifiers are exactly
those the provider returned, and it never carries a settlement receipt. Mapping grants
no authority: the source capability keeps verification eligibility ``False`` until a
separately reviewed verification policy exists.
"""

from __future__ import annotations

from app.daraja.stk_push_query import StkPushQueryResult
from app.payments.provider_verification import (
    STK_PUSH_QUERY_SOURCE,
    AttemptBinding,
    ProviderIdentity,
    ProviderObservation,
)

_DARAJA_MPESA = ProviderIdentity()


def stk_query_observation(
    result: StkPushQueryResult,
    *,
    identity: ProviderIdentity = _DARAJA_MPESA,
    binding: AttemptBinding | None = None,
) -> ProviderObservation | None:
    """Return the query as an unverified observation, or ``None`` if it is unusable.

    Only an accepted query whose returned ``CheckoutRequestID`` exactly matches the
    requested one is mapped; the identifier is never replaced or invented, and no
    attempt binding is manufactured. ``MerchantRequestID`` is included only if returned,
    and no ``MpesaReceiptNumber`` is ever set.
    """

    if (
        result.transport != "completed"
        or result.request_acceptance != "accepted"
        or result.identity_matches is not True
    ):
        # A missing or different CheckoutRequestID is never mapped: the response cannot
        # be attributed to this payment, nor to the payment whose ID it carries. The
        # interpreter result keeps the mismatch reason for diagnostics.
        return None
    return ProviderObservation(
        source=STK_PUSH_QUERY_SOURCE,
        result_code=result.result_code,
        checkout_request_id=result.checkout_request_id,
        merchant_request_id=result.merchant_request_id,
        settlement_id=None,
        identity=identity,
        binding=binding,
    )
