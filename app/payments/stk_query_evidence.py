"""Query Daraja for an attempt's STK status and record it as durable evidence (E2.3a).

``StkQueryEvidenceService.query_and_record(claim_id)``:

1. loads the claim's execution attempt and evidence (no network call yet);
2. requires the Daraja/M-Pesa provider, ``submission_started`` and exactly one
   owner-recorded initiation ``CheckoutRequestID`` (E2.1 requires the claim token for
   initiation evidence), otherwise refuses with ``AttemptNotQueryableError``;
3. sends one read-only STK Push Query for **that** identifier (the caller cannot
   choose another);
4. classifies the result through the E2.2b mapping and E2.2a correlation:

   * a provider-reported result (``ResultCode`` "0" or another numeric code) whose
     identifiers correlate to this attempt is appended as ``provider_response_observed``;
   * anything else (timeout, connection or HTTP error, OAuth failure, open circuit,
     invalid or malformed response, rejected query, no or unrecognized result, missing
     or mismatched identifiers, failed correlation) is appended as
     ``provider_query_unresolved`` with no identifiers or result code;

5. appends it with the redacted outcome as diagnostics, through
   ``PostgresExecutionEvidenceRepository.record_stk_query_evidence``, which re-checks
   the target under the attempt row lock.

A mismatched response is kept for investigation under the attempt that was queried and
is never attached to the payment whose identifier it carries. Nothing here initiates
or retries a payment, retries the query, runs in the background or establishes
completion or settlement; every record stays ``unverified``. If recording fails after
the query, the error is raised and the query is not retried.

Internal only: not built by the application container and not exposed through MCP,
HTTP or the live payment workflow.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import uuid4

from app.daraja.stk_push_query import StkPushQueryResult, redact_provider_payload
from app.payments.account_scope import IntegrationAccountScope
from app.payments.execution_evidence import (
    STK_QUERY_RESULT_FIELDS,
    ExecutionAttemptNotFoundError,
    ExecutionEvidenceError,
    ExecutionEvidenceRecord,
    PostgresExecutionEvidenceRepository,
    StkQueryEvidence,
    structured_field_problem,
)
from app.payments.provider_verification import (
    AttemptCorrelationContext,
    ProviderIdentity,
    correlate_observation,
)
from app.payments.stk_query_observation import stk_query_observation

SUPPORTED_IDENTITY = ProviderIdentity()
REPORTED_RESULTS = frozenset({"reported_success", "reported_failure"})


class StkPushQueryClient(Protocol):
    """The read-only query capability this service needs (``RealDarajaClient``)."""

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        """Query Daraja for an existing STK Push request's status."""


class AttemptNotQueryableError(ExecutionEvidenceError):
    """Raised, before any query is sent, when an attempt has no safe query target."""


@dataclass(frozen=True)
class StkQueryRecording:
    """The query that was sent and the evidence row recorded for it."""

    query: StkPushQueryResult
    evidence: ExecutionEvidenceRecord
    created: bool
    correlated: bool
    completion_established: Literal[False] = False
    settlement_confirmed: Literal[False] = False


class StkQueryEvidenceService:
    """Record a read-only STK Push Query against the attempt it was made for."""

    def __init__(
        self,
        repository: PostgresExecutionEvidenceRepository,
        client: StkPushQueryClient,
    ) -> None:
        self._repository = repository
        self._client = client

    def query_and_record(self, claim_id: str, *, query_key: str | None = None) -> StkQueryRecording:
        """Query the provider once for the claim's attempt and append the outcome.

        ``query_key`` makes recording idempotent for a caller that already holds a
        query identity; by default every call is a new query with a new key.
        """

        attempt = self._repository.get_attempt(claim_id)
        if attempt is None:
            raise ExecutionAttemptNotFoundError("Execution attempt not found.")
        records = self._repository.list_evidence(claim_id)
        context = AttemptCorrelationContext.from_records(attempt, records)
        checkout = queryable_checkout_request_id(context, records)
        self._require_dispatch_account(attempt.attempt_id)

        result = self._client.query_stk_push_status(checkout)
        evidence, correlated = classify_stk_query(result, context)
        outcome = self._repository.record_stk_query_evidence(
            attempt.attempt_id,
            query_key=query_key or str(uuid4()),
            requested_checkout_request_id=checkout,
            evidence=evidence,
        )
        return StkQueryRecording(
            query=result,
            evidence=outcome.evidence,
            created=outcome.created,
            correlated=correlated,
        )

    def _require_dispatch_account(self, attempt_id: str) -> None:
        """Refuse, before any query, to query a dispatch through another account (E3.6b.3a).

        A governed dispatch's ``CheckoutRequestID`` was issued for the account the
        dispatch is bound to. The query client must report exactly that account. A
        dispatch with no recorded account (from before migration 0021) is never queried
        through whatever account is configured now. Attempts that never had a dispatch
        operation keep their existing behaviour.
        """

        lookup = self._repository.dispatch_account_scope(attempt_id)
        if not lookup.dispatched:
            return
        report = getattr(self._client, "integration_account_scope", None)
        current = report() if callable(report) else None
        if (
            lookup.scope is None
            or not isinstance(current, IntegrationAccountScope)
            or current != lookup.scope
        ):
            raise AttemptNotQueryableError(
                "Attempt's dispatch account is unknown or differs from the query client's"
                " account; no query was sent."
            )


def queryable_checkout_request_id(
    context: AttemptCorrelationContext,
    records: Sequence[ExecutionEvidenceRecord],
) -> str:
    """The attempt's only safe query target, or ``AttemptNotQueryableError``.

    Requires the Daraja/M-Pesa provider, ``submission_started`` and exactly one
    owner-recorded initiation ``CheckoutRequestID``. Callers never supply the identifier.
    """

    if context.identity != SUPPORTED_IDENTITY:
        raise AttemptNotQueryableError("Attempt is not a Daraja M-Pesa payment.")
    if not any(r.evidence_type == "submission_started" for r in records):
        raise AttemptNotQueryableError("Attempt has no submission_started evidence.")
    checkout = context.checkout_request_id
    if context.identifiers_conflict or checkout is None:
        raise AttemptNotQueryableError(
            "Attempt has no single owner-recorded CheckoutRequestID to query."
        )
    return checkout


def classify_stk_query(
    result: StkPushQueryResult,
    context: AttemptCorrelationContext,
) -> tuple[StkQueryEvidence, bool]:
    """Classify one query outcome for ``context``'s attempt; ``True`` if correlated."""

    diagnostics = _diagnostics(result)
    observation = stk_query_observation(result, identity=context.identity, binding=context.binding)
    if observation is not None and result.provider_result in REPORTED_RESULTS:
        correlation = correlate_observation(observation, [context])
        columns = {
            "result_code": result.result_code,
            "result_description": result.result_description,
            "checkout_request_id": result.checkout_request_id,
            "merchant_request_id": result.merchant_request_id,
        }
        # Same rules as the repository: a value it would refuse is never offered to it,
        # so a predictable validation failure cannot lose the query after it was sent.
        problems = {
            name: problem
            for name, (limit, required) in STK_QUERY_RESULT_FIELDS.items()
            if (problem := structured_field_problem(columns[name], limit, required=required))
        }
        if correlation.status == "correlated" and not problems:
            return (
                StkQueryEvidence(
                    evidence_type="provider_response_observed",
                    diagnostics={**diagnostics, "classification": "correlated_provider_result"},
                    **columns,
                ),
                True,
            )
        diagnostics["correlation"] = {
            "status": correlation.status,
            "reasons": list(correlation.reasons),
        }
        if problems:
            diagnostics["reasons"] = [*diagnostics["reasons"], "structured_field_invalid"]
            diagnostics["unstorable_fields"] = problems
    return (
        StkQueryEvidence(
            evidence_type="provider_query_unresolved",
            diagnostics={**diagnostics, "classification": "unresolved"},
        ),
        False,
    )


def _diagnostics(result: StkPushQueryResult) -> dict[str, Any]:
    """The redacted query outcome, made storable (finite JSON, no NUL characters)."""

    return {
        "transport": result.transport,
        "http_status": result.http_status,
        "request_acceptance": result.request_acceptance,
        "provider_result": result.provider_result,
        "identity_matches": result.identity_matches,
        "requested_checkout_request_id": _storable(result.requested_checkout_request_id),
        "returned_checkout_request_id": _storable(result.checkout_request_id),
        "returned_merchant_request_id": _storable(result.merchant_request_id),
        "response_code": _storable(result.response_code),
        "result_code": _storable(result.result_code),
        "error_code": _storable(result.error_code),
        "error_message": _storable(result.error_message),
        "reasons": list(result.reasons),
        # Redacted again defensively; the adapter already removed credential keys.
        "response": _storable(redact_provider_payload(result.raw_response)),
        "completion_established": False,
        "settlement_confirmed": False,
    }


def _storable(value: Any) -> Any:
    """Make provider data storable as JSONB without changing its meaning silently.

    Non-finite numbers become their text form and NUL characters (rejected by
    PostgreSQL) become U+FFFD; everything else is kept as received.
    """

    if isinstance(value, dict):
        return {str(key): _storable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_storable(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, str) and "\x00" in value:
        return value.replace("\x00", "\ufffd")
    return value
