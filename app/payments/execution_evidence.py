"""Durable payment execution attempts and append-only outcome evidence (Slice E2.1).

This module records *what was observed* about executing a claimed payment. It never
executes, retries or confirms a payment, and it is not exposed through MCP tools, HTTP
routes or the live payment service.

Model, per E1 execution claim:

* **Claim acquired**: the E1 ``payment_execution_claims`` row (unchanged here).
* **Attempt recorded**: at most one ``payment_execution_attempts`` row, created by the
  claim owner, who proves ownership with the E1 claim token.
* **Submission started**: ``submission_started`` evidence, written by the owner
  *before* calling the provider. It means the payment may have been sent, not that the
  provider received it.
* **Outcome unknown**: ``outcome_unknown`` evidence (timeout, connection error, ...).
* **Provider response observed**: ``provider_response_observed`` evidence from the
  initiation response, a callback or a status query, stored exactly as reported.
* **Verified terminal outcome**: *not recordable in E2.1.* Every row is stored with
  ``verification_level = 'unverified'`` (enforced by a database CHECK) and callers
  cannot choose a verification level. A trusted provider-verification path is E2.2.

Uncertainty is conservative: ``assess_attempt`` never reports a confirmed outcome and
never reports that resubmission is safe, and the absence of evidence is never treated
as proof that no provider side effect occurred.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from secrets import compare_digest
from typing import Any, Literal, TypeVar, get_args
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.integrity import canonical_payload_hash
from app.approvals.postgres_repository import (
    STORAGE_UNAVAILABLE_MESSAGE,
    UNIQUE_VIOLATION_SQLSTATE,
    ApprovalIntegrityError,
    _begin_locked_transaction,
    _verify_payload_integrity,
)
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.account_scope import (
    AccountScopeIntegrityError,
    IntegrationAccountScope,
    stored_account_scope,
)
from app.payments.execution_claims import claim_token_hash
from app.storage.database import SessionFactory
from app.storage.models import (
    ApprovalRequestModel,
    PaymentDispatchOperationModel,
    PaymentExecutionAttemptModel,
    PaymentExecutionClaimModel,
    PaymentExecutionEvidenceModel,
)

EvidenceType = Literal[
    "submission_started",
    "outcome_unknown",
    "provider_response_observed",
    "provider_query_unresolved",
]
EvidenceSource = Literal[
    "execution_worker",
    "provider_initiation_response",
    "provider_callback",
    "provider_status_query",
    "provider_stk_push_query",
]
StkQueryEvidenceType = Literal["provider_response_observed", "provider_query_unresolved"]
ProviderObservationSource = Literal[
    "provider_initiation_response",
    "provider_callback",
    "provider_status_query",
]
UncertaintyReason = Literal["timeout", "connection_error", "unexpected_error", "worker_interrupted"]
VerificationLevel = Literal["unverified"]
AttemptStage = Literal[
    "no_attempt",
    "attempt_recorded",
    "submission_possible",
    "outcome_unknown",
    "provider_response_observed",
    "conflicting_evidence",
]

PROVIDER_OBSERVATION_SOURCES: frozenset[str] = frozenset(get_args(ProviderObservationSource))
OWNER_VERIFIED_SOURCES: frozenset[str] = frozenset(
    {"execution_worker", "provider_initiation_response"}
)
"""Sources only the claim owner can observe; their evidence always requires the token."""
UNCERTAINTY_REASONS: frozenset[str] = frozenset(get_args(UncertaintyReason))
UNVERIFIED: VerificationLevel = "unverified"
DEFAULT_PROVIDER = "daraja"
DEFAULT_RAIL = "mpesa"
MAX_OBSERVATION_KEY_LENGTH = 160
CORRELATION_FIELDS = ("checkout_request_id", "merchant_request_id", "provider_transaction_id")
STK_QUERY_SOURCE: EvidenceSource = "provider_stk_push_query"
STK_QUERY_RESULT_FIELDS: dict[str, tuple[int, bool]] = {
    "result_code": (32, True),
    "result_description": (255, False),
    "checkout_request_id": (128, True),
    "merchant_request_id": (128, False),
}
"""Structured columns of an STK query result: (maximum length, required)."""
"""E2.3a: evidence from our own authenticated STK Push Query (migration 0011)."""
_T = TypeVar("_T")


class ExecutionEvidenceError(ValueError):
    """Base class for refused execution-evidence writes."""


class ExecutionClaimNotFoundError(LookupError):
    """Raised when the execution claim does not exist."""


class ExecutionAttemptNotFoundError(LookupError):
    """Raised when the execution attempt does not exist."""


class ClaimOwnershipError(PermissionError):
    """Raised when the presented claim token does not belong to the claim."""


class AttemptAlreadyRecordedError(ExecutionEvidenceError):
    """Raised when the claim already has an execution attempt.

    A second attempt is never created automatically: an existing attempt may already
    have reached the provider, so its evidence must be reconciled instead.
    """


class SubmissionNotStartedError(ExecutionEvidenceError):
    """Raised when evidence other than ``submission_started`` precedes it."""


class ConflictingEvidenceError(ExecutionEvidenceError):
    """Raised when an observation key is reused with different content."""


class QueryTargetMismatchError(ExecutionEvidenceError):
    """Raised when an STK query did not target the attempt's own CheckoutRequestID.

    The query was about another (or no established) request, so nothing is recorded
    against this attempt.
    """


class InvalidEvidenceError(ExecutionEvidenceError):
    """Raised when evidence fields are missing, malformed or out of bounds."""


@dataclass(frozen=True)
class DispatchAccountScope:
    """Whether an attempt was dispatched, and the account its dispatch is bound to."""

    dispatched: bool
    scope: IntegrationAccountScope | None


class ExecutionAttemptRecord(BaseModel):
    """Read-only view of a persisted execution attempt (never includes the claim token)."""

    model_config = ConfigDict(frozen=True)

    attempt_id: str
    claim_id: str
    approval_id: str
    payload_hash: str
    provider: str
    rail: str
    idempotency_key: str | None
    recorded_by: str
    correlation_id: str | None
    recorded_at: datetime


class ExecutionEvidenceRecord(BaseModel):
    """Read-only view of one append-only evidence row."""

    model_config = ConfigDict(frozen=True)

    evidence_id: str
    attempt_id: str
    claim_id: str
    approval_id: str
    payload_hash: str
    sequence: int
    evidence_type: EvidenceType
    evidence_source: EvidenceSource
    verification_level: VerificationLevel
    observation_key: str
    uncertainty_reason: str | None
    result_code: str | None
    result_description: str | None
    checkout_request_id: str | None
    merchant_request_id: str | None
    provider_transaction_id: str | None
    recorded_at: datetime
    provider_diagnostics: dict[str, Any] | None = None


@dataclass(frozen=True)
class StkQueryEvidence:
    """One STK Push Query outcome to append (built by ``StkQueryEvidenceService``).

    ``provider_response_observed`` carries a correlated, provider-reported result code
    and the attempt's ``CheckoutRequestID``; ``provider_query_unresolved`` carries no
    identifiers or result code. Both keep the redacted outcome in ``diagnostics``.
    Neither is verified, and neither establishes completion or settlement.
    """

    evidence_type: StkQueryEvidenceType
    diagnostics: dict[str, Any]
    result_code: str | None = None
    result_description: str | None = None
    checkout_request_id: str | None = None
    merchant_request_id: str | None = None


@dataclass(frozen=True)
class EvidenceOutcome:
    """Result of an evidence write. ``created`` is false for an identical duplicate."""

    created: bool
    evidence: ExecutionEvidenceRecord


@dataclass(frozen=True)
class AttemptAssessment:
    """Conservative reading of an attempt's evidence.

    ``confirmed`` and ``resubmission_safe`` are always ``False`` in E2.1: unverified
    observations are never authoritative, and once a claim exists a provider side effect
    can never be ruled out from missing evidence.
    """

    stage: AttemptStage
    observed_result_codes: tuple[str, ...]
    conflicting: bool
    confirmed: Literal[False] = False
    resubmission_safe: Literal[False] = False


class PostgresExecutionEvidenceRepository:
    """Record and read execution attempts and evidence for E1 claims.

    Internal infrastructure only: nothing in the application container builds it.
    Database failures raise ``InfrastructureUnavailableError``; there is no in-memory
    fallback.
    """

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    # --- Writes -------------------------------------------------------------------------

    def record_attempt(
        self,
        claim_id: str,
        *,
        claim_token: str,
        correlation_id: str | None = None,
    ) -> ExecutionAttemptRecord:
        """Record the single execution attempt for a claim, as the claim owner.

        Locks the claim row ``FOR UPDATE``, verifies the claim token against its stored
        hash, re-verifies the approval payload integrity, and refuses a second attempt.
        The idempotency key is read from the stored approval payload, never from the
        caller. ``recorded_by`` is the claim owner from the database.
        """

        return self._write(
            lambda session: self._record_attempt(
                session, claim_id, claim_token=claim_token, correlation_id=correlation_id
            )
        )

    def record_attempt_within(
        self,
        session: Session,
        claim_id: str,
        *,
        claim_token: str,
        correlation_id: str | None = None,
    ) -> ExecutionAttemptRecord:
        """Run ``record_attempt``'s checks and insert inside the caller's transaction.

        For trusted internal composition only (E3.1 preparation). The caller must own a
        READ COMMITTED transaction begun with ``_begin_locked_transaction``; nothing is
        committed here. Errors are raised unmapped for the caller to handle.
        """

        return self._record_attempt(
            session, claim_id, claim_token=claim_token, correlation_id=correlation_id
        )

    def record_submission_started(self, attempt_id: str, *, claim_token: str) -> EvidenceOutcome:
        """Record, before calling the provider, that the payment may now be sent."""

        return self._write(
            lambda session: self.record_submission_started_within(
                session, attempt_id, claim_token=claim_token
            )
        )

    def record_submission_started_within(
        self, session: Session, attempt_id: str, *, claim_token: str
    ) -> EvidenceOutcome:
        """``record_submission_started`` inside the caller's locked transaction (E3.2).

        For trusted internal composition only. Nothing is committed here, and errors are
        raised unmapped for the caller to handle.
        """

        return self._append(
            session,
            attempt_id,
            claim_token=claim_token,
            evidence_type="submission_started",
            evidence_source="execution_worker",
            observation_key="submission_started",
            fields={},
        )

    def record_outcome_unknown(
        self, attempt_id: str, *, claim_token: str, reason: UncertaintyReason
    ) -> EvidenceOutcome:
        """Record that the owner could not determine what the provider did."""

        if reason not in UNCERTAINTY_REASONS:
            raise InvalidEvidenceError(f"Unsupported uncertainty reason: {reason!r}")
        return self._write(
            lambda session: self.record_outcome_unknown_within(
                session, attempt_id, claim_token=claim_token, reason=reason
            )
        )

    def record_outcome_unknown_within(
        self,
        session: Session,
        attempt_id: str,
        *,
        claim_token: str,
        reason: UncertaintyReason,
    ) -> EvidenceOutcome:
        """``record_outcome_unknown`` inside the caller's locked transaction (E3.2)."""

        if reason not in UNCERTAINTY_REASONS:
            raise InvalidEvidenceError(f"Unsupported uncertainty reason: {reason!r}")
        return self._append(
            session,
            attempt_id,
            claim_token=claim_token,
            evidence_type="outcome_unknown",
            evidence_source="execution_worker",
            observation_key="outcome_unknown",
            fields={"uncertainty_reason": reason},
        )

    def record_provider_observation(
        self,
        attempt_id: str,
        *,
        source: ProviderObservationSource,
        observation_key: str,
        result_code: str,
        result_description: str | None = None,
        checkout_request_id: str | None = None,
        merchant_request_id: str | None = None,
        provider_transaction_id: str | None = None,
        claim_token: str | None = None,
    ) -> EvidenceOutcome:
        """Record a provider response exactly as observed, always ``unverified``.

        ``observation_key`` is the caller's stable identifier for this observation
        (for example a callback replay key); replaying it with identical content is
        idempotent and with different content raises ``ConflictingEvidenceError``.
        The initiation response is seen only by the claim owner, so it requires the
        claim token; callbacks and status queries do not carry one and must not pass it.
        No argument can make an observation authoritative.
        """

        key, fields = _observation_request(
            source,
            observation_key,
            claim_token=claim_token,
            result_code=result_code,
            result_description=result_description,
            checkout_request_id=checkout_request_id,
            merchant_request_id=merchant_request_id,
            provider_transaction_id=provider_transaction_id,
        )
        return self._write(
            lambda session: self._append(
                session,
                attempt_id,
                claim_token=claim_token,
                evidence_type="provider_response_observed",
                evidence_source=source,
                observation_key=key,
                fields=fields,
            )
        )

    def record_provider_observation_within(
        self,
        session: Session,
        attempt_id: str,
        *,
        source: ProviderObservationSource,
        observation_key: str,
        result_code: str,
        result_description: str | None = None,
        checkout_request_id: str | None = None,
        merchant_request_id: str | None = None,
        provider_transaction_id: str | None = None,
        claim_token: str | None = None,
    ) -> EvidenceOutcome:
        """``record_provider_observation`` inside the caller's locked transaction (E3.2)."""

        key, fields = _observation_request(
            source,
            observation_key,
            claim_token=claim_token,
            result_code=result_code,
            result_description=result_description,
            checkout_request_id=checkout_request_id,
            merchant_request_id=merchant_request_id,
            provider_transaction_id=provider_transaction_id,
        )
        return self._append(
            session,
            attempt_id,
            claim_token=claim_token,
            evidence_type="provider_response_observed",
            evidence_source=source,
            observation_key=key,
            fields=fields,
        )

    def record_stk_query_evidence(
        self,
        attempt_id: str,
        *,
        query_key: str,
        requested_checkout_request_id: str,
        evidence: StkQueryEvidence,
    ) -> EvidenceOutcome:
        """Append one STK Push Query outcome to the attempt it was made for (E2.3a).

        Under the attempt row lock this re-checks that ``requested_checkout_request_id``
        is the attempt's single owner-recorded ``CheckoutRequestID`` (from
        initiation-response evidence, which requires the claim token); otherwise
        ``QueryTargetMismatchError`` is raised and nothing is written. A correlated
        result must carry exactly that identifier; an unresolved outcome carries none.
        ``query_key`` deduplicates: the same key with identical content is idempotent,
        with different content ``ConflictingEvidenceError``. The evidence is always
        ``unverified`` and establishes neither completion nor settlement.
        """

        key = _bounded("query_key", query_key, MAX_OBSERVATION_KEY_LENGTH)
        requested = _bounded("requested_checkout_request_id", requested_checkout_request_id, 128)
        fields: dict[str, str | None]
        if evidence.evidence_type == "provider_response_observed":
            # The same rules the classifier applies (structured_field_problem).
            fields = {
                name: (
                    _bounded(name, value, limit)
                    if required
                    else _optional_bounded(name, value, limit)
                )
                for name, (limit, required) in STK_QUERY_RESULT_FIELDS.items()
                for value in (getattr(evidence, name),)
            }
            if fields["checkout_request_id"] != requested:
                raise InvalidEvidenceError("A query result must carry the queried identifier.")
        elif evidence.evidence_type == "provider_query_unresolved":
            if any(
                value is not None
                for value in (
                    evidence.result_code,
                    evidence.result_description,
                    evidence.checkout_request_id,
                    evidence.merchant_request_id,
                )
            ):
                raise InvalidEvidenceError("Unresolved query evidence carries no identifiers.")
            fields = {}
        else:
            raise InvalidEvidenceError("Unsupported STK query evidence type.")
        diagnostics = _canonical_diagnostics(evidence.diagnostics)

        def operation(session: Session) -> EvidenceOutcome:
            # Lock first, then re-check the target against append-only owner evidence.
            _lock_attempt(session, attempt_id)
            established = _initiation_checkout_ids(session, attempt_id)
            if established != {requested}:
                raise QueryTargetMismatchError(
                    "Query did not target the attempt's established CheckoutRequestID."
                )
            return self._append(
                session,
                attempt_id,
                claim_token=None,
                evidence_type=evidence.evidence_type,
                evidence_source=STK_QUERY_SOURCE,
                observation_key=f"{STK_QUERY_SOURCE}:{key}",
                fields=fields,
                diagnostics=diagnostics,
            )

        return self._write(operation)

    # --- Reads --------------------------------------------------------------------------

    def get_attempt(self, claim_id: str) -> ExecutionAttemptRecord | None:
        """Return the claim's attempt, or ``None`` if none was recorded."""

        try:
            with self._session_factory() as session:
                model = _load_attempt_for_claim(session, claim_id)
                return None if model is None else _to_attempt_record(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def dispatch_account_scope(self, attempt_id: str) -> DispatchAccountScope:
        """The account scope of the attempt's governed dispatch, if it was dispatched.

        ``dispatched`` is false when the attempt has no dispatch operation. A dispatch
        from before migration 0021, or one whose stored scope is not valid, has
        ``scope=None``: its account is unknown and is never inferred.
        """

        try:
            with self._session_factory() as session:
                model = session.scalars(
                    select(PaymentDispatchOperationModel).where(
                        PaymentDispatchOperationModel.attempt_id == attempt_id
                    )
                ).one_or_none()
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc
        if model is None:
            return DispatchAccountScope(dispatched=False, scope=None)
        try:
            return DispatchAccountScope(dispatched=True, scope=stored_account_scope(model))
        except AccountScopeIntegrityError:
            return DispatchAccountScope(dispatched=True, scope=None)

    def list_evidence(self, claim_id: str) -> tuple[ExecutionEvidenceRecord, ...]:
        """Return the claim's evidence in recording order (``sequence``)."""

        try:
            with self._session_factory() as session:
                if session.get(PaymentExecutionClaimModel, claim_id) is None:
                    raise ExecutionClaimNotFoundError("Execution claim not found.")
                return _load_evidence(session, claim_id)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def assess(self, claim_id: str) -> AttemptAssessment:
        """Return the conservative assessment of the claim's persisted evidence."""

        try:
            with self._session_factory() as session, session.begin():
                # One snapshot for both reads.
                session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                if session.get(PaymentExecutionClaimModel, claim_id) is None:
                    raise ExecutionClaimNotFoundError("Execution claim not found.")
                attempt = _load_attempt_for_claim(session, claim_id)
                evidence = _load_evidence(session, claim_id)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc
        return assess_attempt(attempt_recorded=attempt is not None, evidence=evidence)

    def write_locked(self, operation: Callable[[Session], _T]) -> _T:
        """Run ``operation`` in one READ COMMITTED evidence transaction (E3.5b).

        For a caller that must check a precondition in the same transaction as an
        append made with a ``*_within`` method. Errors map exactly as for every other
        write here; any exception from ``operation`` rolls the whole transaction back.
        """

        return self._write(operation)

    # --- Internals ----------------------------------------------------------------------

    def _write(self, operation: Callable[[Session], _T]) -> _T:
        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                return operation(session)
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == UNIQUE_VIOLATION_SQLSTATE:
                raise ConflictingEvidenceError(
                    "Execution evidence conflicts with an existing record."
                ) from exc
            raise InvalidEvidenceError("Execution evidence violates a constraint.") from exc
        except DataError as exc:
            raise InvalidEvidenceError("Execution evidence data is invalid.") from exc
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def _record_attempt(
        self,
        session: Session,
        claim_id: str,
        *,
        claim_token: str,
        correlation_id: str | None,
    ) -> ExecutionAttemptRecord:
        claim = session.scalars(
            select(PaymentExecutionClaimModel)
            .where(PaymentExecutionClaimModel.claim_id == claim_id)
            .with_for_update()
        ).one_or_none()
        if claim is None:
            raise ExecutionClaimNotFoundError("Execution claim not found.")
        _verify_claim_token(claim, claim_token)

        approval = session.get(ApprovalRequestModel, claim.approval_id)
        if approval is None or approval.payload_hash != claim.payload_hash:
            raise ApprovalIntegrityError("Claim is not bound to its approval payload.")
        _verify_payload_integrity(approval)

        if _load_attempt_for_claim(session, claim_id) is not None:
            raise AttemptAlreadyRecordedError("Execution claim already has an attempt.")

        idempotency_key = approval.payment_payload.get("idempotency_key")
        attempt_id = str(uuid4())
        session.add(
            PaymentExecutionAttemptModel(
                attempt_id=attempt_id,
                claim_id=claim.claim_id,
                approval_id=claim.approval_id,
                payload_hash=claim.payload_hash,
                provider=DEFAULT_PROVIDER,
                rail=DEFAULT_RAIL,
                idempotency_key=idempotency_key if isinstance(idempotency_key, str) else None,
                recorded_by=claim.claimed_by,
                correlation_id=correlation_id,
                recorded_at=func.clock_timestamp(),
            )
        )
        session.flush()
        model = session.scalars(
            select(PaymentExecutionAttemptModel)
            .where(PaymentExecutionAttemptModel.attempt_id == attempt_id)
            .execution_options(populate_existing=True)
        ).one()
        return _to_attempt_record(model)

    def _append(
        self,
        session: Session,
        attempt_id: str,
        *,
        claim_token: str | None,
        evidence_type: EvidenceType,
        evidence_source: EvidenceSource,
        observation_key: str,
        fields: dict[str, str | None],
        diagnostics: dict[str, Any] | None = None,
    ) -> EvidenceOutcome:
        # The attempt row lock serializes every evidence write for this attempt.
        attempt = session.scalars(
            select(PaymentExecutionAttemptModel)
            .where(PaymentExecutionAttemptModel.attempt_id == attempt_id)
            .with_for_update()
        ).one_or_none()
        if attempt is None:
            raise ExecutionAttemptNotFoundError("Execution attempt not found.")
        # Ownership is required by the evidence's provenance, never by whether a token
        # happened to be supplied: a missing (None) or non-string token fails closed.
        if evidence_source in OWNER_VERIFIED_SOURCES:
            claim = session.get(PaymentExecutionClaimModel, attempt.claim_id)
            if claim is None:  # pragma: no cover - guaranteed by the foreign key
                raise ExecutionClaimNotFoundError("Execution claim not found.")
            _verify_claim_token(claim, claim_token)
        elif claim_token is not None:
            raise InvalidEvidenceError("Only claim-owner evidence is recorded with the token.")

        content = {
            "evidence_type": evidence_type,
            "evidence_source": evidence_source,
            "verification_level": UNVERIFIED,
            **{name: fields.get(name) for name in _CONTENT_FIELDS},
        }
        if diagnostics is not None:
            content["provider_diagnostics_sha256"] = _diagnostics_hash(diagnostics)
        evidence_hash = canonical_payload_hash(content)

        existing = session.scalars(
            select(PaymentExecutionEvidenceModel).where(
                PaymentExecutionEvidenceModel.attempt_id == attempt_id,
                PaymentExecutionEvidenceModel.observation_key == observation_key,
            )
        ).one_or_none()
        if existing is not None:
            if existing.evidence_hash != evidence_hash:
                raise ConflictingEvidenceError(
                    "Observation key was already recorded with different content."
                )
            return EvidenceOutcome(created=False, evidence=_to_evidence_record(existing))

        if evidence_type != "submission_started" and not _has_submission(session, attempt_id):
            raise SubmissionNotStartedError("Attempt has no submission_started evidence.")

        sequence = (
            session.execute(
                select(func.coalesce(func.max(PaymentExecutionEvidenceModel.sequence), 0)).where(
                    PaymentExecutionEvidenceModel.attempt_id == attempt_id
                )
            ).scalar_one()
            + 1
        )
        evidence_id = str(uuid4())
        session.add(
            PaymentExecutionEvidenceModel(
                evidence_id=evidence_id,
                attempt_id=attempt.attempt_id,
                claim_id=attempt.claim_id,
                approval_id=attempt.approval_id,
                payload_hash=attempt.payload_hash,
                sequence=sequence,
                evidence_type=evidence_type,
                evidence_source=evidence_source,
                verification_level=UNVERIFIED,
                observation_key=observation_key,
                evidence_hash=evidence_hash,
                recorded_at=func.clock_timestamp(),
                provider_diagnostics=diagnostics,
                **{name: fields.get(name) for name in _CONTENT_FIELDS},
            )
        )
        session.flush()
        model = session.scalars(
            select(PaymentExecutionEvidenceModel)
            .where(PaymentExecutionEvidenceModel.evidence_id == evidence_id)
            .execution_options(populate_existing=True)
        ).one()
        return EvidenceOutcome(created=True, evidence=_to_evidence_record(model))


_CONTENT_FIELDS = (
    "uncertainty_reason",
    "result_code",
    "result_description",
    *CORRELATION_FIELDS,
)


def assess_attempt(
    *,
    attempt_recorded: bool,
    evidence: tuple[ExecutionEvidenceRecord, ...],
) -> AttemptAssessment:
    """Derive the conservative stage of an attempt from its evidence.

    Observations are compared, never ranked: if provider observations disagree on the
    result code or on any correlation identifier, the stage is
    ``conflicting_evidence``. No stage implies confirmation or safe resubmission.
    """

    observations = [row for row in evidence if row.evidence_type == "provider_response_observed"]
    codes = tuple(dict.fromkeys(row.result_code for row in observations if row.result_code))
    conflicting = len(codes) > 1 or any(
        len({value for row in observations if (value := getattr(row, name)) is not None}) > 1
        for name in CORRELATION_FIELDS
    )

    stage: AttemptStage
    if conflicting:
        stage = "conflicting_evidence"
    elif observations:
        stage = "provider_response_observed"
    elif any(row.evidence_type == "outcome_unknown" for row in evidence):
        stage = "outcome_unknown"
    elif any(row.evidence_type == "submission_started" for row in evidence):
        stage = "submission_possible"
    elif attempt_recorded:
        stage = "attempt_recorded"
    else:
        stage = "no_attempt"
    return AttemptAssessment(stage=stage, observed_result_codes=codes, conflicting=conflicting)


def _observation_request(
    source: str,
    observation_key: str,
    *,
    claim_token: str | None,
    result_code: str,
    result_description: str | None,
    checkout_request_id: str | None,
    merchant_request_id: str | None,
    provider_transaction_id: str | None,
) -> tuple[str, dict[str, str | None]]:
    """Validate a provider observation; return its stored key and bounded fields."""

    if source not in PROVIDER_OBSERVATION_SOURCES:
        raise InvalidEvidenceError(f"Unsupported observation source: {source!r}")
    # The initiation response's token is verified (and required) in ``_append``.
    if source not in OWNER_VERIFIED_SOURCES and claim_token is not None:
        raise InvalidEvidenceError(
            "Only the provider initiation response is recorded with the claim token."
        )
    key = _bounded("observation_key", observation_key, MAX_OBSERVATION_KEY_LENGTH)
    fields = {
        "result_code": _bounded("result_code", result_code, 32),
        "result_description": _optional_bounded("result_description", result_description, 255),
        "checkout_request_id": _optional_bounded("checkout_request_id", checkout_request_id, 128),
        "merchant_request_id": _optional_bounded("merchant_request_id", merchant_request_id, 128),
        "provider_transaction_id": _optional_bounded(
            "provider_transaction_id", provider_transaction_id, 128
        ),
    }
    return f"{source}:{key}", fields


def _verify_claim_token(claim: PaymentExecutionClaimModel, claim_token: object) -> None:
    if not isinstance(claim_token, str) or not compare_digest(
        claim_token_hash(claim_token), claim.claim_token_hash
    ):
        raise ClaimOwnershipError("Claim token does not match the execution claim.")


def structured_field_problem(value: object, limit: int, *, required: bool) -> str | None:
    """Why ``value`` cannot be stored in a structured evidence column, or ``None``.

    The single rule set behind ``_bounded``; the STK query classifier uses it to fall
    back to unresolved evidence instead of failing after a provider call.
    """

    if value is None:
        return "missing" if required else None
    if not isinstance(value, str):
        return "not_a_string"
    if not value.strip():
        return "empty"
    if value != value.strip():
        return "untrimmed"
    if "\x00" in value:
        return "nul_character"
    if len(value) > limit:
        return "too_long"
    return None


def _bounded(name: str, value: object, limit: int) -> str:
    problem = structured_field_problem(value, limit, required=True)
    if problem in {"missing", "not_a_string", "empty", "untrimmed"}:
        raise InvalidEvidenceError(f"{name} must be a non-empty, trimmed string")
    if problem is not None:
        raise InvalidEvidenceError(f"{name} must be at most {limit} characters")
    assert isinstance(value, str)
    return value


def _optional_bounded(name: str, value: object, limit: int) -> str | None:
    return None if value is None else _bounded(name, value, limit)


def _has_submission(session: Session, attempt_id: str) -> bool:
    return (
        session.scalars(
            select(PaymentExecutionEvidenceModel.evidence_id).where(
                PaymentExecutionEvidenceModel.attempt_id == attempt_id,
                PaymentExecutionEvidenceModel.evidence_type == "submission_started",
            )
        ).first()
        is not None
    )


def _load_attempt_for_claim(session: Session, claim_id: str) -> PaymentExecutionAttemptModel | None:
    return session.scalars(
        select(PaymentExecutionAttemptModel).where(
            PaymentExecutionAttemptModel.claim_id == claim_id
        )
    ).one_or_none()


def _load_evidence(session: Session, claim_id: str) -> tuple[ExecutionEvidenceRecord, ...]:
    models = session.scalars(
        select(PaymentExecutionEvidenceModel)
        .where(PaymentExecutionEvidenceModel.claim_id == claim_id)
        .order_by(PaymentExecutionEvidenceModel.attempt_id, PaymentExecutionEvidenceModel.sequence)
    ).all()
    return tuple(_to_evidence_record(model) for model in models)


def _to_attempt_record(model: PaymentExecutionAttemptModel) -> ExecutionAttemptRecord:
    return ExecutionAttemptRecord(
        attempt_id=model.attempt_id,
        claim_id=model.claim_id,
        approval_id=model.approval_id,
        payload_hash=model.payload_hash,
        provider=model.provider,
        rail=model.rail,
        idempotency_key=model.idempotency_key,
        recorded_by=model.recorded_by,
        correlation_id=model.correlation_id,
        recorded_at=model.recorded_at.astimezone(UTC),
    )


def _to_evidence_record(model: PaymentExecutionEvidenceModel) -> ExecutionEvidenceRecord:
    return ExecutionEvidenceRecord.model_validate(
        {
            "evidence_id": model.evidence_id,
            "attempt_id": model.attempt_id,
            "claim_id": model.claim_id,
            "approval_id": model.approval_id,
            "payload_hash": model.payload_hash,
            "sequence": model.sequence,
            "evidence_type": model.evidence_type,
            "evidence_source": model.evidence_source,
            "verification_level": model.verification_level,
            "observation_key": model.observation_key,
            "uncertainty_reason": model.uncertainty_reason,
            "result_code": model.result_code,
            "result_description": model.result_description,
            "checkout_request_id": model.checkout_request_id,
            "merchant_request_id": model.merchant_request_id,
            "provider_transaction_id": model.provider_transaction_id,
            "recorded_at": model.recorded_at.astimezone(UTC),
            "provider_diagnostics": model.provider_diagnostics,
        }
    )


def _lock_attempt(session: Session, attempt_id: str) -> None:
    attempt = session.scalars(
        select(PaymentExecutionAttemptModel.attempt_id)
        .where(PaymentExecutionAttemptModel.attempt_id == attempt_id)
        .with_for_update()
    ).one_or_none()
    if attempt is None:
        raise ExecutionAttemptNotFoundError("Execution attempt not found.")


def _canonical_diagnostics(diagnostics: object) -> dict[str, Any]:
    """Validate diagnostics as a finite, JSON-native object and return a copy."""

    if not isinstance(diagnostics, dict):
        raise InvalidEvidenceError("STK query diagnostics must be a JSON object.")
    try:
        encoded = json.dumps(diagnostics, sort_keys=True, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise InvalidEvidenceError("STK query diagnostics must be finite JSON.") from exc
    if "\\u0000" in encoded or "\x00" in encoded:
        raise InvalidEvidenceError("STK query diagnostics cannot contain NUL characters.")
    decoded: dict[str, Any] = json.loads(encoded)
    return decoded


def _diagnostics_hash(diagnostics: dict[str, Any]) -> str:
    encoded = json.dumps(
        diagnostics, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _initiation_checkout_ids(session: Session, attempt_id: str) -> set[str]:
    """CheckoutRequestIDs the claim owner recorded from the initiation response."""

    return {
        checkout
        for checkout in session.scalars(
            select(PaymentExecutionEvidenceModel.checkout_request_id).where(
                PaymentExecutionEvidenceModel.attempt_id == attempt_id,
                PaymentExecutionEvidenceModel.evidence_source == "provider_initiation_response",
            )
        )
        if checkout
    }
