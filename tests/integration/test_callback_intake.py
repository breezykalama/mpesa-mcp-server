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
from alembic import command
from app.approvals.durable_decisions import DurableApprovalDecisionService
from app.approvals.postgres_repository import PostgresApprovalRepository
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
from app.payments.execution_handoff import ControlledExecutionHandoff
from app.payments.provider_evidence import assess_dispatch_verification
from app.payments.providers import DarajaPaymentProvider
from app.storage.repositories import PostgresTransactionRepository
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import (
    VERIFIED_TEST_ISSUER,
    application_principal,
    static_token_identity,
    verified_human,
)
from tests.integration.postgres_support import (
    add_current_dispatch_columns,
    alembic_config,
    reset_disposable_schema,
)
from tests.integration.postgres_target import verified_connection
from tests.integration.test_execution_handoff import (
    AUTHENTICATOR,
    FakeDaraja,
    _accepted,
    _admit,
    _executor,
    _key,
)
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
ISSUER_B = "https://login.example.test/issuer-b/v2.0"
ISSUER_C = "https://login.example.test/issuer-c/v2.0"
TRUSTED = frozenset({VERIFIED_TEST_ISSUER, ISSUER_B, ISSUER_C})
BEFORE_STRICT = "0019_provider_callback_intake"
STRICT = "0020_full_correlation_check"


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
            session_factory, trusted_operator_issuers=TRUSTED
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
    return client.post(f"{API}/{intake_id}/attributions")


def _operator(issuer: str = VERIFIED_TEST_ISSUER) -> Any:
    return verified_human(f"operator-{issuer[-12:]}", issuer=issuer)


def _dispatched_by(
    session_factory: sessionmaker[Session], daraja: FakeDaraja, issuer: str, checkout: str
) -> str:
    """A governed dispatch whose payment only a verified human of ``issuer`` approved.

    Since issue #48 only an approver of the request's owner issuer may decide it, so the
    payment is requested by a verified operator of ``issuer`` too.
    """

    approval_id = _admit(
        session_factory,
        requester=verified_human(f"requester-{uuid4().hex[:8]}", issuer=issuer),
        requester_issuers=TRUSTED,
    )
    DurableApprovalDecisionService(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
    ).approve(approval_id, reviewer=verified_human(f"approver-{uuid4().hex[:8]}", issuer=issuer))
    CURRENT["checkout"] = checkout
    daraja.behavior = lambda: _accepted(checkout)
    ControlledExecutionHandoff(
        session_factory,
        execution_authenticator=AUTHENTICATOR,
        trusted_reviewer_issuers=TRUSTED,
        provider=DarajaPaymentProvider(daraja),
    ).execute(approval_id, executor=_executor(), submission_key=_key())
    daraja.behavior = _accepted
    with session_factory() as session:
        recorded = session.execute(
            text(
                "SELECT checkout_request_id FROM payment_dispatch_operations WHERE approval_id = :a"
            ),
            {"a": approval_id},
        ).scalar_one()
    assert recorded == checkout  # the dispatch really owns the identifier
    return approval_id


def _as(client: TestClient, issuer: str) -> TestClient:
    app.dependency_overrides[require_approver] = lambda: _operator(issuer)
    return client


def _listed_ids(client: TestClient, *, limit: int = 100) -> list[str]:
    """Every intake id the current operator can see, traversing all pages."""

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(1000):
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get(API, params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        seen.extend(item["intake_id"] for item in body["retained"])
        cursor = body["next_cursor"]
        if cursor is None:
            return seen
    raise AssertionError("listing never ended")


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
        correlated = TestClient(app).post(f"{API}/{row['intake_id']}/attributions")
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

    # Before the dispatch records the identifier it belongs to no payment: not found.
    pending = _correlate(client, row["intake_id"])
    assert pending.status_code == 404
    assert row["intake_id"] not in _listed_ids(client)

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
    assert [entry["outcome"] for entry in _correlations(engine, row["intake_id"])] == ["correlated"]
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
            trusted_operator_issuers=TRUSTED,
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
    service = CallbackCorrelationService(session_factory, trusted_operator_issuers=TRUSTED)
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

    assert response.status_code == 404  # a legacy owner has no approving issuer scope
    assert row["intake_id"] not in _listed_ids(client)
    assert _correlations(engine, row["intake_id"]) == []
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

    assert response.status_code == 404
    assert retained.intake_id not in _listed_ids(client)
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
    real_get = service.intake.get_in_scope

    def corrupted(intake_id: str, *, issuer: str) -> Any:
        model = real_get(intake_id, issuer=issuer)
        assert model is not None
        model.result_code = "1032"  # a read that no longer reproduces the fingerprint
        return model

    monkeypatch.setattr(service.intake, "get_in_scope", corrupted)
    result = service.correlate(row["intake_id"], operator=_operator())

    assert (result.outcome, result.reason) == ("unresolved", "integrity_failure")
    assert _rows(engine, approval_id) == []


def test_retained_rows_are_append_only(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    _dispatched(session_factory, daraja, checkout=checkout)
    (row,) = _intake_rows(engine, checkout)
    assert client.post(f"{API}/{row['intake_id']}/attributions").status_code == 201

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
        unauthenticated = TestClient(app).post(f"{API}/{row['intake_id']}/attributions")
        app.dependency_overrides[require_approver] = lambda: application_principal()
        machine = TestClient(app).post(f"{API}/{row['intake_id']}/attributions")
        listed = TestClient(app).get(API)
        app.dependency_overrides[require_approver] = lambda: static_token_identity()
        static = TestClient(app).post(f"{API}/{row['intake_id']}/attributions")
        static_list = TestClient(app).get(API)
        app.dependency_overrides[require_approver] = lambda: verified_human(
            "outsider", issuer="https://untrusted.example.test/"
        )
        untrusted = TestClient(app).post(f"{API}/{row['intake_id']}/attributions")
    finally:
        app.dependency_overrides.clear()

    assert unauthenticated.status_code == 401
    assert machine.status_code == 403 and listed.status_code == 403
    assert static.status_code == 403 and static_list.status_code == 403
    assert untrusted.status_code == 403
    assert _correlations(engine, row["intake_id"]) == []


def test_sensitive_payment_data_never_leaves_the_intake_row(
    client: TestClient,
    container: AppContainer,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    caplog: pytest.LogCaptureFixture,
) -> None:
    checkout = _checkout()
    with caplog.at_level(logging.DEBUG):
        response = _post(client, _callback(checkout=checkout))
        _dispatched_by(session_factory, daraja, VERIFIED_TEST_ISSUER, checkout)
        (row,) = _intake_rows(engine, checkout)
        listed_ids = _listed_ids(client)
        listed = client.get(API, params={"limit": 1})
        correlated = _correlate(client, row["intake_id"])

    assert row["intake_id"] in listed_ids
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


# --- Issuer scope (Codex P1 on PR #28) -------------------------------------------------------


def test_another_issuers_callback_is_invisible_and_not_attributable(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Codex reproduction: a payment approved only by issuer B; its callback is retained
    # during an evidence outage, so it already has an authoritative owner.
    checkout = _checkout()
    approval_id = _dispatched_by(session_factory, daraja, ISSUER_B, checkout)
    container = _container(session_factory)
    governed = container.governed_callbacks
    assert governed is not None
    monkeypatch.setattr(governed._recorder._evidence, "write_locked", _unavailable_write)
    app.dependency_overrides[get_app_container] = lambda: container
    retained = TestClient(app).post(ROUTE, json=_callback(checkout=checkout))
    assert retained.json()["status"] == "callback_retained_pending_evidence"
    monkeypatch.undo()
    (row,) = _intake_rows(engine, checkout)
    unknown = _correlate(_as(client, VERIFIED_TEST_ISSUER), str(uuid4()))

    assert row["intake_id"] not in _listed_ids(_as(client, VERIFIED_TEST_ISSUER))
    guessed = _correlate(_as(client, VERIFIED_TEST_ISSUER), row["intake_id"])
    assert guessed.status_code == 404
    assert guessed.json() == unknown.json()  # indistinguishable from an unknown id
    assert _rows(engine, approval_id) == [] and _correlations(engine, row["intake_id"]) == []
    with pytest.raises(IntakeNotFoundError):
        CallbackCorrelationService(session_factory, trusted_operator_issuers=TRUSTED).correlate(
            row["intake_id"], operator=_operator(ISSUER_C)
        )

    assert row["intake_id"] in _listed_ids(_as(client, ISSUER_B))
    attributed = _correlate(_as(client, ISSUER_B), row["intake_id"])
    assert attributed.status_code == 201 and attributed.json()["outcome"] == "correlated"
    assert len(_rows(engine, approval_id)) == 1
    (entry,) = _correlations(engine, row["intake_id"])
    assert entry["actor_issuer"] == ISSUER_B  # the actor and the scope it acted in


def test_ownerless_callbacks_are_hidden_until_an_owner_is_registered(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    _post(client, _callback(checkout=checkout))
    (row,) = _intake_rows(engine, checkout)

    for issuer in (VERIFIED_TEST_ISSUER, ISSUER_B):
        assert row["intake_id"] not in _listed_ids(_as(client, issuer))
        assert _correlate(_as(client, issuer), row["intake_id"]).status_code == 404
    assert _correlations(engine, row["intake_id"]) == []

    _dispatched_by(session_factory, daraja, ISSUER_B, checkout)

    assert row["intake_id"] not in _listed_ids(_as(client, VERIFIED_TEST_ISSUER))
    assert row["intake_id"] in _listed_ids(_as(client, ISSUER_B))
    assert _correlate(_as(client, VERIFIED_TEST_ISSUER), row["intake_id"]).status_code == 404
    assert _correlate(_as(client, ISSUER_B), row["intake_id"]).status_code == 201


def test_authority_is_rechecked_against_the_owner_the_evidence_write_locks(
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
    other = _dispatched(session_factory, daraja)  # same issuer, another payment
    (row,) = _intake_rows(engine, checkout)
    service = container.callback_correlations
    assert service is not None
    # Simulate the identifier resolving to a different payment after the scope check.
    monkeypatch.setattr(
        service._ownership,
        "registered_owner",
        lambda _identifier: ("governed_dispatch", _operation_id(engine, other)),
    )

    with pytest.raises(IntakeNotFoundError):
        service.correlate(row["intake_id"], operator=_operator())

    assert _rows(engine, approval_id) == [] and _rows(engine, other) == []
    assert _correlations(engine, row["intake_id"]) == []


# --- Pagination (Codex P2 on PR #28) ---------------------------------------------------------


def _retain_variant(session_factory: sessionmaker[Session], checkout: str, n: int) -> str:
    event = MpesaStkCallbackAdapter().parse(
        _callback(checkout=checkout, description=f"Variant {n:04d}")
    )
    assert event is not None
    return (
        ProviderCallbackIntakeRepository(session_factory)
        .retain(event, reason="unregistered_identifier", source_verification="development")
        .intake_id
    )


def _retain_same_instant(engine: Engine, checkout: str, count: int) -> list[str]:
    """Rows sharing one ``received_at`` (one transaction), to exercise the id tie-break."""

    ids: list[str] = []
    with engine.begin() as connection:
        for n in range(count):
            event = MpesaStkCallbackAdapter().parse(
                _callback(checkout=checkout, description=f"Tied {n:04d}")
            )
            assert event is not None
            intake_id = str(uuid4())
            connection.execute(
                text(
                    "INSERT INTO provider_callback_intake (intake_id, provider, event_type,"
                    " provider_reference, secondary_reference, result_code, result_description,"
                    " provider_transaction_id, fingerprint, source_verification, intake_reason)"
                    " VALUES (:id, :provider, :event_type, :reference, :secondary, :code,"
                    " :description, :receipt, :fingerprint, 'development',"
                    " 'unregistered_identifier')"
                ),
                {
                    "id": intake_id,
                    "provider": event.provider,
                    "event_type": event.event_type,
                    "reference": event.correlation_reference,
                    "secondary": event.secondary_reference,
                    "code": event.result_code,
                    "description": event.result_description,
                    "receipt": event.provider_transaction_id,
                    "fingerprint": event.fingerprint,
                },
            )
            ids.append(intake_id)
    return ids


def test_listing_pages_through_every_in_scope_row_exactly_once(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    # Issuer B: 110 retained callbacks for its payment (more than one maximum page),
    # 30 of them committed in one transaction so they share a received_at.
    b_checkout = _checkout()
    b_ids = [_retain_variant(session_factory, b_checkout, n) for n in range(80)]
    b_ids += _retain_same_instant(engine, b_checkout, 30)
    _dispatched_by(session_factory, daraja, ISSUER_B, b_checkout)
    # Issuer A's callbacks and ownerless callbacks are interleaved and must stay hidden.
    a_checkout = _checkout()
    a_ids = [_retain_variant(session_factory, a_checkout, n) for n in range(5)]
    _dispatched_by(session_factory, daraja, VERIFIED_TEST_ISSUER, a_checkout)
    ownerless = [_retain_variant(session_factory, _checkout(), n) for n in range(5)]

    as_b = _as(client, ISSUER_B)
    first = as_b.get(API, params={"limit": 25}).json()
    assert len(first["retained"]) == 25 and first["next_cursor"]
    # A callback arriving between page requests never causes an existing row to be skipped.
    late = _retain_variant(session_factory, b_checkout, 999)
    seen = [item["intake_id"] for item in first["retained"]]
    cursor = first["next_cursor"]
    while cursor is not None:
        page = as_b.get(API, params={"limit": 25, "cursor": cursor}).json()
        assert len(page["retained"]) <= 25
        seen.extend(item["intake_id"] for item in page["retained"])
        cursor = page["next_cursor"]

    assert len(seen) == len(set(seen))  # no duplicates
    assert set(b_ids) | {late} <= set(seen)  # nothing missing
    assert not (set(a_ids) | set(ownerless)) & set(seen)  # nothing out of scope
    for item_page in (first,):
        assert not {"count", "total"} & set(item_page)
        assert all(
            set(item)
            == {
                "intake_id",
                "provider",
                "event_type",
                "provider_reference",
                "result_code",
                "intake_reason",
                "source_verification",
                "received_at",
                "correlated",
            }
            for item in item_page["retained"]
        )
    assert set(a_ids) <= set(_listed_ids(_as(client, VERIFIED_TEST_ISSUER)))


def test_listing_handles_empty_results_bounds_and_malformed_cursors(
    client: TestClient,
) -> None:
    as_c = _as(client, ISSUER_C)  # trusted, but approved nothing
    empty = as_c.get(API)
    assert empty.status_code == 200
    assert (empty.json()["retained"], empty.json()["next_cursor"]) == ([], None)
    for limit in (0, 101):
        assert as_c.get(API, params={"limit": limit}).status_code == 422
    for cursor in (
        "not-base64!",
        "Zm9v",  # "foo"
        "MjAyNi0xMi0wMVQwMDowMDowMHxub3QtYS11dWlk",  # valid time, invalid id
        "x" * 129,
    ):
        response = as_c.get(API, params={"cursor": cursor})
        assert response.status_code in (400, 422), cursor
        assert "Traceback" not in response.text


# --- Complete correlation validation (Codex P2 on PR #28, migration 0020) ---------------------


def _retain(session_factory: sessionmaker[Session], event: ProviderEvent | None) -> str:
    assert event is not None
    return (
        ProviderCallbackIntakeRepository(session_factory)
        .retain(event, reason="unregistered_identifier", source_verification="development")
        .intake_id
    )


def _callback_evidence_id(engine: Engine, approval_id: str) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text(
                    "SELECT evidence_id FROM payment_execution_evidence WHERE approval_id = :a"
                    " AND evidence_source = 'provider_callback' ORDER BY sequence LIMIT 1"
                ),
                {"a": approval_id},
            ).scalar_one()
        )


def test_direct_sql_cannot_link_a_different_observation_to_existing_evidence(
    client: TestClient,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    other = _dispatched(session_factory, daraja)
    owner = _operation_id(engine, approval_id)
    base = _callback(checkout=checkout)
    assert _post(client, base).json()["status"] == "governed_evidence_recorded"
    evidence_id = _callback_evidence_id(engine, approval_id)
    adapter = MpesaStkCallbackAdapter()
    base_event = adapter.parse(base)
    assert base_event is not None

    variants = {
        "merchant": adapter.parse(_callback(checkout=checkout, merchant="other-merchant")),
        "description": adapter.parse(_callback(checkout=checkout, description="Different.")),
        "receipt": adapter.parse(_callback(checkout=checkout, receipt="SEQ7HY61QQ")),
        "result_code": adapter.parse(_callback(checkout=checkout, code=1032)),
        "checkout": adapter.parse(_callback(checkout=CURRENT["checkout"])),
        "provider": dataclasses.replace(base_event, provider="test_provider"),
        "event_type": dataclasses.replace(base_event, event_type="other_event"),
    }
    for field, event in variants.items():
        intake_id = _retain(session_factory, event)
        assert _forge_correlation(engine, intake_id, owner, evidence_id) == RESTRICT_VIOLATION, (
            field
        )

    exact = _retain(session_factory, base_event)
    # The right observation, but another payment as owner, or another attempt's evidence.
    assert _forge_correlation(engine, exact, _operation_id(engine, other), evidence_id) == (
        RESTRICT_VIOLATION
    )
    assert (
        _forge_correlation(engine, exact, owner, _any_evidence_id(engine, approval_id))
        == RESTRICT_VIOLATION
    )
    # The complete, matching link is admitted; the evidence then backs nothing else.
    assert _forge_correlation(engine, exact, owner, evidence_id) is None
    twin = _retain(session_factory, dataclasses.replace(base_event, result_description="Twin."))
    assert _forge_correlation(engine, twin, owner, evidence_id) is not None


@pytest.fixture
def at_lenient_revision(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Downgrade to 0019; yield a migrate callable; always restore a fresh head."""

    def migrate(target: str) -> None:
        with verified_connection(postgres_url) as connection:
            config = alembic_config(
                postgres_url,
                monkeypatch,
                connection=connection,
                discard_dispatch_account_scope=True,
            )
            if target == BEFORE_STRICT:
                command.downgrade(config, target)
                add_current_dispatch_columns(connection)
            else:
                command.upgrade(config, target)

    migrate(BEFORE_STRICT)
    try:
        yield migrate
    finally:
        reset_disposable_schema(postgres_url, monkeypatch)


def _revision(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar())


def _forge_lenient_conflict(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja, client: TestClient
) -> tuple[str, str]:
    """Codex reproduction under 0019: a different description linked to other evidence."""

    checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    assert _post(client, _callback(checkout=checkout)).status_code == 200
    variant = MpesaStkCallbackAdapter().parse(
        _callback(checkout=checkout, description="Never recorded.")
    )
    intake_id = _retain(session_factory, variant)
    owner = _operation_id(engine, approval_id)
    assert (
        _forge_correlation(engine, intake_id, owner, _callback_evidence_id(engine, approval_id))
        is None
    )
    return intake_id, approval_id


def test_upgrade_keeps_valid_correlations_and_refuses_forged_ones(
    at_lenient_revision: Any,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    container = _container(session_factory)
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[require_approver] = _operator
    client = TestClient(app)
    try:
        checkout = _checkout()
        _post(client, _callback(checkout=checkout))
        approval_id = _dispatched(session_factory, daraja, checkout=checkout)
        (row,) = _intake_rows(engine, checkout)
        assert _correlate(client, row["intake_id"]).status_code == 201

        at_lenient_revision(STRICT)  # a legitimate correlation passes the stricter rule
        assert _revision(engine) == STRICT
        assert len(_rows(engine, approval_id)) == 1

        at_lenient_revision(BEFORE_STRICT)  # disposable environment only
        forged, _ = _forge_lenient_conflict(session_factory, engine, daraja, client)
        with pytest.raises(Exception, match="correlations are inconsistent") as refused:
            at_lenient_revision(STRICT)
    finally:
        app.dependency_overrides.clear()

    assert "1 successful correlations whose evidence does not match" in str(refused.value)
    assert "Nothing is repaired automatically" in str(refused.value)
    assert _revision(engine) == BEFORE_STRICT
    assert [entry["outcome"] for entry in _correlations(engine, forged)] == ["correlated"]


def test_downgrade_restores_the_previous_rule_and_index(
    at_lenient_revision: Any,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    at_lenient_revision(STRICT)
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT to_regclass('uq_provider_callback_correlations_evidence') IS NOT NULL")
        ).scalar()

    at_lenient_revision(BEFORE_STRICT)

    with engine.connect() as connection:
        assert not connection.execute(
            text("SELECT to_regclass('uq_provider_callback_correlations_evidence') IS NOT NULL")
        ).scalar()
    container = _container(session_factory)
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        # The 0019 rule is back: the lenient forgery commits again (disposable DB only).
        _forge_lenient_conflict(session_factory, engine, daraja, TestClient(app))
    finally:
        app.dependency_overrides.clear()
