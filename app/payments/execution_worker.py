"""Non-dispatching execution worker coordination (Slice E3.4b.1, dry run).

``ExecutionWorker`` is the internal coordination layer a future execution worker will
use. It authenticates as the execution service (E3.3c) and drives the E3.4a
``PaymentExecutionOrchestrator`` for one explicitly named approval at a time. The
orchestrator and E3.1 preparation keep final authority over admission, quorum,
separation of duties, payload binding and intent exclusivity; nothing is re-implemented
here.

Two modes, both dry runs that never dispatch:

* **Inspection** (``inspect``) is read-only. It runs every eligibility check in a
  ``READ ONLY`` transaction without row locks and reserves nothing. It is safe against
  real approvals and works in any deployment tier.
* **Simulation** (``simulate_preparation``) performs a real, durable E3.1 preparation and
  then stops. Because the one-time claim token is deliberately discarded, a simulated
  preparation can never be submitted automatically: it stays blocked and needs an
  operator. Simulation is therefore refused unless the configuration classifies as a
  development deployment that cannot move real money (``app.deployment``); there is no
  flag that enables it elsewhere. It exists to exercise preparation on disposable data.

Claim tokens: the token from a successful preparation stays inside this call and is
dropped; it is never returned, logged, serialized or persisted, and it is never
reissued or recovered. A failure before the preparation commits rolls back and leaves
nothing behind; a failure at or after commit (including a lost response or the process
dying) leaves a committed preparation whose token is lost. The worker cannot tell the
two apart from a storage error, so it never retries on its own: it reports
``storage_unavailable`` with ``preparation_exists=None`` and asks for an operator, and a
later ``inspect`` shows which case occurred. Preparing again is always safe in the sense
that it can never create a second claim or token (it returns ``already_prepared``).

Credentials: ``authenticate`` takes a narrowly scoped credential provider that returns a
bearer token for the execution audience. Provider errors fail closed and are never
logged with their message; tokens are never stored. No OAuth client-credentials flow is
implemented here.

Nothing in the application container, HTTP routes, MCP tools, scripts, startup hooks or
any scheduler builds or calls this worker, it has no polling loop, and it never calls
controlled submission or a provider.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from app.auth.execution_identity import ExecutionAuthenticator, VerifiedExecutionIdentity
from app.config import Settings
from app.deployment import DeploymentTier, classify_deployment
from app.payments.execution_orchestration import (
    OrchestrationResult,
    PaymentExecutionOrchestrator,
)
from app.storage.database import SessionFactory

logger = logging.getLogger(__name__)

WorkerMode = Literal["simulation", "inspection"]
WorkerCategory = Literal[
    "prepared",
    "already_prepared",
    "eligible",
    "not_eligible",
    "integrity_failure",
    "execution_unavailable",
    "not_authorized",
    "invalid_request",
    "storage_unavailable",
    "simulation_refused",
]

# orchestration status -> (category, preparation exists, operator intervention required)
_OUTCOMES: dict[str, tuple[WorkerCategory, bool | None, bool]] = {
    # A simulated preparation's token is discarded, so it can never be submitted
    # automatically; an operator must handle it.
    "ready": ("prepared", True, True),
    "eligible": ("eligible", False, False),
    # This worker never holds an existing preparation's token.
    "already_prepared": ("already_prepared", True, True),
    "execution_unavailable": ("execution_unavailable", None, False),
    "execution_not_authorized": ("not_authorized", None, False),
    "invalid_request": ("invalid_request", None, False),
    # Commit outcome unknown: never retried automatically; inspect before acting.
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
    """Operational result of one worker call. Never carries a claim or access token."""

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


def simulation_allowed(settings: Settings) -> bool:
    """Whether durable simulated preparation may run under ``settings``.

    Only an unambiguous development deployment that cannot move real money qualifies.
    """

    classification = classify_deployment(settings)
    return (
        classification.tier is DeploymentTier.DEVELOPMENT
        and not classification.real_money_capable
        and not classification.contradictions
    )


class ExecutionWorker:
    """Coordinate authenticated, non-dispatching preparation for one approval at a time."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        execution_authenticator: ExecutionAuthenticator | None,
        trusted_reviewer_issuers: frozenset[str] | set[str] | None,
        settings: Settings,
    ) -> None:
        self._authenticator = execution_authenticator
        # The orchestrator verifies identities with this same authenticator instance.
        self._orchestrator = PaymentExecutionOrchestrator(
            session_factory,
            execution_authenticator=execution_authenticator,
            trusted_reviewer_issuers=trusted_reviewer_issuers,
        )
        self._simulation_allowed = simulation_allowed(settings)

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

        refusal = self._identity_refusal("inspection", approval_id, executor, correlation_id)
        if refusal is not None:
            return refusal
        result = self._orchestrator.inspect(
            approval_id, executor=executor, correlation_id=correlation_id
        )
        return self._outcome("inspection", approval_id, correlation_id, result)

    def simulate_preparation(
        self,
        approval_id: str,
        *,
        executor: object,
        correlation_id: str | None = None,
    ) -> WorkerOutcome:
        """Dry run: prepare durably (development deployments only), then stop.

        The claim token of a successful preparation is discarded, never dispatched.
        """

        if not self._simulation_allowed:
            return self._emit(
                WorkerOutcome(
                    mode="simulation",
                    approval_id=_loggable(approval_id),
                    correlation_id=_loggable(correlation_id),
                    category="simulation_refused",
                    status="simulation_refused",
                    preparation_exists=None,
                    operator_intervention_required=False,
                )
            )
        refusal = self._identity_refusal("simulation", approval_id, executor, correlation_id)
        if refusal is not None:
            return refusal
        result = self._orchestrator.prepare(
            approval_id, executor=executor, correlation_id=correlation_id
        )
        # Dry run: stop here. The one-time claim token (if any) is dropped with
        # ``result``; it is never returned, logged, persisted or used.
        return self._outcome("simulation", approval_id, correlation_id, result)

    def _identity_refusal(
        self,
        mode: WorkerMode,
        approval_id: str,
        executor: object,
        correlation_id: str | None,
    ) -> WorkerOutcome | None:
        """Early, local identity check; the orchestrator verifies again."""

        authenticator = self._authenticator
        if authenticator is None or not authenticator.available:
            status = "execution_unavailable"
        elif authenticator.verify(executor) is None:
            status = "execution_not_authorized"
        else:
            return None
        category, exists, intervention = _OUTCOMES[status]
        return self._emit(
            WorkerOutcome(
                mode=mode,
                approval_id=_loggable(approval_id),
                correlation_id=_loggable(correlation_id),
                category=category,
                status=status,
                preparation_exists=exists,
                operator_intervention_required=intervention,
            )
        )

    def _outcome(
        self,
        mode: WorkerMode,
        approval_id: str,
        correlation_id: str | None,
        result: OrchestrationResult,
    ) -> WorkerOutcome:
        category, exists, intervention = _OUTCOMES.get(
            result.status, ("integrity_failure", None, True)
        )
        return self._emit(
            WorkerOutcome(
                mode=mode,
                approval_id=_loggable(approval_id),
                correlation_id=_loggable(correlation_id),
                category=category,
                status=result.status,
                preparation_exists=exists,
                operator_intervention_required=intervention,
            )
        )

    @staticmethod
    def _emit(outcome: WorkerOutcome) -> WorkerOutcome:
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
