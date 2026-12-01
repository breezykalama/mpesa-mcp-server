"""Inactive controlled-submission handoff (Slice E3.4b.2).

``ControlledExecutionHandoff.execute`` is the one trusted execution context that joins
the E3.4a authenticated preparation and the E3.2 controlled submission for one named
approval. It re-implements neither: the orchestrator (with E3.1 preparation) decides
eligibility and reserves the execution right, and ``PaymentSubmissionService`` owns the
dispatch reservation, the single provider call and the evidence.

Flow, in this order:

1. The caller must present a ``VerifiedExecutionIdentity`` that this handoff's
   ``ExecutionAuthenticator`` minted and still verifies; the submission key must be
   well formed. Both are checked before anything is prepared, so a bad request can
   never strand a one-time claim token.
2. The orchestrator prepares the payment (one locked transaction; commits on success).
3. The identity is verified again. If it expired or lost authorization after
   preparation, the handoff stops: the committed preparation is kept, its token is
   dropped, and an operator must intervene.
4. The claim token goes straight from the preparation result into
   ``PaymentSubmissionService.submit``, built for the claim owner derived from the same
   verified identity (``execution_owner_id``). Submission re-verifies the identity,
   the owner, the token, the payload and every binding, reserves the dispatch, commits
   ``dispatch_started`` and only then calls the provider, once, with no lock held.
5. The outcome is read back from the persisted dispatch operation.

Claim token: it is never returned, logged, serialized, persisted or queued, and it is
never reissued or reconstructed. Only a ``ready`` preparation from this very call
carries one; ``already_prepared`` never does, so a repeated, crashed or concurrent
handoff can never dispatch again. A payment whose token was lost (a crash after
preparation, a reservation left ``reserved``, or a provider call left
``dispatch_started``) stays as it is for an authorized recovery process.

Outcomes describe persisted evidence only. A provider acknowledgement is not payment
completion or settlement; ``uncertain`` and ``dispatch_started`` stay unknown and are
never resent. A dispatch record that cannot be read is never taken as proof that
nothing was sent: ``prepared_not_dispatched`` is reported only when this call made no
provider contact *and* a lookup confirmed there is no dispatch record. Possible contact
without a readable record is ``delivery_uncertain``; no contact with an unreadable
record is ``storage_unavailable``. Nothing in the application container, HTTP routes, MCP tools, the
execution worker, scripts, startup hooks or any scheduler builds or calls this
handoff, and no configuration activates it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from app.auth.execution_identity import ExecutionAuthenticator, execution_owner_id
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.execution_orchestration import PaymentExecutionOrchestrator
from app.payments.payment_submission import (
    SUBMISSION_KEY_PATTERN,
    DispatchOperationRecord,
    PaymentSubmissionService,
)
from app.payments.providers import PaymentProviderProtocol
from app.storage.database import SessionFactory

logger = logging.getLogger(__name__)

HandoffCategory = Literal[
    "execution_unavailable",
    "not_authorized",
    "invalid_request",
    "not_eligible",
    "preparation_failed",
    "storage_unavailable",
    "prepared_not_dispatched",
    "dispatch_reserved",
    "provider_call_attempted",
    "provider_acknowledged",
    "provider_rejected",
    "delivery_uncertain",
]

_PREPARATION_FAILURES = frozenset(
    {
        "approval_integrity_failure",
        "intent_mismatch",
        "intent_not_resolvable",
        "preparation_conflict",
        "claimed_outside_preparation",
        "intent_already_prepared",
    }
)
# Persisted dispatch status -> (category, operator or recovery intervention required).
_DISPATCH: dict[str, tuple[HandoffCategory, bool]] = {
    "reserved": ("dispatch_reserved", True),
    "dispatch_started": ("provider_call_attempted", True),
    "acknowledged": ("provider_acknowledged", False),
    "provider_rejected": ("provider_rejected", False),
    "uncertain": ("delivery_uncertain", True),
    "refused": ("prepared_not_dispatched", True),
}


DISPATCH_NONE = "none"
"""``dispatch_status`` when a successful lookup confirmed there is no dispatch record."""
DISPATCH_UNKNOWN = "unknown"
"""``dispatch_status`` when the dispatch record could not be read: existence unknown."""
_NO_CONTACT_STATUSES = frozenset({"reserved", "refused"})
# Submission statuses that mean the provider may have been contacted.
_CONTACT_POSSIBLE = frozenset({"outcome_unrecorded", "dispatch_in_doubt"})


@dataclass(frozen=True)
class _Lookup:
    state: Literal["found", "absent", "unknown"]
    operation: DispatchOperationRecord | None


@dataclass(frozen=True)
class HandoffOutcome:
    """Result of one handoff, from persisted evidence. Never carries a claim token.

    ``dispatch_status`` is the persisted dispatch status; ``"none"`` when a lookup
    confirmed there is no dispatch record; ``"unknown"`` when it could not be read; and
    ``None`` when the handoff stopped before any dispatch could exist.
    ``provider_call_attempted`` is about *this* invocation only.
    """

    approval_id: str | None
    correlation_id: str | None
    category: HandoffCategory
    preparation_status: str | None
    submission_status: str | None
    dispatch_status: str | None
    provider_call_attempted: bool
    operator_intervention_required: bool
    completion_established: Literal[False] = False
    settlement_established: Literal[False] = False
    resubmission_safe: Literal[False] = False


class ControlledExecutionHandoff:
    """Prepare and submit one approved payment in a single trusted execution context."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        execution_authenticator: ExecutionAuthenticator | None,
        trusted_reviewer_issuers: frozenset[str] | set[str] | None,
        provider: PaymentProviderProtocol,
    ) -> None:
        self._session_factory = session_factory
        self._authenticator = execution_authenticator
        self._provider = provider
        self._orchestrator = PaymentExecutionOrchestrator(
            session_factory,
            execution_authenticator=execution_authenticator,
            trusted_reviewer_issuers=trusted_reviewer_issuers,
        )

    def execute(
        self,
        approval_id: str,
        *,
        executor: object,
        submission_key: str,
        correlation_id: str | None = None,
    ) -> HandoffOutcome:
        """Prepare ``approval_id`` and hand it to controlled submission, or refuse."""

        authenticator = self._authenticator
        if authenticator is None or not authenticator.available:
            return self._emit(approval_id, correlation_id, "execution_unavailable")
        principal = authenticator.verify(executor)
        if principal is None:
            return self._emit(approval_id, correlation_id, "not_authorized")
        if not isinstance(submission_key, str) or not SUBMISSION_KEY_PATTERN.fullmatch(
            submission_key
        ):
            return self._emit(approval_id, correlation_id, "invalid_request")

        prepared = self._orchestrator.prepare(
            approval_id, executor=executor, correlation_id=correlation_id
        )
        submissions = PaymentSubmissionService(
            self._session_factory,
            worker_id=execution_owner_id(principal),
            provider=self._provider,
            execution_authenticator=authenticator,
        )
        token = prepared.claim_token
        if token is None or prepared.preparation is None:
            return self._without_token(approval_id, correlation_id, prepared.status, submissions)

        # The irreversible boundary is next: the identity must still be valid now.
        if authenticator.verify(executor) is None:
            return self._emit(
                approval_id,
                correlation_id,
                "prepared_not_dispatched",
                preparation_status=prepared.status,
                intervention=True,
            )
        # The one-time token goes directly to submission and nowhere else.
        submitted = submissions.submit(
            prepared.preparation.preparation_id,
            claim_token=token.reveal(),
            submission_key=submission_key,
            executor=executor,  # type: ignore[arg-type]
        )
        del token  # the local reference goes; nothing else ever held it
        lookup = (
            _Lookup("found", submitted.operation)
            if submitted.operation is not None
            else self._operation(submissions, prepared.preparation.preparation_id)
        )
        contact_possible = submitted.provider_call_may_have_occurred or (
            submitted.dispatched or submitted.status in _CONTACT_POSSIBLE
        )
        return self._classify(
            approval_id,
            correlation_id,
            lookup,
            contact_possible=contact_possible,
            preparation_status=prepared.status,
            submission_status=submitted.status,
            provider_call_attempted=submitted.dispatched,
        )

    def _without_token(
        self,
        approval_id: str,
        correlation_id: str | None,
        status: str,
        submissions: PaymentSubmissionService,
    ) -> HandoffOutcome:
        if status in {"execution_unavailable"}:
            return self._emit(approval_id, correlation_id, "execution_unavailable")
        if status == "execution_not_authorized":
            return self._emit(approval_id, correlation_id, "not_authorized")
        if status == "invalid_request":
            return self._emit(approval_id, correlation_id, "invalid_request")
        if status == "storage_unavailable":
            return self._emit(
                approval_id,
                correlation_id,
                "storage_unavailable",
                preparation_status=status,
                intervention=True,
            )
        if status == "already_prepared":
            # This call holds no token: report what is persisted, never dispatch again.
            # Whether an earlier call reached the provider is known only from records.
            try:
                preparation = self._orchestrator.get_preparation(approval_id)
            except InfrastructureUnavailableError:
                return self._emit(
                    approval_id,
                    correlation_id,
                    "storage_unavailable",
                    preparation_status=status,
                    dispatch_status=DISPATCH_UNKNOWN,
                    intervention=True,
                )
            if preparation is None:
                # Inconsistent: preparation reported but not found. Nothing is assumed.
                return self._emit(
                    approval_id,
                    correlation_id,
                    "preparation_failed",
                    preparation_status=status,
                    dispatch_status=DISPATCH_UNKNOWN,
                    intervention=True,
                )
            return self._classify(
                approval_id,
                correlation_id,
                self._operation(submissions, preparation.preparation_id),
                contact_possible=False,
                preparation_status=status,
                submission_status=None,
                provider_call_attempted=False,
            )
        if status in _PREPARATION_FAILURES:
            return self._emit(
                approval_id,
                correlation_id,
                "preparation_failed",
                preparation_status=status,
                intervention=True,
            )
        return self._emit(approval_id, correlation_id, "not_eligible", preparation_status=status)

    @staticmethod
    def _operation(submissions: PaymentSubmissionService, preparation_id: str) -> _Lookup:
        """Found, confirmed absent, or unknown (storage failed): never conflated."""

        try:
            operation = submissions.get_operation(preparation_id)
        except InfrastructureUnavailableError:
            return _Lookup("unknown", None)
        return _Lookup("found", operation) if operation is not None else _Lookup("absent", None)

    def _classify(
        self,
        approval_id: str,
        correlation_id: str | None,
        lookup: _Lookup,
        *,
        contact_possible: bool,
        preparation_status: str,
        submission_status: str | None,
        provider_call_attempted: bool,
    ) -> HandoffOutcome:
        """Classify from the strongest evidence; never a definite negative by default.

        * A persisted operation decides, except that in-process evidence of possible
          provider contact is never overridden by a record that says otherwise.
        * Possible contact without a readable or consistent record: delivery uncertain.
        * No contact, record confirmed absent: prepared but not dispatched.
        * No contact, record unknown: storage unavailable.
        """

        category: HandoffCategory
        dispatch_status: str
        if lookup.state == "found" and lookup.operation is not None:
            dispatch_status = lookup.operation.status
            category, intervention = _DISPATCH[dispatch_status]
            if contact_possible and dispatch_status in _NO_CONTACT_STATUSES:
                category, intervention = "delivery_uncertain", True
        else:
            dispatch_status = DISPATCH_NONE if lookup.state == "absent" else DISPATCH_UNKNOWN
            intervention = True
            if contact_possible:
                category = "delivery_uncertain"
            elif lookup.state == "absent":
                category = "prepared_not_dispatched"
            else:
                category = "storage_unavailable"
        return self._emit(
            approval_id,
            correlation_id,
            category,
            preparation_status=preparation_status,
            submission_status=submission_status,
            dispatch_status=dispatch_status,
            provider_call_attempted=provider_call_attempted,
            intervention=intervention,
        )

    @staticmethod
    def _emit(
        approval_id: object,
        correlation_id: object,
        category: HandoffCategory,
        *,
        preparation_status: str | None = None,
        submission_status: str | None = None,
        dispatch_status: str | None = None,
        provider_call_attempted: bool = False,
        intervention: bool = False,
    ) -> HandoffOutcome:
        outcome = HandoffOutcome(
            approval_id=_loggable(approval_id),
            correlation_id=_loggable(correlation_id),
            category=category,
            preparation_status=preparation_status,
            submission_status=submission_status,
            dispatch_status=dispatch_status,
            provider_call_attempted=provider_call_attempted,
            operator_intervention_required=intervention,
        )
        logger.info(
            "Execution handoff outcome.",
            extra={
                "event_type": "execution_handoff",
                "approval_id": outcome.approval_id,
                "correlation_id": outcome.correlation_id,
                "outcome": outcome.category,
                "preparation_status": outcome.preparation_status,
                "submission_status": outcome.submission_status,
                "dispatch_status": outcome.dispatch_status,
                "provider_call_attempted": outcome.provider_call_attempted,
                "operator_intervention_required": outcome.operator_intervention_required,
            },
        )
        return outcome


def _loggable(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable():
        return value
    return None
