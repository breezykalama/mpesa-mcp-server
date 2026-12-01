"""PostgreSQL tests for governed callback integration on POST /callbacks/mpesa/stk (E3.5b).

Governed dispatches are produced by the inactive E3.4b.2 handoff with a fake Daraja
client, and legacy transactions by the PostgreSQL transaction repository, as in
``STORAGE_MODE=postgres``. The route is driven with controlled callback fixtures through
FastAPI's test client. Nothing reaches a network and nothing is ever submitted, queried
or resent by the callback path.

The ownership race tests pause the request right after ownership was resolved (or
inside the evidence transaction) and let a competing writer try to give the same
``CheckoutRequestID`` to another payment. Before migration 0017 that write committed and
the callback was attributed while two records held the identifier.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from app.bootstrap.container import AppContainer
from app.callbacks.governed import CallbackOwnership, GovernedCallbackIntake
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import DarajaProviderError, StkPushResponse
from app.infrastructure.health import InfrastructureUnavailableError
from app.main import app
from app.payments.provider_evidence import DispatchVerification, assess_dispatch_verification
from app.storage.repositories import (
    DuplicateTransactionIntegrityError,
    PostgresTransactionRepository,
    TransactionRepositoryProtocol,
)
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.test_execution_handoff import (
    MERCHANT_ID,
    FakeDaraja,
    _accepted,
    _approved,
    _executor,
    _handoff,
    _key,
)
from tests.integration.test_provider_evidence import (
    CURRENT,
    RECEIPT,
    _callback,
    _conflict_rows,
    _dispatch_state,
    _dispatched,
    _evidence,
    _failure,
    _query,
    _rows,
)

ROUTE = "/callbacks/mpesa/stk"
SECRET = "governed-route-secret"
NEVER_ESTABLISHED = {
    "verified": False,
    "completion_established": False,
    "settlement_established": False,
}


class ForbiddenReplayProtection:
    """Route replay protection that must not be consulted on the governed path."""

    def __init__(self) -> None:
        self.calls = 0

    def check_and_store(self, *, key: str, window_seconds: int) -> Any:
        self.calls += 1
        raise AssertionError("governed callbacks never use route replay protection")


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


def _container(
    session_factory: sessionmaker[Session],
    *,
    secret: str | None = None,
    source_mode: str = "development",
    replay_protection: Any = None,
) -> AppContainer:
    container = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            callback_shared_secret=secret,
            callback_source_verification_mode=source_mode,
        )
    )
    container = dataclasses.replace(
        container,
        transaction_repository=PostgresTransactionRepository(session_factory),
        governed_callbacks=GovernedCallbackIntake(session_factory=session_factory),
    )
    if replay_protection is not None:
        container = dataclasses.replace(container, replay_protection=replay_protection)
    return container


@pytest.fixture
def container(session_factory: sessionmaker[Session]) -> AppContainer:
    return _container(session_factory)


@pytest.fixture
def client(container: AppContainer) -> Iterator[TestClient]:
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _post(client: TestClient, payload: dict[str, Any], **headers: str) -> Any:
    return client.post(ROUTE, json=payload, headers=headers)


def _seed_legacy(repository: TransactionRepositoryProtocol, checkout: str) -> None:
    repository.save_pending_transaction(
        phone_number="254700000036",
        amount=4_500,
        account_reference="INV-LEGACY",
        description="Legacy payment",
        checkout_request_id=checkout,
        merchant_request_id=MERCHANT_ID,
    )


def _legacy_status(container: AppContainer, checkout: str) -> str | None:
    transaction = container.transaction_repository.find_by_checkout_request_id(checkout)
    return None if transaction is None else transaction.status


def _evidence_for_checkout(engine: Engine, checkout: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM payment_execution_evidence"
                    " WHERE evidence_source = 'provider_callback'"
                    " AND checkout_request_id = :checkout"
                ),
                {"checkout": checkout},
            ).scalar_one()
        )


def _claims(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(text("SELECT count(*) FROM payment_execution_claims")).scalar_one()
        )


def _assert_governed(body: dict[str, Any], status: str, *, recorded: bool) -> None:
    assert body["status"] == status
    assert body["success"] is False  # never a financial success claim
    assert body["evidence_recorded"] is recorded
    for name, value in NEVER_ESTABLISHED.items():
        assert body[name] is value
    assert "approval_id" not in body
    assert RECEIPT not in str(body)


def _never_settled(assessment: DispatchVerification) -> None:
    assert assessment.verified is False
    assert assessment.completion_established is False
    assert assessment.settlement_established is False
    assert assessment.resubmission_safe is False


# --- Routing ----------------------------------------------------------------------------------


def test_governed_callback_is_recorded_as_unverified_evidence(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    dispatch_before = _dispatch_state(engine, approval_id)

    response = _post(client, _callback())

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded", recorded=True)
    assert response.json()["checkout_request_id"] == CURRENT["checkout"]
    rows = _rows(engine, approval_id)
    assert len(rows) == 1 and rows[0]["result_code"] == "0"
    assert _dispatch_state(engine, approval_id) == dispatch_before
    assert container.transaction_repository.find_by_checkout_request_id(CURRENT["checkout"]) is None
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "callback_observed_unverified"
    _never_settled(assessment)
    event = container.audit_logger.events[-1]
    assert event.event_type == "stk_callback_governed_evidence"
    assert RECEIPT not in str(event.payload)
    assert "254700000036" not in str(event.payload)


def test_legacy_callback_keeps_legacy_behavior_and_creates_no_governed_evidence(
    client: TestClient, container: AppContainer, engine: Engine
) -> None:
    checkout = f"ws_CO_legacy_{uuid4().hex}"
    _seed_legacy(container.transaction_repository, checkout)

    response = _post(client, _callback(checkout=checkout))

    assert response.status_code == 200
    assert (response.json()["status"], response.json()["success"]) == ("completed", True)
    assert _legacy_status(container, checkout) == "completed"
    assert _evidence_for_checkout(engine, checkout) == 0
    # The legacy route replay protection still applies to legacy callbacks.
    assert _post(client, _callback(checkout=checkout)).status_code == 409


def test_unknown_checkout_keeps_the_legacy_unknown_transaction_result(
    client: TestClient, engine: Engine
) -> None:
    checkout = f"ws_CO_unknown_{uuid4().hex}"

    response = _post(client, _callback(checkout=checkout))

    assert response.status_code == 200
    assert response.json()["status"] == "unknown_transaction"
    assert _evidence_for_checkout(engine, checkout) == 0


def test_identifier_repeated_for_a_second_dispatch_is_attributed_to_its_first_owner(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    shared = f"ws_CO_{uuid4().hex}"
    first = _dispatched(session_factory, daraja, checkout=shared)
    second = _dispatched(session_factory, daraja, checkout=shared)  # provider repeats it
    second_before = (_evidence(engine, second), _dispatch_state(engine, second))
    assert second_before[1][:2] == ("uncertain", None)  # never took the identifier

    response = _post(client, _callback(checkout=shared))

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded", recorded=True)
    assert len(_rows(engine, first)) == 1
    assert (_evidence(engine, second), _dispatch_state(engine, second)) == second_before


def test_legacy_transaction_cannot_take_a_governed_identifier(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)

    with pytest.raises(DuplicateTransactionIntegrityError):
        _seed_legacy(container.transaction_repository, CURRENT["checkout"])

    response = _post(client, _callback())

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded", recorded=True)
    assert container.transaction_repository.find_by_checkout_request_id(CURRENT["checkout"]) is None
    assert len(_rows(engine, approval_id)) == 1


# --- Ownership races (Codex P1 on PR #27) -----------------------------------------------------


def _pause_after_resolution(
    monkeypatch: pytest.MonkeyPatch,
    container: AppContainer,
    expected: str,
    competing_write: Any,
) -> list[str]:
    """Run ``competing_write`` after ownership is resolved and before it is acted on."""

    intake = container.governed_callbacks
    assert intake is not None
    resolve = intake.resolve
    outcomes: list[str] = []

    def resolve_then_compete(payload: dict[str, Any]) -> CallbackOwnership:
        ownership = resolve(payload)
        assert ownership.owner == expected
        outcomes.append(competing_write())
        return ownership

    monkeypatch.setattr(intake, "resolve", resolve_then_compete)
    return outcomes


def test_legacy_insert_racing_a_governed_callback_cannot_commit(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    checkout = CURRENT["checkout"]
    other_connection = PostgresTransactionRepository(session_factory)

    def legacy_insert() -> str:
        try:
            _seed_legacy(other_connection, checkout)
        except DuplicateTransactionIntegrityError:
            return "refused"
        return "committed"

    outcomes = _pause_after_resolution(monkeypatch, container, "governed", legacy_insert)

    response = _post(client, _callback())

    assert outcomes == ["refused"]
    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded", recorded=True)
    assert other_connection.find_by_checkout_request_id(checkout) is None
    assert len(_rows(engine, approval_id)) == 1


def test_governed_dispatch_racing_the_evidence_write_cannot_take_the_identifier(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _dispatched(session_factory, daraja)
    checkout = CURRENT["checkout"]
    intake = container.governed_callbacks
    assert intake is not None
    evidence = intake._recorder._evidence
    append = evidence.record_provider_observation_within
    competitors: list[str] = []

    def compete_inside_the_evidence_transaction(
        session: Session, attempt_id: str, **kw: Any
    ) -> Any:
        # The owner was verified in this transaction; another dispatch now receives the
        # same identifier from the provider and commits on its own connection.
        competitors.append(_dispatched(session_factory, daraja, checkout=checkout))
        return append(session, attempt_id, **kw)

    monkeypatch.setattr(
        evidence, "record_provider_observation_within", compete_inside_the_evidence_transaction
    )

    response = _post(client, _callback(checkout=checkout))

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded", recorded=True)
    assert len(_rows(engine, first)) == 1
    (second,) = competitors
    assert _dispatch_state(engine, second)[:2] == ("uncertain", None)
    assert _rows(engine, second) == []


def test_governed_assignment_racing_a_legacy_callback_cannot_commit(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = f"ws_CO_legacy_{uuid4().hex}"
    _seed_legacy(container.transaction_repository, checkout)
    competitors: list[str] = []

    def governed_assignment() -> str:
        competitors.append(_dispatched(session_factory, daraja, checkout=checkout))
        return "attempted"

    _pause_after_resolution(monkeypatch, container, "legacy", governed_assignment)

    response = _post(client, _callback(checkout=checkout))

    assert response.status_code == 200
    assert (response.json()["status"], response.json()["success"]) == ("completed", True)
    assert _legacy_status(container, checkout) == "completed"
    (governed,) = competitors
    assert _dispatch_state(engine, governed)[:2] == ("uncertain", None)
    assert _evidence_for_checkout(engine, checkout) == 0


def test_identifier_registered_after_an_unowned_resolution_is_never_misattributed(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = f"ws_CO_{uuid4().hex}"
    governed: list[str] = []

    def governed_assignment() -> str:
        governed.append(_dispatched(session_factory, daraja, checkout=checkout))
        return "committed"

    _pause_after_resolution(monkeypatch, container, "legacy", governed_assignment)

    early = _post(client, _callback(checkout=checkout))

    # Resolved before anything owned it: the legacy path finds no legacy owner (none can
    # exist now) and attributes nothing. The redelivery reaches the governed owner.
    assert early.json()["status"] == "unknown_transaction"
    assert container.transaction_repository.find_by_checkout_request_id(checkout) is None
    assert _evidence_for_checkout(engine, checkout) == 0
    monkeypatch.undo()
    redelivered = _post(client, _callback(checkout=checkout))
    _assert_governed(redelivered.json(), "governed_evidence_recorded", recorded=True)
    assert len(_rows(engine, governed[0])) == 1


def test_merchant_request_id_mismatch_is_recorded_as_conflicting(
    client: TestClient, session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)

    response = _post(client, _callback(merchant="other-merchant-request"))

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded_conflicting", recorded=True)
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    _never_settled(assessment)


def test_callback_before_acknowledgement_is_unmatched_then_redelivery_is_recorded(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _approved(session_factory)
    checkout = f"ws_CO_{uuid4().hex}"
    CURRENT["checkout"] = checkout
    daraja.behavior = lambda: _accepted(checkout)
    daraja.gate = threading.Event()
    worker = threading.Thread(
        target=lambda: _handoff(session_factory, daraja).execute(
            approval_id, executor=_executor(), submission_key=_key()
        )
    )
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while not daraja.calls and time.monotonic() < deadline:
            time.sleep(0.02)
        assert daraja.calls, "dispatch never reached the provider"

        # The acknowledgement (and its CheckoutRequestID) is not persisted yet.
        early = _post(client, _callback())
        assert early.status_code == 200
        assert early.json()["status"] == "unknown_transaction"
        assert _evidence_for_checkout(engine, checkout) == 0
    finally:
        daraja.gate.set()
        worker.join(10)
    assert _dispatch_state(engine, approval_id)[1] == checkout

    # The route replay key stored for the early delivery cannot hide the redelivery.
    redelivered = _post(client, _callback())

    assert redelivered.status_code == 200
    _assert_governed(redelivered.json(), "governed_evidence_recorded", recorded=True)
    assert len(daraja.calls) == 1


def test_callback_after_an_uncertain_dispatch_is_not_attached(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    def timeout() -> StkPushResponse:
        raise DarajaProviderError("timed out", error_category="timeout")

    approval_id = _dispatched(session_factory, daraja, behavior=timeout)
    before = (_evidence(engine, approval_id), _dispatch_state(engine, approval_id))

    response = _post(client, _callback())

    assert response.status_code == 200
    assert response.json()["status"] == "unknown_transaction"
    assert (_evidence(engine, approval_id), _dispatch_state(engine, approval_id)) == before
    assert assess_dispatch_verification(session_factory, approval_id).category == (
        "delivery_uncertain"
    )


# --- Security ---------------------------------------------------------------------------------


@pytest.mark.parametrize("header", [None, "wrong-secret"])
def test_callback_secret_is_enforced_before_any_governed_evidence(
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    header: str | None,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    container = _container(session_factory, secret=SECRET)
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        headers = {} if header is None else {"X-Callback-Secret": header}
        response = TestClient(app).post(ROUTE, json=_callback(), headers=headers)
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 401
    assert _rows(engine, approval_id) == []


def test_valid_callback_secret_reaches_the_governed_recorder(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    container = _container(session_factory, secret=SECRET)
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        response = TestClient(app).post(
            ROUTE, json=_callback(), headers={"X-Callback-Secret": SECRET}
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert len(_rows(engine, approval_id)) == 1
    # Passing transport controls does not make the evidence verified.
    with engine.connect() as connection:
        level = connection.execute(
            text(
                "SELECT verification_level FROM payment_execution_evidence"
                " WHERE approval_id = :id AND evidence_source = 'provider_callback'"
            ),
            {"id": approval_id},
        ).scalar_one()
    assert level == "unverified"


def test_source_verifier_rejection_happens_before_ownership(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    container = _container(session_factory, source_mode="strict_block")
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        response = TestClient(app).post(ROUTE, json=_callback())
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403
    assert response.json()["status"] == "callback_source_rejected"
    assert _rows(engine, approval_id) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"code": "0"},
        {"code": True},
        {"code": 0, "receipt": None},
        {"description": ""},
        {"merchant": "bad merchant!"},
    ],
    ids=["string-code", "bool-code", "success-without-receipt", "empty-description", "bad-id"],
)
def test_malformed_governed_callback_is_refused_without_evidence(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    overrides: dict[str, Any],
) -> None:
    approval_id = _dispatched(session_factory, daraja)

    response = _post(client, _callback(**overrides))

    assert response.status_code == 400
    _assert_governed(response.json(), "invalid_callback", recorded=False)
    assert _rows(engine, approval_id) == []


def test_replay_key_manipulation_cannot_hide_a_contradiction(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert _post(client, _callback()).status_code == 200

    # A different receipt yields a different replay key, so it is a new observation.
    response = _post(client, _callback(receipt="SEQ7HY61ZZ"))

    assert response.status_code == 200
    assert len(_rows(engine, approval_id)) == 2
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    assert assessment.investigation_required is True
    _never_settled(assessment)


# --- Evidence, replay and concurrency ---------------------------------------------------------


def test_identical_governed_redelivery_is_idempotent_not_a_route_duplicate(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    replay = ForbiddenReplayProtection()
    container = _container(session_factory, replay_protection=replay)
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        client = TestClient(app)
        first = _post(client, _callback())
        second = _post(client, _callback())
    finally:
        app.dependency_overrides.clear()

    assert (first.status_code, second.status_code) == (200, 200)
    _assert_governed(second.json(), "governed_evidence_duplicate", recorded=True)
    assert len(_rows(engine, approval_id)) == 1
    assert replay.calls == 0


def test_conflicting_governed_replay_is_retained_as_evidence(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert _post(client, _callback()).status_code == 200
    original = _rows(engine, approval_id)

    response = _post(client, _callback(merchant="other-merchant-request"))

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_conflict_recorded", recorded=True)
    assert _rows(engine, approval_id)[0] == original[0]
    assert len(_conflict_rows(engine, approval_id)) == 1
    assert assess_dispatch_verification(session_factory, approval_id).category == (
        "conflicting_evidence"
    )


def test_distinct_conflicting_replays_remain_distinguishable(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert _post(client, _callback()).status_code == 200

    for merchant in ("other-merchant-one", "other-merchant-two", "other-merchant-one"):
        assert _post(client, _callback(merchant=merchant)).status_code == 200

    conflicts = _conflict_rows(engine, approval_id)
    assert sorted(row["merchant_request_id"] for row in conflicts) == [
        "other-merchant-one",
        "other-merchant-two",
    ]


def test_concurrent_identical_deliveries_record_one_observation(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    payload = _callback()
    barrier = threading.Barrier(6)
    statuses: list[str] = []
    lock = threading.Lock()

    def deliver() -> None:
        barrier.wait()
        response = _post(client, payload)
        with lock:
            statuses.append(response.json()["status"])

    threads = [threading.Thread(target=deliver) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(statuses) == ["governed_evidence_duplicate"] * 5 + ["governed_evidence_recorded"]
    assert len(_rows(engine, approval_id)) == 1


def test_callback_contradicting_a_query_is_conflicting(
    client: TestClient, session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    _query(session_factory, approval_id, "1032")

    assert _post(client, _callback()).status_code == 200

    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    _never_settled(assessment)


def test_failure_callback_is_recorded_without_changing_any_state(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    dispatch_before = _dispatch_state(engine, approval_id)

    response = _post(client, _failure())

    assert response.status_code == 200
    _assert_governed(response.json(), "governed_evidence_recorded", recorded=True)
    assert _dispatch_state(engine, approval_id) == dispatch_before
    assert assess_dispatch_verification(session_factory, approval_id).reported_outcome == (
        "failure"
    )


def test_redelivery_after_a_restart_is_idempotent(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert _post(client, _callback()).json()["status"] == "governed_evidence_recorded"
    before = assess_dispatch_verification(session_factory, approval_id)

    fresh_engine = create_engine(postgres_url)
    try:
        fresh = _container(sessionmaker(bind=fresh_engine, expire_on_commit=False))
        app.dependency_overrides[get_app_container] = lambda: fresh
        response = TestClient(app).post(ROUTE, json=_callback())
    finally:
        fresh_engine.dispose()

    assert response.json()["status"] == "governed_evidence_duplicate"
    assert len(_rows(engine, approval_id)) == 1
    assert assess_dispatch_verification(session_factory, approval_id) == before


# --- Failure semantics ------------------------------------------------------------------------


def test_ownership_outage_is_retryable_and_leaks_nothing(
    engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("password=hunter2 host down"))

    container = _container(unavailable)  # type: ignore[arg-type]
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        with caplog.at_level(logging.INFO):
            response = TestClient(app).post(ROUTE, json=_callback())
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["status"] == "callback_ownership_unavailable"
    assert response.json()["success"] is False
    assert "hunter2" not in response.text
    assert "hunter2" not in caplog.text
    assert "hunter2" not in str(container.audit_logger.events)


def test_evidence_write_outage_is_retryable_and_claims_nothing(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    intake = container.governed_callbacks
    assert intake is not None

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise InfrastructureUnavailableError("evidence store down: secret-detail")

    monkeypatch.setattr(intake._recorder._evidence, "write_locked", unavailable)

    response = _post(client, _callback())

    assert response.status_code == 503
    _assert_governed(response.json(), "governed_evidence_unavailable", recorded=False)
    assert "secret-detail" not in response.text
    assert _rows(engine, approval_id) == []

    monkeypatch.undo()
    retried = _post(client, _callback())  # the provider's redelivery succeeds later
    assert retried.json()["status"] == "governed_evidence_recorded"


# --- Execution isolation ----------------------------------------------------------------------


def test_governed_callbacks_never_dispatch_query_or_claim(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    other = f"ws_CO_legacy_{uuid4().hex}"
    _seed_legacy(container.transaction_repository, other)
    claims_before = _claims(engine)
    dispatch_before = _dispatch_state(engine, approval_id)

    for payload in (
        _callback(),
        _callback(),
        _failure(),
        _callback(merchant="other-merchant-request"),
        _callback(code="bad"),
    ):
        _post(client, payload)

    assert len(daraja.calls) == 1  # only the original dispatch; nothing resent or queried
    assert _claims(engine) == claims_before
    assert _dispatch_state(engine, approval_id) == dispatch_before
    assert _legacy_status(container, other) == "pending"
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    _never_settled(assessment)
