"""Test-only harness for real E3.4a preparation on disposable PostgreSQL (E3.4b.1).

Durable preparation reserves an execution claim. The deployable ``ExecutionWorker`` is
read-only and cannot do this; tests that need a real preparation (concurrency, rollback,
a worker dying after commit, a lost claim token) use this harness instead. It lives
under ``tests/``, so application code cannot import it, and before doing anything it
positively verifies that its database is the guarded disposable test database:

* the engine URL must pass the shared static guard (``postgres_target``: loopback host,
  explicit port, ``_test`` name, no query-string or environment overrides, and driver
  arguments equal to the URL) and name exactly ``MPESA_TEST_POSTGRES_URL``'s target, and
* a live connection from that engine must pass the shared live check (database name,
  non-public server address and the disposable-database marker).

The one-time claim token of a successful preparation is dropped immediately; the harness
reports only whether one was issued.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.auth.execution_identity import ExecutionAuthenticator
from app.payments.execution_orchestration import PaymentExecutionOrchestrator
from app.payments.execution_preparation import PreparationRecord
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.postgres_support import disposable_postgres_url
from tests.integration.postgres_target import (
    UnsafeDatabaseTargetError,
    approved_target,
    require_target,
    verify_live_target,
)


class NotDisposableDatabaseError(UnsafeDatabaseTargetError):
    """The harness refused a database it could not positively verify as disposable."""


@dataclass(frozen=True)
class HarnessOutcome:
    """A preparation outcome without its claim token."""

    status: str
    prepared: bool
    token_issued: bool
    preparation: PreparationRecord | None


class DisposablePreparationHarness:
    """Run real E3.4a preparation, but only against the disposable test database."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        execution_authenticator: ExecutionAuthenticator | None,
        trusted_reviewer_issuers: frozenset[str],
    ) -> None:
        _require_disposable(session_factory)
        self._orchestrator = PaymentExecutionOrchestrator(
            session_factory,
            execution_authenticator=execution_authenticator,
            trusted_reviewer_issuers=trusted_reviewer_issuers,
        )

    def prepare(
        self, approval_id: str, *, executor: object, correlation_id: str | None = None
    ) -> HarnessOutcome:
        result = self._orchestrator.prepare(
            approval_id, executor=executor, correlation_id=correlation_id
        )
        return HarnessOutcome(
            status=result.status,
            prepared=result.prepared,
            token_issued=result.claim_token is not None,
            preparation=result.preparation,
        )


def _require_disposable(session_factory: sessionmaker[Session]) -> None:
    bind = session_factory.kw.get("bind")
    url = getattr(bind, "url", None)
    if bind is None or url is None:
        raise NotDisposableDatabaseError("harness requires an engine-bound session factory")
    try:
        expected = approved_target(disposable_postgres_url())
        require_target(url, expected)
        with bind.connect() as connection:
            verify_live_target(connection, expected, mark_pristine=False)
            connection.rollback()
    except UnsafeDatabaseTargetError as exc:
        raise NotDisposableDatabaseError(f"refusing to prepare: {exc}") from exc
