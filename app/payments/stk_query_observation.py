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
    """Return the query as an unverified observation, or ``None`` if nothing was reported.

    Transport failures and rejected or unrecognizable query responses are not provider
    observations. The returned ``CheckoutRequestID`` is passed through unchanged, so a
    mismatch with the requested or recorded identifier surfaces in correlation instead
    of being corrected here. ``MerchantRequestID`` is included only if returned, and no
    ``MpesaReceiptNumber`` is ever set.
    """

    if result.transport != "completed" or result.request_acceptance != "accepted":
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
