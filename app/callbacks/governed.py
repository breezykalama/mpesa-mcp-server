"""Callback ownership and governed callback evidence intake (Slice E3.5b).

An STK callback can belong to a legacy ``transactions`` row or to a governed
``payment_dispatch_operations`` row. Ownership is decided only by the callback's exact
``CheckoutRequestID`` against identifiers the system itself persisted; phone number,
amount, timestamps and ``correlation_id`` are never consulted.

* No governed dispatch carries the identifier: ``legacy``. The callback continues on
  the unchanged legacy path (route replay protection, then ``StkCallbackHandler``),
  which also reports a callback that matches nothing as ``unknown_transaction``.
* Exactly one governed dispatch and no legacy transaction: ``governed``. The callback
  is offered to the E3.5a ``GovernedCallbackEvidence`` recorder, which appends it as
  ``unverified`` evidence and never changes a dispatch, transaction or payment state.
* More than one governed dispatch, or a governed dispatch *and* a legacy transaction:
  ``ambiguous``. Nothing is processed or mutated.

Ownership is a pure read. It never calls a provider, never runs an STK Push Query,
never submits or resubmits anything and never establishes completion or settlement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.provider_evidence import CallbackEvidenceResult, GovernedCallbackEvidence
from app.storage.database import SessionFactory
from app.storage.models import PaymentDispatchOperationModel
from app.storage.repositories import TransactionRepositoryProtocol

CallbackOwner = Literal["legacy", "governed", "ambiguous"]
OwnershipReason = Literal[
    "no_governed_dispatch",
    "single_governed_dispatch",
    "multiple_governed_dispatches",
    "legacy_and_governed",
]


@dataclass(frozen=True)
class CallbackOwnership:
    """Which record, if any, an STK callback's identifier belongs to."""

    owner: CallbackOwner
    reason: OwnershipReason
    checkout_request_id: str | None


class GovernedCallbackIntake:
    """Resolve callback ownership and record governed callbacks as evidence."""

    def __init__(
        self,
        *,
        transaction_repository: TransactionRepositoryProtocol,
        session_factory: SessionFactory,
    ) -> None:
        self._transactions = transaction_repository
        self._session_factory = session_factory
        self._recorder = GovernedCallbackEvidence(session_factory)

    def resolve(self, payload: dict[str, Any]) -> CallbackOwnership:
        """Return the callback's owner. Raises ``InfrastructureUnavailableError``.

        The identifier is read exactly as the legacy handler reads it (``str`` of any
        non-null value) so both domains are checked with the same key.
        """

        identifier = _checkout_request_id(payload)
        if identifier is None:
            return CallbackOwnership("legacy", "no_governed_dispatch", None)
        try:
            with self._session_factory() as session:
                governed = session.scalars(
                    select(PaymentDispatchOperationModel.approval_id)
                    .where(PaymentDispatchOperationModel.checkout_request_id == identifier)
                    .limit(2)
                ).all()
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(
                "Callback ownership could not be determined."
            ) from exc
        if not governed:
            return CallbackOwnership("legacy", "no_governed_dispatch", identifier)
        if len(governed) > 1:
            return CallbackOwnership("ambiguous", "multiple_governed_dispatches", identifier)
        if self._transactions.find_by_checkout_request_id(identifier) is not None:
            return CallbackOwnership("ambiguous", "legacy_and_governed", identifier)
        return CallbackOwnership("governed", "single_governed_dispatch", identifier)

    def record(self, payload: dict[str, Any]) -> CallbackEvidenceResult:
        """Append a governed callback as unverified evidence (E3.5a semantics)."""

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
