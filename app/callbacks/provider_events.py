"""Provider-neutral representation of an inbound payment-provider event (Slice E3.5c).

A ``ProviderEvent`` is what the durable callback intake retains: the provider's own
identity, event type and identifiers, normalized by that provider's adapter. Nothing in
it is universal payment semantics:

* every identifier is **provider-scoped**: ``correlation_reference`` means something only
  together with ``provider`` (for M-Pesa it is the ``CheckoutRequestID``), so one
  provider's identifier can never name another provider's payment;
* ``result_code`` is the provider's own code, stored verbatim; there is no universal
  success code, and nothing here interprets it;
* ``provider_transaction_id`` is **restricted** (for M-Pesa, the receipt number): it is
  kept only because the evidence it may later become carries it, and it never appears in
  logs, audit events, responses or listings.

``fingerprint`` is the idempotency identity: a digest of the provider, event type and
every retained field. An identical redelivery has the same fingerprint; a materially
different observation (any field differs) has another. It is recomputed from the stored
fields to verify a retained row before it is ever used.

Arrival time, source verification, the reason for retention, correlation and evidence
status belong to the intake record and its correlation history, not to the event.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ProviderEvent:
    """One structurally valid provider observation. Not authenticated, not verified."""

    provider: str
    event_type: str
    correlation_reference: str
    secondary_reference: str | None
    result_code: str | None
    result_description: str | None
    provider_transaction_id: str | None
    """Restricted: never logged, audited, returned or listed."""

    @property
    def fingerprint(self) -> str:
        return event_fingerprint(
            provider=self.provider,
            event_type=self.event_type,
            correlation_reference=self.correlation_reference,
            secondary_reference=self.secondary_reference,
            result_code=self.result_code,
            result_description=self.result_description,
            provider_transaction_id=self.provider_transaction_id,
        )


def event_fingerprint(**fields: str | None) -> str:
    """SHA-256 of the canonical JSON of every retained field (the idempotency identity)."""

    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ProviderCallbackAdapter(Protocol):
    """Provider-specific parsing of an inbound callback into a ``ProviderEvent``."""

    provider: str

    def parse(self, payload: object) -> ProviderEvent | None:
        """The event if ``payload`` is structurally valid for this provider, else ``None``."""
