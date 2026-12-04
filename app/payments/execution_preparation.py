"""Non-dispatching payment execution preparation (Slice E3.1).

Preparation is the authorization-to-execution step that must precede any provider
submission. For one resolved payment intent it:

1. resolves the intent persisted in the durable approval request's payload and requires
   it to match the expected intent exactly (intent key, recipient, amount, currency,
   account reference, description and canonical payload hash);
2. requires the durable approval to be ``approved`` for ``initiate_stk_push``, within
   its database-clock deadline, with no rejection and a quorum of distinct verified
   human approvals (OIDC JWKS, trusted issuer, approver role) bound to the same payload
   hash, and (E3.3b) the persisted admission of a verified requester who is not among
   those approvers. An approval without a verified requester (``mcp_agent``, or no
   admission record) is never prepared: separation of duties cannot be established;
3. reserves the single E1 execution claim, records the single E2.1 execution attempt,
   and writes the ``payment_execution_preparations`` linkage, all in **one** locked READ
   COMMITTED transaction, so either all three exist or none do.

The result is a structured readiness or refusal. A ready preparation carries the claim
(fencing) token exactly once; it is never re-issued, so a preparation whose token was
lost (crash after commit) stays visibly blocked for the recovery workflow. Claims are
never released, taken over or reassigned.

Boundaries:

* No payment provider, Daraja client, payment service, MCP tool or HTTP route is
  imported or called. Preparation writes no execution evidence (not even
  ``submission_started``), never retries, and never infers completion, settlement or
  provider confirmation. Provider callbacks and status queries are never inputs.
* The intent is supplied by trusted internal wiring, never by an MCP agent, and human
  authority comes only from persisted, verified decisions. Nothing in the application
  container builds this service: governed execution stays unavailable
  (``GOVERNED_EXECUTION_ENABLED`` is refused) and no submission path exists yet.
* Organization or tenant scope is not modelled anywhere in the schema, so it cannot be
  bound here; currency is implicitly KES because the approval payload does not store it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.integrity import NonCanonicalPayloadError, canonical_payload_hash
from app.approvals.postgres_repository import (
    STORAGE_UNAVAILABLE_MESSAGE,
    UNIQUE_VIOLATION_SQLSTATE,
    ApprovalIntegrityError,
    _begin_locked_transaction,
    _verify_payload_integrity,
)
from app.approvals.reviewer import normalize_trusted_issuers
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.account_scope import (
    IntegrationAccountScope,
    scope_from_payload,
    scope_payload,
)
from app.payments.execution_claims import (
    COUNTED_AUTHENTICATION_METHODS,
    EXECUTABLE_PAYMENT_ACTIONS,
    ApprovalNotApprovedError,
    ApprovalQuorumNotMetError,
    ExecutionAlreadyClaimedError,
    ExecutionClaimRecord,
    ExecutionClaimRefusedError,
    PostgresExecutionClaimRepository,
    UnsupportedExecutionActionError,
)
from app.payments.execution_evidence import (
    DEFAULT_PROVIDER,
    DEFAULT_RAIL,
    ExecutionAttemptRecord,
    ExecutionEvidenceError,
    PostgresExecutionEvidenceRepository,
)
from app.payments.phone_numbers import STK_PHONE_NUMBER_FORMAT, is_stk_phone_number
from app.storage.database import SessionFactory
from app.storage.models import (
    ApprovalDecisionModel,
    ApprovalRequestModel,
    PaymentExecutionClaimModel,
    PaymentExecutionPreparationModel,
    PaymentIntentAdmissionModel,
)

SUPPORTED_CURRENCY = "KES"
MAX_INTENT_KEY_LENGTH = 128
APPROVER_ROLE = "approver"
INTENT_KEY_CONSTRAINT = "uq_payment_execution_preparations_intent_key"
INTENT_FIELDS = ("intent_key", "phone_number", "amount", "account_reference", "description")
PAYLOAD_FIELDS = {
    "intent_key": "idempotency_key",
    "phone_number": "phone_number",
    "amount": "amount",
    "account_reference": "account_reference",
    "description": "description",
}
"""Intent field -> approval payload key. A v1 payload contains exactly these keys."""

PAYLOAD_VERSION_KEY = "payload_version"
ACCOUNT_SCOPE_KEY = "account_scope"
APPROVED_ACCOUNT_PAYLOAD_VERSION = 2
"""Approval payload v2 (E3.6b.3b): the v1 keys plus ``payload_version: 2`` and the approved
``account_scope``. v1 payloads (exactly the five keys) keep their digest and stay readable,
but never authorize new preparation, claims or dispatch."""
EXECUTABLE_ACCOUNT_PROVIDERS = frozenset({(DEFAULT_PROVIDER, DEFAULT_RAIL)})
"""Provider and rail an approved account must have to be executable: execution attempts
are still recorded as Daraja / M-Pesa, so any other approved account could never run."""

PreparationStatus = Literal[
    "ready",
    "eligible",
    "already_prepared",
    "approval_not_found",
    "approval_integrity_failure",
    "intent_not_resolvable",
    "intent_mismatch",
    "unsupported_action",
    "approval_pending",
    "approval_rejected",
    "approval_expired",
    "quorum_not_met",
    "requester_unverified",
    "requester_self_approval",
    "claimed_outside_preparation",
    "intent_already_prepared",
    "preparation_conflict",
    "approval_account_unbound",
    "approval_account_unsupported",
    "storage_unavailable",
]

REASONS: dict[str, str] = {
    "ready": "Execution claim and attempt reserved; no payment has been submitted.",
    "eligible": "Payment is eligible for preparation; nothing was reserved or written.",
    "already_prepared": "Payment intent is already prepared; the execution right is not re-issued.",
    "approval_not_found": "Approval request was not found.",
    "approval_integrity_failure": "Stored approval payload failed its integrity check.",
    "intent_not_resolvable": "Approval payload does not describe exactly one payment intent.",
    "intent_mismatch": "Payment intent does not match the approved payload.",
    "unsupported_action": "Approved action is not a supported payment execution action.",
    "approval_pending": "Approval request has not reached its approval quorum.",
    "approval_rejected": "Approval request was rejected.",
    "approval_expired": "Approval request has expired.",
    "quorum_not_met": "Persisted verified human approvals do not satisfy the quorum.",
    "requester_unverified": "Payment has no verified requester, so separation of duties "
    "cannot be established; it is never prepared.",
    "requester_self_approval": "The payment requester is among its approvers; self-approval "
    "never authorizes execution.",
    "claimed_outside_preparation": "Approval already has an execution claim that was not "
    "prepared; it is never taken over.",
    "intent_already_prepared": "Payment intent is already prepared under another approval.",
    "preparation_conflict": "Preparation conflicts with existing execution records.",
    "approval_account_unbound": "The approval does not cover a provider account (a legacy "
    "approval); it never authorizes new execution. A new payment needs a new intent key "
    "and a fresh human approval.",
    "approval_account_unsupported": "The approved provider account is not executable by "
    "this service; nothing was reserved.",
    "storage_unavailable": "Execution storage is unavailable; the preparation outcome is "
    "not established.",
}


@dataclass(frozen=True)
class PaymentIntent:
    """The payment the caller expects to execute, from trusted internal wiring.

    ``intent_key`` is the payment intent identifier: the idempotency key recorded in the
    approved payload. Validation is strict and values are never normalized, so two
    different intents can never compare equal.
    """

    intent_key: str
    phone_number: str
    amount: int
    account_reference: str
    description: str
    currency: str = SUPPORTED_CURRENCY
    account_scope: IntegrationAccountScope | None = None
    """The approved provider account (payload v2), or ``None`` for a legacy v1 payload."""

    def __post_init__(self) -> None:
        if self.account_scope is not None and not isinstance(
            self.account_scope, IntegrationAccountScope
        ):
            raise ValueError("account_scope must be an IntegrationAccountScope")
        for name in ("intent_key", "phone_number"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or value != value.strip():
                raise ValueError(f"{name} must be a non-empty, trimmed string")
        if not is_stk_phone_number(self.phone_number):
            # Never converted and never echoed: see app.payments.phone_numbers.
            raise ValueError(f"phone_number must be {STK_PHONE_NUMBER_FORMAT}")
        if len(self.intent_key) > MAX_INTENT_KEY_LENGTH:
            raise ValueError(f"intent_key must be at most {MAX_INTENT_KEY_LENGTH} characters")
        if not isinstance(self.amount, int) or isinstance(self.amount, bool) or self.amount <= 0:
            raise ValueError("amount must be a positive integer")
        for name in ("account_reference", "description"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"{name} must be a string")
        if self.currency != SUPPORTED_CURRENCY:
            raise ValueError(f"currency must be {SUPPORTED_CURRENCY}")
        # The intent must be storable and hashable exactly as given: the complete
        # canonical hash (JSON encoding and UTF-8) must succeed, which rejects NUL
        # characters and unpaired surrogates. Nothing is ever normalized into a
        # different intent, and the offending value is not included in the message.
        try:
            canonical_payload_hash(self.canonical_payload())
        except (NonCanonicalPayloadError, UnicodeEncodeError):
            raise ValueError("payment intent text cannot be canonically encoded") from None

    def canonical_payload(self) -> dict[str, Any]:
        """Return the approval payload for this intent.

        v1 (no account): exactly the five original keys, unchanged. v2: the same keys
        plus ``payload_version: 2`` and the approved ``account_scope``, so the one
        canonical payload hash covers the account.
        """

        payload = {PAYLOAD_FIELDS[name]: getattr(self, name) for name in INTENT_FIELDS}
        if self.account_scope is not None:
            payload[PAYLOAD_VERSION_KEY] = APPROVED_ACCOUNT_PAYLOAD_VERSION
            payload[ACCOUNT_SCOPE_KEY] = scope_payload(self.account_scope)
        return payload

    def payload_hash(self) -> str:
        """Return the canonical SHA-256 payload hash for this intent."""

        return canonical_payload_hash(self.canonical_payload())


class PreparationRecord(BaseModel):
    """Read-only view of a persisted preparation. Never includes the claim token."""

    model_config = ConfigDict(frozen=True)

    preparation_id: str
    intent_key: str
    approval_id: str
    payload_hash: str
    claim_id: str
    attempt_id: str
    amount: int
    currency: str
    prepared_by: str
    prepared_at: datetime


@dataclass(frozen=True)
class PreparationResult:
    """Structured readiness or refusal.

    ``ready`` is true only for the single call that reserved the execution right, and
    only that result carries ``claim_token`` (excluded from ``repr``). Dispatch,
    payment initiation and completion are always ``False`` in E3.1.
    """

    status: PreparationStatus
    ready: bool
    reason: str
    preparation: PreparationRecord | None = None
    mismatched_fields: tuple[str, ...] = ()
    claim_token: str | None = field(default=None, repr=False)
    dispatch_enabled: Literal[False] = False
    payment_initiated: Literal[False] = False
    completion_established: Literal[False] = False


class _Refused(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(
        self,
        status: PreparationStatus,
        *,
        preparation: PreparationRecord | None = None,
        mismatched_fields: tuple[str, ...] = (),
    ) -> None:
        super().__init__(status)
        self.status: PreparationStatus = status
        self.preparation = preparation
        self.mismatched_fields = mismatched_fields


def _refusal(
    status: PreparationStatus,
    *,
    preparation: PreparationRecord | None = None,
    mismatched_fields: tuple[str, ...] = (),
) -> PreparationResult:
    return PreparationResult(
        status=status,
        ready=False,
        reason=REASONS[status],
        preparation=preparation,
        mismatched_fields=mismatched_fields,
    )


class PaymentExecutionPreparationService:
    """Bind a payment intent to its durable approval and reserve its execution right."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        worker_id: str,
        trusted_reviewer_issuers: frozenset[str] | set[str] | None,
    ) -> None:
        """Create the service for ``worker_id``, set by trusted internal wiring.

        ``trusted_reviewer_issuers`` lists the OIDC issuers whose persisted decisions
        count towards quorum; it defaults to nothing, so nothing is prepared (fail
        closed). The E1 claim repository validates ``worker_id``.
        """

        self._session_factory = session_factory
        self._worker_id = worker_id
        self._claims = PostgresExecutionClaimRepository(session_factory, worker_id=worker_id)
        self._attempts = PostgresExecutionEvidenceRepository(session_factory)
        self._trusted_issuers = normalize_trusted_issuers(trusted_reviewer_issuers)

    def prepare(
        self,
        approval_id: str,
        *,
        intent: PaymentIntent,
        correlation_id: str | None = None,
    ) -> PreparationResult:
        """Prepare ``intent`` for execution under ``approval_id``, or refuse.

        Every refusal and every failure rolls the whole transaction back, so no claim,
        attempt or preparation is left behind. A storage failure, including one while
        committing, is reported as ``storage_unavailable`` and never as success; calling
        again reports the persisted state. Nothing is retried.
        """

        if not isinstance(intent, PaymentIntent):
            raise TypeError("intent must be a PaymentIntent")
        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                return self._prepare_locked(session, approval_id, intent, correlation_id)
        except _Refused as refused:
            return _refusal(
                refused.status,
                preparation=refused.preparation,
                mismatched_fields=refused.mismatched_fields,
            )
        except ApprovalIntegrityError:
            return _refusal("approval_integrity_failure")
        except ExecutionClaimRefusedError as exc:
            return _refusal(_claim_refusal_status(exc))
        except ExecutionEvidenceError:
            return _refusal("preparation_conflict")
        except IntegrityError as exc:
            if _constraint_name(exc) == INTENT_KEY_CONSTRAINT:
                return _refusal("intent_already_prepared")
            return _refusal("preparation_conflict")
        except SQLAlchemyError:
            return _refusal("storage_unavailable")

    def assess(self, approval_id: str, *, intent: PaymentIntent) -> PreparationResult:
        """Run every preparation check read-only; reserve and write nothing (E3.4b.1).

        The checks are exactly those ``prepare`` applies, in a PostgreSQL
        ``READ ONLY`` transaction without row locks, so nothing can be written and no
        concurrent decision or preparation is blocked. ``eligible`` is advisory: only
        ``prepare`` decides, under the row lock. No result carries a claim token.
        """

        if not isinstance(intent, PaymentIntent):
            raise TypeError("intent must be a PaymentIntent")
        try:
            with self._session_factory() as session, session.begin():
                if session.get_bind().dialect.name == "postgresql":
                    session.execute(text("SET TRANSACTION READ ONLY"))
                self._check_eligibility(session, approval_id, intent, lock=False)
                return PreparationResult(status="eligible", ready=False, reason=REASONS["eligible"])
        except _Refused as refused:
            return _refusal(
                refused.status,
                preparation=refused.preparation,
                mismatched_fields=refused.mismatched_fields,
            )
        except ApprovalIntegrityError:
            return _refusal("approval_integrity_failure")
        except SQLAlchemyError:
            return _refusal("storage_unavailable")

    def get_preparation(self, approval_id: str) -> PreparationRecord | None:
        """Return the persisted preparation for ``approval_id``, or ``None``."""

        try:
            with self._session_factory() as session:
                model = _load_preparation(session, approval_id=approval_id)
                return None if model is None else _to_record(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def _check_eligibility(
        self, session: Session, approval_id: str, intent: PaymentIntent, *, lock: bool
    ) -> None:
        """Every preparation check, raising ``_Refused`` on the first failure.

        With ``lock`` (``prepare``) the approval row is locked, the same row lock D3
        decisions, D4.3 expiry and E1 claims take, so concurrent preparers of one
        approval serialize across processes and workers. Without it (``assess``) the
        checks run in a read-only transaction and the outcome is advisory only.
        """

        query = (
            select(ApprovalRequestModel)
            .where(ApprovalRequestModel.approval_id == approval_id)
            .execution_options(populate_existing=True)
        )
        if lock:
            query = query.with_for_update()
        approval = session.scalars(query).one_or_none()
        if approval is None:
            raise _Refused("approval_not_found")
        _verify_payload_integrity(approval)

        persisted = _resolve_intent(approval.payment_payload)
        if persisted is None:
            raise _Refused("intent_not_resolvable")
        mismatched = tuple(
            name
            for name in (*INTENT_FIELDS, "account_scope")
            if getattr(intent, name) != getattr(persisted, name)
        )
        if mismatched:
            raise _Refused("intent_mismatch", mismatched_fields=mismatched)
        if intent.payload_hash() != approval.payload_hash:
            raise _Refused("intent_mismatch", mismatched_fields=("payload_hash",))

        existing = _load_preparation(session, approval_id=approval_id)
        if existing is not None:
            if (existing.intent_key, existing.payload_hash) != (
                intent.intent_key,
                approval.payload_hash,
            ):
                raise ApprovalIntegrityError("Preparation is not bound to its approval.")
            raise _Refused("already_prepared", preparation=_to_record(existing))
        # After ``already_prepared``: an existing preparation (whatever its payload
        # version) is still reported, never masked. Only new execution needs an
        # approval that covers an executable account (E3.6b.3b).
        refusal = _approved_scope_refusal(persisted)
        if refusal is not None:
            raise _Refused(refusal)

        if approval.action not in EXECUTABLE_PAYMENT_ACTIONS:
            raise _Refused("unsupported_action")
        if approval.status != "approved":
            raise _Refused(_status_refusal(approval.status))
        # clock_timestamp(), not now(): the transaction may have waited for the lock.
        database_now = session.execute(select(func.clock_timestamp())).scalar_one()
        if database_now >= approval.expires_at:
            raise _Refused("approval_expired")
        approvers = _require_quorum(session, approval, self._trusted_issuers)

        if session.scalar(
            select(PaymentExecutionClaimModel.claim_id).where(
                PaymentExecutionClaimModel.approval_id == approval_id
            )
        ):
            raise _Refused("claimed_outside_preparation")
        if _load_preparation(session, intent_key=intent.intent_key) is not None:
            raise _Refused("intent_already_prepared")
        # Last check before the execution right is reserved (E3.3b).
        _require_separation(session, approval, intent, approvers)

    def _prepare_locked(
        self,
        session: Session,
        approval_id: str,
        intent: PaymentIntent,
        correlation_id: str | None,
    ) -> PreparationResult:
        self._check_eligibility(session, approval_id, intent, lock=True)

        outcome = self._claims.claim_within(session, approval_id, correlation_id=correlation_id)
        attempt = self._attempts.record_attempt_within(
            session,
            outcome.claim.claim_id,
            claim_token=outcome.claim_token,
            correlation_id=correlation_id,
        )
        record = _insert_preparation(
            session,
            intent=intent,
            claim=outcome.claim,
            attempt=attempt,
            prepared_by=self._worker_id,
        )
        return PreparationResult(
            status="ready",
            ready=True,
            reason=REASONS["ready"],
            preparation=record,
            claim_token=outcome.claim_token,
        )


V1_PAYLOAD_KEYS = frozenset(PAYLOAD_FIELDS.values())
V2_PAYLOAD_KEYS = V1_PAYLOAD_KEYS | {PAYLOAD_VERSION_KEY, ACCOUNT_SCOPE_KEY}


def _resolve_intent(payload: object) -> PaymentIntent | None:
    """Return the single intent an approval payload describes, or ``None`` if ambiguous.

    Exactly the five v1 keys: a legacy intent with no account (readable, never newly
    executable). Exactly the v2 keys, with ``payload_version`` the integer 2 and a valid,
    internally consistent ``account_scope``: an intent bound to that account. Anything
    else, including a tampered scope, resolves to nothing.
    """

    if not isinstance(payload, dict):
        return None
    keys = set(payload)
    scope: IntegrationAccountScope | None = None
    if keys == V2_PAYLOAD_KEYS:
        version = payload[PAYLOAD_VERSION_KEY]
        if (
            not isinstance(version, int)
            or isinstance(version, bool)
            or version != APPROVED_ACCOUNT_PAYLOAD_VERSION
        ):
            return None
        scope = scope_from_payload(payload[ACCOUNT_SCOPE_KEY])
        if scope is None:
            return None
    elif keys != V1_PAYLOAD_KEYS:
        return None
    try:
        return PaymentIntent(
            **{name: payload[PAYLOAD_FIELDS[name]] for name in INTENT_FIELDS},
            account_scope=scope,
        )
    except (TypeError, ValueError):
        return None


def _approved_scope_refusal(intent: PaymentIntent) -> PreparationStatus | None:
    """Why ``intent``'s approval cannot authorize new execution, or ``None`` if it can."""

    scope = intent.account_scope
    if scope is None:
        return "approval_account_unbound"
    if (scope.provider, scope.rail) not in EXECUTABLE_ACCOUNT_PROVIDERS:
        return "approval_account_unsupported"
    return None


def _require_quorum(
    session: Session, approval: ApprovalRequestModel, trusted_issuers: frozenset[str]
) -> set[tuple[str, str]]:
    """Re-derive quorum from persisted decisions, stricter than the E1 claim check.

    Returns the counted approvers' ``(issuer, subject)`` identities.
    """

    decisions = session.scalars(
        select(ApprovalDecisionModel).where(
            ApprovalDecisionModel.approval_id == approval.approval_id
        )
    ).all()
    if any(row.decision == "reject" for row in decisions):
        raise _Refused("approval_rejected")
    approvers = {
        (row.reviewer_issuer, row.reviewer_subject)
        for row in decisions
        if row.decision == "approve"
        and row.principal_type == "human"
        and row.authentication_method in COUNTED_AUTHENTICATION_METHODS
        and row.payload_hash == approval.payload_hash
        and row.reviewer_issuer in trusted_issuers
        and isinstance(row.reviewer_roles, list)
        and APPROVER_ROLE in row.reviewer_roles
    }
    if len(approvers) < approval.required_reviewers:
        raise _Refused("quorum_not_met")
    return approvers


def _require_separation(
    session: Session,
    approval: ApprovalRequestModel,
    intent: PaymentIntent,
    approvers: set[tuple[str, str]],
) -> None:
    """Require a verified requester who is not among the counted approvers.

    The requester comes only from the persisted admission bound to this approval and
    intent. Without one (an approval not created by admission) or with an
    unauthenticated ``mcp_agent`` requester, separation of duties cannot be
    established, so the payment is never prepared.
    """

    admission = session.scalars(
        select(PaymentIntentAdmissionModel).where(
            PaymentIntentAdmissionModel.approval_id == approval.approval_id
        )
    ).one_or_none()
    if admission is None or admission.requester_type != "operator":
        raise _Refused("requester_unverified")
    if (admission.intent_key, admission.payload_hash) != (
        intent.intent_key,
        approval.payload_hash,
    ):
        raise ApprovalIntegrityError("Admission is not bound to its approval and intent.")
    if (admission.requester_issuer, admission.requester_subject) in approvers:
        raise _Refused("requester_self_approval")


def _insert_preparation(
    session: Session,
    *,
    intent: PaymentIntent,
    claim: ExecutionClaimRecord,
    attempt: ExecutionAttemptRecord,
    prepared_by: str,
) -> PreparationRecord:
    preparation_id = str(uuid4())
    session.add(
        PaymentExecutionPreparationModel(
            preparation_id=preparation_id,
            intent_key=intent.intent_key,
            approval_id=claim.approval_id,
            payload_hash=claim.payload_hash,
            claim_id=claim.claim_id,
            attempt_id=attempt.attempt_id,
            amount=intent.amount,
            currency=intent.currency,
            prepared_by=prepared_by,
            prepared_at=func.clock_timestamp(),
        )
    )
    session.flush()
    created = session.scalars(
        select(PaymentExecutionPreparationModel)
        .where(PaymentExecutionPreparationModel.preparation_id == preparation_id)
        .execution_options(populate_existing=True)
    ).one()
    return _to_record(created)


def _load_preparation(
    session: Session, *, approval_id: str | None = None, intent_key: str | None = None
) -> PaymentExecutionPreparationModel | None:
    query = select(PaymentExecutionPreparationModel)
    if approval_id is not None:
        query = query.where(PaymentExecutionPreparationModel.approval_id == approval_id)
    if intent_key is not None:
        query = query.where(PaymentExecutionPreparationModel.intent_key == intent_key)
    return session.scalars(query).one_or_none()


def _to_record(model: PaymentExecutionPreparationModel) -> PreparationRecord:
    return PreparationRecord(
        preparation_id=model.preparation_id,
        intent_key=model.intent_key,
        approval_id=model.approval_id,
        payload_hash=model.payload_hash,
        claim_id=model.claim_id,
        attempt_id=model.attempt_id,
        amount=model.amount,
        currency=model.currency,
        prepared_by=model.prepared_by,
        prepared_at=model.prepared_at.astimezone(UTC),
    )


def _status_refusal(status: str) -> PreparationStatus:
    if status == "pending":
        return "approval_pending"
    if status == "rejected":
        return "approval_rejected"
    if status == "expired":
        return "approval_expired"
    return "approval_integrity_failure"


def _claim_refusal_status(exc: ExecutionClaimRefusedError) -> PreparationStatus:
    """Map an E1 re-check refusal (normally pre-empted by the checks above)."""

    if isinstance(exc, ApprovalNotApprovedError):
        return _status_refusal(exc.status)
    if isinstance(exc, ExecutionAlreadyClaimedError):
        return "claimed_outside_preparation"
    if isinstance(exc, UnsupportedExecutionActionError):
        return "unsupported_action"
    if isinstance(exc, ApprovalQuorumNotMetError):
        return "quorum_not_met"
    return "preparation_conflict"


def _constraint_name(exc: IntegrityError) -> str | None:
    if getattr(exc.orig, "sqlstate", None) != UNIQUE_VIOLATION_SQLSTATE:
        return None
    diag = getattr(exc.orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


__all__ = [
    "PaymentExecutionPreparationService",
    "PaymentIntent",
    "PreparationRecord",
    "PreparationResult",
    "PreparationStatus",
]
