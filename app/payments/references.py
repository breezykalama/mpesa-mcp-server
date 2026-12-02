"""Typed provenance for status-check references (issues #42 and #45).

A bare string passed to ``check_transaction_status`` says nothing about what kind of
identifier it is. Two separate things are recorded here, and neither grants permission
to query a provider:

* **Provenance** (``ReferenceClassification``): what the application can prove about a
  reference from where it came from: the MCP ``check_transaction_status`` tool declares
  its input to be a CheckoutRequestID, and a value equal to a stored legacy
  transaction's ``checkout_request_id`` is one. Anything else is ``caller_supplied`` and
  of ``unknown`` kind; its format is never used to guess the kind, so a receipt-shaped
  string is not a receipt.
* **Verification**: whether the reference is an authenticated, provider-supported
  Transaction Status identifier. Nothing in this repository can establish that today
  (no signed provider evidence, no verified ``TransactionID`` contract and no result
  intake), so the only verification state is ``unverified``. There is deliberately no
  constructor, enum member or function that produces any other state.

Knowing that a reference belongs to a legacy or governed payment is provenance, not
verification: it never makes the reference an M-Pesa transaction receipt.

The Daraja clients refuse every Transaction Status reference (default-deny; see
``app.daraja.client``). ``CheckoutRequestReference`` only selects which refusal they
report (``unsupported_reference`` rather than ``unverified_reference``); it is not a
security boundary, and losing it still refuses.

This module imports nothing from the application, so any layer can use it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ReferenceKind = Literal["checkout_request_id", "unknown"]
ReferenceProvenance = Literal[
    "declared_checkout_request_id", "legacy_transaction", "caller_supplied"
]
ReferenceVerification = Literal["unverified"]


class CheckoutRequestReference(str):
    """A reference proven, by where it came from, to be an STK Push ``CheckoutRequestID``."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class ReferenceClassification:
    """What is known about a status-check reference. Never a permission to query.

    ``account_scope`` (environment and shortcode) is not persisted with any reference
    today, so it is always ``None``. ``verification`` cannot be set by a caller.
    """

    provider: str | None
    kind: ReferenceKind
    value: str = field(repr=False)
    provenance: ReferenceProvenance
    account_scope: str | None = None
    verification: ReferenceVerification = field(default="unverified", init=False)

    def provider_reference(self) -> str:
        """The value to hand to a provider adapter, marked when it is a CheckoutRequestID."""

        if self.kind == "checkout_request_id":
            return CheckoutRequestReference(self.value)
        return str(self.value)


def classify_status_reference(
    value: str,
    *,
    declared_checkout: bool,
    legacy_provider: str | None,
) -> ReferenceClassification:
    """Classify a status-check reference by its provenance alone.

    ``declared_checkout`` is true when the caller's interface declares the value to be a
    CheckoutRequestID; ``legacy_provider`` is the provider of the stored legacy
    transaction whose ``checkout_request_id`` equals the value, if one exists. The
    governed ownership registry is deliberately not consulted: it cannot establish
    provider authentication, and answering differently for a governed payment would
    reveal another issuer's payment to any caller.
    """

    if legacy_provider is not None:
        return ReferenceClassification(
            provider=legacy_provider,
            kind="checkout_request_id",
            value=str(value),
            provenance="legacy_transaction",
        )
    if declared_checkout:
        return ReferenceClassification(
            provider=None,
            kind="checkout_request_id",
            value=str(value),
            provenance="declared_checkout_request_id",
        )
    return ReferenceClassification(
        provider=None,
        kind="unknown",
        value=str(value),
        provenance="caller_supplied",
    )
