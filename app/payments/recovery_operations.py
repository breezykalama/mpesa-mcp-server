"""Operator-authorized recovery investigation (Slice E2.3c.2).

Lets a verified human operator inspect an active recovery case and request one
read-only STK Push Query for the case's own payment attempt, then review the
re-evaluated financial assessment. Internal only: no HTTP or MCP entry point exists.
A future operator interface must call these methods with an ``OperatorIdentity``
produced by the existing authenticated OIDC boundary, never from request data.

Safety model for ``request_status_investigation``:

1. the operator is verified (``VerifiedReviewer``: IdP-verified delegated human,
   approver role, trusted issuer); the case must be active and its attempt queryable
   under the E2.3a rule (``queryable_checkout_request_id``); the operator cannot supply
   a CheckoutRequestID;
2. a ``requested`` operation is **committed before** any provider call (unique per case
   and operation key; the case row lock is held only for this short transaction);
3. the existing ``StkQueryEvidenceService`` sends one read-only query and appends the
   evidence, with no database lock held during the network call;
4. the operation is finished once: ``recorded`` (with the evidence and a re-evaluated
   assessment snapshot), ``failed`` (known not dispatched) or ``uncertain``.

The same operation key never dispatches twice, concurrent requesters with the same key
get the one reserved operation, and an operation left ``requested`` by a crash or
database failure is reported as unfinished and never taken over or redispatched; a new
investigation needs a new operation key. Database ownership of an operation is not
proof of exactly-once HTTP delivery: an ``uncertain`` or unfinished operation may or may
not have reached the provider.

Nothing here initiates or retries a payment, releases a claim, changes a case status,
closes a case or establishes completion or settlement.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.postgres_repository import (
    STORAGE_UNAVAILABLE_MESSAGE,
    _begin_locked_transaction,
)
from app.approvals.reviewer import VerifiedReviewer, normalize_trusted_issuers
from app.auth.oidc import OperatorIdentity
from app.daraja.stk_push_query import StkPushQueryResult
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.execution_evidence import (
    ExecutionAttemptNotFoundError,
    ExecutionAttemptRecord,
    PostgresExecutionEvidenceRepository,
)
from app.payments.outcome_policy import FinancialOutcomeAssessment, assess_financial_outcome
from app.payments.provider_verification import AttemptCorrelationContext
from app.payments.recovery_cases import (
    ACTIVE_STATUSES,
    PostgresRecoveryCaseRepository,
    RecoveryCaseEventRecord,
    RecoveryCaseNotFoundError,
    RecoveryCaseRecord,
    RecoveryCaseTransitionError,
    _to_case,
    assessment_snapshot,
)
from app.payments.stk_query_evidence import (
    AttemptNotQueryableError,
    StkQueryEvidenceService,
    queryable_checkout_request_id,
)
from app.storage.database import SessionFactory
from app.storage.models import (
    ApprovalDecisionModel,
    PaymentRecoveryCaseModel,
    PaymentRecoveryOperationModel,
)

OperationStatus = Literal["requested", "recorded", "failed", "uncertain"]
FinishedStatus = Literal["recorded", "failed", "uncertain"]
OPERATION_TYPE = "provider_status_query"
MAX_OPERATION_KEY_LENGTH = 128
_T = TypeVar("_T")


class RecoveryOperationError(ValueError):
    """Base class for refused recovery operations."""


class InvalidRecoveryOperationError(RecoveryOperationError):
    """Raised for a missing or malformed operation key or finish request."""


class InvestigationCooldownError(RecoveryOperationError):
    """Raised when the case had an investigation within the configured cooldown.

    Enforced under the case row lock at reservation time, so it holds across
    application workers and cannot be bypassed with a different operation key.
    """

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("A recent investigation of this case is still cooling down.")
        self.retry_after_seconds = retry_after_seconds


class RecoveryOperationNotFoundError(LookupError):
    """Raised when the operation does not exist for the requested case."""


class RecoveryOperationFinishedError(RecoveryOperationError):
    """Raised when finishing an operation that is no longer ``requested``."""


class RecoveryOperationRecord(BaseModel):
    """Read-only view of one investigation operation. Never a payment outcome."""

    model_config = ConfigDict(frozen=True)

    operation_id: str
    case_id: str
    attempt_id: str
    claim_id: str
    operation_key: str
    operation_type: str
    status: OperationStatus
    requested_by_issuer: str
    requested_by_subject: str
    requested_by_display_name: str | None
    requested_by_authentication_method: str
    dispatched: bool | None
    evidence_id: str | None
    failure_reason: str | None
    result: dict[str, Any] | None
    requested_at: datetime
    finished_at: datetime | None

    @property
    def unfinished(self) -> bool:
        """``True`` while the outcome is unrecorded: dispatch may or may not have happened."""

        return self.status == "requested"


@dataclass(frozen=True)
class ReservationOutcome:
    operation: RecoveryOperationRecord
    created: bool


class PostgresRecoveryOperationRepository:
    """Durable investigation operations (internal only)."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        trusted_operator_issuers: frozenset[str] | set[str] | None = None,
        investigation_cooldown_seconds: float = 0,
    ) -> None:
        """``trusted_operator_issuers`` defaults to empty: every reservation is refused.

        ``investigation_cooldown_seconds`` is the minimum database-clock time between
        reservations for the same case (any operator, any key); ``0`` disables it.
        """

        if isinstance(investigation_cooldown_seconds, bool) or investigation_cooldown_seconds < 0:
            raise ValueError("investigation_cooldown_seconds must be zero or positive")
        self._session_factory = session_factory
        self._trusted_issuers = normalize_trusted_issuers(trusted_operator_issuers)
        self._cooldown_seconds = float(investigation_cooldown_seconds)

    def reserve(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        operation_key: str,
    ) -> ReservationOutcome:
        """Durably reserve (or return) the case's operation for ``operation_key``.

        Commits a ``requested`` operation in one short transaction under the case row
        lock; refuses closed cases. An existing operation with the same key is returned
        unchanged (``created=False``) whatever its state, so it is never redispatched.
        """

        actor = VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)
        key = _operation_key(operation_key)

        def operation(session: Session) -> ReservationOutcome:
            case = session.scalars(
                select(PaymentRecoveryCaseModel)
                .where(PaymentRecoveryCaseModel.case_id == case_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).one_or_none()
            if case is None:
                raise RecoveryCaseNotFoundError("Recovery case not found.")
            existing = _operation_by_key(session, case_id, key)
            if existing is not None:
                return ReservationOutcome(_to_operation(existing), created=False)
            if case.status not in ACTIVE_STATUSES:
                raise RecoveryCaseTransitionError("Recovery case is closed.")
            if self._cooldown_seconds > 0:
                # Under the case row lock, so concurrent reservations for this case
                # serialize here; the database clock decides, not a worker's clock.
                elapsed = session.execute(
                    select(
                        func.extract(
                            "epoch",
                            func.clock_timestamp()
                            - func.max(PaymentRecoveryOperationModel.requested_at),
                        )
                    ).where(PaymentRecoveryOperationModel.case_id == case_id)
                ).scalar_one()
                if elapsed is not None and float(elapsed) < self._cooldown_seconds:
                    remaining = self._cooldown_seconds - float(elapsed)
                    raise InvestigationCooldownError(max(1, math.ceil(remaining)))
            operation_id = str(uuid4())
            session.add(
                PaymentRecoveryOperationModel(
                    operation_id=operation_id,
                    case_id=case.case_id,
                    attempt_id=case.attempt_id,
                    claim_id=case.claim_id,
                    operation_key=key,
                    operation_type=OPERATION_TYPE,
                    status="requested",
                    requested_by_issuer=actor.issuer,
                    requested_by_subject=actor.subject,
                    requested_by_display_name=actor.display_name,
                    requested_by_authentication_method=actor.authentication_method,
                    requested_at=func.clock_timestamp(),
                )
            )
            session.flush()
            return ReservationOutcome(
                _to_operation(_load_operation(session, operation_id)), created=True
            )

        try:
            return self._write(operation)
        except IntegrityError as exc:
            # A concurrent requester reserved the same key first: return its operation.
            try:
                with self._session_factory() as session:
                    existing = _operation_by_key(session, case_id, key)
            except SQLAlchemyError as read_exc:
                raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from read_exc
            if existing is None:
                raise InvalidRecoveryOperationError(
                    "Recovery operation violates a persistence constraint."
                ) from exc
            return ReservationOutcome(_to_operation(existing), created=False)

    def finish(
        self,
        operation_id: str,
        *,
        status: FinishedStatus,
        dispatched: bool | None,
        failure_reason: str | None = None,
        evidence_id: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> RecoveryOperationRecord:
        """Move a ``requested`` operation to its single terminal state."""

        if status not in ("recorded", "failed", "uncertain"):
            raise InvalidRecoveryOperationError(f"Unsupported terminal status: {status!r}")

        def operation(session: Session) -> RecoveryOperationRecord:
            model = session.scalars(
                select(PaymentRecoveryOperationModel)
                .where(PaymentRecoveryOperationModel.operation_id == operation_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).one_or_none()
            if model is None:
                raise InvalidRecoveryOperationError("Recovery operation not found.")
            if model.status != "requested":
                raise RecoveryOperationFinishedError("Recovery operation is already finished.")
            session.execute(
                update(PaymentRecoveryOperationModel)
                .where(
                    PaymentRecoveryOperationModel.operation_id == operation_id,
                    PaymentRecoveryOperationModel.status == "requested",
                )
                .values(
                    status=status,
                    dispatched=dispatched,
                    failure_reason=failure_reason,
                    evidence_id=evidence_id,
                    result=result,
                    finished_at=func.clock_timestamp(),
                )
                .execution_options(synchronize_session=False)
            )
            return _to_operation(_load_operation(session, operation_id))

        try:
            return self._write(operation)
        except IntegrityError as exc:
            raise InvalidRecoveryOperationError(
                "Recovery operation outcome violates a persistence constraint."
            ) from exc

    def get_operation(self, operation_id: str) -> RecoveryOperationRecord | None:
        try:
            with self._session_factory() as session:
                model = session.get(PaymentRecoveryOperationModel, operation_id)
                return None if model is None else _to_operation(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def get_case_in_scope(self, case_id: str, *, issuer: str) -> RecoveryCaseRecord | None:
        """Return the case only if a verified-human approval from ``issuer`` authorized it.

        Existence and scope are resolved together in one statement: the case row is
        returned only when its own approval (bound by ``approval_id`` and
        ``payload_hash``) has an ``approve`` decision from a human authenticated via
        ``oidc_jwks`` whose issuer is ``issuer``. Unknown and out-of-scope cases both
        yield ``None`` through the same query, with no extra lookup for either. This
        equalizes the database work; it does not make SQL execution constant-time.
        """

        authorized = exists().where(
            ApprovalDecisionModel.approval_id == PaymentRecoveryCaseModel.approval_id,
            ApprovalDecisionModel.payload_hash == PaymentRecoveryCaseModel.payload_hash,
            ApprovalDecisionModel.decision == "approve",
            ApprovalDecisionModel.principal_type == "human",
            ApprovalDecisionModel.authentication_method == "oidc_jwks",
            ApprovalDecisionModel.reviewer_issuer == issuer,
        )
        try:
            with self._session_factory() as session:
                model = session.scalars(
                    select(PaymentRecoveryCaseModel).where(
                        PaymentRecoveryCaseModel.case_id == case_id, authorized
                    )
                ).one_or_none()
                return None if model is None else _to_case(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def list_operations(self, case_id: str) -> tuple[RecoveryOperationRecord, ...]:
        try:
            with self._session_factory() as session:
                models = session.scalars(
                    select(PaymentRecoveryOperationModel)
                    .where(PaymentRecoveryOperationModel.case_id == case_id)
                    .order_by(
                        PaymentRecoveryOperationModel.requested_at,
                        PaymentRecoveryOperationModel.operation_id,
                    )
                ).all()
                return tuple(_to_operation(model) for model in models)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def _write(self, operation: Callable[[Session], _T]) -> _T:
        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                return operation(session)
        except IntegrityError:
            raise
        except DataError as exc:
            raise InvalidRecoveryOperationError("Recovery operation data is invalid.") from exc
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc


@dataclass(frozen=True)
class RecoveryCaseInspection:
    """A case with its opening and *current* assessments and full history."""

    case: RecoveryCaseRecord
    opening_assessment: dict[str, Any]
    current_assessment: FinancialOutcomeAssessment
    current_assessment_snapshot: dict[str, Any]
    assessment_changed: bool
    events: tuple[RecoveryCaseEventRecord, ...]
    operations: tuple[RecoveryOperationRecord, ...]
    completion_established: Literal[False] = False
    settlement_confirmed: Literal[False] = False


@dataclass(frozen=True)
class InvestigationResult:
    """The operation, whether this call dispatched it, and the current assessment."""

    operation: RecoveryOperationRecord
    dispatched_now: bool
    query: StkPushQueryResult | None
    assessment: FinancialOutcomeAssessment
    completion_established: Literal[False] = False
    settlement_confirmed: Literal[False] = False


class RecoveryInvestigationService:
    """Inspect recovery cases and run operator-authorized, read-only status queries."""

    def __init__(
        self,
        *,
        evidence: PostgresExecutionEvidenceRepository,
        cases: PostgresRecoveryCaseRepository,
        operations: PostgresRecoveryOperationRepository,
        status_queries: StkQueryEvidenceService,
        trusted_operator_issuers: frozenset[str] | set[str] | None = None,
    ) -> None:
        self._evidence = evidence
        self._cases = cases
        self._operations = operations
        self._status_queries = status_queries
        self._trusted_issuers = normalize_trusted_issuers(trusted_operator_issuers)

    def inspect_case(self, case_id: str, *, operator: OperatorIdentity) -> RecoveryCaseInspection:
        """Read a case and reassess its attempt now; nothing is modified."""

        actor = self._verify(operator)
        case, attempt = self._case_and_attempt(case_id, actor)
        current = assess_financial_outcome(attempt, self._evidence.list_evidence(case.claim_id))
        snapshot = assessment_snapshot(current)
        return RecoveryCaseInspection(
            case=case,
            opening_assessment=case.opening_assessment,
            current_assessment=current,
            current_assessment_snapshot=snapshot,
            assessment_changed=snapshot != case.opening_assessment,
            events=self._cases.list_events(case_id),
            operations=self._operations.list_operations(case_id),
        )

    def request_status_investigation(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        operation_key: str,
    ) -> InvestigationResult:
        """Run (at most once per key) a read-only STK query for the case's attempt."""

        actor = self._verify(operator)
        case, attempt = self._case_and_attempt(case_id, actor)
        if case.status not in ACTIVE_STATUSES:
            raise RecoveryCaseTransitionError("Recovery case is closed.")
        records = self._evidence.list_evidence(case.claim_id)
        queryable_checkout_request_id(
            AttemptCorrelationContext.from_records(attempt, records), records
        )

        reservation = self._operations.reserve(
            case_id, operator=operator, operation_key=operation_key
        )
        operation = reservation.operation
        if not reservation.created:
            return InvestigationResult(
                operation=operation,
                dispatched_now=False,
                query=None,
                assessment=self._assess(attempt, case.claim_id),
            )

        # The operation is committed; no database lock is held during the provider call.
        try:
            recording = self._status_queries.query_and_record(
                case.claim_id, query_key=f"recovery-operation:{operation.operation_id}"
            )
        except AttemptNotQueryableError:
            finished = self._operations.finish(
                operation.operation_id,
                status="failed",
                dispatched=False,
                failure_reason="attempt_not_queryable",
            )
            return InvestigationResult(finished, False, None, self._assess(attempt, case.claim_id))
        except InfrastructureUnavailableError:
            # The query may have been sent; its evidence could not be recorded.
            finished = self._operations.finish(
                operation.operation_id,
                status="uncertain",
                dispatched=None,
                failure_reason="evidence_recording_unavailable",
            )
            return InvestigationResult(finished, True, None, self._assess(attempt, case.claim_id))
        except Exception:
            self._operations.finish(
                operation.operation_id,
                status="uncertain",
                dispatched=None,
                failure_reason="unexpected_error",
            )
            raise

        assessment = self._assess(attempt, case.claim_id)
        finished = self._operations.finish(
            operation.operation_id,
            status="recorded",
            dispatched=True,
            evidence_id=recording.evidence.evidence_id,
            result={
                "query": {
                    "transport": recording.query.transport,
                    "request_acceptance": recording.query.request_acceptance,
                    "provider_result": recording.query.provider_result,
                    "identity_matches": recording.query.identity_matches,
                    "reasons": list(recording.query.reasons),
                },
                "evidence_id": recording.evidence.evidence_id,
                "evidence_type": recording.evidence.evidence_type,
                "correlated": recording.correlated,
                "assessment": assessment_snapshot(assessment),
                "completion_established": False,
                "settlement_confirmed": False,
            },
        )
        return InvestigationResult(finished, True, recording.query, assessment)

    def get_investigation(
        self,
        case_id: str,
        operation_id: str,
        *,
        operator: OperatorIdentity,
    ) -> RecoveryOperationRecord:
        """Return one of the case's operations; out of scope reads as not found."""

        actor = self._verify(operator)
        self._case_and_attempt(case_id, actor)
        operation = self._operations.get_operation(operation_id)
        if operation is None or operation.case_id != case_id:
            raise RecoveryOperationNotFoundError("Recovery operation not found.")
        return operation

    def _verify(self, operator: OperatorIdentity) -> VerifiedReviewer:
        return VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)

    def _case_and_attempt(
        self, case_id: str, actor: VerifiedReviewer
    ) -> tuple[RecoveryCaseRecord, ExecutionAttemptRecord]:
        # Existence and organizational scope are resolved by one scoped query, so unknown
        # and out-of-scope cases take the same path and get the same answer.
        case = self._operations.get_case_in_scope(case_id, issuer=actor.issuer)
        if case is None:
            raise RecoveryCaseNotFoundError("Recovery case not found.")
        attempt = self._evidence.get_attempt(case.claim_id)
        if attempt is None or (
            attempt.attempt_id,
            attempt.approval_id,
            attempt.payload_hash,
        ) != (case.attempt_id, case.approval_id, case.payload_hash):
            raise ExecutionAttemptNotFoundError("Recovery case attempt not found.")
        return case, attempt

    def _assess(self, attempt: ExecutionAttemptRecord, claim_id: str) -> FinancialOutcomeAssessment:
        return assess_financial_outcome(attempt, self._evidence.list_evidence(claim_id))


def _operation_key(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise InvalidRecoveryOperationError("operation_key must be a non-empty, trimmed string")
    if len(value) > MAX_OPERATION_KEY_LENGTH or "\x00" in value:
        raise InvalidRecoveryOperationError("operation_key is too long or contains NUL")
    return value


def _operation_by_key(
    session: Session, case_id: str, key: str
) -> PaymentRecoveryOperationModel | None:
    return session.scalars(
        select(PaymentRecoveryOperationModel).where(
            PaymentRecoveryOperationModel.case_id == case_id,
            PaymentRecoveryOperationModel.operation_key == key,
        )
    ).one_or_none()


def _load_operation(session: Session, operation_id: str) -> PaymentRecoveryOperationModel:
    return session.scalars(
        select(PaymentRecoveryOperationModel)
        .where(PaymentRecoveryOperationModel.operation_id == operation_id)
        .execution_options(populate_existing=True)
    ).one()


def _to_operation(model: PaymentRecoveryOperationModel) -> RecoveryOperationRecord:
    return RecoveryOperationRecord.model_validate(
        {
            "operation_id": model.operation_id,
            "case_id": model.case_id,
            "attempt_id": model.attempt_id,
            "claim_id": model.claim_id,
            "operation_key": model.operation_key,
            "operation_type": model.operation_type,
            "status": model.status,
            "requested_by_issuer": model.requested_by_issuer,
            "requested_by_subject": model.requested_by_subject,
            "requested_by_display_name": model.requested_by_display_name,
            "requested_by_authentication_method": model.requested_by_authentication_method,
            "dispatched": model.dispatched,
            "evidence_id": model.evidence_id,
            "failure_reason": model.failure_reason,
            "result": model.result,
            "requested_at": model.requested_at.astimezone(UTC),
            "finished_at": model.finished_at.astimezone(UTC) if model.finished_at else None,
        }
    )
