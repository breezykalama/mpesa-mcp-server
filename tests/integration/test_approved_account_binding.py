"""PostgreSQL tests: a payment is sent only through the account the human approved (E3.6b.3b).

The approval payload (v2) embeds the ``IntegrationAccountScope`` stamped from the trusted
adapter at admission, so the existing payload digest, every decision, the preparation,
the claim and the dispatch all cover the account. Legacy v1 approvals stay readable
but never authorize new preparation, claims or dispatch. Migration
``0022_bind_dispatch_to_approved_account`` refuses, in the database, any reservation
whose account differs field by field from the approved one. Crossed dispatches still
replay their durable state whatever the adapter reports (PR #47).

Nothing reaches a network. Fixtures live in ``tests/integration/conftest.py``; these tests
skip unless ``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from app.approvals.durable_store import DurableApprovalStore
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.payments import execution_preparation, payment_submission
from app.payments.account_scope import IntegrationAccountScope
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_preparation import (
    PaymentExecutionPreparationService,
    PaymentIntent,
)
from app.payments.payment_admission import (
    MCP_AGENT,
    PaymentAdmissionRequest,
    PaymentAdmissionService,
)
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import DarajaPaymentProvider
from app.safety.policy import PaymentPolicy
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import OTHER_ACCOUNT_SCOPE, TEST_ACCOUNT_SCOPE
from tests.identity_fixtures import application_principal
from tests.integration.postgres_support import alembic_config, reset_disposable_schema
from tests.integration.postgres_target import verified_connection
from tests.integration.test_dispatch_account_scope import (
    INSERT,
    SCOPE_COLUMNS,
    _adapter,
    _fake,
    _guard_source,
    _insert_params,
    _reserve_only,
    _revision,
    _scope_columns,
    _service,
)
from tests.integration.test_execution_handoff import FakeDaraja as HandoffDaraja
from tests.integration.test_execution_handoff import _settings
from tests.integration.test_payment_submission import (
    RESTRICT_VIOLATION,
    TRUSTED,
    WORKER,
    Prepared,
    _approved,
    _evidence,
    _fresh_checkout_id,  # noqa: F401 - autouse: a fresh CheckoutRequestID per test
    _intent,
    _operations,
    _submit,
    no_live_payment_path,  # noqa: F401 - autouse: the legacy payment path is forbidden
)

PREVIOUS = "0021_bind_dispatch_account_scope"
HEAD = "0022_approved_account_binding"
AIRTEL_SCOPE = dataclasses.replace(TEST_ACCOUNT_SCOPE, provider="airtel", rail="airtel_money")


@pytest.fixture
def approvals(session_factory: sessionmaker[Session]) -> PostgresApprovalRepository:
    return PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)


@pytest.fixture
def preparations(session_factory: sessionmaker[Session]) -> PaymentExecutionPreparationService:
    return PaymentExecutionPreparationService(
        session_factory, worker_id=WORKER, trusted_reviewer_issuers=TRUSTED
    )


@pytest.fixture
def approved(
    approvals: PostgresApprovalRepository,
) -> Callable[..., tuple[PaymentIntent, str]]:
    """An approved payment whose payload approves ``scope`` (``None``: a legacy v1 payload)."""

    def make(
        scope: IntegrationAccountScope | None = TEST_ACCOUNT_SCOPE,
    ) -> tuple[PaymentIntent, str]:
        intent = _intent(account_scope=scope)
        return intent, _approved(approvals, intent)

    return make


@pytest.fixture
def prepared(
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
) -> Callable[..., Prepared]:
    def make(scope: IntegrationAccountScope | None = TEST_ACCOUNT_SCOPE) -> Prepared:
        intent, approval_id = approved(scope)
        result = preparations.prepare(approval_id, intent=intent)
        assert result.status == "ready", result
        return Prepared(intent, approval_id, result)

    return make


def _claims(engine: Engine, approval_id: str) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text("SELECT count(*) FROM payment_execution_claims WHERE approval_id = :a"),
                {"a": approval_id},
            ).scalar_one()
        )


def _payload_hash(engine: Engine, approval_id: str) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text("SELECT payload_hash FROM approval_requests WHERE approval_id = :a"),
                {"a": approval_id},
            ).scalar_one()
        )


def _never_complete(result: Any) -> None:
    for name in ("completion_established", "settlement_established", "resubmission_safe"):
        assert getattr(result, name) is False


def _legacy_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Recreate pre-E3.6b.3b application behaviour, to build historical records only."""

    monkeypatch.setattr(execution_preparation, "_approved_scope_refusal", lambda _intent: None)
    monkeypatch.setattr(payment_submission, "_approved_account_refusal", lambda *_args: None)


# --- Admission ---------------------------------------------------------------------------------


def _admission(session_factory: sessionmaker[Session], provider: Any) -> PaymentAdmissionService:
    return PaymentAdmissionService(
        session_factory,
        approval_store=DurableApprovalStore.from_settings(_settings(), session_factory),
        policy=PaymentPolicy(max_stk_amount=10_000),
        trusted_requester_issuers=TRUSTED,
        payment_provider=provider,
    )


def _request(**overrides: Any) -> PaymentAdmissionRequest:
    values: dict[str, Any] = {
        "phone_number": "254700000063",
        "amount": 4_500,
        "account_reference": "INV-E363B",
        "description": "Approved account",
        "idempotency_key": f"client-{uuid4()}",
    }
    values.update(overrides)
    return PaymentAdmissionRequest(**values)


def test_admission_stamps_the_trusted_adapters_scope_into_the_approved_payload(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    daraja = HandoffDaraja()
    admissions = _admission(session_factory, DarajaPaymentProvider(daraja))

    result = admissions.admit(_request(), requester=MCP_AGENT)

    assert result.status == "approval_required", result
    assert result.approval_id is not None
    record = DurableApprovalStore.from_settings(_settings(), session_factory).get_approval_request(
        result.approval_id
    )
    assert record is not None
    payload = record.approval.payload
    assert payload["payload_version"] == 2
    shown = payload["account_scope"]
    # What the approver sees: provider, rail, environment, destination account, type.
    assert (shown["provider"], shown["rail"], shown["environment"]) == ("daraja", "mpesa", "mock")
    assert shown["collection_account"] == TEST_ACCOUNT_SCOPE.collection_account
    assert shown["integration_account"] == TEST_ACCOUNT_SCOPE.integration_account
    assert shown["transaction_type"] == "CustomerPayBillOnline"
    assert shown["scope_hash"] == TEST_ACCOUNT_SCOPE.scope_hash
    intent = admissions.intent_for(result.intent_key)
    assert intent is not None and intent.account_scope == TEST_ACCOUNT_SCOPE
    assert _payload_hash(engine, result.approval_id) == intent.payload_hash()
    for word in ("secret", "passkey", "token", "credential", "password"):
        assert word not in json.dumps(payload).lower()
    assert daraja.calls == []  # admission never contacts the provider


def test_the_wired_approval_view_shows_the_approved_account_and_no_credentials(
    session_factory: sessionmaker[Session],
) -> None:
    from app.approvals.durable_routes import get_durable_approval_store
    from app.auth.security import require_approver
    from app.bootstrap.container import AppContainer
    from app.callbacks.routes import get_app_container
    from app.main import app
    from fastapi.testclient import TestClient
    from tests.identity_fixtures import verified_human

    store = DurableApprovalStore.from_settings(_settings(), session_factory)
    # Issue #48: only an approver of the request's owner issuer may read it, so the
    # request comes from a verified operator of the test issuer, read with a reader
    # trusting that issuer.
    store._reader = PostgresApprovalRepository(  # noqa: SLF001
        session_factory, trusted_reviewer_issuers=TRUSTED
    )
    result = _admission(session_factory, DarajaPaymentProvider(HandoffDaraja())).admit(
        _request(), requester=application_principal()
    )
    assert result.approval_id is not None
    container = AppContainer.mock()
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[get_durable_approval_store] = lambda: store
    app.dependency_overrides[require_approver] = lambda: verified_human("approver-e363b")
    try:
        response = TestClient(app).get(f"/durable-approvals/{result.approval_id}")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200, response.text
    shown = response.json()["approval"]["approval"]["payload"]["account_scope"]
    assert {key: shown[key] for key in ("provider", "rail", "environment")} == {
        "provider": "daraja",
        "rail": "mpesa",
        "environment": "mock",
    }
    assert shown["collection_account"] == TEST_ACCOUNT_SCOPE.collection_account
    assert shown["integration_account"] == TEST_ACCOUNT_SCOPE.integration_account
    assert shown["transaction_type"] == "CustomerPayBillOnline"
    for word in ("secret", "passkey", "token", "credential", "password", "consumer"):
        assert word not in response.text.lower()


@pytest.mark.parametrize(
    ("scope", "status"),
    [
        (None, "account_scope_unavailable"),
        (AIRTEL_SCOPE, "account_scope_unsupported"),
        (dataclasses.replace(TEST_ACCOUNT_SCOPE, rail="card"), "account_scope_unsupported"),
    ],
    ids=["no-scope", "airtel", "other-rail"],
)
def test_admission_refuses_without_an_executable_trusted_scope(
    session_factory: sessionmaker[Session],
    engine: Engine,
    scope: IntegrationAccountScope | None,
    status: str,
) -> None:
    daraja = HandoffDaraja()
    daraja.account_scope = scope
    with engine.connect() as connection:
        before = connection.execute(text("SELECT count(*) FROM approval_requests")).scalar_one()

    result = _admission(session_factory, DarajaPaymentProvider(daraja)).admit(
        _request(), requester=MCP_AGENT
    )

    assert (result.status, result.admitted, result.approval_id) == (status, False, None)
    with engine.connect() as connection:
        after = connection.execute(text("SELECT count(*) FROM approval_requests")).scalar_one()
    assert after == before


def test_admission_without_any_adapter_fails_closed(session_factory: sessionmaker[Session]) -> None:
    result = _admission(session_factory, None).admit(_request(), requester=MCP_AGENT)
    assert result.status == "account_scope_unavailable"


def test_the_caller_cannot_choose_or_impersonate_the_account(
    session_factory: sessionmaker[Session],
) -> None:
    @dataclasses.dataclass(frozen=True)
    class Smuggling(PaymentAdmissionRequest):
        account_scope: Any = OTHER_ACCOUNT_SCOPE
        payload_version: Any = 2

    admissions = _admission(session_factory, DarajaPaymentProvider(HandoffDaraja()))
    result = admissions.admit(
        Smuggling(
            phone_number="254700000063",
            amount=4_500,
            account_reference="INV-E363B",
            description="Approved account",
            idempotency_key=f"client-{uuid4()}",
        ),
        requester=MCP_AGENT,
    )

    assert result.status == "approval_required", result
    intent = admissions.intent_for(result.intent_key)
    assert intent is not None and intent.account_scope == TEST_ACCOUNT_SCOPE
    # The request type has no account field at all: there is nothing to pass.
    assert "account_scope" not in {f.name for f in dataclasses.fields(PaymentAdmissionRequest)}


# --- Preparation and claims ---------------------------------------------------------------------


def test_a_legacy_v1_approval_creates_no_preparation_or_claim(
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    engine: Engine,
) -> None:
    intent, approval_id = approved(None)
    assert intent.account_scope is None
    digest = _payload_hash(engine, approval_id)

    assessed = preparations.assess(approval_id, intent=intent)
    result = preparations.prepare(approval_id, intent=intent)

    assert assessed.status == "approval_account_unbound", assessed
    assert result.status == "approval_account_unbound", result
    assert result.claim_token is None and result.preparation is None
    assert _claims(engine, approval_id) == 0
    assert _payload_hash(engine, approval_id) == digest == intent.payload_hash()


def test_an_approved_account_that_cannot_execute_is_refused_at_preparation(
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    engine: Engine,
) -> None:
    intent, approval_id = approved(AIRTEL_SCOPE)

    result = preparations.prepare(approval_id, intent=intent)

    assert result.status == "approval_account_unsupported", result
    assert _claims(engine, approval_id) == 0


def test_a_caller_intent_with_another_account_does_not_match_the_approval(
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    engine: Engine,
) -> None:
    intent, approval_id = approved(TEST_ACCOUNT_SCOPE)
    forged = dataclasses.replace(intent, account_scope=OTHER_ACCOUNT_SCOPE)

    result = preparations.prepare(approval_id, intent=forged)

    assert result.status == "intent_mismatch", result
    assert "account_scope" in result.mismatched_fields
    assert _claims(engine, approval_id) == 0


# --- Reservation -----------------------------------------------------------------------------


def test_the_approved_account_is_the_reserved_and_sent_account(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    prep = prepared(TEST_ACCOUNT_SCOPE)
    fake = _fake(TEST_ACCOUNT_SCOPE)

    result = _submit(_service(session_factory, DarajaPaymentProvider(fake)), prep)

    assert result.status == "acknowledged", result
    assert result.operation is not None
    assert result.operation.account_scope == prep.intent.account_scope == TEST_ACCOUNT_SCOPE
    assert fake.received_scopes == [TEST_ACCOUNT_SCOPE]
    _never_complete(result)


@pytest.mark.parametrize("adapter", ["other_scope", "fake_other"])
def test_another_account_than_the_approved_one_reserves_and_sends_nothing(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    adapter: str,
) -> None:
    """Configuration changed after approval: the payment never goes elsewhere."""

    prep = prepared(TEST_ACCOUNT_SCOPE)
    requests: list[Any] = []
    if adapter == "other_scope":
        provider, requests = _adapter("other_scope")  # a real client, other shortcode
    else:
        fake = _fake(OTHER_ACCOUNT_SCOPE)
        provider = DarajaPaymentProvider(fake)

    result = _submit(_service(session_factory, provider), prep)

    assert result.status == "integration_account_not_approved", result
    assert (result.dispatched, result.provider_call_may_have_occurred) == (False, False)
    assert result.operation is None
    assert _operations(engine, prep.preparation_id) == []
    assert _evidence(engine, prep.attempt_id) == []
    assert requests == []  # no OAuth and no STK Push request
    if adapter == "fake_other":
        assert fake.calls == []
    _never_complete(result)


def test_a_changed_account_after_reservation_continues_only_under_the_approved_one(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared(TEST_ACCOUNT_SCOPE)
    key = f"submit-{prep.preparation_id}"
    _reserve_only(session_factory, DarajaPaymentProvider(_fake()), prep, key, monkeypatch)
    reserved = _operations(engine, prep.preparation_id)

    other = _fake(OTHER_ACCOUNT_SCOPE)
    refused = _submit(_service(session_factory, DarajaPaymentProvider(other)), prep, key=key)
    assert refused.status == "integration_account_mismatch", refused
    assert _operations(engine, prep.preparation_id) == reserved
    assert other.calls == []

    original = _fake(TEST_ACCOUNT_SCOPE)
    resumed = _submit(_service(session_factory, DarajaPaymentProvider(original)), prep, key=key)
    assert resumed.status == "acknowledged", resumed
    assert original.received_scopes == [TEST_ACCOUNT_SCOPE]


# --- Database: approved-account enforcement (direct SQL) ---------------------------------------


def _expect(engine: Engine, sqlstate: str, statement: str, **params: Any) -> None:
    with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate, raised.value


def test_direct_inserts_must_carry_exactly_the_approved_account(
    prepared: Callable[..., Prepared], engine: Engine
) -> None:
    prep = prepared(TEST_ACCOUNT_SCOPE)
    # A complete, internally consistent scope that is simply not the approved one.
    _expect(
        engine,
        RESTRICT_VIOLATION,
        INSERT,
        **_insert_params(prep, **_scope_columns(OTHER_ACCOUNT_SCOPE)),
    )
    assert _operations(engine, prep.preparation_id) == []
    with engine.begin() as connection:  # the approved one is admitted
        connection.execute(text(INSERT), _insert_params(prep))
    assert len(_operations(engine, prep.preparation_id)) == 1


def test_direct_inserts_for_a_legacy_v1_approval_are_refused(
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:  # a v1 preparation, as before E3.6b.3b
        _legacy_rules(patch)
        intent, approval_id = approved(None)
        result = preparations.prepare(approval_id, intent=intent)
        assert result.status == "ready", result
    prep = Prepared(intent, approval_id, result)

    _expect(engine, RESTRICT_VIOLATION, INSERT, **_insert_params(prep))
    assert _operations(engine, prep.preparation_id) == []


def _tamper_approved_scope(engine: Engine, approval_id: str, path: str, value: str) -> Any:
    """Rewrite the approved payload in place (bypassing its immutability), uncommitted."""

    connection = engine.connect()
    transaction = connection.begin()
    connection.execute(
        text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
    )
    connection.execute(
        text(
            "UPDATE approval_requests SET payment_payload ="
            f" jsonb_set(payment_payload, '{path}', CAST(:v AS jsonb))"
            " WHERE approval_id = :a"
        ),
        {"v": value, "a": approval_id},
    )
    connection.execute(
        text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
    )
    return connection, transaction


@pytest.mark.parametrize(
    ("path", "value"),
    [
        # Fields of another account under the approved hash: a hash-only check would pass.
        ("{account_scope,integration_account}", json.dumps("SYN-ACCOUNT-B")),
        ("{account_scope,collection_account}", json.dumps("SYN-ACCOUNT-B")),
        ("{account_scope,environment}", json.dumps("production")),
        ("{account_scope,provider}", json.dumps("airtel")),
        ("{account_scope,transaction_type}", json.dumps("CustomerBuyGoodsOnline")),
        ("{account_scope,scope_hash}", json.dumps("0" * 64)),
        # Type confusion: the same text, but not a JSON string / number.
        ("{account_scope,scope_version}", json.dumps("1")),
        ("{payload_version}", json.dumps("2")),
        ("{payload_version}", "1"),
        ("{account_scope}", json.dumps("SYN-ACCOUNT-A")),
        ("{account_scope,extra}", json.dumps("x")),
    ],
)
def test_the_database_compares_every_approved_field_not_just_the_hash(
    prepared: Callable[..., Prepared], engine: Engine, path: str, value: str
) -> None:
    prep = prepared(TEST_ACCOUNT_SCOPE)
    connection, transaction = _tamper_approved_scope(engine, prep.approval_id, path, value)
    try:
        with pytest.raises(DBAPIError) as raised:
            connection.execute(text(INSERT), _insert_params(prep))
        assert getattr(raised.value.orig, "sqlstate", None) == RESTRICT_VIOLATION
    finally:
        transaction.rollback()
        connection.close()
    assert _operations(engine, prep.preparation_id) == []


def test_a_numeric_approved_account_never_matches_its_text(
    prepared: Callable[..., Prepared], engine: Engine
) -> None:
    numeric = dataclasses.replace(
        TEST_ACCOUNT_SCOPE, integration_account="174379", collection_account="174379"
    )
    prep = prepared(numeric)
    connection, transaction = _tamper_approved_scope(
        engine, prep.approval_id, "{account_scope,integration_account}", "174379"
    )
    try:
        with pytest.raises(DBAPIError) as raised:
            connection.execute(text(INSERT), _insert_params(prep, **_scope_columns(numeric)))
        assert getattr(raised.value.orig, "sqlstate", None) == RESTRICT_VIOLATION
    finally:
        transaction.rollback()
        connection.close()


# --- Migration 0022 and historical records -----------------------------------------------------


@pytest.fixture
def migrate(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    def run(target: str) -> None:
        with verified_connection(postgres_url) as connection:
            config = alembic_config(postgres_url, monkeypatch, connection=connection)
            if target == PREVIOUS:
                command.downgrade(config, target)
            else:
                command.upgrade(config, target)

    reset_disposable_schema(postgres_url, monkeypatch)
    try:
        yield run
    finally:
        reset_disposable_schema(postgres_url, monkeypatch)


def _strict_0021() -> str:
    from tests.integration.test_dispatch_account_scope import _migration_module

    return str(_migration_module().STRICT_FUNCTION)


def _migration_0022() -> Any:
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/0022_bind_dispatch_to_approved_account.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0022", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_0022_guard_keeps_every_line_of_the_0021_guard() -> None:
    migration = _migration_0022()
    assert migration.PREVIOUS_FUNCTION == _strict_0021()
    strict = [line.strip() for line in migration.STRICT_FUNCTION.splitlines()]
    position = 0
    for line in (line.strip() for line in migration.PREVIOUS_FUNCTION.splitlines()):
        assert line in strict[position:], line
        position = strict.index(line, position) + 1


def test_migration_0022_round_trips_and_restores_the_0021_guard_exactly(
    migrate: Any, engine: Engine
) -> None:
    assert _revision(engine) == HEAD
    strict = _guard_source(engine)
    migrate(PREVIOUS)
    assert _revision(engine) == PREVIOUS
    restored = _guard_source(engine)
    assert restored != strict
    assert restored.strip() in _strict_0021()
    migrate(HEAD)
    assert _revision(engine) == HEAD and _guard_source(engine) == strict


def _historical_v1(
    session_factory: sessionmaker[Session],
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    migrate: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    crossed: bool,
) -> tuple[Prepared, str]:
    """A v1 payment reserved (or dispatched) under 0021, before E3.6b.3b; then upgraded."""

    migrate(PREVIOUS)
    with monkeypatch.context() as patch:
        _legacy_rules(patch)
        intent, approval_id = approved(None)
        result = preparations.prepare(approval_id, intent=intent)
        assert result.status == "ready", result
        prep = Prepared(intent, approval_id, result)
        key = f"submit-{prep.preparation_id}"
        provider = DarajaPaymentProvider(_fake())
        if crossed:
            assert _submit(_service(session_factory, provider), prep, key=key).status == (
                "acknowledged"
            )
        else:
            _reserve_only(session_factory, provider, prep, key, patch)
    migrate(HEAD)
    return prep, key


def test_a_historical_v1_reservation_can_never_progress(
    session_factory: sessionmaker[Session],
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    migrate: Any,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep, key = _historical_v1(
        session_factory, approved, preparations, migrate, monkeypatch, crossed=False
    )
    digest = _payload_hash(engine, prep.approval_id)
    reserved = _operations(engine, prep.preparation_id)
    assert [row["status"] for row in reserved] == ["reserved"]
    fake = _fake()

    result = _submit(_service(session_factory, DarajaPaymentProvider(fake)), prep, key=key)

    assert result.status == "approval_account_unbound", result
    assert (result.dispatched, result.provider_call_may_have_occurred) == (False, False)
    assert fake.calls == []
    assert _operations(engine, prep.preparation_id) == reserved
    assert _evidence(engine, prep.attempt_id) == []
    # Nor by direct SQL, even with genuine submission_started evidence in place: only
    # the 0022 approved-account rule stands between this reservation and the boundary.
    evidence = PostgresExecutionEvidenceRepository(session_factory).record_submission_started(
        prep.attempt_id, claim_token=prep.token
    )
    _expect(
        engine,
        RESTRICT_VIOLATION,
        "UPDATE payment_dispatch_operations SET status = 'dispatch_started',"
        " dispatch_started_at = clock_timestamp(), submission_evidence_id = :e"
        " WHERE operation_id = :id",
        e=evidence.evidence.evidence_id,
        id=reserved[0]["operation_id"],
    )
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == ["reserved"]
    assert _payload_hash(engine, prep.approval_id) == digest  # never rewritten


def test_a_historical_v1_reservation_is_refused_at_continuation_before_the_boundary(
    session_factory: sessionmaker[Session],
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    migrate: Any,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep, key = _historical_v1(
        session_factory, approved, preparations, migrate, monkeypatch, crossed=False
    )
    entered: list[str] = []

    def no_boundary(*_args: object, **_kwargs: object) -> Any:
        entered.append("dispatch")
        raise AssertionError("a v1 reservation must be refused before the boundary phase")

    monkeypatch.setattr(PaymentSubmissionService, "_dispatch", no_boundary)
    result = _submit(_service(session_factory, DarajaPaymentProvider(_fake())), prep, key=key)

    assert result.status == "approval_account_unbound", result
    assert entered == []


def test_the_boundary_itself_refuses_an_unapproved_reserved_account(
    session_factory: sessionmaker[Session],
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    migrate: Any,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defence in depth: the boundary phase re-checks the approval on its own."""

    prep, _ = _historical_v1(
        session_factory, approved, preparations, migrate, monkeypatch, crossed=False
    )
    [row] = _operations(engine, prep.preparation_id)
    fake = _fake()
    service = _service(session_factory, DarajaPaymentProvider(fake))

    result = service._dispatch(  # noqa: SLF001 - the boundary phase, on its own
        prep.preparation_id, row["operation_id"], prep.token
    )

    assert result.status == "approval_account_unbound", result
    assert (result.dispatched, result.provider_call_may_have_occurred) == (False, False)
    assert fake.calls == []
    assert _operations(engine, prep.preparation_id) == [row]
    assert _evidence(engine, prep.attempt_id) == []


@pytest.mark.parametrize("adapter", ["no_scope", "other_scope", "same"])
def test_a_historical_crossed_v1_dispatch_still_replays_its_durable_state(
    session_factory: sessionmaker[Session],
    approved: Callable[..., tuple[PaymentIntent, str]],
    preparations: PaymentExecutionPreparationService,
    migrate: Any,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
) -> None:
    prep, key = _historical_v1(
        session_factory, approved, preparations, migrate, monkeypatch, crossed=True
    )
    operations = _operations(engine, prep.preparation_id)
    evidence = _evidence(engine, prep.attempt_id)
    requests: list[Any] = []
    if adapter == "same":
        provider: Any = DarajaPaymentProvider(_fake())
    else:
        provider, requests = _adapter(adapter)

    result = _submit(_service(session_factory, provider), prep, key=key)

    assert result.status == "acknowledged", result
    assert (result.replayed, result.dispatched) == (True, False)
    assert result.provider_call_may_have_occurred is True
    assert result.operation is not None
    assert result.operation.checkout_request_id is not None
    assert requests == []
    assert _operations(engine, prep.preparation_id) == operations
    assert _evidence(engine, prep.attempt_id) == evidence
    _never_complete(result)


def test_no_scope_column_or_approval_column_was_added(engine: Engine) -> None:
    with engine.connect() as connection:
        columns = {
            (row[0], row[1])
            for row in connection.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns"
                    " WHERE table_name IN ('approval_requests', 'payment_dispatch_operations')"
                )
            )
        }
    assert {name for table, name in columns if table == "payment_dispatch_operations"} >= set(
        SCOPE_COLUMNS
    )
    assert not [name for table, name in columns if table == "approval_requests" and "scope" in name]
