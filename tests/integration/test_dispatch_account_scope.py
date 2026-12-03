"""PostgreSQL tests: every governed dispatch is bound to an immutable account scope (E3.6b.3a).

The account a payment is sent through is read from the provider adapter before the
dispatch is reserved, stored with the reservation, compared again before the
``dispatch_started`` boundary, and passed to the adapter, which refuses to send through
any other account. Migration ``0021_bind_dispatch_account_scope`` makes the scope
complete, consistent with its attempt and immutable in the database; rows from before
0021 keep no scope and stay unknown.

Nothing reaches a network. Fixtures live in ``tests/integration/conftest.py``; these tests
skip unless ``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from alembic import command
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.daraja.client import DarajaProviderError, RealDarajaClient, StkPushResponse
from app.daraja.stk_push_query import StkPushQueryResult, transport_failure
from app.payments.account_scope import IntegrationAccountScope
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.execution_preparation import PaymentExecutionPreparationService
from app.payments.financial_outcome import FinancialOutcomeAuthorityService
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import DarajaPaymentProvider
from app.payments.stk_query_evidence import AttemptNotQueryableError, StkQueryEvidenceService
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import (
    OTHER_ACCOUNT_SCOPE,
    SANDBOX_SCOPE,
    TEST_ACCOUNT_SCOPE,
)
from tests.identity_fixtures import verified_human
from tests.integration.postgres_support import alembic_config, reset_disposable_schema
from tests.integration.postgres_target import verified_connection
from tests.integration.test_callback_intake import ISSUER_B, _dispatched_by
from tests.integration.test_callback_intake import TRUSTED as ISSUERS_ABC
from tests.integration.test_execution_handoff import FakeDaraja as HandoffDaraja
from tests.integration.test_payment_submission import (
    AUTHENTICATOR,
    MERCHANT_ID,
    RESTRICT_VIOLATION,
    SECOND_EXECUTOR,
    SECOND_WORKER,
    TRUSTED,
    WORKER,
    FakeDaraja,
    Prepared,
    _approved,
    _evidence,
    _executor,
    _fresh_checkout_id,  # noqa: F401 - autouse: a fresh CheckoutRequestID per test
    _intent,
    _operations,
    _submit,
    no_live_payment_path,  # noqa: F401 - autouse: the legacy payment path is forbidden
)
from tests.unit.test_daraja_client import sandbox_settings

CHECK_VIOLATION = "23514"
BEFORE_SCOPE = "0020_full_correlation_check"
SCOPED = "0021_bind_dispatch_account_scope"
SCOPE_COLUMNS = (
    "account_scope_version",
    "account_provider",
    "account_rail",
    "account_environment",
    "account_integration_id",
    "account_collection_id",
    "account_transaction_type",
    "account_scope_hash",
)
SECRETS = ("consumer-key", "consumer-secret", "passkey", "encrypted-credential", "sandbox-token")


@pytest.fixture
def approvals(session_factory: sessionmaker[Session]) -> PostgresApprovalRepository:
    return PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)


@pytest.fixture
def prepared(
    session_factory: sessionmaker[Session], approvals: PostgresApprovalRepository
) -> Callable[..., Prepared]:
    preparations = PaymentExecutionPreparationService(
        session_factory, worker_id=WORKER, trusted_reviewer_issuers=TRUSTED
    )

    def make(scope: IntegrationAccountScope | None = TEST_ACCOUNT_SCOPE) -> Prepared:
        intent = _intent(account_scope=scope)  # the approved account (E3.6b.3b)
        approval_id = _approved(approvals, intent)
        result = preparations.prepare(approval_id, intent=intent)
        assert result.status == "ready", result
        return Prepared(intent, approval_id, result)

    return make


def _service(session_factory: sessionmaker[Session], provider: Any) -> PaymentSubmissionService:
    return PaymentSubmissionService(
        session_factory,
        worker_id=WORKER,
        provider=provider,
        execution_authenticator=AUTHENTICATOR,
    )


def _fake(scope: IntegrationAccountScope | None = TEST_ACCOUNT_SCOPE) -> FakeDaraja:
    fake = FakeDaraja()
    fake.account_scope = scope
    return fake


def _scope_row(engine: Engine, preparation_id: str) -> dict[str, Any]:
    [row] = _operations(engine, preparation_id)
    return {name: row[name] for name in SCOPE_COLUMNS}


def _scope_columns(scope: IntegrationAccountScope) -> dict[str, Any]:
    return {
        "account_scope_version": scope.scope_version,
        "account_provider": scope.provider,
        "account_rail": scope.rail,
        "account_environment": scope.environment,
        "account_integration_id": scope.integration_account,
        "account_collection_id": scope.collection_account,
        "account_transaction_type": scope.transaction_type,
        "account_scope_hash": scope.scope_hash,
    }


def _never_complete(result: Any) -> None:
    assert result.completion_established is False
    assert result.settlement_established is False
    assert result.resubmission_safe is False


def _nothing_written(engine: Engine, prep: Prepared) -> None:
    assert _operations(engine, prep.preparation_id) == []
    assert _evidence(engine, prep.attempt_id) == []


def _reserve_only(
    session_factory: sessionmaker[Session],
    provider: Any,
    prep: Prepared,
    key: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commit a ``reserved`` operation and stop before the boundary (a crash)."""

    class _Crash(BaseException):
        pass

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash

    with monkeypatch.context() as patch:
        patch.setattr(PaymentSubmissionService, "_dispatch", crash)
        with pytest.raises(_Crash):
            _submit(_service(session_factory, provider), prep, key=key)


# --- Binding at reservation -----------------------------------------------------------------


def test_reservation_binds_the_adapters_scope_and_sends_through_it(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    fake = _fake()
    prep = prepared()

    result = _submit(_service(session_factory, DarajaPaymentProvider(fake)), prep)

    assert result.status == "acknowledged", result
    _never_complete(result)
    assert result.operation is not None
    assert result.operation.account_scope == TEST_ACCOUNT_SCOPE
    assert _scope_row(engine, prep.preparation_id) == _scope_columns(TEST_ACCOUNT_SCOPE)
    assert fake.received_scopes == [TEST_ACCOUNT_SCOPE]
    assert len(fake.calls) == 1


def test_the_bound_scope_equals_the_request_actually_sent(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    payloads: list[dict[str, Any]] = []
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "CheckoutRequestID": f"ws_CO_e36b3a_{uuid4().hex}",
                "MerchantRequestID": MERCHANT_ID,
                "ResponseCode": "0",
                "ResponseDescription": "Accepted",
            },
        )

    client = RealDarajaClient(
        settings=sandbox_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    prep = prepared(SANDBOX_SCOPE)  # the real client's account was approved

    result = _submit(_service(session_factory, DarajaPaymentProvider(client)), prep)

    assert result.status == "acknowledged", result
    scope = result.operation.account_scope if result.operation else None
    assert scope is not None and scope == client.integration_account_scope()
    [payload] = payloads
    assert payload["BusinessShortCode"] == scope.integration_account
    assert payload["PartyB"] == scope.collection_account
    assert payload["TransactionType"] == scope.transaction_type
    assert scope.environment == "sandbox" and set(hosts) == {"sandbox.safaricom.co.ke"}
    # No credential is persisted anywhere for this payment.
    stored = json.dumps(
        [_operations(engine, prep.preparation_id), _evidence(engine, prep.attempt_id)],
        default=str,
    )
    assert not [secret for secret in SECRETS if secret in stored]


def test_the_account_is_approved_with_the_payment_not_chosen_at_reservation(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    # Account A was approved (E3.6b.3b); the adapter reports B at reservation.
    prep = prepared()
    with engine.connect() as connection:
        columns = {
            row[0]
            for row in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'payment_execution_preparations'"
                )
            )
        }
    assert not [name for name in columns if name.startswith("account_")]
    fake = _fake(OTHER_ACCOUNT_SCOPE)

    result = _submit(_service(session_factory, DarajaPaymentProvider(fake)), prep)

    # Before E3.6b.3b this dispatched through B; now nothing is reserved or sent.
    assert result.status == "integration_account_not_approved", result
    assert result.operation is None
    _nothing_written(engine, prep)
    assert fake.calls == []


def test_a_missing_adapter_scope_refuses_reservation(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    fake = _fake(None)
    prep = prepared()

    result = _submit(_service(session_factory, DarajaPaymentProvider(fake)), prep)

    assert result.status == "integration_account_unavailable", result
    assert (result.dispatched, result.provider_call_may_have_occurred) == (False, False)
    _never_complete(result)
    _nothing_written(engine, prep)
    assert fake.calls == []


@pytest.mark.parametrize(
    "changes",
    [{"provider": "airtel"}, {"rail": "airtel_money"}, {"provider": "pesapal", "rail": "card"}],
    ids=["provider", "rail", "both"],
)
def test_a_scope_for_another_provider_or_rail_refuses_reservation(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    changes: dict[str, str],
) -> None:
    fake = _fake(dataclasses.replace(TEST_ACCOUNT_SCOPE, **changes))  # type: ignore[arg-type]
    prep = prepared()

    result = _submit(_service(session_factory, DarajaPaymentProvider(fake)), prep)

    # Another provider or rail is never the approved account (E3.6b.3b).
    assert result.status == "integration_account_not_approved", result
    assert result.dispatched is False
    _nothing_written(engine, prep)
    assert fake.calls == []


def test_an_adapter_returning_a_lookalike_is_treated_as_having_no_scope(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    class Lookalike:
        calls = 0

        def integration_account_scope(self) -> Any:
            return json.loads(TEST_ACCOUNT_SCOPE.canonical_json())

        def initiate_payment(self, **_kwargs: object) -> Any:
            Lookalike.calls += 1
            raise AssertionError("never sent")

        def check_transaction_status(self, reference: str) -> Any:
            raise AssertionError("not used")

    prep = prepared()
    result = _submit(_service(session_factory, Lookalike()), prep)

    assert result.status == "integration_account_unavailable"
    _nothing_written(engine, prep)
    assert Lookalike.calls == 0


# --- The boundary ---------------------------------------------------------------------------


def test_a_changed_account_cannot_cross_the_boundary_and_the_original_can_continue(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()
    key = f"submit-{prep.preparation_id}"
    original = _fake(TEST_ACCOUNT_SCOPE)
    _reserve_only(session_factory, DarajaPaymentProvider(original), prep, key, monkeypatch)
    reserved = _operations(engine, prep.preparation_id)
    assert [row["status"] for row in reserved] == ["reserved"]

    changed = _fake(OTHER_ACCOUNT_SCOPE)
    refused = _submit(_service(session_factory, DarajaPaymentProvider(changed)), prep, key=key)

    assert refused.status == "integration_account_mismatch", refused
    assert (refused.dispatched, refused.provider_call_may_have_occurred) == (False, False)
    _never_complete(refused)
    assert _operations(engine, prep.preparation_id) == reserved  # unchanged, still reserved
    assert _evidence(engine, prep.attempt_id) == []
    assert changed.calls == []

    # An adapter with no scope cannot continue it either.
    missing = _fake(None)
    assert (
        _submit(_service(session_factory, DarajaPaymentProvider(missing)), prep, key=key).status
        == "integration_account_unavailable"
    )
    assert _operations(engine, prep.preparation_id) == reserved

    # The original account, with the same submission identity, continues exactly once.
    resumed = _submit(_service(session_factory, DarajaPaymentProvider(original)), prep, key=key)
    assert resumed.status == "acknowledged", resumed
    assert resumed.operation is not None
    assert resumed.operation.account_scope == TEST_ACCOUNT_SCOPE
    assert original.received_scopes == [TEST_ACCOUNT_SCOPE]
    # Another submission key is still refused, and nothing is resent.
    again = _submit(_service(session_factory, DarajaPaymentProvider(original)), prep)
    assert again.status in ("dispatch_exists", "acknowledged") and again.dispatched is False
    assert len(original.calls) == 1


def test_the_boundary_check_runs_inside_the_locked_transaction(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope changes between reservation and boundary within one service call."""

    class Flipping(DarajaPaymentProvider):
        reports = 0

        def integration_account_scope(self) -> IntegrationAccountScope | None:
            Flipping.reports += 1
            return TEST_ACCOUNT_SCOPE if Flipping.reports == 1 else OTHER_ACCOUNT_SCOPE

    fake = _fake(TEST_ACCOUNT_SCOPE)
    prep = prepared()

    result = _submit(_service(session_factory, Flipping(fake)), prep)

    assert result.status == "integration_account_mismatch", result
    assert [row["status"] for row in _operations(engine, prep.preparation_id)] == ["reserved"]
    assert _evidence(engine, prep.attempt_id) == []
    assert fake.calls == []


def test_a_mismatch_immediately_before_sending_sends_nothing_and_is_never_retried(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    """The adapter reports A, but the client would build the request for B."""

    class Misreporting(DarajaPaymentProvider):
        def integration_account_scope(self) -> IntegrationAccountScope | None:
            return TEST_ACCOUNT_SCOPE

    fake = _fake(OTHER_ACCOUNT_SCOPE)
    prep = prepared()
    service = _service(session_factory, Misreporting(fake))

    result = _submit(service, prep)

    assert result.status == "uncertain", result
    _never_complete(result)
    assert result.operation is not None
    assert result.operation.failure_classification == "integration_account_mismatch"
    assert result.operation.account_scope == TEST_ACCOUNT_SCOPE
    assert fake.calls == []  # no STK Push (or OAuth) request was built or sent
    rows = _evidence(engine, prep.attempt_id)
    assert [row["evidence_type"] for row in rows] == ["submission_started", "outcome_unknown"]
    assert rows[1]["uncertainty_reason"] == "unexpected_error"
    # Conservative: past the boundary nothing is ever resent.
    replay = _submit(service, prep)
    assert (replay.status, replay.dispatched) == ("uncertain", False)
    assert fake.calls == []


def test_the_real_client_refuses_before_any_http_when_its_scope_differs(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    client = RealDarajaClient(
        settings=sandbox_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    class Misreporting(DarajaPaymentProvider):
        def integration_account_scope(self) -> IntegrationAccountScope | None:
            return dataclasses.replace(
                TEST_ACCOUNT_SCOPE, environment="sandbox", integration_account="SYN-ELSEWHERE"
            )

    # The adapter misreports exactly the approved account; the client's own differs.
    prep = prepared(
        dataclasses.replace(
            TEST_ACCOUNT_SCOPE, environment="sandbox", integration_account="SYN-ELSEWHERE"
        )
    )
    result = _submit(_service(session_factory, Misreporting(client)), prep)

    assert result.status == "uncertain"
    assert result.operation is not None
    assert result.operation.failure_classification == "integration_account_mismatch"
    assert requests == []


def test_handoff_reports_a_scope_refusal_as_not_dispatched(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    from tests.integration.test_execution_handoff import _approved, _handoff, _key
    from tests.integration.test_execution_handoff import _executor as handoff_executor

    handoff_daraja = HandoffDaraja()
    handoff_daraja.account_scope = None
    approval_id = _approved(session_factory)

    outcome = _handoff(session_factory, handoff_daraja).execute(
        approval_id, executor=handoff_executor(), submission_key=_key()
    )

    assert outcome.submission_status == "integration_account_unavailable"
    assert outcome.category == "prepared_not_dispatched"
    assert outcome.provider_call_attempted is False
    assert outcome.operator_intervention_required is True
    assert handoff_daraja.calls == []


# --- Database guarantees (direct SQL, bypassing the application) ----------------------------


def _expect(engine: Engine, sqlstate: str, statement: str, **params: Any) -> None:
    with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate, raised.value


INSERT = (
    "INSERT INTO payment_dispatch_operations (operation_id, preparation_id, intent_key,"
    " approval_id, payload_hash, claim_id, attempt_id, submission_key, status,"
    " executor_worker, requested_by_issuer, requested_by_subject,"
    " requested_by_authentication_method, requested_by_principal_type, reserved_at, "
    + ", ".join(SCOPE_COLUMNS)
    + ") SELECT :op, preparation_id, intent_key, approval_id, payload_hash, claim_id,"
    " attempt_id, :submission, 'reserved', :worker, 'issuer', 'subject', 'oidc_jwks',"
    " 'application', clock_timestamp(), "
    + ", ".join(f":{name}" for name in SCOPE_COLUMNS)
    + " FROM payment_execution_preparations WHERE preparation_id = :prep"
)


def _insert_params(prep: Prepared, **scope: Any) -> dict[str, Any]:
    return {
        "op": str(uuid4()),
        "submission": f"direct-{uuid4()}",
        "worker": WORKER,
        "prep": prep.preparation_id,
        **_scope_columns(TEST_ACCOUNT_SCOPE),
        **scope,
    }


INVALID_SCOPES: tuple[dict[str, object], ...] = (
    *(dict[str, object]({name: None}) for name in SCOPE_COLUMNS),  # any one field missing
    {"account_environment": "staging"},
    {"account_scope_version": 2},
    {"account_scope_hash": "abc"},
    {"account_integration_id": ""},
)
"""Rejected by both layers: the trigger (first) and the CHECK constraint on its own."""


def test_direct_inserts_need_a_complete_valid_scope_for_the_attempts_provider(
    prepared: Callable[..., Prepared], engine: Engine
) -> None:
    prep = prepared()
    # BEFORE triggers run before constraints, so the trigger refuses every one of these.
    attempts: list[dict[str, object]] = [
        dict.fromkeys(SCOPE_COLUMNS),  # no scope at all (allowed only for old rows)
        *INVALID_SCOPES,
        {"account_scope_hash": "0" * 64},
        {"account_integration_id": "SYN-ACCOUNT-Z"},  # the hash no longer matches
        {"account_collection_id": "SYN-ACCOUNT-Z"},
        {"account_transaction_type": "CustomerBuyGoodsOnline"},
        {"account_scope_hash": TEST_ACCOUNT_SCOPE.scope_hash.upper()},
        {"account_integration_id": "SYN ACCOUNT"},  # outside the scope alphabet
        {"account_collection_id": 'SYN"A'},
        # Consistent scopes for another provider or rail than the attempt's.
        _scope_columns(dataclasses.replace(TEST_ACCOUNT_SCOPE, provider="airtel")),
        _scope_columns(dataclasses.replace(TEST_ACCOUNT_SCOPE, rail="airtel_money")),
    ]
    for scope in attempts:
        _expect(engine, RESTRICT_VIOLATION, INSERT, **_insert_params(prep, **scope))
    assert _operations(engine, prep.preparation_id) == []
    # The complete, correct scope is admitted.
    with engine.begin() as connection:
        connection.execute(text(INSERT), _insert_params(prep))
    assert _scope_row(engine, prep.preparation_id) == _scope_columns(TEST_ACCOUNT_SCOPE)


def test_scope_columns_can_never_change(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserved = prepared()
    _reserve_only(
        session_factory, DarajaPaymentProvider(_fake()), reserved, "scope-frozen", monkeypatch
    )
    done = prepared()
    _submit(_service(session_factory, DarajaPaymentProvider(_fake())), done)
    other = _scope_columns(OTHER_ACCOUNT_SCOPE)
    for prep in (reserved, done):
        [row] = _operations(engine, prep.preparation_id)
        for name in SCOPE_COLUMNS:
            _expect(
                engine,
                RESTRICT_VIOLATION,
                f"UPDATE payment_dispatch_operations SET {name} = :v WHERE operation_id = :id",
                v=other[name],
                id=row["operation_id"],
            )
        # Replacing the whole scope consistently is refused too.
        assignments = ", ".join(f"{name} = :{name}" for name in SCOPE_COLUMNS)
        _expect(
            engine,
            RESTRICT_VIOLATION,
            f"UPDATE payment_dispatch_operations SET {assignments} WHERE operation_id = :id",
            id=row["operation_id"],
            **other,
        )
        assert _scope_row(engine, prep.preparation_id) == _scope_columns(TEST_ACCOUNT_SCOPE)


def test_the_check_constraint_holds_without_the_trigger(
    prepared: Callable[..., Prepared], engine: Engine
) -> None:
    prep = prepared()
    for scope in INVALID_SCOPES:
        with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
            connection.execute(
                text(
                    "ALTER TABLE payment_dispatch_operations"
                    " DISABLE TRIGGER trg_payment_dispatch_operations_guard"
                )
            )
            connection.execute(text(INSERT), _insert_params(prep, **scope))
        assert getattr(raised.value.orig, "sqlstate", None) == CHECK_VIOLATION, scope
    with engine.connect() as connection:  # each ALTER was rolled back with its transaction
        enabled = connection.execute(
            text(
                "SELECT tgenabled FROM pg_trigger"
                " WHERE tgname = 'trg_payment_dispatch_operations_guard'"
            )
        ).scalar_one()
    assert enabled == "O"
    assert _operations(engine, prep.preparation_id) == []


def test_the_new_guard_keeps_every_line_of_the_0015_guard() -> None:
    migration = _migration_module()
    previous = migration.PREVIOUS_FUNCTION
    strict = migration.STRICT_FUNCTION
    original = _original_0015_function()
    assert previous == original.replace(
        "CREATE FUNCTION payment_dispatch_operations_guard()",
        "CREATE OR REPLACE FUNCTION payment_dispatch_operations_guard()",
    )
    strict_lines = [line.strip() for line in strict.splitlines()]
    position = 0
    for line in (line.strip() for line in previous.splitlines()):
        assert line in strict_lines[position:], line  # same order, nothing removed
        position = strict_lines.index(line, position) + 1


# --- Recovery --------------------------------------------------------------------------------


class ScopedQueryClient:
    def __init__(self, scope: IntegrationAccountScope | None) -> None:
        self.scope = scope
        self.queries: list[str] = []

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        return self.scope

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        self.queries.append(checkout_request_id)
        return transport_failure(checkout_request_id, "timeout")


def test_recovery_queries_only_through_the_dispatchs_own_account(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    prep = prepared()
    assert (
        _submit(_service(session_factory, DarajaPaymentProvider(_fake())), prep).status
        == "acknowledged"
    )
    evidence = PostgresExecutionEvidenceRepository(session_factory)
    before = _evidence(engine, prep.attempt_id)

    for client in (ScopedQueryClient(OTHER_ACCOUNT_SCOPE), ScopedQueryClient(None)):
        with pytest.raises(AttemptNotQueryableError) as raised:
            StkQueryEvidenceService(evidence, client).query_and_record(prep.claim_id)
        assert "SYN" not in str(raised.value)
        assert client.queries == []
    assert _evidence(engine, prep.attempt_id) == before

    same = ScopedQueryClient(TEST_ACCOUNT_SCOPE)
    StkQueryEvidenceService(evidence, same).query_and_record(prep.claim_id)
    assert len(same.queries) == 1


# --- Issuer boundary and collisions ---------------------------------------------------------


def test_another_issuer_learns_nothing_about_the_account(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    handoff_daraja = HandoffDaraja()
    approval_id = _dispatched_by(session_factory, handoff_daraja, ISSUER_B, f"ws_CO_{uuid4().hex}")
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT * FROM payment_dispatch_operations WHERE approval_id = :a"),
                {"a": approval_id},
            )
            .mappings()
            .one()
        )
    assert row["account_scope_hash"] == TEST_ACCOUNT_SCOPE.scope_hash
    # The scope carries no issuer: it never grants or implies authority.
    assert not [name for name in SCOPE_COLUMNS if "issuer" in name]

    service = FinancialOutcomeAuthorityService(
        session_factory, trusted_operator_issuers=ISSUERS_ABC
    )
    stranger = verified_human("operator-scope", issuer=next(iter(ISSUERS_ABC - {ISSUER_B})))
    assert service.assess(approval_id, operator=stranger) is None
    assert service.assess(str(uuid4()), operator=stranger) is None
    own = service.assess(approval_id, operator=verified_human("owner-b", issuer=ISSUER_B))
    assert own is not None
    shown = repr(own)
    assert TEST_ACCOUNT_SCOPE.integration_account not in shown
    assert TEST_ACCOUNT_SCOPE.scope_hash not in shown


def test_another_account_cannot_attach_an_identifier_owned_by_another_payment(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    checkout = f"ws_CO_e36b3a_{uuid4().hex}"

    def accepted() -> StkPushResponse:
        return StkPushResponse(
            checkout_request_id=checkout,
            merchant_request_id=MERCHANT_ID,
            response_code="0",
            response_description="Accepted",
            raw_response={
                "CheckoutRequestID": checkout,
                "MerchantRequestID": MERCHANT_ID,
                "ResponseCode": "0",
            },
        )

    first, second = _fake(TEST_ACCOUNT_SCOPE), _fake(OTHER_ACCOUNT_SCOPE)
    first.behavior = second.behavior = accepted
    a, b = prepared(), prepared(OTHER_ACCOUNT_SCOPE)

    assert _submit(_service(session_factory, DarajaPaymentProvider(first)), a).status == (
        "acknowledged"
    )
    collided = _submit(_service(session_factory, DarajaPaymentProvider(second)), b)

    # Ownership is per provider identifier, not per account: never transferred.
    assert collided.status == "uncertain"
    assert collided.operation is not None
    assert collided.operation.failure_classification == "provider_identifier_collision"
    assert collided.operation.checkout_request_id is None
    assert collided.operation.account_scope == OTHER_ACCOUNT_SCOPE


# --- Migration, historical rows and downgrade -----------------------------------------------


def _migration_module() -> Any:
    import importlib.util
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2] / "alembic/versions/0021_bind_dispatch_account_scope.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0021", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _original_0015_function() -> str:
    import ast
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/0015_create_payment_dispatch_operations.py"
    )
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == (
            "POSTGRES_GUARD_FUNCTIONS"
        ):
            value = node.value.elts[0]  # type: ignore[attr-defined]
            return str(value.value)
    raise AssertionError("0015 guard function not found")


@pytest.fixture
def migrate(postgres_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Migrate the disposable database; always restore a fresh head afterwards."""

    def run(target: str, *, discard: bool = False) -> None:
        with verified_connection(postgres_url) as connection:
            config = alembic_config(
                postgres_url,
                monkeypatch,
                connection=connection,
                discard_dispatch_account_scope=discard,
            )
            if target == BEFORE_SCOPE:
                command.downgrade(config, target)
            else:
                command.upgrade(config, target)

    reset_disposable_schema(postgres_url, monkeypatch)
    try:
        yield run
    finally:
        reset_disposable_schema(postgres_url, monkeypatch)


def _revision(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar())


def _guard_source(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text(
                    "SELECT prosrc FROM pg_proc WHERE proname = 'payment_dispatch_operations_guard'"
                )
            ).scalar_one()
        )


def test_historical_reservations_stay_unknown_and_can_never_be_dispatched(
    migrate: Any,
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
) -> None:
    migrate(BEFORE_SCOPE)
    original_guard = _guard_source(engine)
    historical = prepared()
    with engine.begin() as connection:  # a reservation written under 0020
        connection.execute(
            text(
                "INSERT INTO payment_dispatch_operations (operation_id, preparation_id,"
                " intent_key, approval_id, payload_hash, claim_id, attempt_id, submission_key,"
                " status, executor_worker, requested_by_issuer, requested_by_subject,"
                " requested_by_authentication_method, requested_by_principal_type, reserved_at)"
                " SELECT :op, preparation_id, intent_key, approval_id, payload_hash, claim_id,"
                " attempt_id, :key, 'reserved', :worker, 'issuer', 'subject', 'oidc_jwks',"
                " 'application', clock_timestamp() FROM payment_execution_preparations"
                " WHERE preparation_id = :prep"
            ),
            {
                "op": str(uuid4()),
                "key": f"submit-{historical.preparation_id}",
                "worker": WORKER,
                "prep": historical.preparation_id,
            },
        )

    migrate(SCOPED)
    assert _revision(engine) == SCOPED
    assert _scope_row(engine, historical.preparation_id) == dict.fromkeys(SCOPE_COLUMNS)
    [row] = _operations(engine, historical.preparation_id)

    # Readable, and explicitly unknown.
    service = _service(session_factory, DarajaPaymentProvider(_fake()))
    record = service.get_operation(historical.preparation_id)
    assert record is not None and record.account_scope is None
    # Never patched from configuration: not one column, not the whole scope.
    current = _scope_columns(TEST_ACCOUNT_SCOPE)
    _expect(
        engine,
        RESTRICT_VIOLATION,
        "UPDATE payment_dispatch_operations SET account_rail = 'mpesa' WHERE operation_id = :id",
        id=row["operation_id"],
    )
    assignments = ", ".join(f"{name} = :{name}" for name in SCOPE_COLUMNS)
    _expect(
        engine,
        RESTRICT_VIOLATION,
        f"UPDATE payment_dispatch_operations SET {assignments} WHERE operation_id = :id",
        id=row["operation_id"],
        **current,
    )
    # It can never cross the boundary: neither through the service...
    fake = _fake()
    continued = _submit(
        _service(session_factory, DarajaPaymentProvider(fake)),
        historical,
        key=f"submit-{historical.preparation_id}",
    )
    assert continued.status == "integration_account_mismatch", continued
    assert fake.calls == []
    # ...nor by direct SQL with its submission evidence in place.
    _expect(
        engine,
        RESTRICT_VIOLATION,
        "UPDATE payment_dispatch_operations SET status = 'dispatch_started',"
        " dispatch_started_at = clock_timestamp(), submission_evidence_id = :e"
        " WHERE operation_id = :id",
        e=str(uuid4()),
        id=row["operation_id"],
    )
    assert _scope_row(engine, historical.preparation_id) == dict.fromkeys(SCOPE_COLUMNS)

    # Downgrade with no scoped row restores the 0015 guard exactly.
    migrate(BEFORE_SCOPE)
    assert _revision(engine) == BEFORE_SCOPE
    assert _guard_source(engine) == original_guard
    with engine.connect() as connection:
        columns = {
            r[0]
            for r in connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'payment_dispatch_operations'"
                )
            )
        }
    assert not columns & set(SCOPE_COLUMNS)


def test_downgrade_refuses_while_any_reservation_has_a_scope(
    migrate: Any,
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
) -> None:
    prep = prepared()
    assert (
        _submit(_service(session_factory, DarajaPaymentProvider(_fake())), prep).status
        == "acknowledged"
    )
    guard = _guard_source(engine)

    with pytest.raises(Exception, match="attribution"):
        migrate(BEFORE_SCOPE)

    # The whole downgrade rolled back: still at the head (0022 reverts with it).
    assert _revision(engine) == "0022_approved_account_binding"
    assert _guard_source(engine) == guard
    assert _scope_row(engine, prep.preparation_id) == _scope_columns(TEST_ACCOUNT_SCOPE)
    # Only an explicit, harness-only opt-in discards it (disposable database).
    migrate(BEFORE_SCOPE, discard=True)
    assert _revision(engine) == BEFORE_SCOPE


# --- Replay ordering (Codex P2 on PR #47) ------------------------------------------------------
#
# A replay of an operation that already crossed the provider boundary must report its
# durable state whatever account the current adapter reports (none, or another one): the
# scope gates only a new reservation and the continuation of a ``reserved`` one.

REPLAYED_STATUS = {
    "acknowledged": "acknowledged",
    "provider_rejected": "provider_rejected",
    "uncertain": "uncertain",
    "dispatch_started": "dispatch_in_doubt",
}


class _Crash(BaseException):
    """Simulates the process dying right after the boundary committed."""


def _recording_client(shortcode: str | None) -> tuple[RealDarajaClient, list[httpx.Request]]:
    """A real Daraja client whose every HTTP request (OAuth included) is recorded."""

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    settings = sandbox_settings().model_copy(update={"daraja_shortcode": shortcode})
    client = RealDarajaClient(
        settings=settings, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    return client, requests


def _adapter(kind: str) -> tuple[Any, list[httpx.Request]]:
    """``no_scope``: no shortcode configured; ``other_scope``: a different sandbox account."""

    client, requests = _recording_client(None if kind == "no_scope" else "600000")
    assert (client.integration_account_scope() is None) == (kind == "no_scope")
    assert client.integration_account_scope() != TEST_ACCOUNT_SCOPE
    return DarajaPaymentProvider(client), requests


def _durable(
    state: str,
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Prepared, str]:
    """A payment whose dispatch, under the test account, ended in ``state``."""

    prep = prepared()
    key = f"submit-{prep.preparation_id}"
    fake = _fake()
    checkout = f"ws_CO_e36b3a_{uuid4().hex}"
    if state == "provider_rejected":
        fake.behavior = lambda: StkPushResponse(
            checkout_request_id=checkout,
            merchant_request_id=MERCHANT_ID,
            response_code="1032",
            response_description="Request cancelled by user",
            raw_response={
                "CheckoutRequestID": checkout,
                "MerchantRequestID": MERCHANT_ID,
                "ResponseCode": "1032",
            },
        )
    elif state == "uncertain":

        def timeout() -> StkPushResponse:
            raise DarajaProviderError("timed out", error_category="timeout")

        fake.behavior = timeout
    service = _service(session_factory, DarajaPaymentProvider(fake))
    if state == "dispatch_started":

        def crash(*_args: object, **_kwargs: object) -> Any:
            raise _Crash

        with monkeypatch.context() as patch:
            patch.setattr(PaymentSubmissionService, "_call_provider", crash)
            with pytest.raises(_Crash):
                _submit(service, prep, key=key)
    else:
        _submit(service, prep, key=key)
    stored = service.get_operation(prep.preparation_id)
    assert stored is not None and stored.status == state, stored
    return prep, key


@pytest.mark.parametrize("adapter", ["no_scope", "other_scope"])
@pytest.mark.parametrize("state", list(REPLAYED_STATUS))
def test_a_crossed_dispatch_replays_its_durable_state_whatever_the_adapter_account(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    adapter: str,
) -> None:
    prep, key = _durable(state, session_factory, prepared, monkeypatch)
    stored = _service(session_factory, DarajaPaymentProvider(_fake())).get_operation(
        prep.preparation_id
    )
    assert stored is not None and stored.account_scope == TEST_ACCOUNT_SCOPE
    operations = _operations(engine, prep.preparation_id)
    evidence = _evidence(engine, prep.attempt_id)
    provider, requests = _adapter(adapter)

    result = _submit(_service(session_factory, provider), prep, key=key)

    assert result.status == REPLAYED_STATUS[state], result
    assert (result.replayed, result.dispatched) == (True, False)
    assert result.provider_call_may_have_occurred is True  # the original call may have
    assert result.operation == stored  # exactly the durable record, scope included
    if state in ("acknowledged", "provider_rejected"):
        assert result.operation is not None
        assert result.operation.checkout_request_id is not None
        assert result.operation.merchant_request_id == MERCHANT_ID
    _never_complete(result)
    assert requests == []  # no OAuth and no STK Push request
    assert _operations(engine, prep.preparation_id) == operations  # nothing overwritten
    assert _evidence(engine, prep.attempt_id) == evidence  # no fabricated evidence


@pytest.mark.parametrize("adapter", ["no_scope", "other_scope"])
def test_another_submission_key_on_a_crossed_dispatch_reports_it_exists(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
) -> None:
    prep, _ = _durable("acknowledged", session_factory, prepared, monkeypatch)
    operations = _operations(engine, prep.preparation_id)
    provider, requests = _adapter(adapter)
    service = _service(session_factory, provider)

    other_key = _submit(service, prep, key=f"other-{prep.preparation_id}")
    malformed = _submit(service, prep, key="not a key")

    assert other_key.status == "dispatch_exists", other_key
    assert other_key.provider_call_may_have_occurred is True
    assert other_key.operation is not None and other_key.operation.status == "acknowledged"
    assert malformed.status == "invalid_submission_key" and malformed.operation is None
    _never_complete(other_key)
    assert requests == []
    assert _operations(engine, prep.preparation_id) == operations


@pytest.mark.parametrize("adapter", ["no_scope", "other_scope"])
def test_unauthorized_replays_disclose_nothing_whatever_the_adapter_account(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
) -> None:
    prep, key = _durable("acknowledged", session_factory, prepared, monkeypatch)
    operations = _operations(engine, prep.preparation_id)
    provider, requests = _adapter(adapter)
    owner = _service(session_factory, provider)
    second = PaymentSubmissionService(
        session_factory,
        worker_id=SECOND_WORKER,
        provider=provider,
        execution_authenticator=AUTHENTICATOR,
    )

    outcomes = {
        "wrong_token": _submit(owner, prep, key=key, token="not-the-claim-token"),
        "other_principal_for_this_worker": _submit(
            owner, prep, key=key, executor=_executor(subject=SECOND_EXECUTOR)
        ),
        "not_the_claim_owner": _submit(
            second, prep, key=key, executor=_executor(subject=SECOND_EXECUTOR)
        ),
        "unverified_executor": _submit(owner, prep, key=key, executor=object()),
    }

    assert {name: result.status for name, result in outcomes.items()} == {
        "wrong_token": "claim_token_invalid",
        "other_principal_for_this_worker": "execution_not_authorized",
        "not_the_claim_owner": "claim_not_owned",
        "unverified_executor": "execution_not_authorized",
    }
    for result in outcomes.values():
        assert result.operation is None  # nothing about the dispatch is disclosed
        assert (result.dispatched, result.provider_call_may_have_occurred) == (False, False)
        _never_complete(result)
    assert requests == []
    assert _operations(engine, prep.preparation_id) == operations


def test_a_reserved_operation_continues_only_under_its_own_account(
    session_factory: sessionmaker[Session],
    prepared: Callable[..., Prepared],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prep = prepared()
    key = f"submit-{prep.preparation_id}"
    _reserve_only(session_factory, DarajaPaymentProvider(_fake()), prep, key, monkeypatch)
    reserved = _operations(engine, prep.preparation_id)

    for kind, status in (
        ("no_scope", "integration_account_unavailable"),
        ("other_scope", "integration_account_mismatch"),
    ):
        provider, requests = _adapter(kind)
        refused = _submit(_service(session_factory, provider), prep, key=key)
        assert refused.status == status, refused
        assert (refused.dispatched, refused.provider_call_may_have_occurred) == (False, False)
        assert requests == []
        assert _operations(engine, prep.preparation_id) == reserved  # still reserved
        assert _evidence(engine, prep.attempt_id) == []

    original = _fake()
    resumed = _submit(_service(session_factory, DarajaPaymentProvider(original)), prep, key=key)
    assert resumed.status == "acknowledged", resumed
    assert original.received_scopes == [TEST_ACCOUNT_SCOPE]


def test_a_new_submission_without_an_adapter_scope_reserves_nothing(
    session_factory: sessionmaker[Session], prepared: Callable[..., Prepared], engine: Engine
) -> None:
    prep = prepared()
    provider, requests = _adapter("no_scope")

    result = _submit(_service(session_factory, provider), prep)

    assert result.status == "integration_account_unavailable", result
    assert result.operation is None
    _nothing_written(engine, prep)
    assert requests == []
