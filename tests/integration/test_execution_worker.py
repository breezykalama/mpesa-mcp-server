"""PostgreSQL tests for the non-dispatching execution worker (E3.4b.1).

The worker authenticates as the execution service and coordinates E3.4a preparation in a
dry run: *simulation* performs real preparation, but only on a development deployment
and only against test data here. *Inspection* is read-only and works anywhere. Nothing
ever calls controlled submission or a provider.
"""

from __future__ import annotations

import ast
import dataclasses
import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.durable_decisions import DurableApprovalDecisionService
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
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, application_principal, verified_human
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
DEVELOPMENT = Settings(app_env="development", daraja_mode="mock")
EXECUTION_TABLES = (
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_preparations",
    "payment_dispatch_operations",
    "payment_execution_evidence",
)


class _Crash(BaseException):
    """Simulates the worker process dying (not an ordinary, catchable error)."""


@pytest.fixture(autouse=True)
def no_dispatch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        calls.append("dispatch")
        raise AssertionError("the dry-run worker must never dispatch")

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
    settings: Settings = DEVELOPMENT,
) -> ExecutionWorker:
    return ExecutionWorker(
        session_factory,
        execution_authenticator=authenticator,
        trusted_reviewer_issuers=TRUSTED,
        settings=settings,
    )


@pytest.fixture
def worker(session_factory: sessionmaker[Session]) -> ExecutionWorker:
    return _worker(session_factory)


@pytest.fixture
def make_worker(postgres_url: str) -> Iterator[Callable[..., ExecutionWorker]]:
    """Workers on independent engines (separate processes' connection pools)."""

    engines: list[Engine] = []

    def factory(**kwargs: Any) -> ExecutionWorker:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return _worker(
            sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False),
            **kwargs,
        )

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
        DurableApprovalDecisionService(
            PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
        ).approve(admitted.approval_id, reviewer=verified_human("bob"))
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


# --- Simulation: authenticated preparation, then stop --------------------------------------


def test_simulation_prepares_then_stops_without_dispatch(
    worker: ExecutionWorker,
    session_factory: sessionmaker[Session],
    engine: Engine,
    no_dispatch: list[str],
) -> None:
    approval_id = _approved(session_factory)

    outcome = worker.simulate_preparation(approval_id, executor=_executor(), correlation_id="c-1")

    assert (outcome.mode, outcome.category, outcome.status) == ("simulation", "prepared", "ready")
    assert (outcome.approval_id, outcome.correlation_id) == (approval_id, "c-1")
    assert outcome.preparation_exists is True
    # The dry run discards the one-time claim token, so this preparation can never be
    # submitted automatically: an operator must handle it.
    assert outcome.operator_intervention_required is True
    _never_dispatched(outcome)
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]
    assert no_dispatch == []


def test_simulation_is_refused_outside_a_development_deployment(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    approval_id = _approved(session_factory)
    for settings in (
        Settings(app_env="production", daraja_mode="mock"),
        Settings(app_env="staging", daraja_mode="sandbox"),
        Settings(
            app_env="development",
            daraja_mode="production",
            daraja_production_consumer_key="k",
            daraja_production_consumer_secret="s",
            daraja_production_passkey="p",
            daraja_production_shortcode="1",
            daraja_production_callback_url="https://callbacks.example.test/stk",
        ),
    ):
        outcome = _worker(session_factory, settings=settings).simulate_preparation(
            approval_id, executor=_executor()
        )
        assert outcome.category == "simulation_refused", settings
        assert outcome.preparation_exists is None
        _never_dispatched(outcome)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_simulation_refusal_touches_no_storage(session_factory: sessionmaker[Session]) -> None:
    def no_session(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("a refused simulation must not open a session")

    production = _worker(
        no_session,  # type: ignore[arg-type]
        settings=Settings(app_env="production", daraja_mode="mock"),
    )

    outcome = production.simulate_preparation(str(uuid4()), executor=_executor())

    assert outcome.category == "simulation_refused"


# --- Operational inspection: read-only -----------------------------------------------------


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


def test_inspection_works_in_production_without_writing(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    approval_id = _approved(session_factory)
    production = _worker(
        session_factory, settings=Settings(app_env="production", daraja_mode="mock")
    )

    assert production.inspect(approval_id, executor=_executor()).category == "eligible"
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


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
    worker: ExecutionWorker, session_factory: sessionmaker[Session]
) -> None:
    approval_id = _approved(session_factory)
    assert worker.simulate_preparation(approval_id, executor=_executor()).category == "prepared"

    outcome = worker.inspect(approval_id, executor=_executor())

    assert (outcome.category, outcome.status) == ("already_prepared", "already_prepared")
    assert outcome.preparation_exists is True
    assert outcome.operator_intervention_required is True


# --- Execution identity --------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["inspect", "simulate_preparation"])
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
    session_factory: sessionmaker[Session],
    engine: Engine,
    mode: str,
    executor: Callable[[], Any],
) -> None:
    approval_id = _approved(session_factory)

    outcome = getattr(_worker(session_factory), mode)(approval_id, executor=executor())

    assert outcome.category == "not_authorized"
    _never_dispatched(outcome)
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_unconfigured_execution_authority_is_unavailable(
    session_factory: sessionmaker[Session],
) -> None:
    approval_id = _approved(session_factory)
    for authenticator in (None, make_execution_authenticator(execution_allowed_subjects="")):
        unavailable = _worker(session_factory, authenticator=authenticator)
        for mode in ("inspect", "simulate_preparation"):
            outcome = getattr(unavailable, mode)(approval_id, executor=_executor())
            assert outcome.category == "execution_unavailable"


def test_identity_expired_before_the_operation_is_refused(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    now = [datetime.now(UTC).timestamp()]
    authenticator = make_execution_authenticator(clock=lambda: now[0])
    identity = _executor(authenticator)
    approval_id = _approved(session_factory)
    now[0] = identity.expires_at

    outcome = _worker(session_factory, authenticator=authenticator).simulate_preparation(
        approval_id, executor=identity
    )

    assert outcome.category == "not_authorized"
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]


def test_identity_expiring_between_check_and_preparation_is_refused(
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

    outcome = _worker(session_factory, authenticator=authenticator).simulate_preparation(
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


# --- Concurrency, crash and restart ----------------------------------------------------------


def _race(workers: list[ExecutionWorker], approval_id: str, identities: list[Any]) -> list[Any]:
    barrier = threading.Barrier(len(workers))
    results: list[Any] = [None] * len(workers)

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = workers[index].simulate_preparation(
                approval_id, executor=identities[index]
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(workers))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(isinstance(result, WorkerOutcome) for result in results), results
    return results


@pytest.mark.parametrize(
    "subjects",
    [(EXECUTOR,) * 6, (EXECUTOR, SECOND_EXECUTOR) * 3],
    ids=["shared-identity", "two-identities"],
)
def test_concurrent_workers_produce_one_preparation(
    make_worker: Callable[..., ExecutionWorker],
    session_factory: sessionmaker[Session],
    engine: Engine,
    subjects: tuple[str, ...],
) -> None:
    approval_id = _approved(session_factory)
    workers = [make_worker() for _ in subjects]

    results = _race(workers, approval_id, [_executor(subject=s) for s in subjects])

    assert [r.category for r in results].count("prepared") == 1
    assert {r.category for r in results} <= {"prepared", "already_prepared"}
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_worker_dying_after_commit_never_gets_a_second_token(
    worker: ExecutionWorker,
    make_worker: Callable[..., ExecutionWorker],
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
            worker.simulate_preparation(approval_id, executor=_executor())
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]

    restarted = make_worker()
    for identity in (_executor(), _executor(subject=SECOND_EXECUTOR)):
        again = restarted.simulate_preparation(approval_id, executor=identity)
        assert (again.category, again.preparation_exists) == ("already_prepared", True)
        assert again.operator_intervention_required is True
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_failure_before_commit_rolls_back_and_is_safely_retryable(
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
        outcome = worker.simulate_preparation(approval_id, executor=_executor())
    # The worker cannot tell a pre-commit failure from a commit-time one, so it never
    # retries on its own; it reports an unknown state for an operator to inspect.
    assert (outcome.category, outcome.preparation_exists) == ("storage_unavailable", None)
    assert outcome.operator_intervention_required is True
    assert _rows(engine, approval_id) == [0, 0, 0, 0, 0]

    # Inspection shows nothing was committed, so preparing again is safe and happens once.
    assert worker.inspect(approval_id, executor=_executor()).category == "eligible"
    assert worker.simulate_preparation(approval_id, executor=_executor()).category == "prepared"
    assert _rows(engine, approval_id) == [1, 1, 1, 0, 0]


def test_database_outage_fails_closed() -> None:
    def unavailable(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    broken = _worker(unavailable)  # type: ignore[arg-type]
    for mode in ("inspect", "simulate_preparation"):
        outcome = getattr(broken, mode)(str(uuid4()), executor=_executor())
        assert outcome.category == "storage_unavailable"
        assert outcome.preparation_exists is None
        _never_dispatched(outcome)


def test_outcomes_are_not_execution_authority(
    worker: ExecutionWorker, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    approval_id = _approved(session_factory)
    first = worker.simulate_preparation(approval_id, executor=_executor())
    other = _approved(session_factory)

    # Replaying an earlier outcome (or a preparation record) proves nothing.
    replayed = worker.simulate_preparation(other, executor=first)
    assert replayed.category == "not_authorized"
    assert _rows(engine, other) == [0, 0, 0, 0, 0]
    assert not hasattr(first, "claim_token")


# --- Claim-token confidentiality and observability ------------------------------------------


def test_claim_token_never_leaves_the_worker(
    worker: ExecutionWorker,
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
        outcome = worker.simulate_preparation(approval_id, executor=_executor())

    assert outcome.category == "prepared" and len(seen) == 1
    token = seen[0]
    assert token not in repr(outcome) and token not in str(outcome)
    assert token not in caplog.text
    assert token not in str(dataclasses.asdict(outcome))
    record = worker.inspect(approval_id, executor=_executor())
    assert token not in repr(record)


def test_outcome_is_logged_with_allowed_fields_only(
    worker: ExecutionWorker,
    session_factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    approval_id = _approved(session_factory)
    with caplog.at_level(logging.INFO, logger="app.payments.execution_worker"):
        worker.simulate_preparation(approval_id, executor=_executor(), correlation_id="c-9")

    [record] = [r for r in caplog.records if getattr(r, "event_type", "") == "execution_worker"]
    assert record.approval_id == approval_id  # type: ignore[attr-defined]
    assert record.correlation_id == "c-9"  # type: ignore[attr-defined]
    assert record.outcome == "prepared"  # type: ignore[attr-defined]
    assert record.preparation_exists is True  # type: ignore[attr-defined]
    assert record.operator_intervention_required is True  # type: ignore[attr-defined]
    assert "254700000035" not in caplog.text and EXECUTOR not in caplog.text


# --- Isolation -------------------------------------------------------------------------------


def test_worker_never_imports_submission_providers_or_entry_points() -> None:
    source = Path(execution_worker.__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    forbidden_modules = (
        "app.payments.payment_submission",
        "app.payments.providers",
        "app.daraja",
        "app.services",
        "app.mcp",
        "fastapi",
        "threading",
        "sched",
        "asyncio",
        "concurrent",
        "multiprocessing",
    )
    assert not any(name.startswith(forbidden_modules) for name in imported), imported
    for call in ("initiate_payment", ".submit(", "PaymentSubmissionService"):
        assert call not in source, call


def test_production_gate_is_unchanged() -> None:
    issues = collect_config_issues(Settings(app_env="production"))

    assert APPROVAL_PERSISTENCE_ISSUE in {issue.setting for issue in issues}
