"""Test-only harness for real E3.4a preparation on disposable PostgreSQL (E3.4b.1).

Durable preparation reserves an execution claim. The deployable ``ExecutionWorker`` is
read-only and cannot do this; tests that need a real preparation (concurrency, rollback,
a worker dying after commit, a lost claim token) use this harness instead. It lives
under ``tests/``, so application code cannot import it, and before doing anything it
positively verifies that its database is the guarded disposable test database:

* the engine URL must be a local PostgreSQL instance whose host and database name equal
  those of ``MPESA_TEST_POSTGRES_URL`` (``disposable_postgres_url`` enforces a local host
  and a ``_test`` database name), and
* the live connection's ``current_database()`` must end with ``_test``.

The one-time claim token of a successful preparation is dropped immediately; the harness
reports only whether one was issued.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.auth.execution_identity import ExecutionAuthenticator
from app.payments.execution_orchestration import PaymentExecutionOrchestrator
from app.payments.execution_preparation import PreparationRecord
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.postgres_support import LOCAL_HOSTS, disposable_postgres_url


class NotDisposableDatabaseError(RuntimeError):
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
    if url is None:
        raise NotDisposableDatabaseError("harness requires an engine-bound session factory")
    expected = make_url(disposable_postgres_url())
    if (
        not url.drivername.startswith("postgresql")
        or url.host not in LOCAL_HOSTS
        or (url.host, url.port, url.database) != (expected.host, expected.port, expected.database)
        or not (url.database or "").endswith("_test")
    ):
        raise NotDisposableDatabaseError("refusing to prepare on a non-disposable database")
    with session_factory() as session:
        current = session.execute(text("SELECT current_database()")).scalar_one()
    if not str(current).endswith("_test"):
        raise NotDisposableDatabaseError("connected database is not a disposable test database")
