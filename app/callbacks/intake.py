"""Durable provider callback intake and controlled correlation (Slice E3.5c).

**Retention.** ``ProviderCallbackIntakeRepository.retain`` appends a structurally valid
provider event that could not be attributed when it arrived (unregistered identifier,
inconsistent owner, ownership or evidence storage unavailable). Identity is provider
scoped and content addressed (``fingerprint``): an identical redelivery is
``duplicate``, a materially different one is a new row. Storage failure raises
``InfrastructureUnavailableError``; a caller never reports retention it did not get.

**Issuer scope.** Listing and correlation use the recovery-case authorization: a
verified human (OIDC JWKS) from a trusted issuer with the approver role, and *in scope*
only for a retained callback whose provider-scoped identifier is registered in
``payment_checkout_ownership`` to a governed dispatch whose payment a verified human of
the operator's own issuer approved (``app.approvals.issuer_scope``, the predicate
recovery cases use). Trusted issuers are separate boundaries. Ownerless, legacy-owned
and other-provider callbacks belong to no approved payment, so they are in no operator's
scope: they stay retained but are never listed, and a direct attempt is ``not found``,
exactly like an unknown or another issuer's callback. Scope is never taken from the
request or the callback payload; it is derived from the immutable ownership registry and
the persisted approval decisions, and re-checked inside the evidence transaction and the
correlation transaction.

**Correlation.** ``CallbackCorrelationService.correlate`` is run by such an operator,
never by a worker. For one in-scope retained row it:

1. fails closed if its stored fields no longer reproduce its fingerprint
   (``integrity_failure``);
2. returns the existing result if the row is already correlated (idempotent);
3. resolves the owner only through the registry, by the exact provider-scoped reference
   (no phone, amount, time or ``correlation_id`` matching);
4. appends the observation through the E3.5a recorder (owner re-checked in the evidence
   transaction, replay-key idempotency, conflicts appended) and then records the
   correlation, which the database admits only when it matches the registered owner
   and that evidence row's complete observation.

**Listing** is keyset-paginated by ``(received_at, intake_id)`` after the scope filter,
at most ``MAX_PAGE_SIZE`` rows per page, with an opaque cursor naming the last row
returned. No count and no out-of-scope identifier is ever exposed.

Every attempt is appended to ``provider_callback_correlations`` with the operator. The
evidence stays ``unverified``. Nothing here completes or settles a payment, changes a
dispatch or transaction, creates a claim, queries a provider, retries or resubmits.
"""

from __future__ import annotations

import base64
import binascii
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.issuer_scope import approved_by_issuer
from app.approvals.reviewer import VerifiedReviewer, normalize_trusted_issuers
from app.auth.oidc import OperatorIdentity
from app.callbacks.governed import GovernedCallbackIntake
from app.callbacks.mpesa_adapter import MPESA_PROVIDER, MpesaStkCallbackAdapter
from app.callbacks.provider_events import ProviderEvent
from app.infrastructure.health import InfrastructureUnavailableError
from app.storage.database import SessionFactory
from app.storage.models import (
    PaymentCheckoutOwnershipModel,
    PaymentDispatchOperationModel,
    ProviderCallbackCorrelationModel,
    ProviderCallbackIntakeModel,
)

logger = logging.getLogger(__name__)

IntakeReason = Literal[
    "unregistered_identifier",
    "ownership_unavailable",
    "ownership_inconsistent",
    "evidence_unavailable",
]
CorrelationReason = Literal[
    "evidence_recorded",
    "evidence_recorded_conflicting",
    "evidence_duplicate",
    "evidence_conflict_recorded",
    "unregistered_identifier",
    "legacy_owner",
    "ownership_inconsistent",
    "unsupported_provider",
    "integrity_failure",
]
GOVERNED_OWNER = "governed_dispatch"
STORAGE_UNAVAILABLE = "Callback intake storage is unavailable."
UNIQUE_VIOLATION = "23505"
MAX_PAGE_SIZE = 100
_CURSOR_SEPARATOR = "|"

_EVIDENCE_REASONS: dict[str, CorrelationReason] = {
    "recorded": "evidence_recorded",
    "recorded_conflicting": "evidence_recorded_conflicting",
    "duplicate": "evidence_duplicate",
    "conflicting_duplicate": "evidence_conflict_recorded",
}


class IntakeNotFoundError(LookupError):
    """No retained callback with this identifier is in the operator's scope."""


class InvalidCursorError(ValueError):
    """The listing cursor is malformed."""


class _OutOfScope(Exception):  # noqa: N818 - internal control flow, never escapes
    """The owner seen inside a write transaction is not in the operator's scope."""


@dataclass(frozen=True)
class IntakePage:
    """One page of in-scope retained callbacks; ``next_cursor`` is ``None`` at the end."""

    records: list[IntakeRecord]
    next_cursor: str | None


@dataclass(frozen=True)
class IntakeResult:
    """Outcome of offering an event to the durable intake. Never a payment result."""

    status: Literal["retained", "duplicate"]
    intake_id: str


@dataclass(frozen=True)
class IntakeRecord:
    """A retained observation, without its restricted field."""

    intake_id: str
    provider: str
    event_type: str
    provider_reference: str
    result_code: str | None
    intake_reason: str
    source_verification: str
    received_at: object
    correlated: bool


@dataclass(frozen=True)
class CorrelationResult:
    """One correlation attempt. ``correlated`` never means verified, complete or settled."""

    intake_id: str
    outcome: Literal["correlated", "unresolved"]
    reason: CorrelationReason
    created: bool
    owner_type: str | None = None
    evidence_recorded: bool = False


class ProviderCallbackIntakeRepository:
    """Append-only retention of provider events. Raises ``InfrastructureUnavailableError``."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def retain(
        self, event: ProviderEvent, *, reason: IntakeReason, source_verification: str
    ) -> IntakeResult:
        fingerprint = event.fingerprint
        try:
            existing = self._find(event.provider, fingerprint)
            if existing is not None:
                return IntakeResult("duplicate", existing)
            intake_id = str(uuid4())
            try:
                with self._session_factory() as session, session.begin():
                    session.add(
                        ProviderCallbackIntakeModel(
                            intake_id=intake_id,
                            provider=event.provider,
                            event_type=event.event_type,
                            provider_reference=event.correlation_reference,
                            secondary_reference=event.secondary_reference,
                            result_code=event.result_code,
                            result_description=event.result_description,
                            provider_transaction_id=event.provider_transaction_id,
                            fingerprint=fingerprint,
                            source_verification=source_verification,
                            intake_reason=reason,
                        )
                    )
            except IntegrityError:
                # A concurrent identical delivery committed first: one row, idempotent.
                existing = self._find(event.provider, fingerprint)
                if existing is None:
                    raise
                return IntakeResult("duplicate", existing)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc
        return IntakeResult("retained", intake_id)

    def get_in_scope(self, intake_id: str, *, issuer: str) -> ProviderCallbackIntakeModel | None:
        """The retained row only if it is in ``issuer``'s scope (one query for both)."""

        try:
            with self._session_factory() as session:
                return session.scalars(
                    select(ProviderCallbackIntakeModel).where(
                        ProviderCallbackIntakeModel.intake_id == intake_id,
                        _intake_in_scope(issuer),
                    )
                ).one_or_none()
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc

    def list_uncorrelated(
        self, *, issuer: str, limit: int, cursor: str | None = None
    ) -> IntakePage:
        """In-scope, uncorrelated rows after ``cursor``, ordered by ``(received_at, id)``."""

        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise InvalidCursorError("Page size is out of range.")
        after = _decode_cursor(cursor) if cursor is not None else None
        correlated = select(ProviderCallbackCorrelationModel.intake_id).where(
            ProviderCallbackCorrelationModel.outcome == "correlated"
        )
        conditions: list[ColumnElement[bool]] = [
            _intake_in_scope(issuer),
            ProviderCallbackIntakeModel.intake_id.not_in(correlated),
        ]
        if after is not None:
            received_at, intake_id = after
            conditions.append(
                or_(
                    ProviderCallbackIntakeModel.received_at > received_at,
                    and_(
                        ProviderCallbackIntakeModel.received_at == received_at,
                        ProviderCallbackIntakeModel.intake_id > intake_id,
                    ),
                )
            )
        try:
            with self._session_factory() as session:
                rows = session.scalars(
                    select(ProviderCallbackIntakeModel)
                    .where(*conditions)
                    .order_by(
                        ProviderCallbackIntakeModel.received_at,
                        ProviderCallbackIntakeModel.intake_id,
                    )
                    .limit(limit + 1)
                ).all()
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc
        page = list(rows[:limit])
        next_cursor = _encode_cursor(page[-1]) if len(rows) > limit else None
        return IntakePage([_record(row, correlated=False) for row in page], next_cursor)

    def _find(self, provider: str, fingerprint: str) -> str | None:
        with self._session_factory() as session:
            return session.scalar(
                select(ProviderCallbackIntakeModel.intake_id).where(
                    ProviderCallbackIntakeModel.provider == provider,
                    ProviderCallbackIntakeModel.fingerprint == fingerprint,
                )
            )


class CallbackCorrelationService:
    """Operator-triggered, idempotent correlation of retained callbacks."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        trusted_operator_issuers: frozenset[str] | set[str] | None = None,
    ) -> None:
        """``trusted_operator_issuers`` defaults to empty: every attempt is refused."""

        self._session_factory = session_factory
        self._intake = ProviderCallbackIntakeRepository(session_factory)
        self._ownership = GovernedCallbackIntake(session_factory=session_factory)
        self._trusted_issuers = normalize_trusted_issuers(trusted_operator_issuers)

    @property
    def intake(self) -> ProviderCallbackIntakeRepository:
        return self._intake

    def list_uncorrelated(
        self, *, operator: OperatorIdentity, limit: int, cursor: str | None = None
    ) -> IntakePage:
        """Raises ``ReviewerNotEligibleError``, ``InvalidCursorError`` or
        ``InfrastructureUnavailableError``."""

        actor = VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)
        return self._intake.list_uncorrelated(issuer=actor.issuer, limit=limit, cursor=cursor)

    def correlate(self, intake_id: str, *, operator: OperatorIdentity) -> CorrelationResult:
        """Correlate one retained callback. Raises ``ReviewerNotEligibleError``,
        ``IntakeNotFoundError`` or ``InfrastructureUnavailableError``."""

        actor = VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)
        # Unknown, ownerless, legacy-owned, other-provider and other-issuer callbacks are
        # indistinguishable: none is in scope.
        row = self._intake.get_in_scope(intake_id, issuer=actor.issuer)
        if row is None:
            raise IntakeNotFoundError("Retained callback not found.")
        existing = self._existing_correlation(intake_id)
        if existing is not None:
            return existing
        event = _event(row)
        if event.fingerprint != row.fingerprint:
            return self._unresolved(intake_id, "integrity_failure", actor)
        observation = MpesaStkCallbackAdapter.observation(event)
        registered = self._ownership.registered_owner(event.correlation_reference)
        if observation is None or registered is None or registered[0] != GOVERNED_OWNER:
            # Unreachable for an in-scope row (registrations never change); fail closed.
            raise IntakeNotFoundError("Retained callback not found.")
        owner_id = registered[1]

        def authorize(session: Session, operation_id: str) -> None:
            # Final check in the evidence transaction: the owner the recorder locked is
            # the one the scope was derived from, and it is still in this issuer's scope.
            if operation_id != owner_id or not _owner_in_scope(session, operation_id, actor.issuer):
                raise _OutOfScope()

        try:
            result = self._ownership.record_observation(observation, authorize=authorize)
        except _OutOfScope:
            raise IntakeNotFoundError("Retained callback not found.") from None
        if result.status == "storage_unavailable":
            raise InfrastructureUnavailableError("Callback evidence could not be recorded.")
        reason = _EVIDENCE_REASONS.get(result.status)
        if reason is None or result.evidence_id is None:
            return self._unresolved(intake_id, "ownership_inconsistent", actor)
        return self._correlated(intake_id, reason, owner_id, result.evidence_id, actor)

    def _existing_correlation(self, intake_id: str) -> CorrelationResult | None:
        try:
            with self._session_factory() as session:
                row = session.scalars(
                    select(ProviderCallbackCorrelationModel).where(
                        ProviderCallbackCorrelationModel.intake_id == intake_id,
                        ProviderCallbackCorrelationModel.outcome == "correlated",
                    )
                ).one_or_none()
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc
        if row is None:
            return None
        return CorrelationResult(
            intake_id,
            "correlated",
            row.reason,  # type: ignore[arg-type]
            created=False,
            owner_type=row.owner_type,
            evidence_recorded=True,
        )

    def _correlated(
        self,
        intake_id: str,
        reason: CorrelationReason,
        owner_id: str,
        evidence_id: str,
        actor: VerifiedReviewer,
    ) -> CorrelationResult:
        try:
            self._append(
                intake_id,
                "correlated",
                reason,
                actor,
                owner_type=GOVERNED_OWNER,
                owner_id=owner_id,
                evidence_id=evidence_id,
            )
        except _OutOfScope:
            raise IntakeNotFoundError("Retained callback not found.") from None
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) != UNIQUE_VIOLATION:
                # The database refused it: not the registered owner and its evidence.
                return self._unresolved(intake_id, "ownership_inconsistent", actor)
            # A concurrent attempt correlated it first; the evidence write was idempotent.
            existing = self._existing_correlation(intake_id)
            if existing is None:
                raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from None
            return existing
        self._log(intake_id, "correlated", reason)
        return CorrelationResult(
            intake_id,
            "correlated",
            reason,
            created=True,
            owner_type=GOVERNED_OWNER,
            evidence_recorded=True,
        )

    def _unresolved(
        self, intake_id: str, reason: CorrelationReason, actor: VerifiedReviewer
    ) -> CorrelationResult:
        try:
            self._append(intake_id, "unresolved", reason, actor)
        except IntegrityError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc
        self._log(intake_id, "unresolved", reason)
        return CorrelationResult(intake_id, "unresolved", reason, created=True)

    def _append(
        self,
        intake_id: str,
        outcome: str,
        reason: CorrelationReason,
        actor: VerifiedReviewer,
        *,
        owner_type: str | None = None,
        owner_id: str | None = None,
        evidence_id: str | None = None,
    ) -> None:
        try:
            with self._session_factory() as session, session.begin():
                if owner_id is not None and not _owner_in_scope(session, owner_id, actor.issuer):
                    raise _OutOfScope()
                session.add(
                    ProviderCallbackCorrelationModel(
                        correlation_id=str(uuid4()),
                        intake_id=intake_id,
                        outcome=outcome,
                        reason=reason,
                        owner_type=owner_type,
                        owner_id=owner_id,
                        evidence_id=evidence_id,
                        actor_issuer=actor.issuer,
                        actor_subject=actor.subject,
                    )
                )
        except IntegrityError:
            raise
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc

    @staticmethod
    def _log(intake_id: str, outcome: str, reason: str) -> None:
        logger.info(
            "Retained callback correlation attempt.",
            extra={
                "event_type": "callback_intake_correlation",
                "intake_id": intake_id,
                "status": outcome,
                "reason": reason,
            },
        )


def _intake_in_scope(issuer: str) -> ColumnElement[bool]:
    """An M-Pesa row registered to a governed dispatch approved by ``issuer``'s humans."""

    return and_(
        ProviderCallbackIntakeModel.provider == MPESA_PROVIDER,
        exists().where(
            PaymentCheckoutOwnershipModel.checkout_request_id
            == ProviderCallbackIntakeModel.provider_reference,
            PaymentCheckoutOwnershipModel.owner_type == GOVERNED_OWNER,
            PaymentDispatchOperationModel.operation_id == PaymentCheckoutOwnershipModel.owner_id,
            PaymentDispatchOperationModel.checkout_request_id
            == ProviderCallbackIntakeModel.provider_reference,
            approved_by_issuer(
                PaymentDispatchOperationModel.approval_id,
                PaymentDispatchOperationModel.payload_hash,
                issuer,
            ),
        ),
    )


def _owner_in_scope(session: Session, operation_id: str, issuer: str) -> bool:
    return (
        session.scalar(
            select(PaymentDispatchOperationModel.operation_id).where(
                PaymentDispatchOperationModel.operation_id == operation_id,
                approved_by_issuer(
                    PaymentDispatchOperationModel.approval_id,
                    PaymentDispatchOperationModel.payload_hash,
                    issuer,
                ),
            )
        )
        is not None
    )


def _encode_cursor(row: ProviderCallbackIntakeModel) -> str:
    raw = f"{row.received_at.isoformat()}{_CURSOR_SEPARATOR}{row.intake_id}"
    return base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    """Strictly parse a cursor: a timezone-aware timestamp and a UUID, nothing else."""

    try:
        if not 0 < len(cursor) <= 128:
            raise ValueError
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("ascii")
        stamp, intake_id = raw.split(_CURSOR_SEPARATOR)
        received_at = datetime.fromisoformat(stamp)
        if received_at.tzinfo is None or str(UUID(intake_id)) != intake_id:
            raise ValueError
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise InvalidCursorError("Malformed listing cursor.") from exc
    return received_at, intake_id


def _event(row: ProviderCallbackIntakeModel) -> ProviderEvent:
    return ProviderEvent(
        provider=row.provider,
        event_type=row.event_type,
        correlation_reference=row.provider_reference,
        secondary_reference=row.secondary_reference,
        result_code=row.result_code,
        result_description=row.result_description,
        provider_transaction_id=row.provider_transaction_id,
    )


def _record(row: ProviderCallbackIntakeModel, *, correlated: bool) -> IntakeRecord:
    return IntakeRecord(
        intake_id=row.intake_id,
        provider=row.provider,
        event_type=row.event_type,
        provider_reference=row.provider_reference,
        result_code=row.result_code,
        intake_reason=row.intake_reason,
        source_verification=row.source_verification,
        received_at=row.received_at,
        correlated=correlated,
    )


__all__ = [
    "MAX_PAGE_SIZE",
    "CallbackCorrelationService",
    "CorrelationResult",
    "IntakeNotFoundError",
    "IntakePage",
    "IntakeRecord",
    "IntakeResult",
    "InvalidCursorError",
    "ProviderCallbackIntakeRepository",
]
