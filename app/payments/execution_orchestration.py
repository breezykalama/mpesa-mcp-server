"""Authenticated, non-dispatching execution orchestration (Slice E3.4a).

``PaymentExecutionOrchestrator.prepare`` lets the authenticated execution service reserve
the execution right for one admitted, human-approved payment. It joins existing pieces
and duplicates none of their logic:

1. **Execution identity (E3.3c).** The caller must present a ``VerifiedExecutionIdentity``
   that this orchestrator's ``ExecutionAuthenticator`` minted and still verifies.
   Anything else (an operator identity, ``MCP_AGENT``, a raw token, principal or subject,
   an identity from another authenticator, or a tampered or expired one) is refused.
   Authenticating the execution service authorizes no particular payment: every
   payment-specific check below still applies.
2. **Claim ownership.** The preparation's worker ID (the claim owner) is derived from the
   verified principal with ``execution_owner_id``. Callers cannot choose it, and
   controlled submission accepts only that same owner for the same principal.
3. **Admitted intent.** In a short read-only session, the persisted admission for the
   approval is loaded and its intent is rebuilt from the stored, integrity-checked
   approval payload. An approval without an admission (for example one created through
   an older API) is ``admission_not_found``; an ``mcp_agent`` admission is
   ``requester_unverified``. Any mismatch between admission and approval refuses.
4. **Preparation (E3.1).** The existing ``PaymentExecutionPreparationService`` then
   re-verifies everything under the approval row lock and, in one transaction, reserves
   the claim, records the attempt and writes the preparation: approval status and
   deadline, a quorum of distinct verified human approvers from currently trusted
   issuers, requester-approver separation, payload binding and intent exclusivity.

The claim token is returned exactly once, wrapped in ``ExecutionClaimToken``, which never
renders, logs or pickles its value. Lookups (``get_preparation``) never include it, and it
is never reissued: a lost token leaves the preparation blocked for the recovery workflow.
Nothing here calls a provider or controlled submission, and nothing in the application
container, HTTP routes, MCP tools, scripts or any worker builds or calls this
orchestrator, and governed execution stays unavailable (``GOVERNED_EXECUTION_ENABLED`` is refused).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Literal, NoReturn

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.postgres_repository import ApprovalIntegrityError, _verify_payload_integrity
from app.auth.execution_identity import (
    ExecutionAuthenticator,
    ExecutionPrincipal,
    execution_owner_id,
)
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.execution_preparation import (
    REASONS as PREPARATION_REASONS,
)
from app.payments.execution_preparation import (
    PaymentExecutionPreparationService,
    PaymentIntent,
    PreparationRecord,
    PreparationStatus,
    _resolve_intent,
)
from app.storage.database import SessionFactory
from app.storage.models import ApprovalRequestModel, PaymentIntentAdmissionModel

logger = logging.getLogger(__name__)

MAX_APPROVAL_ID_LENGTH = 36
MAX_CORRELATION_ID_LENGTH = 128

OrchestrationOnlyStatus = Literal[
    "execution_unavailable",
    "execution_not_authorized",
    "admission_not_found",
    "invalid_request",
]
OrchestrationStatus = OrchestrationOnlyStatus | PreparationStatus

REASONS: dict[str, str] = {
    **PREPARATION_REASONS,
    "execution_unavailable": "The execution-service identity is not configured; nothing is "
    "prepared.",
    "execution_not_authorized": "Caller is not the authenticated payment execution service.",
    "admission_not_found": "Approval has no governed payment admission; it is never prepared.",
    "requester_unverified": "Payment has no verified requester, so separation of duties cannot "
    "be established; it is never prepared.",
    "invalid_request": "Orchestration request is malformed.",
}


class ExecutionClaimToken:
    """Sensitive execution-claim token. Never rendered, logged, compared or pickled."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        """Return the token for the single future submission call that needs it."""

        value: str = object.__getattribute__(self, "_value")
        return value

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("claim tokens are immutable")

    def __repr__(self) -> str:
        return "ExecutionClaimToken(<redacted>)"

    __str__ = __repr__

    def __format__(self, format_spec: str) -> str:
        return repr(self)

    def __reduce__(self) -> NoReturn:
        raise TypeError("claim tokens cannot be serialized")


@dataclass(frozen=True)
class OrchestrationResult:
    """Structured orchestration outcome. Never reports a payment as initiated."""

    status: OrchestrationStatus
    reason: str
    prepared: bool
    preparation: PreparationRecord | None = None
    mismatched_fields: tuple[str, ...] = ()
    claim_token: ExecutionClaimToken | None = field(default=None, repr=False)
    dispatch_enabled: Literal[False] = False
    payment_initiated: Literal[False] = False
    provider_called: Literal[False] = False
    completion_established: Literal[False] = False


def _refusal(status: OrchestrationStatus) -> OrchestrationResult:
    return OrchestrationResult(status=status, reason=REASONS[status], prepared=False)


class _Ineligible(Exception):  # noqa: N818 - internal control flow, never escapes
    def __init__(self, status: OrchestrationStatus) -> None:
        super().__init__(status)
        self.status: OrchestrationStatus = status


class PaymentExecutionOrchestrator:
    """Prepare admitted, approved payments for the authenticated execution service."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        execution_authenticator: ExecutionAuthenticator | None,
        trusted_reviewer_issuers: frozenset[str] | set[str] | None,
    ) -> None:
        """Both default to deny: no authenticator or no trusted issuer prepares nothing."""

        self._session_factory = session_factory
        self._authenticator = execution_authenticator
        self._trusted_reviewer_issuers = frozenset(trusted_reviewer_issuers or ())

    def prepare(
        self,
        approval_id: str,
        *,
        executor: object,
        correlation_id: str | None = None,
    ) -> OrchestrationResult:
        """Reserve the execution right for ``approval_id``, or refuse. Never dispatches."""

        checked = self._checked_request(approval_id, executor, correlation_id)
        if isinstance(checked, OrchestrationResult):
            return checked
        principal, intent = checked
        prepared = self._preparations(execution_owner_id(principal)).prepare(
            approval_id, intent=intent, correlation_id=correlation_id
        )
        token = prepared.claim_token if prepared.ready else None
        result = OrchestrationResult(
            status=prepared.status,
            reason=REASONS[prepared.status],
            prepared=prepared.ready and token is not None,
            preparation=prepared.preparation,
            mismatched_fields=prepared.mismatched_fields,
            claim_token=ExecutionClaimToken(token) if token is not None else None,
        )
        return self._log(result, approval_id)

    def inspect(
        self,
        approval_id: str,
        *,
        executor: object,
        correlation_id: str | None = None,
    ) -> OrchestrationResult:
        """Read-only eligibility for ``approval_id`` (E3.4b.1). Reserves and writes nothing.

        The same authentication and admitted-intent checks as ``prepare``, then E3.1's
        checks in a read-only transaction without row locks. The best possible result is
        ``eligible``; ``prepared`` is always ``False`` and no claim token exists.
        """

        checked = self._checked_request(approval_id, executor, correlation_id)
        if isinstance(checked, OrchestrationResult):
            return checked
        principal, intent = checked
        assessed = self._preparations(execution_owner_id(principal)).assess(
            approval_id, intent=intent
        )
        result = OrchestrationResult(
            status=assessed.status,
            reason=REASONS[assessed.status],
            prepared=False,
            preparation=assessed.preparation,
            mismatched_fields=assessed.mismatched_fields,
        )
        return self._log(result, approval_id)

    def _checked_request(
        self, approval_id: str, executor: object, correlation_id: str | None
    ) -> tuple[ExecutionPrincipal, PaymentIntent] | OrchestrationResult:
        authenticator = self._authenticator
        if authenticator is None or not authenticator.available:
            return self._log(_refusal("execution_unavailable"), approval_id)
        principal = authenticator.verify(executor)
        if principal is None:
            return self._log(_refusal("execution_not_authorized"), approval_id)
        if not _valid_text(approval_id, MAX_APPROVAL_ID_LENGTH):
            return self._log(_refusal("approval_not_found"), None)
        if correlation_id is not None and not _valid_text(
            correlation_id, MAX_CORRELATION_ID_LENGTH
        ):
            return self._log(_refusal("invalid_request"), approval_id)
        try:
            return principal, self._admitted_intent(approval_id)
        except _Ineligible as ineligible:
            return self._log(_refusal(ineligible.status), approval_id)

    def _preparations(self, worker_id: str) -> PaymentExecutionPreparationService:
        return PaymentExecutionPreparationService(
            self._session_factory,
            worker_id=worker_id,
            trusted_reviewer_issuers=self._trusted_reviewer_issuers,
        )

    def get_preparation(self, approval_id: str) -> PreparationRecord | None:
        """Return the persisted preparation for ``approval_id`` (never its claim token)."""

        if not _valid_text(approval_id, MAX_APPROVAL_ID_LENGTH):
            return None
        # The worker ID is irrelevant to a read; the lookup reveals no execution right.
        reader = PaymentExecutionPreparationService(
            self._session_factory,
            worker_id="preparation-reader",
            trusted_reviewer_issuers=frozenset(),
        )
        return reader.get_preparation(approval_id)

    def _admitted_intent(self, approval_id: str) -> PaymentIntent:
        """Rebuild the admitted intent from persisted data (read-only, no locks)."""

        try:
            with self._session_factory() as session:
                return _intent_from_admission(session, approval_id)
        except ApprovalIntegrityError:
            raise _Ineligible("approval_integrity_failure") from None
        except (SQLAlchemyError, InfrastructureUnavailableError):
            raise _Ineligible("storage_unavailable") from None

    @staticmethod
    def _log(result: OrchestrationResult, approval_id: str | None) -> OrchestrationResult:
        logger.info(
            "Execution orchestration completed.",
            extra={
                "event_type": "execution_orchestration",
                "approval_id": approval_id[:MAX_APPROVAL_ID_LENGTH] if approval_id else None,
                "status": result.status,
                "prepared": result.prepared,
            },
        )
        return result


def _intent_from_admission(session: Session, approval_id: str) -> PaymentIntent:
    admission = session.scalars(
        select(PaymentIntentAdmissionModel).where(
            PaymentIntentAdmissionModel.approval_id == approval_id
        )
    ).one_or_none()
    if admission is None:
        if session.get(ApprovalRequestModel, approval_id) is None:
            raise _Ineligible("approval_not_found")
        raise _Ineligible("admission_not_found")
    if admission.requester_type != "operator":
        raise _Ineligible("requester_unverified")
    approval = session.get(ApprovalRequestModel, approval_id)
    if approval is None or approval.payload_hash != admission.payload_hash:
        raise _Ineligible("approval_integrity_failure")
    _verify_payload_integrity(approval)
    intent = _resolve_intent(approval.payment_payload)
    if intent is None:
        raise _Ineligible("intent_not_resolvable")
    if (intent.intent_key, intent.payload_hash()) != (
        admission.intent_key,
        admission.payload_hash,
    ):
        raise _Ineligible("intent_mismatch")
    return intent


def _valid_text(value: object, max_length: int) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        return False
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
