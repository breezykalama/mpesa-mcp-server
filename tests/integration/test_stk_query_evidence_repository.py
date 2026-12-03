"""PostgreSQL tests for durable STK Push Query evidence (Slice E2.3a, migration 0011).

``record_stk_query_evidence`` appends an STK query outcome to the execution attempt it
was made for, after re-checking under the attempt row lock that the query targeted the
attempt's own owner-recorded ``CheckoutRequestID``. These tests cover attribution,
independent retrieval, refusal of mismatched targets, idempotency and concurrency,
append-only database guards, rollback and database failure. Fixtures live in
``tests/integration/conftest.py``; tests skip unless ``MPESA_TEST_POSTGRES_URL`` points
at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.config import get_settings
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments import execution_evidence
from app.payments.execution_claims import ClaimOutcome, PostgresExecutionClaimRepository
from app.payments.execution_evidence import (
    ConflictingEvidenceError,
    EvidenceOutcome,
    ExecutionAttemptNotFoundError,
    ExecutionAttemptRecord,
    InvalidEvidenceError,
    PostgresExecutionEvidenceRepository,
    QueryTargetMismatchError,
    StkQueryEvidence,
    assess_attempt,
)
from app.payments.provider_verification import (
    AttemptCorrelationContext,
    ProviderIdentity,
    correlate_observation,
    observation_from_evidence,
)
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, verified_human
from tests.integration.postgres_support import alembic_config, create_owned_approval

PREVIOUS_REVISION = "0010_payment_execution_evidence"
CHECK_VIOLATION = "23514"
RESTRICT_VIOLATION = "23001"
PAYLOAD: dict[str, Any] = {
    "phone_number": "254700000000",
    "amount": 75_000,
    "account_reference": "INV-E23A",
    "description": "Supplier settlement",
    "idempotency_key": "idem-e23a",
}
DIAGNOSTICS: dict[str, Any] = {
    "transport": "completed",
    "request_acceptance": "accepted",
    "provider_result": "reported_failure",
    "reasons": [],
    "response": {"ResponseCode": "0", "ResultCode": "1032"},
}


@pytest.fixture
def repositories(
    session_factory: sessionmaker[Session],
) -> tuple[
    PostgresApprovalRepository,
    PostgresExecutionClaimRepository,
    PostgresExecutionEvidenceRepository,
]:
    return (
        PostgresApprovalRepository(
            session_factory, trusted_reviewer_issuers=frozenset({VERIFIED_TEST_ISSUER})
        ),
        PostgresExecutionClaimRepository(session_factory, worker_id="worker-e23a"),
        PostgresExecutionEvidenceRepository(session_factory),
    )


@pytest.fixture
def make_evidence(postgres_url: str) -> Iterator[Callable[[], PostgresExecutionEvidenceRepository]]:
    engines: list[Engine] = []

    def factory() -> PostgresExecutionEvidenceRepository:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return PostgresExecutionEvidenceRepository(
            sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False)
        )

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _initiated(
    repositories: tuple[Any, Any, Any], checkout: str | None = None
) -> tuple[ClaimOutcome, ExecutionAttemptRecord, str]:
    """An approved, claimed, submitted attempt with an owner-recorded initiation response."""

    approvals, claims, evidence = repositories
    checkout = checkout or f"ws_CO_{uuid4().hex[:16]}"
    with approvals._session_factory() as session:  # noqa: SLF001 - database clock
        now = session.execute(text("SELECT clock_timestamp()")).scalar_one()
    record = create_owned_approval(
        approvals,
        action="initiate_stk_push",
        payload=PAYLOAD,
        reason="High-value payment requires approval",
        created_at=now - timedelta(hours=1),
        expires_at=now + timedelta(minutes=30),
        required_reviewers=1,
        policy_version="approval-policy/v1",
        policy_snapshot={"required_reviewers": 1},
    )
    approval_id = record.approval.approval_id
    approvals.record_decision(
        approval_id, reviewer=verified_human(f"approver-{uuid4()}"), decision="approve"
    )
    claim = claims.claim_execution(approval_id)
    owner = claim.claim_token
    attempt = evidence.record_attempt(claim.claim.claim_id, claim_token=owner)
    evidence.record_submission_started(attempt.attempt_id, claim_token=owner)
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_initiation_response",
        observation_key="initiation",
        result_code="0",
        checkout_request_id=checkout,
        merchant_request_id=f"mr-{checkout}",
        provider_transaction_id=checkout,
        claim_token=owner,
    )
    return claim, attempt, checkout


def _observed(checkout: str, code: str = "1032") -> StkQueryEvidence:
    return StkQueryEvidence(
        evidence_type="provider_response_observed",
        diagnostics=DIAGNOSTICS,
        result_code=code,
        result_description="Request cancelled by user",
        checkout_request_id=checkout,
        merchant_request_id=f"mr-{checkout}",
    )


def _unresolved(**diagnostics: Any) -> StkQueryEvidence:
    return StkQueryEvidence(
        evidence_type="provider_query_unresolved",
        diagnostics={"transport": "timeout", "reasons": ["transport_timeout"], **diagnostics},
    )


def _rows(engine: Engine, attempt_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT * FROM payment_execution_evidence WHERE attempt_id = :a"
                    " ORDER BY sequence"
                ),
                {"a": attempt_id},
            ).mappings()
        ]


def _protected(engine: Engine, approval_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            tuple(tuple(row) for row in connection.execute(text(query), {"id": approval_id}))
            for query in (
                "SELECT * FROM approval_requests WHERE approval_id = :id",
                "SELECT * FROM approval_decisions WHERE approval_id = :id ORDER BY decision_id",
                "SELECT * FROM payment_execution_claims WHERE approval_id = :id",
                "SELECT * FROM payment_execution_attempts WHERE approval_id = :id",
            )
        )


# --- Attribution and retrieval -------------------------------------------------------------


def test_correlated_query_result_is_persisted_and_retrievable(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    postgres_url: str,
) -> None:
    _, _, evidence = repositories
    claim, attempt, checkout = _initiated(repositories)
    before = _protected(engine, claim.claim.approval_id)

    outcome = evidence.record_stk_query_evidence(
        attempt.attempt_id,
        query_key="query-1",
        requested_checkout_request_id=checkout,
        evidence=_observed(checkout),
    )

    record = outcome.evidence
    assert outcome.created is True
    assert (record.evidence_type, record.evidence_source) == (
        "provider_response_observed",
        "provider_stk_push_query",
    )
    assert record.verification_level == "unverified"
    assert (record.result_code, record.checkout_request_id) == ("1032", checkout)
    assert record.provider_transaction_id is None  # never a settlement identifier
    assert record.provider_diagnostics == DIAGNOSTICS
    assert record.observation_key == "provider_stk_push_query:query-1"
    assert _protected(engine, claim.claim.approval_id) == before

    fresh_engine = create_engine(postgres_url)
    try:
        fresh = PostgresExecutionEvidenceRepository(sessionmaker(bind=fresh_engine))
        stored = fresh.list_evidence(claim.claim.claim_id)
        assert stored[-1] == record
        context = AttemptCorrelationContext.from_records(attempt, stored)
        observation = observation_from_evidence(stored[-1], identity=ProviderIdentity())
        assert observation.source == "provider_stk_push_query"
        correlation = correlate_observation(observation, [context])
        assert correlation.status == "correlated"
        assert correlation.eligibility.eligible is False
        assert correlation.completion_established is False
    finally:
        fresh_engine.dispose()


def test_unresolved_query_outcome_is_persisted_without_identifiers(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    claim, attempt, checkout = _initiated(repositories)
    stage_before = evidence.assess(claim.claim.claim_id)

    outcome = evidence.record_stk_query_evidence(
        attempt.attempt_id,
        query_key="query-timeout",
        requested_checkout_request_id=checkout,
        evidence=_unresolved(),
    )

    record = outcome.evidence
    assert record.evidence_type == "provider_query_unresolved"
    assert record.evidence_source == "provider_stk_push_query"
    assert (record.result_code, record.checkout_request_id, record.merchant_request_id) == (
        None,
        None,
        None,
    )
    assert record.provider_diagnostics == {"transport": "timeout", "reasons": ["transport_timeout"]}
    # An unresolved query is not a provider observation: the assessment is unchanged.
    assert evidence.assess(claim.claim.claim_id) == stage_before
    assert stage_before.confirmed is False
    with pytest.raises(ValueError, match="Only provider observations"):
        observation_from_evidence(record, identity=ProviderIdentity())


# --- Target and identity validation --------------------------------------------------------


def test_query_for_another_payment_is_never_attached(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    _, attempt_a, checkout_a = _initiated(repositories)
    _, attempt_b, checkout_b = _initiated(repositories)
    before_a, before_b = _rows(engine, attempt_a.attempt_id), _rows(engine, attempt_b.attempt_id)

    for requested, payload in (
        (checkout_b, _observed(checkout_b)),
        (checkout_b, _unresolved()),
        ("ws_CO_unknown", _unresolved()),
    ):
        with pytest.raises(QueryTargetMismatchError):
            evidence.record_stk_query_evidence(
                attempt_a.attempt_id,
                query_key=f"q-{uuid4()}",
                requested_checkout_request_id=requested,
                evidence=payload,
            )

    assert _rows(engine, attempt_a.attempt_id) == before_a
    assert _rows(engine, attempt_b.attempt_id) == before_b
    del checkout_a


def test_attempt_without_or_with_conflicting_initiation_ids_refuses_query_evidence(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    approvals, claims, evidence = repositories
    claim, attempt, checkout = _initiated(repositories)
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_initiation_response",
        observation_key="initiation-second",
        result_code="0",
        checkout_request_id="ws_CO_second",
        provider_transaction_id="ws_CO_second",
        claim_token=claim.claim_token,
    )
    before = _rows(engine, attempt.attempt_id)

    for requested in (checkout, "ws_CO_second"):
        with pytest.raises(QueryTargetMismatchError):
            evidence.record_stk_query_evidence(
                attempt.attempt_id,
                query_key=f"q-{uuid4()}",
                requested_checkout_request_id=requested,
                evidence=_unresolved(),
            )
    assert _rows(engine, attempt.attempt_id) == before
    del approvals, claims


@pytest.mark.parametrize(
    "bad",
    [
        StkQueryEvidence(evidence_type="provider_response_observed", diagnostics=DIAGNOSTICS),
        StkQueryEvidence(
            evidence_type="provider_query_unresolved",
            diagnostics=DIAGNOSTICS,
            checkout_request_id="ws_CO_x",
        ),
        StkQueryEvidence(
            evidence_type="provider_query_unresolved", diagnostics=DIAGNOSTICS, result_code="0"
        ),
        StkQueryEvidence(evidence_type="provider_query_unresolved", diagnostics=[]),  # type: ignore[arg-type]
        StkQueryEvidence(
            evidence_type="provider_query_unresolved", diagnostics={"v": float("nan")}
        ),
        StkQueryEvidence(evidence_type="provider_query_unresolved", diagnostics={"v": "a\x00b"}),
        StkQueryEvidence(evidence_type="submission_started", diagnostics=DIAGNOSTICS),  # type: ignore[arg-type]
    ],
    ids=[
        "observed-without-code",
        "unresolved-with-checkout",
        "unresolved-with-code",
        "diagnostics-not-object",
        "diagnostics-nan",
        "diagnostics-nul",
        "wrong-type",
    ],
)
def test_invalid_query_evidence_is_refused(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    bad: StkQueryEvidence,
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)
    before = _rows(engine, attempt.attempt_id)

    with pytest.raises(InvalidEvidenceError):
        evidence.record_stk_query_evidence(
            attempt.attempt_id,
            query_key="q-bad",
            requested_checkout_request_id=checkout,
            evidence=bad,
        )
    assert _rows(engine, attempt.attempt_id) == before


def test_observed_result_must_carry_the_queried_identifier(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)

    with pytest.raises(InvalidEvidenceError):
        evidence.record_stk_query_evidence(
            attempt.attempt_id,
            query_key="q-mismatch",
            requested_checkout_request_id=checkout,
            evidence=_observed("ws_CO_other"),
        )


def test_generic_observation_path_cannot_write_stk_query_evidence(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)

    with pytest.raises(InvalidEvidenceError):
        evidence.record_provider_observation(
            attempt.attempt_id,
            source="provider_stk_push_query",
            observation_key="forged",
            result_code="0",
            checkout_request_id=checkout,
        )


def test_unknown_attempt_is_refused(repositories: tuple[Any, Any, Any]) -> None:
    _, _, evidence = repositories

    with pytest.raises(ExecutionAttemptNotFoundError):
        evidence.record_stk_query_evidence(
            str(uuid4()),
            query_key="q",
            requested_checkout_request_id="ws_CO_x",
            evidence=_unresolved(),
        )


# --- Duplicates, concurrency, append-only --------------------------------------------------


def test_duplicate_query_keys_are_idempotent_or_conflict(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)
    record = partial(
        evidence.record_stk_query_evidence,
        attempt.attempt_id,
        requested_checkout_request_id=checkout,
    )

    first = record(query_key="q-dup", evidence=_observed(checkout))
    again = record(query_key="q-dup", evidence=_observed(checkout))
    with pytest.raises(ConflictingEvidenceError):
        record(query_key="q-dup", evidence=_observed(checkout, code="0"))
    with pytest.raises(ConflictingEvidenceError):
        record(query_key="q-dup", evidence=_unresolved())

    assert first.created is True and again.created is False
    assert again.evidence == first.evidence
    stk_rows = [
        r
        for r in _rows(engine, attempt.attempt_id)
        if r["evidence_source"] == "provider_stk_push_query"
    ]
    assert len(stk_rows) == 1


def test_concurrent_query_recording_is_serialized(
    repositories: tuple[Any, Any, Any],
    make_evidence: Callable[[], PostgresExecutionEvidenceRepository],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)
    workers = [make_evidence() for _ in range(10)]
    results: list[Any] = [None] * len(workers)
    barrier = threading.Barrier(len(workers))

    def run(index: int) -> None:
        barrier.wait()
        key = "q-same" if index < 5 else f"q-{index}"
        try:
            results[index] = workers[index].record_stk_query_evidence(
                attempt.attempt_id,
                query_key=key,
                requested_checkout_request_id=checkout,
                evidence=_observed(checkout),
            )
        except BaseException as exc:  # noqa: BLE001 - collected for assertions
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(workers))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert all(isinstance(r, EvidenceOutcome) for r in results), results
    assert sum(r.created for r in results[:5]) == 1
    assert all(r.created for r in results[5:])
    rows = _rows(engine, attempt.attempt_id)
    assert [r["sequence"] for r in rows] == list(range(1, len(rows) + 1))
    assert sum(r["evidence_source"] == "provider_stk_push_query" for r in rows) == 6


def _assert_rejected(sqlstate: str, engine: Engine, statement: str, **params: Any) -> None:
    with pytest.raises(IntegrityError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate


RAW_INSERT = (
    "INSERT INTO payment_execution_evidence (evidence_id, attempt_id, claim_id, approval_id,"
    " payload_hash, sequence, evidence_type, evidence_source, verification_level,"
    " observation_key, evidence_hash, result_code, checkout_request_id,"
    " provider_transaction_id, provider_diagnostics)"
    " SELECT :id, attempt_id, claim_id, approval_id, payload_hash, 90, :type, :source,"
    " 'unverified', :key, :hash, :code, :checkout, :settlement, CAST(:diag AS jsonb)"
    " FROM payment_execution_attempts WHERE attempt_id = :attempt"
)


def test_database_guards_stk_query_evidence(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)
    stored = evidence.record_stk_query_evidence(
        attempt.attempt_id,
        query_key="q-guard",
        requested_checkout_request_id=checkout,
        evidence=_observed(checkout),
    ).evidence

    base = {
        "attempt": attempt.attempt_id,
        "type": "provider_response_observed",
        "source": "provider_stk_push_query",
        "hash": "d" * 64,
        "code": "0",
        "checkout": checkout,
        "settlement": None,
        "diag": '{"transport": "completed"}',
    }
    for overrides in (
        {"settlement": "RCPT1"},  # STK query never carries a receipt
        {"diag": None},  # STK query rows require diagnostics
        {"diag": "[1, 2]"},  # diagnostics must be an object
        {"checkout": None},  # a correlated query result must carry the identifier
        {"type": "provider_query_unresolved"},  # unresolved rows carry no code or identifiers
        {"source": "provider_callback"},  # diagnostics only on STK query rows
    ):
        params = {**base, **overrides, "id": str(uuid4()), "key": f"raw-{uuid4()}"}
        _assert_rejected(CHECK_VIOLATION, engine, RAW_INSERT, **params)

    for statement in (
        "UPDATE payment_execution_evidence SET provider_diagnostics = '{}' WHERE evidence_id = :id",
        "UPDATE payment_execution_evidence SET result_code = '0' WHERE evidence_id = :id",
        "DELETE FROM payment_execution_evidence WHERE evidence_id = :id",
    ):
        _assert_rejected(RESTRICT_VIOLATION, engine, statement, id=stored.evidence_id)


# --- Conflicts remain visible ---------------------------------------------------------------


def test_conflicting_callback_and_query_results_remain_visible(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    claim, attempt, checkout = _initiated(repositories)
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_callback",
        observation_key="callback-1",
        result_code="0",
        checkout_request_id=checkout,
        provider_transaction_id="RCPTE23A",
    )
    evidence.record_stk_query_evidence(
        attempt.attempt_id,
        query_key="q-conflict",
        requested_checkout_request_id=checkout,
        evidence=_observed(checkout, code="1032"),
    )

    rows = evidence.list_evidence(claim.claim.claim_id)
    sources = {(r.evidence_source, r.result_code) for r in rows if r.result_code}
    assert {("provider_callback", "0"), ("provider_stk_push_query", "1032")} <= sources
    assessment = assess_attempt(attempt_recorded=True, evidence=rows)
    assert assessment.stage == "conflicting_evidence"
    assert assessment.confirmed is False and assessment.resubmission_safe is False


# --- Rollback and failure ------------------------------------------------------------------


def test_failure_after_insert_leaves_no_query_evidence(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)
    before = _rows(engine, attempt.attempt_id)

    def fail(_model: object) -> Any:
        raise RuntimeError("simulated failure after flush")

    with monkeypatch.context() as patch:
        patch.setattr(execution_evidence, "_to_evidence_record", fail)
        with pytest.raises(RuntimeError, match="simulated failure"):
            evidence.record_stk_query_evidence(
                attempt.attempt_id,
                query_key="q-rollback",
                requested_checkout_request_id=checkout,
                evidence=_observed(checkout),
            )
    assert _rows(engine, attempt.attempt_id) == before


def test_unreachable_database_fails_closed() -> None:
    unreachable = create_engine(
        "postgresql+psycopg://nobody:nobody@127.0.0.1:1/unreachable_test",
        connect_args={"connect_timeout": 2},
    )
    try:
        repository = PostgresExecutionEvidenceRepository(sessionmaker(bind=unreachable))
        with pytest.raises(InfrastructureUnavailableError):
            repository.record_stk_query_evidence(
                str(uuid4()),
                query_key="q",
                requested_checkout_request_id="ws_CO_x",
                evidence=_unresolved(),
            )
    finally:
        unreachable.dispose()


# --- Migration ------------------------------------------------------------------------------


def test_migration_round_trip_keeps_append_only_query_rows(
    repositories: tuple[Any, Any, Any],
    postgres_url: str,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, evidence = repositories
    _, attempt, checkout = _initiated(repositories)
    evidence.record_stk_query_evidence(
        attempt.attempt_id,
        query_key="q-migration",
        requested_checkout_request_id=checkout,
        evidence=_observed(checkout),
    )
    rows_before = len(_rows(engine, attempt.attempt_id))
    config = alembic_config(postgres_url, monkeypatch)
    try:
        command.downgrade(config, PREVIOUS_REVISION)
        columns = {c["name"] for c in inspect(engine).get_columns("payment_execution_evidence")}
        assert "provider_diagnostics" not in columns
        assert len(_rows(engine, attempt.attempt_id)) == rows_before  # nothing deleted
    finally:
        command.upgrade(config, "head")
        get_settings.cache_clear()

    columns = {c["name"] for c in inspect(engine).get_columns("payment_execution_evidence")}
    assert "provider_diagnostics" in columns
    assert len(_rows(engine, attempt.attempt_id)) == rows_before
    # New rows are fully enforced again after the round trip.
    evidence.record_stk_query_evidence(
        attempt.attempt_id,
        query_key="q-after",
        requested_checkout_request_id=checkout,
        evidence=_unresolved(),
    )


def test_sqlite_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'stk-query.sqlite'}"
    config = alembic_config(database_url, monkeypatch)
    sqlite_engine = create_engine(database_url)
    try:
        command.upgrade(config, "head")
        columns = {
            c["name"] for c in inspect(sqlite_engine).get_columns("payment_execution_evidence")
        }
        assert "provider_diagnostics" in columns
        command.downgrade(config, PREVIOUS_REVISION)
        columns = {
            c["name"] for c in inspect(sqlite_engine).get_columns("payment_execution_evidence")
        }
        assert "provider_diagnostics" not in columns
    finally:
        sqlite_engine.dispose()
        get_settings.cache_clear()


def test_populated_sqlite_migration_round_trip_keeps_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database_url = f"sqlite+pysqlite:///{tmp_path / 'stk-query-populated.sqlite'}"
    config = alembic_config(database_url, monkeypatch)
    sqlite_engine = create_engine(database_url)
    columns = (
        "evidence_id, attempt_id, claim_id, approval_id, payload_hash, sequence,"
        " evidence_type, evidence_source, verification_level, observation_key, evidence_hash,"
        " result_code, checkout_request_id, provider_diagnostics"
    )
    rows = [
        (
            "e-1",
            1,
            "submission_started",
            "execution_worker",
            "submission_started",
            None,
            None,
            None,
        ),
        (
            "e-2",
            2,
            "provider_response_observed",
            "provider_stk_push_query",
            "q-1",
            "1032",
            "ws_CO_sqlite",
            '{"transport": "completed"}',
        ),
        (
            "e-3",
            3,
            "provider_query_unresolved",
            "provider_stk_push_query",
            "q-2",
            None,
            None,
            '{"transport": "timeout"}',
        ),
    ]
    try:
        command.upgrade(config, "head")
        with sqlite_engine.begin() as connection:
            for evidence_id, sequence, kind, source, key, code, checkout, diagnostics in rows:
                connection.execute(
                    text(
                        f"INSERT INTO payment_execution_evidence ({columns}) VALUES (:id, 'a-1',"
                        " 'c-1', 'p-1', :hash, :seq, :kind, :source, 'unverified', :key,"
                        " :hash, :code, :checkout, :diag)"
                    ),
                    {
                        "id": evidence_id,
                        "hash": "e" * 64,
                        "seq": sequence,
                        "kind": kind,
                        "source": source,
                        "key": key,
                        "code": code,
                        "checkout": checkout,
                        "diag": diagnostics,
                    },
                )

        def stored() -> list[tuple[Any, ...]]:
            with sqlite_engine.connect() as connection:
                return [
                    tuple(row)
                    for row in connection.execute(
                        text(
                            "SELECT evidence_id, evidence_type, evidence_source, result_code,"
                            " checkout_request_id FROM payment_execution_evidence"
                            " ORDER BY sequence"
                        )
                    )
                ]

        before = stored()
        command.downgrade(config, PREVIOUS_REVISION)
        assert stored() == before  # no evidence deleted or rewritten
        columns_after = {
            c["name"] for c in inspect(sqlite_engine).get_columns("payment_execution_evidence")
        }
        assert "provider_diagnostics" not in columns_after  # this column's data is lost

        command.upgrade(config, "head")
        assert stored() == before
        columns_after = {
            c["name"] for c in inspect(sqlite_engine).get_columns("payment_execution_evidence")
        }
        assert "provider_diagnostics" in columns_after
    finally:
        sqlite_engine.dispose()
        get_settings.cache_clear()
