"""PostgreSQL tests for the read-only execution worker (E3.4b.1).

The deployable ``ExecutionWorker`` authenticates as the execution service and inspects
payments read-only. Tests that need a real, durable preparation (concurrency, rollback,
a worker dying after commit, a lost claim token) run the E3.4a orchestrator through the
test-only ``DisposablePreparationHarness``, which positively verifies the database is the
disposable test database. Nothing ever calls controlled submission or a provider.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.durable_store import DurableApprovalStore
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.auth.execution_identity import ExecutionAuthenticator, VerifiedExecutionIdentity
from app.config import Settings
from app.config_validation import APPROVAL_PERSISTENCE_ISSUE, collect_config_issues
from app.daraja.client import MockDarajaClient
from app.payments import execution_worker
from app.payments.execution_claims import PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_preparation import PaymentExecutionPreparationService
from app.payments.execution_worker import ExecutionWorker, WorkerOutcome
from app.payments.payment_admission import (
    MCP_AGENT,
    PaymentAdmissionRequest,
    PaymentAdmissionService,
)
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from app.safety.policy import PaymentPolicy
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import ScopedDaraja
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, application_principal, verified_human
from tests.integration import postgres_target, preparation_harness
from tests.integration.postgres_support import POSTGRES_URL_ENV, decide_owned_or_historically
from tests.integration.preparation_harness import (
    DisposablePreparationHarness,
    HarnessOutcome,
    NotDisposableDatabaseError,
)
from tests.unit.test_execution_identity import (
    EXECUTOR,
    execution_token,
    make_execution_authenticator,
)
from tests.unit.test_oidc_jwks_provider import AUDIENCE

TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
SECOND_EXECUTOR = "svc-payment-executor-2"
AUTHENTICATOR = make_execution_authenticator(
    execution_allowed_subjects=f"{EXECUTOR},{SECOND_EXECUTOR}"
)
EXECUTION_TABLES = (
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_preparations",
    "payment_dispatch_operations",
    "payment_execution_evidence",
)


class _Crash(BaseException):
    """Simulates a process dying (not an ordinary, catchable error)."""


@pytest.fixture(autouse=True)
def no_dispatch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        calls.append("dispatch")
        raise AssertionError("nothing in these tests may dispatch")

    monkeypatch.setattr(DarajaPaymentProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(AirtelMoneyMockProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(MockDarajaClient, "initiate_stk_push", forbidden)
    monkeypatch.setattr(PaymentSubmissionService, "submit", forbidden)
    return calls


def _settings() -> Settings:
    return Settings(
        approval_expiry_minutes=30,
        approval_required_reviewers=1,
        high_risk_approval_required_reviewers=2,
        high_risk_amount_threshold=50_000,
        max_stk_amount=10_000,
    )


def _worker(
    session_factory: sessionmaker[Session],
    *,
    authenticator: ExecutionAuthenticator | None = AUTHENTICATOR,
) -> ExecutionWorker:
    return ExecutionWorker(
        session_factory,
        execution_authenticator=authenticator,
        trusted_reviewer_issuers=TRUSTED,
    )


def _harness(
    *, authenticator: ExecutionAuthenticator | None = AUTHENTICATOR
) -> DisposablePreparationHarness:
    return DisposablePreparationHarness(
        execution_authenticator=authenticator, trusted_reviewer_issuers=TRUSTED
    )


@pytest.fixture
def worker(session_factory: sessionmaker[Session]) -> ExecutionWorker:
    return _worker(session_factory)


@pytest.fixture
def harness(postgres_url: str) -> Iterator[DisposablePreparationHarness]:
    built = _harness()
    yield built
    built.close()


@pytest.fixture
def make_session_factory(postgres_url: str) -> Iterator[Callable[[], sessionmaker[Session]]]:
    """Session factories on independent engines (separate processes' pools)."""

    engines: list[Engine] = []

    def factory() -> sessionmaker[Session]:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _executor(
    authenticator: ExecutionAuthenticator = AUTHENTICATOR, *, subject: str = EXECUTOR
) -> VerifiedExecutionIdentity:
    result = authenticator.authenticate(execution_token(subject=subject))
    assert result.identity is not None, result
    return result.identity


def _approved(
    session_factory: sessionmaker[Session], *, requester: Any = None, approve: bool = True
) -> str:
    admitted = PaymentAdmissionService(
        session_factory,
        approval_store=DurableApprovalStore.from_settings(_settings(), session_factory),
        policy=PaymentPolicy(max_stk_amount=10_000),
        trusted_requester_issuers=TRUSTED,
        payment_provider=DarajaPaymentProvider(ScopedDaraja()),
    ).admit(
        PaymentAdmissionRequest(
            phone_number="254700000035",
            amount=4_500,
            account_reference="INV-E34B",
            description="Supplier settlement",
            idempotency_key=f"e34b-{uuid4()}",
        ),
        requester=requester if requester is not None else application_principal(),
    )
    assert admitted.approval_id is not None, admitted
    if approve:
        # MCP-agent requests have no owner (issue #48): approved as before #48.
        decide_owned_or_historically(
            PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED),
            admitted.approval_id,
            verified_human("bob"),
        )
    return admitted.approval_id


def _rows(engine: Engine, approval_id: str) -> list[int]:
    with engine.connect() as connection:
        return [
            int(
                connection.execute(
                    text(f"SELECT count(*) FROM {table} WHERE approval_id = :id"),  # noqa: S608
                    {"id": approval_id},
                ).scalar_one()
            )
            for table in EXECUTION_TABLES
        ]


def _never_dispatched(outcome: WorkerOutcome) -> None:
    assert outcome.dispatched is False
    assert outcome.completed is False
    assert outcome.settled is False
    assert outcome.submission_invoked is False


# --- The deployable worker cannot mutate ---------------------------------------------------


def test_worker_exposes_only_authentication_and_read_only_inspection() -> None:
    public = {
        name
        for name, member in inspect.getmembers(ExecutionWorker)
        if not name.startswith("_") and callable(member)
    }

    assert public == {"authenticate", "inspect"}
    for name in dir(ExecutionWorker):
        lowered = name.lower()
        assert not any(
            word in lowered for word in ("prepar", "simul", "submit", "dispatch", "claim")
        ), name


def test_no_configuration_or_flag_can_add_a_mutating_operation(
    session_factory: sessionmaker[Session],
) -> None:
    parameters = set(inspect.signature(ExecutionWorker.__init__).parameters)

    assert parameters == {
        "self",
        "session_factory",
        "execution_authenticator",
        "trusted_reviewer_issuers",
    }
    for settings in (
        Settings(app_env="development", daraja_mode="mock"),
        Settings(app_env="production", daraja_mode="mock"),
    ):
        with pytest.raises(TypeError):
            ExecutionWorker(  # type: ignore[call-arg]
                session_factory,
                execution_authenticator=AUTHENTICATOR,
                trusted_reviewer_issuers=TRUSTED,
                settings=settings,
            )
    for removed in ("simulation_allowed", "simulate_preparation"):
        assert not hasattr(execution_worker, removed)
        assert not hasattr(ExecutionWorker, removed)


def test_worker_source_never_prepares_claims_or_dispatches() -> None:
    source = Path(execution_worker.__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }

    assert called.isdisjoint(
        {"prepare", "claim_within", "claim_execution", "record_attempt_within", "submit"}
    ), called
    forbidden_modules = (
        "app.payments.payment_submission",
        "app.payments.providers",
        "app.payments.execution_preparation",
        "app.payments.execution_claims",
        "app.deployment",
        "app.config",
        "app.daraja",
        "app.services",
        "app.mcp",
        "fastapi",
        "threading",
        "sched",
        "asyncio",
        "concurrent",
        "multiprocessing",
        "os",
    )
    assert not any(name.startswith(forbidden_modules) for name in imported), imported


REDIRECTED_URL = (
    "postgresql+psycopg://user:password@127.0.0.1:15432/payments_test?host=remote.example.test"
)


def test_development_configuration_on_a_non_disposable_database_cannot_prepare(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The worker has no mutating operation at all, whatever the configuration says.
    assert not hasattr(ExecutionWorker, "simulate_preparation")

    # The harness takes its target only from MPESA_TEST_POSTGRES_URL, validated before
    # any engine exists; a redirected URL is refused before anything is created.
    def no_engine(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("a rejected target must not get an engine")

    monkeypatch.setattr(preparation_harness, "create_engine", no_engine)
    for url in (
        REDIRECTED_URL,
        "postgresql+psycopg://app:secret@db.example.test:5432/payments_test",
        "postgresql+psycopg://ci_test:ci_test@127.0.0.1:15432/payments",
    ):
        monkeypatch.setenv(POSTGRES_URL_ENV, url)
        with pytest.raises(pytest.fail.Exception):
            _harness()


@pytest.mark.parametrize(
    "arguments",
    [
        lambda: ((create_engine(REDIRECTED_URL),), {}),
        lambda: ((sessionmaker(),), {}),
        lambda: ((), {"engine": create_engine(REDIRECTED_URL)}),
        lambda: ((), {"session_factory": sessionmaker()}),
        lambda: ((), {"connect_args": {"port": 25432}}),
        lambda: ((), {"creator": lambda: None}),
        lambda: ((), {"execution_options": {"isolation_level": "AUTOCOMMIT"}}),
    ],
    ids=[
        "engine",
        "session-factory",
        "engine-keyword",
        "session-factory-keyword",
        "connect-args",
        "creator",
        "execution-options",
    ],
)
def test_harness_accepts_no_caller_controlled_connection(
    arguments: Callable[[], tuple[tuple[Any, ...], dict[str, Any]]],
) -> None:
    args, kwargs = arguments()
    with pytest.raises(TypeError):
        DisposablePreparationHarness(
            *args,
            execution_authenticator=AUTHENTICATOR,
            trusted_reviewer_issuers=TRUSTED,
            **kwargs,
        )
    assert set(inspect.signature(DisposablePreparationHarness).parameters) == {
        "execution_authenticator",
        "trusted_reviewer_issuers",
    }


def _dbapi(connection: Any) -> Any:
    return connection.connection.dbapi_connection


def test_preparation_runs_on_the_exact_connection_that_was_verified(
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    verified: list[Any] = []
    mutated: list[Any] = []
    real_verify = postgres_target.verify_live_target
    real_check = PaymentExecutionPreparationService._check_eligibility  # noqa: SLF001

    def record_verify(connection: Any, *args: Any, **kwargs: Any) -> None:
        verified.append(_dbapi(connection))
        real_verify(connection, *args, **kwargs)

    def record_check(self: Any, session: Session, *args: Any, **kwargs: Any) -> Any:
        mutated.append(_dbapi(session.connection()))
        return real_check(self, session, *args, **kwargs)

    monkeypatch.setattr(postgres_target, "verify_live_target", record_verify)
    monkeypatch.setattr(PaymentExecutionPreparationService, "_check_eligibility", record_check)

    assert harness.prepare(approval_id, executor=_executor()).status == "ready"

    assert len(verified) == 1 and len(mutated) == 1
    assert mutated[0] is verified[0]


def test_construction_never_stands_in_for_verification_at_preparation(
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def substituted(*_args: Any, **_kwargs: Any) -> None:
        # The connection opened for this preparation is not the approved database.
        raise postgres_target.UnsafeDatabaseTargetError("connected to a different database")

    def no_preparation(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("preparation ran on an unverified connection")

    monkeypatch.setattr(postgres_target, "verify_live_target", substituted)
    monkeypatch.setattr(PaymentExecutionPreparationService, "prepare", no_preparation)

    with pytest.raises(NotDisposableDatabaseError):
        harness.prepare(approval_id, executor=_executor())
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_a_connection_failure_prepares_nothing_and_never_retries(
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    attempts: list[int] = []

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        attempts.append(1)
        raise OperationalError("connect", {}, Exception("connection refused"))

    monkeypatch.setattr(harness._engine, "connect", refused)  # noqa: SLF001

    outcome = harness.prepare(approval_id, executor=_executor())

    assert (outcome.status, outcome.token_issued) == ("storage_unavailable", False)
    assert attempts == [1]  # no retry, no fallback connection
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


# --- Read-only inspection -------------------------------------------------------------------


def test_inspection_reports_eligibility_and_writes_nothing(
    worker: ExecutionWorker,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def no_write(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("inspection must never reserve a claim or attempt")

    monkeypatch.setattr(PostgresExecutionClaimRepository, "claim_within", no_write)
    monkeypatch.setattr(PostgresExecutionEvidenceRepository, "record_attempt_within", no_write)
    monkeypatch.setattr(PaymentExecutionPreparationService, "prepare", no_write)

    outcome = worker.inspect(approval_id, executor=_executor())

    assert (outcome.mode, outcome.category, outcome.status) == (
        "inspection",
        "eligible",
        "eligible",
    )
    assert outcome.preparation_exists is False
    assert outcome.operator_intervention_required is False
    _never_dispatched(outcome)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_inspection_of_existing_records_never_writes(
    worker: ExecutionWorker, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    # Existing approvals in several states; repeated inspection changes none of them.
    approved = _approved(session_factory)
    pending = _approved(session_factory, approve=False)
    mcp = _approved(session_factory, requester=MCP_AGENT)
    ids = (approved, pending, mcp)
    before = {approval_id: _rows(engine, approval_id) for approval_id in ids}
    query = text(
        "SELECT approval_id, status, version FROM approval_requests"
        " WHERE approval_id IN (:a, :b, :c) ORDER BY 1"
    )
    params = {"a": approved, "b": pending, "c": mcp}
    with engine.connect() as connection:
        states_before = connection.execute(query, params).all()

    for _ in range(3):
        for approval_id in ids:
            worker.inspect(approval_id, executor=_executor())

    assert {approval_id: _rows(engine, approval_id) for approval_id in ids} == before
    with engine.connect() as connection:
        assert connection.execute(query, params).all() == states_before


def test_inspection_takes_no_row_lock(
    worker: ExecutionWorker, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    approval_id = _approved(session_factory)
    with engine.connect() as holder:
        transaction = holder.begin()
        holder.execute(
            text("SELECT 1 FROM approval_requests WHERE approval_id = :id FOR UPDATE"),
            {"id": approval_id},
        )
        started = time.monotonic()
        outcome = worker.inspect(approval_id, executor=_executor())
        elapsed = time.monotonic() - started
        transaction.rollback()

    assert outcome.category == "eligible"
    assert elapsed < 3  # a FOR UPDATE would wait for the 5 s lock timeout


def test_inspection_runs_in_a_read_only_transaction(
    session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    approval_id = _approved(session_factory)
    original = PaymentExecutionPreparationService._check_eligibility  # noqa: SLF001
    observed: list[str] = []

    def spy(self: Any, session: Session, *args: Any, **kwargs: Any) -> Any:
        observed.append(str(session.execute(text("SHOW transaction_read_only")).scalar_one()))
        return original(self, session, *args, **kwargs)

    monkeypatch.setattr(PaymentExecutionPreparationService, "_check_eligibility", spy)

    _worker(session_factory).inspect(approval_id, executor=_executor())

    assert observed == ["on"]


@pytest.mark.parametrize(
    ("setup", "category", "status"),
    [
        ("pending", "not_eligible", "approval_pending"),
        ("mcp", "not_eligible", "requester_unverified"),
        ("unknown", "not_eligible", "approval_not_found"),
    ],
)
def test_inspection_reports_ineligible_payments(
    worker: ExecutionWorker,
    session_factory: sessionmaker[Session],
    setup: str,
    category: str,
    status: str,
) -> None:
    if setup == "pending":
        approval_id = _approved(session_factory, approve=False)
    elif setup == "mcp":
        approval_id = _approved(session_factory, requester=MCP_AGENT)
    else:
        approval_id = str(uuid4())

    outcome = worker.inspect(approval_id, executor=_executor())

    assert (outcome.category, outcome.status) == (category, status)
    assert outcome.preparation_exists is False


def test_inspection_of_a_prepared_payment_reports_it_and_needs_an_operator(
    worker: ExecutionWorker,
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
) -> None:
    approval_id = _approved(session_factory)
    assert harness.prepare(approval_id, executor=_executor()).status == "ready"

    outcome = worker.inspect(approval_id, executor=_executor())

    assert (outcome.category, outcome.status) == ("already_prepared", "already_prepared")
    assert outcome.preparation_exists is True
    assert outcome.operator_intervention_required is True


# --- Execution identity --------------------------------------------------------------------


@pytest.mark.parametrize(
    "executor",
    [
        lambda: None,
        lambda: MCP_AGENT,
        lambda: verified_human("bob"),
        lambda: application_principal(EXECUTOR),
        lambda: execution_token(),
        lambda: _executor(make_execution_authenticator()),
    ],
    ids=["none", "mcp-agent", "human", "app-operator", "raw-token", "foreign-identity"],
)
def test_only_an_authenticated_execution_identity_is_accepted(
    worker: ExecutionWorker,
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    engine: Engine,
    executor: Callable[[], Any],
) -> None:
    approval_id = _approved(session_factory)

    outcome = worker.inspect(approval_id, executor=executor())
    prepared = harness.prepare(approval_id, executor=executor())

    assert outcome.category == "not_authorized"
    _never_dispatched(outcome)
    assert (prepared.status, prepared.token_issued) == ("execution_not_authorized", False)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_unconfigured_execution_authority_is_unavailable(
    session_factory: sessionmaker[Session],
) -> None:
    approval_id = _approved(session_factory)
    for authenticator in (None, make_execution_authenticator(execution_allowed_subjects="")):
        outcome = _worker(session_factory, authenticator=authenticator).inspect(
            approval_id, executor=_executor()
        )
        assert outcome.category == "execution_unavailable"


def test_identity_expired_before_the_operation_is_refused(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    now = [datetime.now(UTC).timestamp()]
    authenticator = make_execution_authenticator(clock=lambda: now[0])
    identity = _executor(authenticator)
    approval_id = _approved(session_factory)
    now[0] = identity.expires_at

    inspected = _worker(session_factory, authenticator=authenticator).inspect(
        approval_id, executor=identity
    )
    prepared = _harness(authenticator=authenticator).prepare(approval_id, executor=identity)

    assert inspected.category == "not_authorized"
    assert (prepared.status, prepared.token_issued) == ("execution_not_authorized", False)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_identity_expiring_between_the_workers_check_and_the_orchestrator_is_refused(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    calls = [0]
    start = datetime.now(UTC).timestamp()
    identity_holder: list[VerifiedExecutionIdentity] = []

    def clock() -> float:
        # Valid for the worker's own check (the first verification); expired afterwards.
        calls[0] += 1
        if calls[0] <= 1:
            return start
        return float(identity_holder[0].expires_at)

    authenticator = make_execution_authenticator(clock=clock)
    identity_holder.append(_executor(authenticator))
    approval_id = _approved(session_factory)

    outcome = _worker(session_factory, authenticator=authenticator).inspect(
        approval_id, executor=identity_holder[0]
    )

    assert calls[0] >= 2  # the orchestrator verified again after the worker's check
    assert outcome.category == "not_authorized"
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_credential_provider_authenticates_the_execution_service(
    worker: ExecutionWorker,
) -> None:
    identity = worker.authenticate(lambda: execution_token())

    assert isinstance(identity, VerifiedExecutionIdentity)


@pytest.mark.parametrize(
    "provider",
    [
        lambda: None,
        lambda: "",
        lambda: "not-a-jwt",
        lambda: execution_token(audience=AUDIENCE),
        lambda: execution_token(subject="svc-unlisted"),
    ],
    ids=["none", "empty", "garbage", "operator-audience", "unlisted-subject"],
)
def test_credential_provider_failures_fail_closed(
    worker: ExecutionWorker, provider: Callable[[], str | None]
) -> None:
    assert worker.authenticate(provider) is None


def test_credential_provider_errors_fail_closed_without_leaking(
    worker: ExecutionWorker, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "client-secret-value-should-never-be-logged"

    def failing() -> str:
        raise RuntimeError(secret)

    with caplog.at_level(logging.DEBUG):
        assert worker.authenticate(failing) is None
    assert secret not in caplog.text


# --- Preparation through the disposable harness: concurrency, crash, restart -----------------


def _race(
    harnesses: list[DisposablePreparationHarness], approval_id: str, identities: list[Any]
) -> list[HarnessOutcome]:
    barrier = threading.Barrier(len(harnesses))
    results: list[Any] = [None] * len(harnesses)

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = harnesses[index].prepare(approval_id, executor=identities[index])
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(harnesses))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(isinstance(result, HarnessOutcome) for result in results), results
    return results


@pytest.mark.parametrize(
    "subjects",
    [(EXECUTOR,) * 6, (EXECUTOR, SECOND_EXECUTOR) * 3],
    ids=["shared-identity", "two-identities"],
)
def test_concurrent_preparation_produces_one_preparation_and_one_token(
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    subjects: tuple[str, ...],
) -> None:
    approval_id = _approved(session_factory)
    harnesses = [_harness() for _ in subjects]
    verified: list[int] = []
    real_verify = postgres_target.verify_live_target

    def record_verify(connection: Any, *args: Any, **kwargs: Any) -> None:
        verified.append(id(_dbapi(connection)))
        real_verify(connection, *args, **kwargs)

    monkeypatch.setattr(postgres_target, "verify_live_target", record_verify)

    results = _race(harnesses, approval_id, [_executor(subject=s) for s in subjects])

    # Every worker verified its own, distinct connection.
    assert len(verified) == len(subjects) == len(set(verified))

    assert [r.status for r in results].count("ready") == 1
    assert {r.status for r in results} <= {"ready", "already_prepared"}
    assert sum(r.token_issued for r in results) == 1
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_dying_after_commit_loses_the_token_and_never_gets_a_second_one(
    harness: DisposablePreparationHarness,
    make_session_factory: Callable[[], sessionmaker[Session]],
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    original = PaymentExecutionPreparationService.prepare

    def commit_then_die(self: Any, *args: Any, **kwargs: Any) -> Any:
        original(self, *args, **kwargs)  # committed; its result (and token) is lost
        raise _Crash

    with monkeypatch.context() as patched:
        patched.setattr(PaymentExecutionPreparationService, "prepare", commit_then_die)
        with pytest.raises(_Crash):
            harness.prepare(approval_id, executor=_executor())
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]

    restarted = _harness()  # a new process: its own engine and connections
    for identity in (_executor(), _executor(subject=SECOND_EXECUTOR)):
        again = restarted.prepare(approval_id, executor=identity)
        assert (again.status, again.token_issued) == ("already_prepared", False)
    inspected = _worker(make_session_factory()).inspect(approval_id, executor=_executor())
    assert (inspected.category, inspected.preparation_exists) == ("already_prepared", True)
    assert inspected.operator_intervention_required is True
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_failure_before_commit_rolls_back_and_is_safely_retryable(
    harness: DisposablePreparationHarness,
    worker: ExecutionWorker,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)

    def failing(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    with monkeypatch.context() as patched:
        patched.setattr(PostgresExecutionEvidenceRepository, "record_attempt_within", failing)
        failed = harness.prepare(approval_id, executor=_executor())
    assert (failed.status, failed.token_issued) == ("storage_unavailable", False)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]

    # Read-only inspection shows nothing was committed, so preparing again is safe and
    # happens exactly once.
    assert worker.inspect(approval_id, executor=_executor()).category == "eligible"
    assert harness.prepare(approval_id, executor=_executor()).status == "ready"
    assert harness.prepare(approval_id, executor=_executor()).token_issued is False
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_database_outage_fails_closed() -> None:
    def unavailable(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    outcome = _worker(unavailable).inspect(str(uuid4()), executor=_executor())  # type: ignore[arg-type]

    assert outcome.category == "storage_unavailable"
    assert outcome.preparation_exists is None
    assert outcome.operator_intervention_required is True
    _never_dispatched(outcome)


def test_outcomes_are_not_execution_authority(
    worker: ExecutionWorker,
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    approval_id = _approved(session_factory)
    inspected = worker.inspect(approval_id, executor=_executor())
    prepared = harness.prepare(approval_id, executor=_executor())
    other = _approved(session_factory)

    # Replaying an earlier outcome or record proves nothing.
    for replayed in (inspected, prepared, prepared.preparation):
        assert worker.inspect(other, executor=replayed).category == "not_authorized"
        assert harness.prepare(other, executor=replayed).token_issued is False
    assert _rows(engine, other) == [0, 0, 0, 0, 0]
    assert not hasattr(inspected, "claim_token")


# --- Claim-token confidentiality and observability ------------------------------------------


def test_claim_token_never_reaches_the_worker_or_logs(
    worker: ExecutionWorker,
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _approved(session_factory)
    seen: list[str] = []
    original = PaymentExecutionPreparationService.prepare

    def capture(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = original(self, *args, **kwargs)
        if result.claim_token:
            seen.append(result.claim_token)
        return result

    monkeypatch.setattr(PaymentExecutionPreparationService, "prepare", capture)
    with caplog.at_level(logging.DEBUG):
        prepared = harness.prepare(approval_id, executor=_executor())
        inspected = worker.inspect(approval_id, executor=_executor())

    assert prepared.token_issued and len(seen) == 1
    token = seen[0]
    for rendered in (repr(prepared), str(dataclasses.asdict(inspected)), repr(inspected)):
        assert token not in rendered
    assert token not in caplog.text


def test_inspection_is_logged_with_allowed_fields_only(
    worker: ExecutionWorker,
    harness: DisposablePreparationHarness,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    approval_id = _approved(session_factory)
    assert harness.prepare(approval_id, executor=_executor()).status == "ready"
    with caplog.at_level(logging.INFO, logger="app.payments.execution_worker"):
        worker.inspect(approval_id, executor=_executor(), correlation_id="c-9")

    [record] = [r for r in caplog.records if getattr(r, "event_type", "") == "execution_worker"]
    assert record.approval_id == approval_id  # type: ignore[attr-defined]
    assert record.correlation_id == "c-9"  # type: ignore[attr-defined]
    assert record.outcome == "already_prepared"  # type: ignore[attr-defined]
    assert record.preparation_exists is True  # type: ignore[attr-defined]
    assert record.operator_intervention_required is True  # type: ignore[attr-defined]
    assert "254700000035" not in caplog.text and EXECUTOR not in caplog.text


def test_production_gate_is_unchanged() -> None:
    issues = collect_config_issues(Settings(app_env="production"))

    assert APPROVAL_PERSISTENCE_ISSUE in {issue.setting for issue in issues}
