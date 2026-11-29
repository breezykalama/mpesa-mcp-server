"""Durable payment recovery cases for uncertain or conflicting attempts (Slice E2.3c.1).

A recovery case records that a human must investigate an execution attempt whose
financial outcome the E2.3b policy could not settle (``investigation_required``). It
explains why (the opening reason and an assessment snapshot with evidence references),
who is responsible (the assigned operator) and what was done (an append-only history).

Case statuses - ``open``, ``investigating``, ``awaiting_provider_evidence``,
``escalated``, ``closed`` - are investigation states, never payment states. Closing a
case does not mean the payment succeeded, failed or settled, does not release or change
the execution claim, and does not alter attempts or evidence. Nothing here initiates,
retries or queries a payment, and nothing is wired into HTTP, MCP, workers or startup.

Authorization: every operator mutation takes a server-side ``OperatorIdentity`` and
verifies it with the existing ``VerifiedReviewer`` rules (IdP-verified delegated human,
approver role, trusted issuer). Application principals, MCP agents, static tokens,
development and disabled-auth identities are refused. Integrating these operations into
an operator interface requires an authenticated route that obtains the identity from the
existing OIDC boundary; none exists in this slice.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar, get_args
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.postgres_repository import (
    STORAGE_UNAVAILABLE_MESSAGE,
    _begin_locked_transaction,
)
from app.approvals.reviewer import VerifiedReviewer, normalize_trusted_issuers
from app.auth.oidc import OperatorIdentity
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.execution_evidence import (
    ExecutionAttemptNotFoundError,
    ExecutionAttemptRecord,
    PostgresExecutionEvidenceRepository,
)
from app.payments.outcome_policy import FinancialOutcomeAssessment, assess_financial_outcome
from app.storage.database import SessionFactory
from app.storage.models import (
    PaymentExecutionAttemptModel,
    PaymentRecoveryCaseEventModel,
    PaymentRecoveryCaseModel,
)

RecoveryCaseStatus = Literal[
    "open", "investigating", "awaiting_provider_evidence", "escalated", "closed"
]
OpeningReason = Literal[
    "conflicting_provider_evidence",
    "unresolved_provider_evidence",
    "no_financial_result_reported",
]
ClosureDecision = Literal["investigation_complete", "referred_externally", "opened_in_error"]
InvestigationStatus = Literal["investigating", "awaiting_provider_evidence"]
RecoveryEventType = Literal[
    "opened", "assigned", "note_recorded", "status_changed", "escalated", "closed"
]

ACTIVE_STATUSES: frozenset[str] = frozenset(
    {"open", "investigating", "awaiting_provider_evidence", "escalated"}
)
OPENING_REASONS: frozenset[str] = frozenset(get_args(OpeningReason))
CLOSURE_DECISIONS: frozenset[str] = frozenset(get_args(ClosureDecision))
INVESTIGATION_STATUSES: frozenset[str] = frozenset(get_args(InvestigationStatus))
MAX_NOTE_LENGTH = 4000
_T = TypeVar("_T")


class RecoveryCaseError(ValueError):
    """Base class for refused recovery-case operations."""


class RecoveryCaseNotFoundError(LookupError):
    """Raised when the recovery case does not exist."""


class RecoveryCaseTransitionError(RecoveryCaseError):
    """Raised for a transition the case lifecycle does not allow (including closed cases)."""


class StaleRecoveryCaseError(RecoveryCaseError):
    """Raised when ``expected_version`` no longer matches the case."""


class InvalidRecoveryCaseInputError(RecoveryCaseError):
    """Raised for missing, malformed or out-of-bounds input."""


class RecoveryCaseRecord(BaseModel):
    """Read-only view of a recovery case. Never a payment outcome."""

    model_config = ConfigDict(frozen=True)

    case_id: str
    attempt_id: str
    claim_id: str
    approval_id: str
    payload_hash: str
    status: RecoveryCaseStatus
    opening_reason: OpeningReason
    opening_assessment: dict[str, Any]
    assigned_issuer: str | None
    assigned_subject: str | None
    closure_decision: ClosureDecision | None
    closed_at: datetime | None
    version: int
    created_at: datetime
    updated_at: datetime
    completion_established: Literal[False] = False
    settlement_confirmed: Literal[False] = False


class RecoveryCaseEventRecord(BaseModel):
    """Read-only view of one append-only recovery-case history entry."""

    model_config = ConfigDict(frozen=True)

    event_id: str
    case_id: str
    sequence: int
    event_type: RecoveryEventType
    actor_type: Literal["system", "operator"]
    actor_issuer: str | None
    actor_subject: str | None
    actor_display_name: str | None
    actor_authentication_method: str | None
    from_status: str | None
    to_status: str | None
    note: str | None
    details: dict[str, Any] | None
    recorded_at: datetime


@dataclass(frozen=True)
class OpenCaseOutcome:
    """Result of opening or retrieving the attempt's case."""

    case: RecoveryCaseRecord
    created: bool
    closed_case_exists: bool


class PostgresRecoveryCaseRepository:
    """Durable recovery cases and their append-only history (internal only)."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        trusted_operator_issuers: frozenset[str] | set[str] | None = None,
    ) -> None:
        """``trusted_operator_issuers`` defaults to empty: every mutation is refused."""

        self._session_factory = session_factory
        self._trusted_issuers = normalize_trusted_issuers(trusted_operator_issuers)

    # --- System action: open or retrieve -----------------------------------------------

    def open_case(
        self,
        attempt: ExecutionAttemptRecord,
        *,
        reason: OpeningReason,
        assessment_snapshot: dict[str, Any],
    ) -> OpenCaseOutcome:
        """Open the attempt's case, or return the existing one (idempotent).

        Serialized per attempt by locking the attempt row. If an active case exists it is
        returned unchanged. A closed case is never reopened: if the attempt only has
        closed cases, the latest is returned with ``closed_case_exists=True`` and no new
        case is opened. The partial unique index guarantees at most one active case.
        """

        if reason not in OPENING_REASONS:
            raise InvalidRecoveryCaseInputError(f"Unsupported opening reason: {reason!r}")
        if not isinstance(assessment_snapshot, dict):
            raise InvalidRecoveryCaseInputError("Assessment snapshot must be an object.")

        def operation(session: Session) -> OpenCaseOutcome:
            locked = session.scalars(
                select(PaymentExecutionAttemptModel)
                .where(PaymentExecutionAttemptModel.attempt_id == attempt.attempt_id)
                .with_for_update()
            ).one_or_none()
            if locked is None or (
                locked.claim_id,
                locked.approval_id,
                locked.payload_hash,
            ) != (attempt.claim_id, attempt.approval_id, attempt.payload_hash):
                raise ExecutionAttemptNotFoundError("Execution attempt not found.")
            active = _active_case(session, attempt.attempt_id)
            if active is not None:
                return OpenCaseOutcome(_to_case(active), created=False, closed_case_exists=False)
            latest = _latest_case(session, attempt.attempt_id)
            if latest is not None:
                return OpenCaseOutcome(_to_case(latest), created=False, closed_case_exists=True)

            case_id = str(uuid4())
            now = func.clock_timestamp()
            session.add(
                PaymentRecoveryCaseModel(
                    case_id=case_id,
                    attempt_id=attempt.attempt_id,
                    claim_id=attempt.claim_id,
                    approval_id=attempt.approval_id,
                    payload_hash=attempt.payload_hash,
                    status="open",
                    opening_reason=reason,
                    opening_assessment=assessment_snapshot,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            _append_event(
                session,
                case_id,
                event_type="opened",
                operator=None,
                to_status="open",
                details={"opening_reason": reason},
            )
            return OpenCaseOutcome(
                _to_case(_load_case(session, case_id)), created=True, closed_case_exists=False
            )

        try:
            return self._write(operation)
        except IntegrityError as exc:
            # A concurrent opener won the unique active-case index: return its case.
            try:
                with self._session_factory() as session:
                    active = _active_case(session, attempt.attempt_id)
            except SQLAlchemyError as read_exc:
                raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from read_exc
            if active is None:
                raise InvalidRecoveryCaseInputError(
                    "Recovery case violates a persistence constraint."
                ) from exc
            return OpenCaseOutcome(_to_case(active), created=False, closed_case_exists=False)

    # --- Operator actions ---------------------------------------------------------------

    def assign_case(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        assignee_subject: str | None = None,
        note: str | None = None,
        expected_version: int | None = None,
    ) -> RecoveryCaseRecord:
        """Assign the case (to the operator by default) within the operator's issuer."""

        actor = self._verify(operator)
        subject = (
            actor.subject
            if assignee_subject is None
            else _text("assignee_subject", assignee_subject, 255)
        )
        text_note = _optional_text("note", note)

        def change(model: PaymentRecoveryCaseModel) -> _Change:
            _require_active(model)
            return _Change(
                event_type="assigned",
                values={"assigned_issuer": actor.issuer, "assigned_subject": subject},
                details={"assignee_issuer": actor.issuer, "assignee_subject": subject},
                note=text_note,
            )

        return self._mutate(case_id, actor, expected_version, change)

    def record_note(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        note: str,
        expected_version: int | None = None,
    ) -> RecoveryCaseRecord:
        """Append an investigation note to an active case."""

        actor = self._verify(operator)
        text_note = _text("note", note, MAX_NOTE_LENGTH)

        def change(model: PaymentRecoveryCaseModel) -> _Change:
            _require_active(model)
            return _Change(event_type="note_recorded", values={}, details=None, note=text_note)

        return self._mutate(case_id, actor, expected_version, change)

    def update_status(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        status: InvestigationStatus,
        note: str | None = None,
        expected_version: int | None = None,
    ) -> RecoveryCaseRecord:
        """Move an active case to ``investigating`` or ``awaiting_provider_evidence``."""

        actor = self._verify(operator)
        if status not in INVESTIGATION_STATUSES:
            raise RecoveryCaseTransitionError(
                "Use escalate_case or close_case for those transitions."
            )
        text_note = _optional_text("note", note)

        def change(model: PaymentRecoveryCaseModel) -> _Change:
            _require_active(model)
            if model.status == status:
                raise RecoveryCaseTransitionError(f"Case is already {status}.")
            return _Change(
                event_type="status_changed",
                values={"status": status},
                details=None,
                note=text_note,
                from_status=model.status,
                to_status=status,
            )

        return self._mutate(case_id, actor, expected_version, change)

    def escalate_case(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        note: str,
        expected_version: int | None = None,
    ) -> RecoveryCaseRecord:
        """Escalate an active, not-yet-escalated case; a reason is required."""

        actor = self._verify(operator)
        text_note = _text("note", note, MAX_NOTE_LENGTH)

        def change(model: PaymentRecoveryCaseModel) -> _Change:
            _require_active(model)
            if model.status == "escalated":
                raise RecoveryCaseTransitionError("Case is already escalated.")
            return _Change(
                event_type="escalated",
                values={"status": "escalated"},
                details=None,
                note=text_note,
                from_status=model.status,
                to_status="escalated",
            )

        return self._mutate(case_id, actor, expected_version, change)

    def close_case(
        self,
        case_id: str,
        *,
        operator: OperatorIdentity,
        decision: ClosureDecision,
        rationale: str,
        expected_version: int | None = None,
    ) -> RecoveryCaseRecord:
        """Close an active case with an investigation decision and rationale.

        The decision describes the *investigation*, never the payment: closing does not
        establish success, failure or settlement and does not touch the claim or evidence.
        """

        actor = self._verify(operator)
        if decision not in CLOSURE_DECISIONS:
            raise InvalidRecoveryCaseInputError(f"Unsupported closure decision: {decision!r}")
        text_rationale = _text("rationale", rationale, MAX_NOTE_LENGTH)

        def change(model: PaymentRecoveryCaseModel) -> _Change:
            _require_active(model)
            return _Change(
                event_type="closed",
                values={
                    "status": "closed",
                    "closure_decision": decision,
                    "closed_at": func.clock_timestamp(),
                },
                details={"closure_decision": decision},
                note=text_rationale,
                from_status=model.status,
                to_status="closed",
            )

        return self._mutate(case_id, actor, expected_version, change)

    # --- Reads --------------------------------------------------------------------------

    def get_case(self, case_id: str) -> RecoveryCaseRecord | None:
        try:
            with self._session_factory() as session:
                model = session.get(PaymentRecoveryCaseModel, case_id)
                return None if model is None else _to_case(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def get_current_case(self, attempt_id: str) -> RecoveryCaseRecord | None:
        """The attempt's active case, else its most recent closed case, else ``None``."""

        try:
            with self._session_factory() as session:
                model = _active_case(session, attempt_id) or _latest_case(session, attempt_id)
                return None if model is None else _to_case(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def list_events(self, case_id: str) -> tuple[RecoveryCaseEventRecord, ...]:
        try:
            with self._session_factory() as session:
                if session.get(PaymentRecoveryCaseModel, case_id) is None:
                    raise RecoveryCaseNotFoundError("Recovery case not found.")
                models = session.scalars(
                    select(PaymentRecoveryCaseEventModel)
                    .where(PaymentRecoveryCaseEventModel.case_id == case_id)
                    .order_by(PaymentRecoveryCaseEventModel.sequence)
                ).all()
                return tuple(_to_event(model) for model in models)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    # --- Internals ----------------------------------------------------------------------

    def _verify(self, operator: OperatorIdentity) -> VerifiedReviewer:
        # Raises ReviewerNotEligibleError for anything but a verified human approver.
        return VerifiedReviewer.from_identity(operator, trusted_issuers=self._trusted_issuers)

    def _mutate(
        self,
        case_id: str,
        actor: VerifiedReviewer,
        expected_version: int | None,
        change: Callable[[PaymentRecoveryCaseModel], _Change],
    ) -> RecoveryCaseRecord:
        def operation(session: Session) -> RecoveryCaseRecord:
            model = session.scalars(
                select(PaymentRecoveryCaseModel)
                .where(PaymentRecoveryCaseModel.case_id == case_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            ).one_or_none()
            if model is None:
                raise RecoveryCaseNotFoundError("Recovery case not found.")
            if expected_version is not None and model.version != expected_version:
                raise StaleRecoveryCaseError("Recovery case changed; reload and retry.")
            planned = change(model)
            values = {
                **planned.values,
                "version": model.version + 1,
                "updated_at": func.clock_timestamp(),
            }
            result = session.execute(
                update(PaymentRecoveryCaseModel)
                .where(
                    PaymentRecoveryCaseModel.case_id == case_id,
                    PaymentRecoveryCaseModel.version == model.version,
                    PaymentRecoveryCaseModel.status != "closed",
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            if getattr(result, "rowcount", 0) != 1:  # pragma: no cover - guarded by row lock
                raise StaleRecoveryCaseError("Recovery case changed; reload and retry.")
            _append_event(
                session,
                case_id,
                event_type=planned.event_type,
                operator=actor,
                from_status=planned.from_status,
                to_status=planned.to_status,
                note=planned.note,
                details=planned.details,
            )
            return _to_case(_load_case(session, case_id))

        try:
            return self._write(operation)
        except IntegrityError as exc:
            raise InvalidRecoveryCaseInputError(
                "Recovery case change violates a persistence constraint."
            ) from exc

    def _write(self, operation: Callable[[Session], _T]) -> _T:
        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                return operation(session)
        except IntegrityError:
            raise
        except DataError as exc:
            raise InvalidRecoveryCaseInputError("Recovery case data is invalid.") from exc
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc


@dataclass(frozen=True)
class _Change:
    event_type: RecoveryEventType
    values: dict[str, Any]
    details: dict[str, Any] | None
    note: str | None
    from_status: str | None = None
    to_status: str | None = None


@dataclass(frozen=True)
class RecoveryCaseResult:
    """What ``RecoveryCaseService.evaluate_and_open`` found and did."""

    assessment: FinancialOutcomeAssessment
    case: RecoveryCaseRecord | None
    created: bool
    closed_case_exists: bool


class RecoveryCaseService:
    """Open a recovery case when the E2.3b assessment requires investigation."""

    def __init__(
        self,
        evidence: PostgresExecutionEvidenceRepository,
        cases: PostgresRecoveryCaseRepository,
    ) -> None:
        self._evidence = evidence
        self._cases = cases

    def evaluate_and_open(self, claim_id: str) -> RecoveryCaseResult:
        """Assess the claim's attempt; open or retrieve its case only if investigation is required.

        Reads evidence, assesses it (pure, no external call, no lock held), then opens or
        retrieves the case in one short transaction. A clean assessment opens nothing;
        an existing case is never updated, closed or reopened here.
        """

        attempt = self._evidence.get_attempt(claim_id)
        if attempt is None:
            raise ExecutionAttemptNotFoundError("Execution attempt not found.")
        assessment = assess_financial_outcome(attempt, self._evidence.list_evidence(claim_id))
        if not assessment.investigation_required:
            current = self._cases.get_current_case(attempt.attempt_id)
            # Derived from the returned case, never from the assessment: new evidence
            # must not change how an existing (possibly closed) case is reported.
            return RecoveryCaseResult(
                assessment,
                current,
                created=False,
                closed_case_exists=current is not None and current.status == "closed",
            )
        if assessment.outcome not in OPENING_REASONS:  # pragma: no cover - policy invariant
            raise InvalidRecoveryCaseInputError("Assessment cannot open a recovery case.")
        reason: OpeningReason = assessment.outcome  # type: ignore[assignment]
        outcome = self._cases.open_case(
            attempt, reason=reason, assessment_snapshot=assessment_snapshot(assessment)
        )
        return RecoveryCaseResult(
            assessment,
            outcome.case,
            created=outcome.created,
            closed_case_exists=outcome.closed_case_exists,
        )


def assessment_snapshot(assessment: FinancialOutcomeAssessment) -> dict[str, Any]:
    """The JSON snapshot stored with a case: reasons and evidence references only."""

    return {
        "outcome": assessment.outcome,
        "correlation_status": assessment.correlation_status,
        "conflict_reasons": list(assessment.conflict_reasons),
        "uncertainty_reasons": list(assessment.uncertainty_reasons),
        "notes": list(assessment.notes),
        "reported_results": [
            {
                "evidence_id": r.evidence_id,
                "sequence": r.sequence,
                "source": r.source,
                "result_code": r.result_code,
                "classification": r.classification,
            }
            for r in assessment.reported_results
        ],
        "evidence": [
            {
                "evidence_id": ref.evidence_id,
                "sequence": ref.sequence,
                "evidence_type": ref.evidence_type,
                "evidence_source": ref.evidence_source,
                "role": ref.role,
            }
            for ref in assessment.evidence
        ],
        "evidence_through_sequence": max((ref.sequence for ref in assessment.evidence), default=0),
        "verification_status": assessment.verification_status,
        "verification_reasons": list(assessment.verification_reasons),
        "completion_established": False,
        "settlement_confirmed": False,
    }


def _append_event(
    session: Session,
    case_id: str,
    *,
    event_type: RecoveryEventType,
    operator: VerifiedReviewer | None,
    from_status: str | None = None,
    to_status: str | None = None,
    note: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    sequence = (
        session.execute(
            select(func.coalesce(func.max(PaymentRecoveryCaseEventModel.sequence), 0)).where(
                PaymentRecoveryCaseEventModel.case_id == case_id
            )
        ).scalar_one()
        + 1
    )
    session.add(
        PaymentRecoveryCaseEventModel(
            event_id=str(uuid4()),
            case_id=case_id,
            sequence=sequence,
            event_type=event_type,
            actor_type="system" if operator is None else "operator",
            actor_issuer=None if operator is None else operator.issuer,
            actor_subject=None if operator is None else operator.subject,
            actor_display_name=None if operator is None else operator.display_name,
            actor_authentication_method=None
            if operator is None
            else operator.authentication_method,
            from_status=from_status,
            to_status=to_status,
            note=note,
            details=details,
            recorded_at=func.clock_timestamp(),
        )
    )
    session.flush()


def _require_active(model: PaymentRecoveryCaseModel) -> None:
    if model.status not in ACTIVE_STATUSES:
        raise RecoveryCaseTransitionError("Recovery case is closed and cannot change.")


def _text(name: str, value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidRecoveryCaseInputError(f"{name} must be a non-empty string")
    if len(value) > limit or "\x00" in value:
        raise InvalidRecoveryCaseInputError(f"{name} must be at most {limit} characters")
    return value


def _optional_text(name: str, value: object) -> str | None:
    return None if value is None else _text(name, value, MAX_NOTE_LENGTH)


def _active_case(session: Session, attempt_id: str) -> PaymentRecoveryCaseModel | None:
    return session.scalars(
        select(PaymentRecoveryCaseModel).where(
            PaymentRecoveryCaseModel.attempt_id == attempt_id,
            PaymentRecoveryCaseModel.status != "closed",
        )
    ).one_or_none()


def _latest_case(session: Session, attempt_id: str) -> PaymentRecoveryCaseModel | None:
    return session.scalars(
        select(PaymentRecoveryCaseModel)
        .where(PaymentRecoveryCaseModel.attempt_id == attempt_id)
        .order_by(PaymentRecoveryCaseModel.created_at.desc(), PaymentRecoveryCaseModel.case_id)
        .limit(1)
    ).one_or_none()


def _load_case(session: Session, case_id: str) -> PaymentRecoveryCaseModel:
    return session.scalars(
        select(PaymentRecoveryCaseModel)
        .where(PaymentRecoveryCaseModel.case_id == case_id)
        .execution_options(populate_existing=True)
    ).one()


def _to_case(model: PaymentRecoveryCaseModel) -> RecoveryCaseRecord:
    return RecoveryCaseRecord.model_validate(
        {
            "case_id": model.case_id,
            "attempt_id": model.attempt_id,
            "claim_id": model.claim_id,
            "approval_id": model.approval_id,
            "payload_hash": model.payload_hash,
            "status": model.status,
            "opening_reason": model.opening_reason,
            "opening_assessment": model.opening_assessment,
            "assigned_issuer": model.assigned_issuer,
            "assigned_subject": model.assigned_subject,
            "closure_decision": model.closure_decision,
            "closed_at": model.closed_at.astimezone(UTC) if model.closed_at else None,
            "version": model.version,
            "created_at": model.created_at.astimezone(UTC),
            "updated_at": model.updated_at.astimezone(UTC),
        }
    )


def _to_event(model: PaymentRecoveryCaseEventModel) -> RecoveryCaseEventRecord:
    return RecoveryCaseEventRecord.model_validate(
        {
            "event_id": model.event_id,
            "case_id": model.case_id,
            "sequence": model.sequence,
            "event_type": model.event_type,
            "actor_type": model.actor_type,
            "actor_issuer": model.actor_issuer,
            "actor_subject": model.actor_subject,
            "actor_display_name": model.actor_display_name,
            "actor_authentication_method": model.actor_authentication_method,
            "from_status": model.from_status,
            "to_status": model.to_status,
            "note": model.note,
            "details": model.details,
            "recorded_at": model.recorded_at.astimezone(UTC),
        }
    )
