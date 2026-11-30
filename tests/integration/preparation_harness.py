"""Test-only harness for real E3.4a preparation on disposable PostgreSQL (E3.4b.1).

Durable preparation reserves an execution claim. The deployable ``ExecutionWorker`` is
read-only and cannot do this; tests that need a real preparation (concurrency, rollback,
a worker dying after commit, a lost claim token) use this harness instead. It lives
under ``tests/``, so application code cannot import it.

The harness owns its database connection end to end:

* **No caller-controlled target.** It accepts no engine, session factory,
  ``connect_args``, creator or execution options. It builds its own engine from
  ``MPESA_TEST_POSTGRES_URL`` after the shared static guard (``postgres_target``) approves
  that URL: loopback host, explicit port, ``_test`` name, no query-string or environment
  overrides, and driver arguments equal to the URL. Nothing else is passed to
  ``create_engine`` (``NullPool``, so connections are never reused).
* **Same-connection verification for every preparation.** ``prepare`` opens one
  connection, verifies it live (database name, server address, disposable marker),
  then binds the orchestrator's sessions to that exact connection, so the E3.1
  preparation transaction runs on the connection that was verified. The constructor's
  check is never treated as authorization for later connections. If the connection
  cannot be opened or verified, nothing is prepared and nothing is retried.

E3.1 is unchanged: a ``Session`` bound to an idle ``Connection`` begins its own
transaction on it, so preparation still takes the approval row lock, commits atomically
on success and rolls back completely on failure. Each ``prepare`` uses a fresh
connection, so concurrent workers never share one.

The one-time claim token of a successful preparation is dropped immediately; the harness
reports only whether one was issued.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.auth.execution_identity import ExecutionAuthenticator
from app.payments.execution_orchestration import PaymentExecutionOrchestrator
from app.payments.execution_preparation import PreparationRecord
from sqlalchemy import Connection, create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from tests.integration import postgres_target
from tests.integration.postgres_support import disposable_postgres_url
from tests.integration.postgres_target import UnsafeDatabaseTargetError, approved_target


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
    """Run real E3.4a preparation, only on verified connections to the test database."""

    def __init__(
        self,
        *,
        execution_authenticator: ExecutionAuthenticator | None,
        trusted_reviewer_issuers: frozenset[str],
    ) -> None:
        raw_url = disposable_postgres_url()
        try:
            self._target = approved_target(raw_url)
        except UnsafeDatabaseTargetError as exc:
            raise NotDisposableDatabaseError(f"refusing to prepare: {exc}") from exc
        # Only the approved URL; no connect_args, creator or execution options.
        self._engine = create_engine(raw_url, poolclass=NullPool)
        self._authenticator = execution_authenticator
        self._trusted_reviewer_issuers = trusted_reviewer_issuers

    def prepare(
        self, approval_id: str, *, executor: object, correlation_id: str | None = None
    ) -> HarnessOutcome:
        try:
            connection = self._engine.connect()
        except SQLAlchemyError:
            return _unavailable()
        with connection:
            try:
                postgres_target.verify_live_target(connection, self._target, mark_pristine=False)
                connection.rollback()  # leave the verified connection idle for E3.1
            except UnsafeDatabaseTargetError as exc:
                raise NotDisposableDatabaseError(f"refusing to prepare: {exc}") from exc
            except SQLAlchemyError:
                return _unavailable()
            result = self._orchestrator(connection).prepare(
                approval_id, executor=executor, correlation_id=correlation_id
            )
        return HarnessOutcome(
            status=result.status,
            prepared=result.prepared,
            token_issued=result.claim_token is not None,
            preparation=result.preparation,
        )

    def close(self) -> None:
        self._engine.dispose()

    def _orchestrator(self, connection: Connection) -> PaymentExecutionOrchestrator:
        # Every session the orchestrator and E3.1 open is bound to this one connection.
        sessions = sessionmaker(bind=connection, autoflush=False, expire_on_commit=False)
        return PaymentExecutionOrchestrator(
            sessions,
            execution_authenticator=self._authenticator,
            trusted_reviewer_issuers=self._trusted_reviewer_issuers,
        )


def _unavailable() -> HarnessOutcome:
    return HarnessOutcome(
        status="storage_unavailable", prepared=False, token_issued=False, preparation=None
    )
