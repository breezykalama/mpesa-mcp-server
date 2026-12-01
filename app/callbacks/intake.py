"""Durable provider callback intake and controlled correlation (Slice E3.5c).

**Retention.** ``ProviderCallbackIntakeRepository.retain`` appends a structurally valid
provider event that could not be attributed when it arrived (unregistered identifier,
inconsistent owner, ownership or evidence storage unavailable). Identity is provider
scoped and content addressed (``fingerprint``): an identical redelivery is
``duplicate``, a materially different one is a new row. Storage failure raises
``InfrastructureUnavailableError``; a caller never reports retention it did not get.

**Correlation.** ``CallbackCorrelationService.correlate`` is run by a verified human
operator (OIDC JWKS, approver role, trusted issuer: the recovery-case authorization),
never by a worker. For one retained row it:

1. fails closed if the row is missing, or if its stored fields no longer reproduce its
   fingerprint (``integrity_failure``);
2. returns the existing result if the row is already correlated (idempotent);
3. resolves the owner only through the provider's authoritative registry, by the exact
   provider-scoped reference. M-Pesa is the only provider with one
   (``payment_checkout_ownership``); any other provider is ``unsupported_provider``.
   No phone, amount, time or ``correlation_id`` matching exists. An unregistered
   identifier stays unresolved, and so does a legacy owner: applying a retained callback
   to a legacy transaction would change financial state, which this increment never does;
4. for a governed owner, appends the observation through the E3.5a recorder (owner
   re-checked in the evidence transaction, replay-key idempotency, conflicts appended)
   and then records the correlation, which the database admits only when it matches the
   registered owner and that evidence row.

Every attempt is appended to ``provider_callback_correlations`` with the operator. The
evidence stays ``unverified``. Nothing here completes or settles a payment, changes a
dispatch or transaction, creates a claim, queries a provider, retries or resubmits.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.approvals.reviewer import VerifiedReviewer, normalize_trusted_issuers
from app.auth.oidc import OperatorIdentity
from app.callbacks.governed import GovernedCallbackIntake
from app.callbacks.mpesa_adapter import MPESA_PROVIDER, MpesaStkCallbackAdapter
from app.callbacks.provider_events import ProviderEvent
from app.infrastructure.health import InfrastructureUnavailableError
from app.storage.database import SessionFactory
from app.storage.models import ProviderCallbackCorrelationModel, ProviderCallbackIntakeModel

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

_EVIDENCE_REASONS: dict[str, CorrelationReason] = {
    "recorded": "evidence_recorded",
    "recorded_conflicting": "evidence_recorded_conflicting",
    "duplicate": "evidence_duplicate",
    "conflicting_duplicate": "evidence_conflict_recorded",
}


class IntakeNotFoundError(LookupError):
    """No retained callback has this identifier."""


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

    def get(self, intake_id: str) -> ProviderCallbackIntakeModel | None:
        try:
            with self._session_factory() as session:
                return session.get(ProviderCallbackIntakeModel, intake_id)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc

    def list_uncorrelated(self, limit: int) -> list[IntakeRecord]:
        correlated = select(ProviderCallbackCorrelationModel.intake_id).where(
            ProviderCallbackCorrelationModel.outcome == "correlated"
        )
        try:
            with self._session_factory() as session:
                rows = session.scalars(
                    select(ProviderCallbackIntakeModel)
                    .where(ProviderCallbackIntakeModel.intake_id.not_in(correlated))
                    .order_by(ProviderCallbackIntakeModel.received_at)
                    .limit(limit)
                ).all()
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE) from exc
        return [_record(row, correlated=False) for row in rows]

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

    def list_uncorrelated(self, *, operator: OperatorIdentity, limit: int) -> list[IntakeRecord]:
        VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)
        return self._intake.list_uncorrelated(limit)

    def correlate(self, intake_id: str, *, operator: OperatorIdentity) -> CorrelationResult:
        """Correlate one retained callback. Raises ``ReviewerNotEligibleError``,
        ``IntakeNotFoundError`` or ``InfrastructureUnavailableError``."""

        actor = VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)
        row = self._intake.get(intake_id)
        if row is None:
            raise IntakeNotFoundError("Retained callback not found.")
        existing = self._existing_correlation(intake_id)
        if existing is not None:
            return existing
        event = _event(row)
        if event.fingerprint != row.fingerprint:
            return self._unresolved(intake_id, "integrity_failure", actor)
        observation = (
            MpesaStkCallbackAdapter.observation(event) if row.provider == MPESA_PROVIDER else None
        )
        if observation is None:
            return self._unresolved(intake_id, "unsupported_provider", actor)
        registered = self._ownership.registered_owner(event.correlation_reference)
        if registered is None:
            return self._unresolved(intake_id, "unregistered_identifier", actor)
        owner_type, owner_id = registered
        if owner_type != GOVERNED_OWNER:
            return self._unresolved(intake_id, "legacy_owner", actor)

        result = self._ownership.record_observation(observation)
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
    "CallbackCorrelationService",
    "CorrelationResult",
    "IntakeNotFoundError",
    "IntakeRecord",
    "IntakeResult",
    "ProviderCallbackIntakeRepository",
]
