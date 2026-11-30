"""Read-only execution worker coordination (Slice E3.4b.1).

``ExecutionWorker`` is the internal coordination layer a future execution worker will
use. It authenticates as the execution service (E3.3c) and asks the E3.4a
``PaymentExecutionOrchestrator`` about one explicitly named approval at a time. The
orchestrator and E3.1 preparation keep final authority over admission, quorum,
separation of duties, payload binding and intent exclusivity; nothing is re-implemented
here.

The worker is **read-only**. ``inspect`` runs every eligibility check in a PostgreSQL
``READ ONLY`` transaction without row locks, reserves nothing, writes nothing and
returns no claim token, so it is safe against real approvals in any deployment. The
worker exposes no operation that prepares, claims, submits or dispatches a payment, and
no configuration, environment setting or flag can add one. Durable preparation is
exercised only by test code against disposable PostgreSQL.

Credentials: ``authenticate`` takes a narrowly scoped credential provider that returns a
bearer token for the execution audience. Provider errors fail closed and are never
logged with their message; tokens are never stored. No OAuth client-credentials flow is
implemented here.

Nothing in the application container, HTTP routes, MCP tools, scripts, startup hooks or
any scheduler builds or calls this worker, and it has no polling loop.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from app.auth.execution_identity import ExecutionAuthenticator, VerifiedExecutionIdentity
from app.payments.execution_orchestration import (
    OrchestrationResult,
    PaymentExecutionOrchestrator,
)
from app.storage.database import SessionFactory

logger = logging.getLogger(__name__)

WorkerMode = Literal["inspection"]
WorkerCategory = Literal[
    "already_prepared",
    "eligible",
    "not_eligible",
    "integrity_failure",
    "execution_unavailable",
    "not_authorized",
    "invalid_request",
    "storage_unavailable",
]

# orchestration status -> (category, preparation exists, operator intervention required)
_OUTCOMES: dict[str, tuple[WorkerCategory, bool | None, bool]] = {
    "eligible": ("eligible", False, False),
    # The worker never holds an existing preparation's claim token, so a prepared
    # payment cannot progress through it; an operator decides what happens next.
    "already_prepared": ("already_prepared", True, True),
    "execution_unavailable": ("execution_unavailable", None, False),
    "execution_not_authorized": ("not_authorized", None, False),
    "invalid_request": ("invalid_request", None, False),
    "storage_unavailable": ("storage_unavailable", None, True),
    "approval_integrity_failure": ("integrity_failure", None, True),
    "preparation_conflict": ("integrity_failure", None, True),
    "intent_mismatch": ("integrity_failure", None, True),
    "intent_not_resolvable": ("integrity_failure", None, True),
    "claimed_outside_preparation": ("not_eligible", False, True),
    "intent_already_prepared": ("not_eligible", False, True),
    "requester_self_approval": ("not_eligible", False, True),
    "approval_not_found": ("not_eligible", False, False),
    "admission_not_found": ("not_eligible", False, False),
    "requester_unverified": ("not_eligible", False, False),
    "unsupported_action": ("not_eligible", False, False),
    "approval_pending": ("not_eligible", False, False),
    "approval_rejected": ("not_eligible", False, False),
    "approval_expired": ("not_eligible", False, False),
    "quorum_not_met": ("not_eligible", False, False),
}


@dataclass(frozen=True)
class WorkerOutcome:
    """Operational result of one inspection. Never carries a claim or access token."""

    mode: WorkerMode
    approval_id: str | None
    correlation_id: str | None
    category: WorkerCategory
    status: str
    preparation_exists: bool | None
    operator_intervention_required: bool
    dispatched: Literal[False] = False
    completed: Literal[False] = False
    settled: Literal[False] = False
    submission_invoked: Literal[False] = False


class ExecutionWorker:
    """Authenticate as the execution service and inspect payments, read-only."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        execution_authenticator: ExecutionAuthenticator | None,
        trusted_reviewer_issuers: frozenset[str] | set[str] | None,
    ) -> None:
        self._authenticator = execution_authenticator
        # The orchestrator verifies identities with this same authenticator instance.
        self._orchestrator = PaymentExecutionOrchestrator(
            session_factory,
            execution_authenticator=execution_authenticator,
            trusted_reviewer_issuers=trusted_reviewer_issuers,
        )

    def authenticate(
        self, credential_provider: Callable[[], str | None]
    ) -> VerifiedExecutionIdentity | None:
        """Authenticate as the execution service with a provider-supplied bearer token.

        Returns ``None`` (fail closed) when execution authority is unavailable, the
        provider fails or returns nothing, or the token is not an execution token.
        Neither the token nor a provider error message is ever logged or kept.
        """

        authenticator = self._authenticator
        if authenticator is None or not authenticator.available:
            return None
        try:
            credential = credential_provider()
        except Exception:  # noqa: BLE001 - an untrusted provider must fail closed
            logger.warning(
                "Execution credential provider failed.",
                extra={"event_type": "execution_worker_credential_unavailable"},
            )
            return None
        if not isinstance(credential, str) or not credential.strip():
            return None
        result = authenticator.authenticate(credential)
        return result.identity if result.authenticated else None

    def inspect(
        self,
        approval_id: str,
        *,
        executor: object,
        correlation_id: str | None = None,
    ) -> WorkerOutcome:
        """Read-only eligibility and preparation status. Reserves and writes nothing."""

        authenticator = self._authenticator
        if authenticator is None or not authenticator.available:
            return self._emit(approval_id, correlation_id, "execution_unavailable")
        # Early, local identity check; the orchestrator verifies again.
        if authenticator.verify(executor) is None:
            return self._emit(approval_id, correlation_id, "execution_not_authorized")
        result: OrchestrationResult = self._orchestrator.inspect(
            approval_id, executor=executor, correlation_id=correlation_id
        )
        return self._emit(approval_id, correlation_id, result.status)

    @staticmethod
    def _emit(approval_id: object, correlation_id: object, status: str) -> WorkerOutcome:
        category, exists, intervention = _OUTCOMES.get(status, ("integrity_failure", None, True))
        outcome = WorkerOutcome(
            mode="inspection",
            approval_id=_loggable(approval_id),
            correlation_id=_loggable(correlation_id),
            category=category,
            status=status,
            preparation_exists=exists,
            operator_intervention_required=intervention,
        )
        logger.info(
            "Execution worker outcome.",
            extra={
                "event_type": "execution_worker",
                "mode": outcome.mode,
                "approval_id": outcome.approval_id,
                "correlation_id": outcome.correlation_id,
                "outcome": outcome.category,
                "preparation_exists": outcome.preparation_exists,
                "operator_intervention_required": outcome.operator_intervention_required,
            },
        )
        return outcome


def _loggable(value: object) -> str | None:
    """Echo identifiers only when they are plain bounded text (never arbitrary objects)."""

    if isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable():
        return value
    return None
