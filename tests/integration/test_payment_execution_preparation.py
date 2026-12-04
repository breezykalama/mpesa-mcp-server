"""PostgreSQL tests for non-dispatching payment execution preparation (Slice E3.1).

Preparation binds a resolved payment intent to its matching durable human approval and,
in one locked READ COMMITTED transaction, reserves the single E1 execution claim, records
the single E2.1 execution attempt and persists the ``payment_execution_preparations``
linkage. These tests prove refusals reserve nothing, mismatches never borrow another
approval, concurrent preparers get at most one execution right, failures leave no
partial state, persisted state survives a restart, and nothing reaches a payment
provider, initiates a payment, retries, or infers a financial outcome.

Fixtures live in ``tests/integration/conftest.py``; these tests skip unless
``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import ast
import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.bootstrap.container import AppContainer
from app.config import Settings
from app.config_validation import APPROVAL_PERSISTENCE_ISSUE, collect_config_issues
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.payments import execution_preparation
from app.payments.execution_claims import PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_preparation import (
    PaymentExecutionPreparationService,
    PaymentIntent,
    PreparationResult,
)
from app.payments.providers import DarajaPaymentProvider
from app.policy.tool_policy import CURRENT_MCP_TOOLS
from app.services.payment_service import PaymentService
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import TEST_ACCOUNT_SCOPE
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, verified_human
from tests.integration.postgres_support import (
    decide_owned_or_historically,
    link_verified_admission,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
OTHER_ISSUER = "https://login.example.test/other-tenant/v2.0"
WORKER = "preparation-worker-1"
RESTRICT_VIOLATION = "23001"
POLICY_SNAPSHOT: dict[str, Any] = {
    "required_reviewers": 1,
    "decision_authority": "verified_human_oidc",
    "minimum_reviewer_role": "approver",
}
PREPARATION_STATUSES_WITHOUT_RIGHT = {
    "already_prepared",
    "approval_not_found",
    "approval_integrity_failure",
    "intent_not_resolvable",
    "intent_mismatch",
    "unsupported_action",
    "approval_pending",
    "approval_rejected",
    "approval_expired",
    "quorum_not_met",
    "requester_unverified",
    "requester_self_approval",
    "claimed_outside_preparation",
    "intent_already_prepared",
    "storage_unavailable",
}


def _intent(**overrides: Any) -> PaymentIntent:
    values: dict[str, Any] = {
        "intent_key": f"idem-e31-{uuid4()}",
        "phone_number": "254700000031",
        "amount": 82_000,
        "account_reference": "INV-E31",
        "description": "Supplier settlement",
        "account_scope": TEST_ACCOUNT_SCOPE,
    }
    values.update(overrides)
    return PaymentIntent(**values)


@pytest.fixture(autouse=True)
def no_payment_provider(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail the test if preparation reaches any payment provider or execution path."""

    calls: list[str] = []

    def forbidden(name: str) -> Callable[..., Any]:
        def _call(*_args: object, **_kwargs: object) -> Any:
            calls.append(name)
            raise AssertionError(f"payment path must not be called: {name}")

        return _call

    for owner, attribute in (
        (DarajaPaymentProvider, "initiate_payment"),
        (MockDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "query_stk_push_status"),
        (PaymentService, "initiate_stk_push"),
        (PostgresExecutionEvidenceRepository, "record_submission_started"),
        (PostgresExecutionEvidenceRepository, "record_outcome_unknown"),
        (PostgresExecutionEvidenceRepository, "record_provider_observation"),
        (PostgresExecutionEvidenceRepository, "record_stk_query_evidence"),
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


@pytest.fixture
def approvals(session_factory: sessionmaker[Session]) -> PostgresApprovalRepository:
    return PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)


@pytest.fixture
def service(session_factory: sessionmaker[Session]) -> PaymentExecutionPreparationService:
    return PaymentExecutionPreparationService(
        session_factory, worker_id=WORKER, trusted_reviewer_issuers=TRUSTED
    )


@pytest.fixture
def make_service(
    postgres_url: str,
) -> Iterator[Callable[..., PaymentExecutionPreparationService]]:
    """Build services on independent engines (separate processes' connection pools)."""

    engines: list[Engine] = []

    def factory(
        worker_id: str = WORKER, trusted: frozenset[str] = TRUSTED
    ) -> PaymentExecutionPreparationService:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return PaymentExecutionPreparationService(
            sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False),
            worker_id=worker_id,
            trusted_reviewer_issuers=trusted,
        )

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _db_now(approvals: PostgresApprovalRepository) -> Any:
    with approvals._session_factory() as session:  # noqa: SLF001 - database clock
        return session.execute(text("SELECT clock_timestamp()")).scalar_one()


def _create(
    approvals: PostgresApprovalRepository,
    intent: PaymentIntent,
    *,
    payload: dict[str, Any] | None = None,
    required_reviewers: int = 1,
    expires_in: timedelta = timedelta(minutes=30),
    action: str = "initiate_stk_push",
) -> str:
    now = _db_now(approvals)
    record = approvals.create(
        action=action,
        payload=payload if payload is not None else intent.canonical_payload(),
        reason="High-value payment requires approval",
        created_at=now - timedelta(minutes=5),
        expires_at=now + expires_in,
        required_reviewers=required_reviewers,
        policy_version="approval-policy/v1",
        policy_snapshot={**POLICY_SNAPSHOT, "required_reviewers": required_reviewers},
        requested_by="mcp_agent",
        correlation_id="corr-e31",
    )
    if action == "initiate_stk_push" and payload is None:
        link_verified_admission(approvals._session_factory, record.approval.approval_id)  # noqa: SLF001
    return record.approval.approval_id


def _approve(approvals: PostgresApprovalRepository, approval_id: str, count: int = 1) -> None:
    # Ownerless requests (malformed, other actions, duplicate intents) are approved as
    # before issue #48, so preparation can still be shown to refuse them on its own.
    for _ in range(count):
        decide_owned_or_historically(approvals, approval_id, verified_human(f"approver-{uuid4()}"))


def _approved(approvals: PostgresApprovalRepository, intent: PaymentIntent, **kwargs: Any) -> str:
    approval_id = _create(approvals, intent, **kwargs)
    _approve(approvals, approval_id, kwargs.get("required_reviewers", 1))
    return approval_id


def _count(engine: Engine, table: str, approval_id: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(f"SELECT count(*) FROM {table} WHERE approval_id = :id"),  # noqa: S608
                {"id": approval_id},
            ).scalar_one()
        )


def _counts(engine: Engine, approval_id: str) -> tuple[int, int, int, int]:
    return (
        _count(engine, "payment_execution_claims", approval_id),
        _count(engine, "payment_execution_attempts", approval_id),
        _count(engine, "payment_execution_preparations", approval_id),
        _count(engine, "payment_execution_evidence", approval_id),
    )


def _approval_row(engine: Engine, approval_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        request = connection.execute(
            text("SELECT * FROM approval_requests WHERE approval_id = :id"), {"id": approval_id}
        ).one()
        decisions = connection.execute(
            text("SELECT * FROM approval_decisions WHERE approval_id = :id ORDER BY decision_id"),
            {"id": approval_id},
        ).all()
    return (tuple(request), tuple(tuple(row) for row in decisions))


def _force_approved_with_decision(
    engine: Engine, approval_id: str, *, issuer: str, **columns: Any
) -> None:
    """Mark a request approved backed only by one raw (possibly ineligible) decision."""

    values = {
        "principal_type": "human",
        "authentication_method": "oidc_jwks",
        "roles": ["viewer", "approver"],
        **columns,
    }
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO approval_decisions (decision_id, approval_id, payload_hash,"
                " decision, reviewer_issuer, reviewer_subject, reviewer_roles,"
                " authentication_method, principal_type, decided_at)"
                " SELECT :id, approval_id, payload_hash, 'approve', :issuer, :subject,"
                " CAST(:roles AS jsonb), :method, :principal, clock_timestamp()"
                " FROM approval_requests WHERE approval_id = :approval"
            ),
            {
                "id": str(uuid4()),
                "issuer": issuer,
                "subject": f"raw-{uuid4()}",
                "roles": json.dumps(values["roles"]),
                "method": values["authentication_method"],
                "principal": values["principal_type"],
                "approval": approval_id,
            },
        )
        connection.execute(
            text(
                "UPDATE approval_requests SET status = 'approved',"
                " resolved_at = clock_timestamp(), version = version + 1"
                " WHERE approval_id = :approval"
            ),
            {"approval": approval_id},
        )


def _assert_no_right(result: PreparationResult, status: str) -> None:
    assert result.status == status, result
    assert status in PREPARATION_STATUSES_WITHOUT_RIGHT
    assert result.ready is False
    assert result.claim_token is None
    assert result.dispatch_enabled is False
    assert result.payment_initiated is False
    assert result.completion_established is False


# --- Valid preparation ------------------------------------------------------------------


def test_matching_approval_is_prepared_with_one_bound_claim_and_attempt(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
    no_payment_provider: list[str],
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    before = _approval_row(engine, approval_id)

    result = service.prepare(approval_id, intent=intent, correlation_id="corr-prep")

    assert result.status == "ready" and result.ready is True
    assert isinstance(result.claim_token, str) and len(result.claim_token) >= 32
    assert result.claim_token not in repr(result)
    assert (result.dispatch_enabled, result.payment_initiated) == (False, False)
    assert result.completion_established is False
    record = result.preparation
    assert record is not None
    stored = approvals.get(approval_id)
    assert stored is not None
    assert (record.intent_key, record.approval_id) == (intent.intent_key, approval_id)
    assert record.payload_hash == stored.payload_hash == intent.payload_hash()
    assert (record.amount, record.currency, record.prepared_by) == (82_000, "KES", WORKER)

    claim = PostgresExecutionClaimRepository(
        approvals._session_factory,  # noqa: SLF001 - same database
        worker_id=WORKER,
    ).get_claim(approval_id)
    attempt = PostgresExecutionEvidenceRepository(
        approvals._session_factory  # noqa: SLF001
    ).get_attempt(record.claim_id)
    assert claim is not None and attempt is not None
    assert (claim.claim_id, claim.payload_hash, claim.status) == (
        record.claim_id,
        record.payload_hash,
        "claimed",
    )
    assert (attempt.attempt_id, attempt.claim_id, attempt.idempotency_key) == (
        record.attempt_id,
        record.claim_id,
        intent.intent_key,
    )
    assert (claim.correlation_id, attempt.correlation_id) == ("corr-prep", "corr-prep")

    # No evidence (not even submission_started), approval untouched, no provider call.
    assert _counts(engine, approval_id) == (1, 1, 1, 0)
    assert _approval_row(engine, approval_id) == before
    assert no_payment_provider == []


# --- Refusals reserve nothing -----------------------------------------------------------


def test_missing_approval_is_refused(
    service: PaymentExecutionPreparationService, engine: Engine
) -> None:
    missing = str(uuid4())
    _assert_no_right(service.prepare(missing, intent=_intent()), "approval_not_found")
    assert _counts(engine, missing) == (0, 0, 0, 0)


def test_insufficient_quorum_pending_approval_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _create(approvals, intent, required_reviewers=2)
    _approve(approvals, approval_id, 1)

    _assert_no_right(service.prepare(approval_id, intent=intent), "approval_pending")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_rejected_approval_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _create(approvals, intent)
    approvals.record_decision(approval_id, reviewer=verified_human("rejecter"), decision="reject")

    _assert_no_right(service.prepare(approval_id, intent=intent), "approval_rejected")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_expired_status_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _create(approvals, intent, expires_in=timedelta(milliseconds=200))
    time.sleep(0.4)
    assert approvals.expire_request(approval_id).expired is True

    _assert_no_right(service.prepare(approval_id, intent=intent), "approval_expired")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_approval_past_its_deadline_is_refused_even_when_approved(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent, expires_in=timedelta(milliseconds=600))
    time.sleep(0.8)

    _assert_no_right(service.prepare(approval_id, intent=intent), "approval_expired")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


@pytest.mark.parametrize(
    ("issuer", "columns"),
    [
        (OTHER_ISSUER, {}),
        (VERIFIED_TEST_ISSUER, {"principal_type": "application"}),
        (VERIFIED_TEST_ISSUER, {"authentication_method": "static_token"}),
        (VERIFIED_TEST_ISSUER, {"roles": ["viewer"]}),
    ],
    ids=["untrusted-issuer", "agent-application", "static-token", "not-approver-role"],
)
def test_unauthorized_human_or_agent_approval_does_not_count(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
    issuer: str,
    columns: dict[str, Any],
) -> None:
    intent = _intent()
    approval_id = _create(approvals, intent)
    _force_approved_with_decision(engine, approval_id, issuer=issuer, **columns)

    _assert_no_right(service.prepare(approval_id, intent=intent), "quorum_not_met")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_approvals_from_an_issuer_no_longer_trusted_do_not_count(
    make_service: Callable[..., PaymentExecutionPreparationService],
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    untrusting = make_service(trusted=frozenset({OTHER_ISSUER}))

    _assert_no_right(untrusting.prepare(approval_id, intent=intent), "quorum_not_met")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount", 82_001),
        ("phone_number", "254700000099"),
        ("intent_key", "idem-someone-else"),
        ("account_reference", "INV-OTHER"),
        ("description", "Different purpose"),
    ],
)
def test_intent_mismatch_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
    field: str,
    value: Any,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)

    result = service.prepare(approval_id, intent=replace(intent, **{field: value}))

    _assert_no_right(result, "intent_mismatch")
    assert result.mismatched_fields == (field,)
    assert str(value) not in repr(result.mismatched_fields)
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_a_payload_cannot_use_another_approval(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    mine, theirs = _intent(), _intent(amount=9_999_999)
    my_approval = _approved(approvals, mine)
    their_approval = _approved(approvals, theirs)

    _assert_no_right(service.prepare(their_approval, intent=mine), "intent_mismatch")
    assert _counts(engine, their_approval) == (0, 0, 0, 0)
    assert service.prepare(my_approval, intent=mine).status == "ready"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: {**payload, "currency": "USD"},
        lambda payload: {k: v for k, v in payload.items() if k != "idempotency_key"},
        lambda payload: {**payload, "amount": str(payload["amount"])},
        lambda payload: {**payload, "idempotency_key": " "},
    ],
    ids=["unexpected-field", "missing-intent-key", "amount-not-integer", "blank-intent-key"],
)
def test_ambiguous_approval_payload_is_not_resolvable(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
    mutate: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent, payload=mutate(intent.canonical_payload()))

    _assert_no_right(service.prepare(approval_id, intent=intent), "intent_not_resolvable")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_unsupported_action_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent, action="query_account_balance")

    _assert_no_right(service.prepare(approval_id, intent=intent), "unsupported_action")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_tampered_payload_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    # Simulates a privileged actor who bypasses the D1 guard trigger.
    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET payment_payload = jsonb_set("
                    "payment_payload, '{amount}', to_jsonb(1)) WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )

    _assert_no_right(service.prepare(approval_id, intent=intent), "approval_integrity_failure")
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


# --- Idempotency, duplicates and existing claims ----------------------------------------


def test_repeated_request_returns_the_existing_preparation_without_a_new_right(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    first = service.prepare(approval_id, intent=intent)

    again = service.prepare(approval_id, intent=intent)

    _assert_no_right(again, "already_prepared")
    assert again.preparation == first.preparation
    assert _counts(engine, approval_id) == (1, 1, 1, 0)
    # A repeated request with a different intent learns nothing about the preparation.
    other = service.prepare(approval_id, intent=replace(intent, amount=1))
    _assert_no_right(other, "intent_mismatch")
    assert other.preparation is None


def test_duplicate_intent_on_another_approval_is_refused(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    first_approval = _approved(approvals, intent)
    second_approval = _approved(approvals, intent)
    assert service.prepare(first_approval, intent=intent).status == "ready"

    result = service.prepare(second_approval, intent=intent)

    _assert_no_right(result, "intent_already_prepared")
    assert result.preparation is None
    assert _counts(engine, second_approval) == (0, 0, 0, 0)


def test_existing_claim_outside_preparation_is_never_taken_over(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    other_worker = PostgresExecutionClaimRepository(session_factory, worker_id="other-worker")
    existing = other_worker.claim_execution(approval_id)

    _assert_no_right(service.prepare(approval_id, intent=intent), "claimed_outside_preparation")
    claim = other_worker.get_claim(approval_id)
    assert claim == existing.claim and claim.claimed_by == "other-worker"
    assert _counts(engine, approval_id) == (1, 0, 0, 0)


# --- Concurrency ------------------------------------------------------------------------


def _race(
    services: list[PaymentExecutionPreparationService], calls: list[tuple[str, PaymentIntent]]
) -> list[PreparationResult]:
    barrier = threading.Barrier(len(services))
    results: list[PreparationResult | BaseException] = [RuntimeError("not run")] * len(services)

    def run(index: int) -> None:
        approval_id, intent = calls[index]
        barrier.wait()
        try:
            results[index] = services[index].prepare(approval_id, intent=intent)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(services))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(isinstance(result, PreparationResult) for result in results), results
    return [result for result in results if isinstance(result, PreparationResult)]


def test_concurrent_preparers_of_one_approval_get_one_execution_right(
    make_service: Callable[..., PaymentExecutionPreparationService],
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    services = [make_service(worker_id=f"worker-{index}") for index in range(6)]

    results = _race(services, [(approval_id, intent)] * len(services))

    winners = [result for result in results if result.ready]
    assert len(winners) == 1 and winners[0].claim_token
    for loser in (result for result in results if not result.ready):
        _assert_no_right(loser, "already_prepared")
        assert loser.preparation == winners[0].preparation
    assert _counts(engine, approval_id) == (1, 1, 1, 0)


def test_concurrent_preparers_of_one_intent_on_different_approvals_get_one_right(
    make_service: Callable[..., PaymentExecutionPreparationService],
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_ids = [_approved(approvals, intent) for _ in range(5)]
    services = [make_service(worker_id=f"worker-{index}") for index in range(5)]

    results = _race(services, [(approval_id, intent) for approval_id in approval_ids])

    assert sum(result.ready for result in results) == 1
    # Since E3.3b an intent key is admitted for exactly one approval (the first), so only
    # it can win. A loser is refused for the already prepared intent, or, if it ran
    # before the winner committed, for having no verified requester admission.
    assert results[0].ready
    for loser in (result for result in results if not result.ready):
        assert loser.status in ("intent_already_prepared", "requester_unverified"), loser
        _assert_no_right(loser, loser.status)
    assert sum(_counts(engine, approval_id)[2] for approval_id in approval_ids) == 1
    # Losers' claims and attempts were rolled back with their transaction.
    assert sum(_counts(engine, approval_id)[0] for approval_id in approval_ids) == 1
    assert sum(_counts(engine, approval_id)[1] for approval_id in approval_ids) == 1


# --- Failure, restart and recovery ------------------------------------------------------


def test_attempt_failure_rolls_back_the_claim(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    calls: list[str] = []

    def failing(*_args: object, **_kwargs: object) -> Any:
        calls.append("record_attempt_within")
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(PostgresExecutionEvidenceRepository, "record_attempt_within", failing)

    _assert_no_right(service.prepare(approval_id, intent=intent), "storage_unavailable")
    assert calls == ["record_attempt_within"]  # no automatic retry
    assert _counts(engine, approval_id) == (0, 0, 0, 0)

    monkeypatch.undo()
    assert service.prepare(approval_id, intent=intent).status == "ready"


def test_linkage_failure_rolls_back_claim_and_attempt(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("worker interrupted before the linkage was written")

    monkeypatch.setattr(execution_preparation, "_insert_preparation", crash)

    with pytest.raises(RuntimeError, match="worker interrupted"):
        service.prepare(approval_id, intent=intent)
    assert _counts(engine, approval_id) == (0, 0, 0, 0)


def test_database_failure_never_reports_authorization(
    approvals: PostgresApprovalRepository,
) -> None:
    unreachable = create_engine(
        "postgresql+psycopg://ci_test:ci_test@127.0.0.1:1/mpesa_ci_test",
        connect_args={"connect_timeout": 2},
    )
    try:
        broken = PaymentExecutionPreparationService(
            sessionmaker(bind=unreachable), worker_id=WORKER, trusted_reviewer_issuers=TRUSTED
        )
        _assert_no_right(broken.prepare(str(uuid4()), intent=_intent()), "storage_unavailable")
        with pytest.raises(Exception, match="unavailable"):
            broken.get_preparation(str(uuid4()))
    finally:
        unreachable.dispose()


def test_persisted_preparation_survives_a_restart_and_stays_blocked(
    service: PaymentExecutionPreparationService,
    make_service: Callable[..., PaymentExecutionPreparationService],
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    first = service.prepare(approval_id, intent=intent)
    assert first.ready

    # A new process (new engine, same worker identity) after the token was lost.
    restarted = make_service(worker_id=WORKER)
    assert restarted.get_preparation(approval_id) == first.preparation
    assert restarted.get_preparation(str(uuid4())) is None
    again = restarted.prepare(approval_id, intent=intent)

    # The execution right is never re-issued: the interrupted preparation stays visibly
    # blocked for the recovery workflow, and the claim is never released.
    _assert_no_right(again, "already_prepared")
    assert again.preparation == first.preparation
    assert _counts(engine, approval_id) == (1, 1, 1, 0)


# --- Database guards --------------------------------------------------------------------


def _expect_restrict(engine: Engine, statement: str, params: dict[str, Any]) -> None:
    with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == RESTRICT_VIOLATION


def test_preparations_are_append_only_and_bound_to_the_approved_intent(
    service: PaymentExecutionPreparationService,
    approvals: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    intent = _intent()
    approval_id = _approved(approvals, intent)
    record = service.prepare(approval_id, intent=intent).preparation
    assert record is not None
    params = {"id": record.preparation_id}

    _expect_restrict(
        engine,
        "UPDATE payment_execution_preparations SET amount = 1 WHERE preparation_id = :id",
        params,
    )
    _expect_restrict(
        engine, "DELETE FROM payment_execution_preparations WHERE preparation_id = :id", params
    )
    # CASCADE reaches the guard triggers; plain TRUNCATE is refused earlier by the
    # E3.2 dispatch-operation foreign key.
    _expect_restrict(engine, "TRUNCATE payment_execution_preparations CASCADE", {})

    # A linkage row for an existing attempt but a different intent or amount is refused.
    other = _intent()
    other_approval = _approved(approvals, other)
    claims = PostgresExecutionClaimRepository(
        approvals._session_factory,  # noqa: SLF001
        worker_id=WORKER,
    )
    outcome = claims.claim_execution(other_approval)
    attempt = PostgresExecutionEvidenceRepository(
        approvals._session_factory  # noqa: SLF001
    ).record_attempt(outcome.claim.claim_id, claim_token=outcome.claim_token)
    insert = (
        "INSERT INTO payment_execution_preparations (preparation_id, intent_key,"
        " approval_id, payload_hash, claim_id, attempt_id, amount, currency, prepared_by,"
        " prepared_at) VALUES (:pid, :key, :approval, :hash, :claim, :attempt, :amount,"
        " 'KES', :by, clock_timestamp())"
    )
    base = {
        "pid": str(uuid4()),
        "key": other.intent_key,
        "approval": other_approval,
        "hash": attempt.payload_hash,
        "claim": attempt.claim_id,
        "attempt": attempt.attempt_id,
        "amount": other.amount,
        "by": WORKER,
    }
    _expect_restrict(engine, insert, {**base, "key": "idem-not-this-intent"})
    _expect_restrict(engine, insert, {**base, "amount": other.amount + 1})
    _expect_restrict(engine, insert, {**base, "by": "not-the-claim-owner"})


# --- Boundaries -------------------------------------------------------------------------


def test_preparation_is_not_wired_into_any_live_path_and_gates_are_unchanged() -> None:
    container = AppContainer.mock()
    assert not any(
        isinstance(value, PaymentExecutionPreparationService) for value in vars(container).values()
    )
    assert not any("prepar" in tool for tool in CURRENT_MCP_TOOLS)

    production = Settings(app_env="production")
    assert APPROVAL_PERSISTENCE_ISSUE in {
        issue.setting for issue in collect_config_issues(production)
    }

    source = Path(execution_preparation.__file__).read_text(encoding="utf-8")
    imported = {
        node.module
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    forbidden = ("app.daraja", "app.services", "app.mcp", "app.payments.providers", "httpx")
    assert not any(name.startswith(forbidden) for name in imported), imported
    # E3.4a: only the internal orchestrator uses preparation, and nothing wires the
    # orchestrator (see tests/unit/test_provider_entry_points.py).
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        if path.name in {"execution_preparation.py", "execution_orchestration.py"}:
            continue
        assert "PaymentExecutionPreparationService" not in path.read_text(encoding="utf-8"), path


def test_intent_rejects_unsupported_currency_and_malformed_values() -> None:
    with pytest.raises(ValueError, match="currency"):
        _intent(currency="USD")
    for bad in ({"amount": 0}, {"amount": True}, {"intent_key": " x"}, {"phone_number": ""}):
        with pytest.raises(ValueError):
            _intent(**bad)
    v1_keys = {
        "phone_number",
        "amount",
        "account_reference",
        "description",
        "idempotency_key",
    }
    assert set(_intent(account_scope=None).canonical_payload()) == v1_keys
    assert set(_intent().canonical_payload()) == v1_keys | {"payload_version", "account_scope"}
