"""PostgreSQL tests for the durable provider callback intake (Slice E3.5c).

Callbacks are posted to ``POST /callbacks/mpesa/stk`` through FastAPI's test client with a
container wired as in ``STORAGE_MODE=postgres`` (PostgreSQL legacy repository, governed
intake, durable callback intake and correlation service). Governed dispatches come from
the inactive E3.4b.2 handoff with a fake Daraja client. Operators are verified identity
fixtures injected in place of ``require_approver``; nothing reaches a network.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from app.auth.security import require_approver
from app.bootstrap.container import AppContainer
from app.callbacks.governed import GovernedCallbackIntake
from app.callbacks.intake import (
    CallbackCorrelationService,
    IntakeNotFoundError,
    ProviderCallbackIntakeRepository,
)
from app.callbacks.mpesa_adapter import MPESA_PROVIDER, MpesaStkCallbackAdapter
from app.callbacks.provider_events import ProviderEvent
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.infrastructure.health import InfrastructureUnavailableError
from app.main import app
from app.payments.provider_evidence import assess_dispatch_verification
from app.storage.repositories import PostgresTransactionRepository
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, application_principal, verified_human
from tests.integration.test_execution_handoff import FakeDaraja
from tests.integration.test_provider_evidence import (
    CURRENT,
    RECEIPT,
    _callback,
    _dispatch_state,
    _dispatched,
    _query,
    _rows,
)

ROUTE = "/callbacks/mpesa/stk"
API = "/api/v1/operator/callback-intake"
PHONE = "254700000036"
RESTRICT_VIOLATION = "23001"
NEVER_ESTABLISHED = ("verified", "completion_established", "settlement_established")


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


def _unavailable(*_args: Any, **_kwargs: Any) -> Any:
    raise OperationalError("SELECT 1", {}, Exception("password=hunter2 host down"))


def _container(
    session_factory: Any,
    *,
    intake_factory: Any = None,
    ownership_factory: Any = None,
) -> AppContainer:
    container = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            callback_source_verification_mode="development",
        )
    )
    return dataclasses.replace(
        container,
        transaction_repository=PostgresTransactionRepository(session_factory),
        governed_callbacks=GovernedCallbackIntake(
            session_factory=ownership_factory or session_factory
        ),
        callback_intake=ProviderCallbackIntakeRepository(intake_factory or session_factory),
        callback_correlations=CallbackCorrelationService(
            session_factory, trusted_operator_issuers={VERIFIED_TEST_ISSUER}
        ),
    )


@pytest.fixture
def container(session_factory: sessionmaker[Session]) -> AppContainer:
    return _container(session_factory)


@pytest.fixture
def client(container: AppContainer) -> Iterator[TestClient]:
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[require_approver] = lambda: verified_human("intake-operator")
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _post(client: TestClient, payload: dict[str, Any]) -> Any:
    return client.post(ROUTE, json=payload)


def _checkout() -> str:
    return f"ws_CO_intake_{uuid4().hex}"


def _intake_rows(engine: Engine, checkout: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT * FROM provider_callback_intake"
                    " WHERE provider_reference = :checkout ORDER BY received_at"
                ),
                {"checkout": checkout},
            ).mappings()
        ]


def _correlations(engine: Engine, intake_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT * FROM provider_callback_correlations"
                    " WHERE intake_id = :id ORDER BY created_at"
                ),
                {"id": intake_id},
            ).mappings()
        ]


def _correlate(client: TestClient, intake_id: str) -> Any:
    return client.post(f"{API}/{intake_id}/correlations")


def _operator() -> Any:
    return verified_human("intake-operator")


def _sqlstate(engine: Engine, statement: str, **params: object) -> str | None:
    try:
        with engine.begin() as connection:
            connection.execute(text(statement), params)
    except DBAPIError as exc:
        return getattr(exc.orig, "sqlstate", None)
    return None


def _never_established(body: dict[str, Any]) -> None:
    assert body.get("success", False) is False
    for name in NEVER_ESTABLISHED:
        assert body[name] is False


# --- Retention of callbacks that cannot be attributed yet ---------------------------------


def test_unknown_callback_is_retained_and_keeps_the_legacy_result(
    client: TestClient, engine: Engine
) -> None:
    checkout = _checkout()

    response = _post(client, _callback(checkout=checkout))

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["success"]) == ("unknown_transaction", False)
    assert (body["intake_recorded"], body["intake_duplicate"]) == (True, False)
    (row,) = _intake_rows(engine, checkout)
    assert (row["provider"], row["event_type"]) == (MPESA_PROVIDER, "stk_push_result")
    assert (row["intake_reason"], row["source_verification"]) == (
        "unregistered_identifier",
        "development",
    )
    assert (row["result_code"], row["provider_transaction_id"]) == ("0", RECEIPT)


def test_duplicate_delivery_is_one_intake_row(client: TestClient, engine: Engine) -> None:
    checkout = _checkout()
    first = _post(client, _callback(checkout=checkout))
    second = _post(client, _callback(checkout=checkout))

    assert first.json()["intake_recorded"] is True
    # The legacy route replay protection still answers the redelivery; the intake held it.
    assert second.status_code == 409
    assert len(_intake_rows(engine, checkout)) == 1


def test_materially_different_deliveries_stay_distinguishable(
    client: TestClient, engine: Engine
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    _post(client, _callback(checkout=checkout, description="A different description."))
    _post(client, _callback(checkout=checkout, receipt="SEQ7HY61ZZ"))

    rows = _intake_rows(engine, checkout)
    assert len(rows) == 3
    assert len({row["fingerprint"] for row in rows}) == 3


def test_concurrent_identical_deliveries_retain_one_row(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    event = MpesaStkCallbackAdapter().parse(_callback(checkout=checkout))
    assert event is not None
    repository = ProviderCallbackIntakeRepository(session_factory)
    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def deliver() -> None:
        barrier.wait(5)
        outcome = repository.retain(
            event, reason="unregistered_identifier", source_verification="development"
        )
        with lock:
            results.append(outcome.status)

    threads = [threading.Thread(target=deliver) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert sorted(results) == ["duplicate"] * 5 + ["retained"]
    assert len(_intake_rows(engine, checkout)) == 1


def test_malformed_and_untrusted_callbacks_are_never_retained(
    client: TestClient, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    for payload in (
        _callback(checkout=checkout, code="0"),
        _callback(checkout=checkout, code=0, receipt=None),
        _callback(checkout=checkout, description=""),
    ):
        response = _post(client, payload)
        assert response.status_code != 503
        assert "intake_recorded" not in response.json()
    secured = dataclasses.replace(
        _container(session_factory),
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            callback_shared_secret="intake-secret",
        ),
    )
    app.dependency_overrides[get_app_container] = lambda: secured
    rejected = TestClient(app).post(
        ROUTE, json=_callback(checkout=checkout), headers={"X-Callback-Secret": "wrong"}
    )

    assert rejected.status_code == 401
    assert _intake_rows(engine, checkout) == []


def test_registered_legacy_callback_is_unchanged_and_not_retained(
    client: TestClient, container: AppContainer, engine: Engine
) -> None:
    checkout = _checkout()
    container.transaction_repository.save_pending_transaction(
        phone_number=PHONE,
        amount=4_500,
        account_reference="INV-LEGACY",
        description="Legacy payment",
        checkout_request_id=checkout,
        merchant_request_id="e34b2-merchant-request",
    )

    response = _post(client, _callback(checkout=checkout))

    assert (response.json()["status"], response.json()["success"]) == ("completed", True)
    assert "intake_recorded" not in response.json()
    assert _intake_rows(engine, checkout) == []


# --- Storage failures: never a false claim of retention --------------------------------------


def test_intake_outage_is_retryable_and_the_redelivery_is_retained(
    session_factory: sessionmaker[Session], engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    checkout = _checkout()
    broken = _container(session_factory, intake_factory=_unavailable)
    app.dependency_overrides[get_app_container] = lambda: broken
    try:
        with caplog.at_level(logging.INFO):
            failed = TestClient(app).post(ROUTE, json=_callback(checkout=checkout))
        assert failed.status_code == 503
        assert (failed.json()["status"], failed.json()["intake_recorded"]) == (
            "callback_intake_unavailable",
            False,
        )
        assert "hunter2" not in failed.text and "hunter2" not in caplog.text
        assert _intake_rows(engine, checkout) == []

        # Retention runs before route replay protection, so the redelivery is not a
        # "duplicate" and is retained once storage is back.
        working = dataclasses.replace(
            broken, callback_intake=ProviderCallbackIntakeRepository(session_factory)
        )
        app.dependency_overrides[get_app_container] = lambda: working
        retried = TestClient(app).post(ROUTE, json=_callback(checkout=checkout))
    finally:
        app.dependency_overrides.clear()

    assert retried.status_code == 200 and retried.json()["intake_recorded"] is True
    assert len(_intake_rows(engine, checkout)) == 1


def test_governed_evidence_outage_is_retained_and_correlated_later(
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    container = _container(session_factory)
    governed = container.governed_callbacks
    assert governed is not None
    monkeypatch.setattr(governed._recorder._evidence, "write_locked", _unavailable_write)
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[require_approver] = _operator
    try:
        response = TestClient(app).post(ROUTE, json=_callback())
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "callback_retained_pending_evidence"
        assert (body["evidence_recorded"], body["intake_recorded"]) == (False, True)
        _never_established(body)
        assert _rows(engine, approval_id) == []

        monkeypatch.undo()
        (row,) = _intake_rows(engine, CURRENT["checkout"])
        assert row["intake_reason"] == "evidence_unavailable"
        correlated = TestClient(app).post(f"{API}/{row['intake_id']}/correlations")
    finally:
        app.dependency_overrides.clear()

    assert correlated.status_code == 201
    assert (correlated.json()["outcome"], correlated.json()["reason"]) == (
        "correlated",
        "evidence_recorded",
    )
    assert len(_rows(engine, approval_id)) == 1


def _unavailable_write(*_args: Any, **_kwargs: Any) -> Any:
    raise InfrastructureUnavailableError("evidence store down: secret-detail")


def test_evidence_and_intake_outage_together_is_retryable(
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    container = _container(session_factory, intake_factory=_unavailable)
    governed = container.governed_callbacks
    assert governed is not None
    monkeypatch.setattr(governed._recorder._evidence, "write_locked", _unavailable_write)
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        response = TestClient(app).post(ROUTE, json=_callback())
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert response.json()["status"] == "governed_evidence_unavailable"
    assert "secret-detail" not in response.text
    assert _rows(engine, approval_id) == []
    assert _intake_rows(engine, CURRENT["checkout"]) == []


def test_ownership_outage_is_retained_when_the_intake_is_available(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    container = _container(session_factory, ownership_factory=_unavailable)
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        response = TestClient(app).post(ROUTE, json=_callback(checkout=checkout))
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["status"] == "callback_retained_unresolved"
    assert "hunter2" not in response.text
    (row,) = _intake_rows(engine, checkout)
    assert row["intake_reason"] == "ownership_unavailable"


# --- Correlation ----------------------------------------------------------------------------


def test_early_callback_is_correlated_once_ownership_is_registered(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    early = _post(client, _callback(checkout=checkout))
    assert early.json()["status"] == "unknown_transaction"
    (row,) = _intake_rows(engine, checkout)

    # Before the dispatch records the identifier nothing can be attributed.
    pending = _correlate(client, row["intake_id"])
    assert (pending.json()["outcome"], pending.json()["reason"]) == (
        "unresolved",
        "unregistered_identifier",
    )

    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    calls = len(daraja.calls)
    correlated = _correlate(client, row["intake_id"])

    assert correlated.status_code == 201
    body = correlated.json()
    assert (body["outcome"], body["reason"], body["owner_type"]) == (
        "correlated",
        "evidence_recorded",
        "governed_dispatch",
    )
    _never_established(body)
    assert body["payment_execution"] == "not_performed"
    rows = _rows(engine, approval_id)
    assert len(rows) == 1 and rows[0]["result_code"] == "0"
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "callback_observed_unverified"
    assert assessment.settlement_established is False
    assert [entry["outcome"] for entry in _correlations(engine, row["intake_id"])] == [
        "unresolved",
        "correlated",
    ]
    # A live redelivery after correlation is the same observation, not a second one.
    redelivered = _post(client, _callback(checkout=checkout))
    assert redelivered.json()["status"] == "governed_evidence_duplicate"
    assert len(_rows(engine, approval_id)) == 1
    assert len(daraja.calls) == calls  # nothing submitted or queried


def test_correlation_is_idempotent_and_survives_a_restart(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    (row,) = _intake_rows(engine, checkout)
    assert _correlate(client, row["intake_id"]).status_code == 201

    fresh_engine = create_engine(postgres_url)
    try:
        fresh = CallbackCorrelationService(
            sessionmaker(bind=fresh_engine, expire_on_commit=False),
            trusted_operator_issuers={VERIFIED_TEST_ISSUER},
        )
        again = fresh.correlate(row["intake_id"], operator=_operator())
    finally:
        fresh_engine.dispose()

    assert (again.outcome, again.created, again.reason) == (
        "correlated",
        False,
        "evidence_recorded",
    )
    assert len(_rows(engine, approval_id)) == 1
    assert [entry["outcome"] for entry in _correlations(engine, row["intake_id"])] == ["correlated"]


def test_concurrent_correlation_attempts_correlate_once(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    (row,) = _intake_rows(engine, checkout)
    service = CallbackCorrelationService(
        session_factory, trusted_operator_issuers={VERIFIED_TEST_ISSUER}
    )
    results: list[Any] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def correlate() -> None:
        barrier.wait(5)
        result = service.correlate(row["intake_id"], operator=_operator())
        with lock:
            results.append(result)

    threads = [threading.Thread(target=correlate) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert len(results) == 4
    assert {result.outcome for result in results} == {"correlated"}
    assert len(_rows(engine, approval_id)) == 1
    assert [entry["outcome"] for entry in _correlations(engine, row["intake_id"])] == ["correlated"]


def test_conflicting_retained_replays_are_kept_as_conflicts(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    _post(client, _callback(checkout=checkout, description="A different description."))
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    first, second = _intake_rows(engine, checkout)

    reasons = [_correlate(client, row["intake_id"]).json()["reason"] for row in (first, second)]

    assert reasons == ["evidence_recorded", "evidence_conflict_recorded"]
    assert len(_rows(engine, approval_id)) == 2  # the original and its preserved conflict
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    assert assessment.investigation_required is True


def test_callback_contradicting_a_query_stays_conflicting_after_correlation(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    _query(session_factory, approval_id, "1032")
    (row,) = _intake_rows(engine, checkout)

    assert _correlate(client, row["intake_id"]).json()["outcome"] == "correlated"

    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    assert assessment.verified is False and assessment.settlement_established is False


def test_identifier_later_owned_by_a_legacy_transaction_is_never_applied(
    client: TestClient, container: AppContainer, engine: Engine
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    container.transaction_repository.save_pending_transaction(
        phone_number=PHONE,
        amount=4_500,
        account_reference="INV-LEGACY",
        description="Legacy payment",
        checkout_request_id=checkout,
        merchant_request_id="e34b2-merchant-request",
    )
    (row,) = _intake_rows(engine, checkout)

    response = _correlate(client, row["intake_id"])

    assert (response.json()["outcome"], response.json()["reason"]) == (
        "unresolved",
        "legacy_owner",
    )
    transaction = container.transaction_repository.find_by_checkout_request_id(checkout)
    assert transaction is not None and transaction.status == "pending"


def test_other_provider_identifier_never_reaches_the_mpesa_registry(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    other = ProviderEvent(
        provider="test_provider",
        event_type="payment_result",
        correlation_reference=checkout,  # the same string, but another provider's id
        secondary_reference=None,
        result_code="0",
        result_description="ok",
        provider_transaction_id=None,
    )
    retained = ProviderCallbackIntakeRepository(session_factory).retain(
        other, reason="unregistered_identifier", source_verification="development"
    )
    (row,) = _intake_rows(engine, checkout)
    assert row["provider"] == "test_provider"
    operation_id = _operation_id(engine, approval_id)

    response = _correlate(client, retained.intake_id)

    assert (response.json()["outcome"], response.json()["reason"]) == (
        "unresolved",
        "unsupported_provider",
    )
    assert _rows(engine, approval_id) == []
    # Even a forged correlation row is refused by the database.
    evidence_id = _any_evidence_id(engine, approval_id)
    assert (
        _forge_correlation(engine, retained.intake_id, operation_id, evidence_id)
        == RESTRICT_VIOLATION
    )


def _operation_id(engine: Engine, approval_id: str) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text("SELECT operation_id FROM payment_dispatch_operations WHERE approval_id = :a"),
                {"a": approval_id},
            ).scalar_one()
        )


def _any_evidence_id(engine: Engine, approval_id: str) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text(
                    "SELECT evidence_id FROM payment_execution_evidence"
                    " WHERE approval_id = :a ORDER BY sequence LIMIT 1"
                ),
                {"a": approval_id},
            ).scalar_one()
        )


def _forge_correlation(engine: Engine, intake_id: str, owner_id: str, evidence_id: str) -> Any:
    return _sqlstate(
        engine,
        "INSERT INTO provider_callback_correlations (correlation_id, intake_id, outcome,"
        " reason, owner_type, owner_id, evidence_id, actor_issuer, actor_subject)"
        " VALUES (:id, :intake, 'correlated', 'evidence_recorded', 'governed_dispatch',"
        " :owner, :evidence, 'issuer', 'forger')",
        id=str(uuid4()),
        intake=intake_id,
        owner=owner_id,
        evidence=evidence_id,
    )


def test_correlation_cannot_be_forged_to_another_payment(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    (row,) = _intake_rows(engine, checkout)
    owner = _dispatched(session_factory, daraja, checkout=checkout)
    other = _dispatched(session_factory, daraja)  # a different payment

    # Not the registered owner, and evidence that is not this callback: both refused.
    assert (
        _forge_correlation(
            engine, row["intake_id"], _operation_id(engine, other), _any_evidence_id(engine, other)
        )
        == RESTRICT_VIOLATION
    )
    assert (
        _forge_correlation(
            engine, row["intake_id"], _operation_id(engine, owner), _any_evidence_id(engine, owner)
        )
        == RESTRICT_VIOLATION  # the owner's submission evidence, not a callback
    )
    assert _correlations(engine, row["intake_id"]) == []


def test_evidence_write_failure_during_correlation_records_nothing(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    (row,) = _intake_rows(engine, checkout)
    service = container.callback_correlations
    assert service is not None
    monkeypatch.setattr(service._ownership._recorder._evidence, "write_locked", _unavailable_write)

    failed = _correlate(client, row["intake_id"])

    assert failed.status_code == 503
    assert "secret-detail" not in failed.text
    assert _rows(engine, approval_id) == [] and _correlations(engine, row["intake_id"]) == []
    monkeypatch.undo()
    assert _correlate(client, row["intake_id"]).json()["outcome"] == "correlated"


def test_missing_or_unverifiable_records_fail_closed(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _correlate(client, str(uuid4())).status_code == 404

    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    (row,) = _intake_rows(engine, checkout)
    service = container.callback_correlations
    assert service is not None
    with pytest.raises(IntakeNotFoundError):
        service.correlate(str(uuid4()), operator=_operator())
    real_get = service.intake.get

    def corrupted(intake_id: str) -> Any:
        model = real_get(intake_id)
        assert model is not None
        model.result_code = "1032"  # a read that no longer reproduces the fingerprint
        return model

    monkeypatch.setattr(service.intake, "get", corrupted)
    result = service.correlate(row["intake_id"], operator=_operator())

    assert (result.outcome, result.reason) == ("unresolved", "integrity_failure")
    assert _rows(engine, approval_id) == []


def test_retained_rows_are_append_only(client: TestClient, engine: Engine) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    (row,) = _intake_rows(engine, checkout)
    client.post(f"{API}/{row['intake_id']}/correlations")

    for statement in (
        "UPDATE provider_callback_intake SET result_code = '1' WHERE intake_id = :id",
        "DELETE FROM provider_callback_intake WHERE intake_id = :id",
        "UPDATE provider_callback_correlations SET reason = 'legacy_owner' WHERE intake_id = :id",
        "DELETE FROM provider_callback_correlations WHERE intake_id = :id",
    ):
        assert _sqlstate(engine, statement, id=row["intake_id"]) == RESTRICT_VIOLATION
    for table in ("provider_callback_intake", "provider_callback_correlations"):
        assert _sqlstate(engine, f"TRUNCATE {table} CASCADE") == RESTRICT_VIOLATION
    assert _intake_rows(engine, checkout) == [row]


# --- Operator authorization and sensitive data ------------------------------------------------


def test_only_verified_human_operators_may_list_or_correlate(
    container: AppContainer, engine: Engine
) -> None:
    checkout = _checkout()
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        TestClient(app).post(ROUTE, json=_callback(checkout=checkout))
        (row,) = _intake_rows(engine, checkout)
        unauthenticated = TestClient(app).post(f"{API}/{row['intake_id']}/correlations")
        app.dependency_overrides[require_approver] = lambda: application_principal()
        machine = TestClient(app).post(f"{API}/{row['intake_id']}/correlations")
        listed = TestClient(app).get(API)
        app.dependency_overrides[require_approver] = lambda: verified_human(
            "outsider", issuer="https://untrusted.example.test/"
        )
        untrusted = TestClient(app).post(f"{API}/{row['intake_id']}/correlations")
    finally:
        app.dependency_overrides.clear()

    assert unauthenticated.status_code == 401
    assert machine.status_code == 403 and listed.status_code == 403
    assert untrusted.status_code == 403
    assert _correlations(engine, row["intake_id"]) == []


def test_sensitive_payment_data_never_leaves_the_intake_row(
    client: TestClient,
    container: AppContainer,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    checkout = _checkout()
    with caplog.at_level(logging.DEBUG):
        response = _post(client, _callback(checkout=checkout))
        listed = client.get(API, params={"limit": 100})
        (row,) = _intake_rows(engine, checkout)
        correlated = _correlate(client, row["intake_id"])

    assert listed.status_code == 200
    assert any(item["intake_id"] == row["intake_id"] for item in listed.json()["retained"])
    for text_out in (
        response.text,
        listed.text,
        correlated.text,
        caplog.text,
        str(container.audit_logger.events[-3:]),
    ):
        assert RECEIPT not in text_out
        assert PHONE not in text_out
    assert "4500" not in str(row) and PHONE not in str(row)
    assert not {"phone_number", "amount", "raw_payload", "payload"} & set(row)
    assert "result_description" not in listed.json()["retained"][0]


def test_no_submission_query_claim_or_retry_is_triggered(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=_checkout())
    calls = len(daraja.calls)
    with engine.connect() as connection:
        claims = connection.execute(
            text("SELECT count(*) FROM payment_execution_claims")
        ).scalar_one()
    state = _dispatch_state(engine, approval_id)

    _post(client, _callback(checkout=checkout))
    (row,) = _intake_rows(engine, checkout)
    _correlate(client, row["intake_id"])
    _correlate(client, row["intake_id"])

    assert len(daraja.calls) == calls
    with engine.connect() as connection:
        assert (
            connection.execute(text("SELECT count(*) FROM payment_execution_claims")).scalar_one()
            == claims
        )
    assert _dispatch_state(engine, approval_id) == state


def test_intake_is_built_only_for_postgres_storage() -> None:
    memory = AppContainer.mock()
    assert memory.callback_intake is None and memory.callback_correlations is None
    postgres = AppContainer.mock(
        settings=Settings(database_url="sqlite+pysqlite:///:memory:", storage_mode="postgres")
    )
    assert isinstance(postgres.callback_intake, ProviderCallbackIntakeRepository)
    assert isinstance(postgres.callback_correlations, CallbackCorrelationService)
