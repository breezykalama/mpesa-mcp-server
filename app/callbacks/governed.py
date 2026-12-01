"""Callback ownership and governed callback evidence intake (Slice E3.5b).

An STK callback can belong to a legacy ``transactions`` row or to a governed
``payment_dispatch_operations`` row. Ownership is decided only by the callback's exact
``CheckoutRequestID`` against ``payment_checkout_ownership``, the registry that the
database itself maintains (migration ``0017_payment_checkout_ownership``). Phone number,
amount, timestamps and ``correlation_id`` are never consulted.

The registry is authoritative, not a cache: a PostgreSQL trigger registers the owner in
the same statement that persists an identifier on either table, an identifier has
exactly one owner across both tables, and a registration is never changed, removed or
reassigned. So the answer below cannot be invalidated by a concurrent writer:

* No registration: ``legacy``. Nothing owns the identifier yet, and nothing governed can
  be attributed. The callback continues on the unchanged legacy path (route replay
  protection, then ``StkCallbackHandler``), which reports it as ``unknown_transaction``
  unless a legacy transaction now owns it. A legacy transaction carrying the identifier
  is always its registered owner, so the handler can only ever update that owner.
* Registered to a legacy transaction: ``legacy``, as above.
* Registered to a governed dispatch: ``governed``. The callback is offered to the E3.5a
  ``GovernedCallbackEvidence`` recorder, which re-checks the registration inside the
  transaction that appends the evidence, appends it as ``unverified`` evidence and never
  changes a dispatch, transaction or payment state.

Ownership is a pure read. It never calls a provider, never runs an STK Push Query,
never submits or resubmits anything and never establishes completion or settlement.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.provider_evidence import (
    GOVERNED_OWNER,
    CallbackEvidenceResult,
    CallbackObservation,
    GovernedCallbackEvidence,
)
from app.storage.database import SessionFactory
from app.storage.models import PaymentCheckoutOwnershipModel

CallbackOwner = Literal["legacy", "governed"]
OwnershipReason = Literal["unregistered", "legacy_transaction", "governed_dispatch"]


@dataclass(frozen=True)
class CallbackOwnership:
    """Which record, if any, an STK callback's identifier belongs to."""

    owner: CallbackOwner
    reason: OwnershipReason
    checkout_request_id: str | None


class GovernedCallbackIntake:
    """Resolve callback ownership and record governed callbacks as evidence."""

    def __init__(self, *, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory
        self._recorder = GovernedCallbackEvidence(session_factory)

    def resolve(self, payload: dict[str, Any]) -> CallbackOwnership:
        """Return the callback's registered owner. Raises ``InfrastructureUnavailableError``.

        The identifier is read exactly as the legacy handler reads it (``str`` of any
        non-null value) so both paths use the same key.
        """

        identifier = _checkout_request_id(payload)
        if identifier is None:
            return CallbackOwnership("legacy", "unregistered", None)
        registered = self.registered_owner(identifier)
        if registered is None:
            return CallbackOwnership("legacy", "unregistered", identifier)
        owner_type, _owner_id = registered
        if owner_type != GOVERNED_OWNER:
            return CallbackOwnership("legacy", "legacy_transaction", identifier)
        return CallbackOwnership("governed", "governed_dispatch", identifier)

    def registered_owner(self, identifier: str) -> tuple[str, str] | None:
        """``(owner_type, owner_id)`` registered for ``identifier``, or ``None``.

        Raises ``InfrastructureUnavailableError``. Registrations never change, so the
        answer stays true once given.
        """

        try:
            with self._session_factory() as session:
                row = session.get(PaymentCheckoutOwnershipModel, identifier)
                registered = None if row is None else (row.owner_type, row.owner_id)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(
                "Callback ownership could not be determined."
            ) from exc
        return registered

    def record_observation(
        self,
        observation: CallbackObservation,
        *,
        authorize: Callable[[Session, str], None] | None = None,
    ) -> CallbackEvidenceResult:
        """Append an already-parsed (for example retained) callback; same rules as ``record``.

        ``authorize`` runs inside the evidence transaction once the owner is verified.
        """

        return self._recorder.record_observation(observation, authorize=authorize)

    def record(self, payload: dict[str, Any]) -> CallbackEvidenceResult:
        """Append a governed callback as unverified evidence (E3.5a semantics).

        The recorder re-reads the registration in the transaction that writes the
        evidence; it never relies on ``resolve`` having been called.
        """

        return self._recorder.record(payload)


def _checkout_request_id(payload: dict[str, Any]) -> str | None:
    body = payload.get("Body")
    callback = body.get("stkCallback") if isinstance(body, dict) else None
    if not isinstance(callback, dict):
        return None
    value = callback.get("CheckoutRequestID")
    if value is None:
        return None
    return str(value)
