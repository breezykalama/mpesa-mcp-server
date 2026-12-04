"""PostgreSQL tests for the governed operator payment admission API (MVP activation E2).

``POST /api/v1/operator/payments`` admits a payment request through the existing
``PaymentAdmissionService``. It creates one durable, account-bound approval request that a
different verified human must decide, and it never prepares, claims, dispatches or sends
a payment.

The HTTP tests use real RS256 JWTs, verified by ``JWKSOIDCIdentityProvider`` against an
in-process mock discovery/JWKS endpoint. The requester identity therefore comes only from
the server-side authentication dependency. Every test runs with failing stubs on each
payment, provider and dispatch entry point, and with real outbound HTTP refused.

Fixtures live in ``tests/integration/conftest.py``. These tests skip unless
``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.activation import GOVERNED_EXECUTION_AVAILABLE
from app.approvals.integrity import canonical_payload_hash
from app.approvals.service import ApprovalService
from app.auth import security
from app.auth.oidc import JWKSOIDCIdentityProvider
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.main import app
from app.payments import payment_admission
from app.payments.account_scope import scope_payload
from app.payments.payment_admission import PaymentAdmissionService
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import DarajaPaymentProvider
from app.services.payment_service import PaymentService
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from tests.account_scope_fixtures import SANDBOX_SCOPE, ScopedDaraja
from tests.unit.test_oidc_jwks_provider import AUDIENCE, ISSUER, create_key_pair, create_token

PATH = "/api/v1/operator/payments"
SIGNING_KEY = create_key_pair(kid="operator-admission-key")
OTHER_ISSUER = "https://other-identity.example.test"
DELEGATED: dict[str, object] = {"scp": "operator.access"}
PHONE = "254712345678"
MAX_STK_AMOUNT = 10_000
EXECUTION_TABLES = (
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_preparations",
    "payment_dispatch_operations",
)
SANDBOX_DARAJA: dict[str, Any] = {
    "daraja_mode": "sandbox",
    "daraja_sandbox_consumer_key": "consumer-key",
    "daraja_sandbox_consumer_secret": "consumer-secret",
    "daraja_sandbox_passkey": "passkey",
    "daraja_sandbox_shortcode": "174379",
    "daraja_sandbox_callback_url": "https://example.test/callback",
    "daraja_retry_backoff_seconds": 0,
}


def _oidc(issuer: str) -> dict[str, Any]:
    return {
        "auth_mode": "oidc",
        "oidc_provider_mode": "jwks",
        "oidc_issuer": issuer,
        "oidc_audience": AUDIENCE,
        "oidc_viewer_groups": "finance_viewers",
        "oidc_approver_groups": "finance_approvers",
        "oidc_admin_groups": "finance_admins",
    }


@pytest.fixture(autouse=True)
def mock_jwks_endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200, json={"jwks_uri": f"{request.url.scheme}://{request.url.host}/keys"}
            )
        if request.url.path == "/keys":
            return httpx.Response(200, json={"keys": [SIGNING_KEY["jwk"]]})
        return httpx.Response(404)

    def provider_factory(settings: Settings) -> JWKSOIDCIdentityProvider:
        return JWKSOIDCIdentityProvider(
            settings,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr(security, "JWKSOIDCIdentityProvider", provider_factory)
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def no_execution(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail on any payment, provider, dispatch or real outbound HTTP call."""

    calls: list[str] = []

    def forbidden(name: str) -> Callable[..., Any]:
        def _call(*_args: object, **_kwargs: object) -> Any:
            calls.append(name)
            raise AssertionError(f"admission must not call {name}")

        return _call

    targets: tuple[tuple[type, str], ...] = (
        (DarajaPaymentProvider, "initiate_payment"),
        (DarajaPaymentProvider, "check_transaction_status"),
        (MockDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "query_stk_push_status"),
        (PaymentService, "initiate_stk_push"),
        (PaymentSubmissionService, "submit"),
        (ApprovalService, "approve_request"),
        (httpx.HTTPTransport, "handle_request"),
    )
    for owner, attribute in targets:
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


@pytest.fixture
def make_container(postgres_url: str) -> Iterator[Callable[..., AppContainer]]:
    """Build independent API instances, each with its own engine and connection pool."""

    containers: list[AppContainer] = []

    def factory(**overrides: Any) -> AppContainer:
        values: dict[str, Any] = {
            "storage_mode": "postgres",
            "database_url": postgres_url,
            "approval_expiry_minutes": 45,
            "approval_required_reviewers": 1,
            "high_risk_approval_required_reviewers": 2,
            "high_risk_amount_threshold": 50_000,
            "max_stk_amount": MAX_STK_AMOUNT,
            "rate_limit_max_stk_push": 1_000,
            **SANDBOX_DARAJA,
            **_oidc(ISSUER),
        }
        values.update(overrides)
        container = AppContainer.mock(settings=Settings(**values))
        containers.append(container)
        return container

    yield factory
    for container in containers:
        store = container.durable_approval_store
        if store is not None:
            bind = getattr(store._repository._session_factory, "kw", {}).get("bind")  # noqa: SLF001
            if bind is not None:
                bind.dispose()


def _token(
    subject: str,
    *,
    groups: list[str] | None = None,
    issuer: str = ISSUER,
    audience: str = AUDIENCE,
    delegated: bool = True,
    **claims: object,
) -> str:
    extra: dict[str, object] = {
        "sub": subject,
        "email": f"{subject}@example.test",
        "name": subject.replace("-", " ").title(),
        **(DELEGATED if delegated else {}),
    }
    extra.update(claims)
    return create_token(
        key_pair=SIGNING_KEY,
        groups=groups or ["finance_approvers"],
        issuer=issuer,
        audience=audience,
        extra_claims=extra,
    )


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "phone_number": PHONE,
        "amount": 2_500,
        "account_reference": "INV-E2-001",
        "description": "Supplier payment",
    }
    body.update(overrides)
    return body


def _key() -> str:
    return f"e2-{uuid4().hex}"


def _post(
    container: AppContainer,
    *,
    token: str | None,
    body: Any = None,
    key: str | None = None,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> httpx.Response:
    app.dependency_overrides[get_app_container] = lambda: container
    request_headers: dict[str, str] = {}
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        request_headers["Idempotency-Key"] = key
    request_headers.update(headers or {})
    client = TestClient(app)
    if content is not None:
        request_headers.setdefault("Content-Type", "application/json")
        return client.post(PATH, headers=request_headers, content=content)
    return client.post(PATH, headers=request_headers, json=body)


def _admit(container: AppContainer, subject: str = "requester-1", **kwargs: Any) -> httpx.Response:
    kwargs.setdefault("body", _body())
    kwargs.setdefault("key", _key())
    return _post(container, token=_token(subject), **kwargs)


def _approval_count(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(connection.execute(text("SELECT count(*) FROM approval_requests")).scalar_one())


def _admission_count(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(text("SELECT count(*) FROM payment_intent_admissions")).scalar_one()
        )


def _execution_rows(engine: Engine, approval_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as connection:
        for table in EXECUTION_TABLES:
            columns = {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = :table"
                    ),
                    {"table": table},
                )
            }
            if "approval_id" in columns:
                query = text(f"SELECT count(*) FROM {table} WHERE approval_id = :id")  # noqa: S608
                counts[table] = int(connection.execute(query, {"id": approval_id}).scalar_one())
            else:
                query = text(f"SELECT count(*) FROM {table}")  # noqa: S608
                counts[table] = int(connection.execute(query).scalar_one())
    return counts


def _stored(engine: Engine, approval_id: str) -> dict[str, Any]:
    with engine.connect() as connection:
        approval = (
            connection.execute(
                text(
                    "SELECT status, payment_payload, payload_hash, requested_by "
                    "FROM approval_requests WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
            .mappings()
            .one()
        )
        admission = (
            connection.execute(
                text(
                    "SELECT intent_key, payload_hash, amount, requester_type, requester_issuer, "
                    "requester_subject, requester_principal_type "
                    "FROM payment_intent_admissions WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
            .mappings()
            .one()
        )
    return {"approval": dict(approval), "admission": dict(admission)}


# --- Successful admission ----------------------------------------------------------------


def test_verified_human_admits_a_durable_account_bound_approval(
    make_container: Callable[..., AppContainer], engine: Engine, no_execution: list[str]
) -> None:
    container = make_container()
    key = _key()

    response = _admit(container, "requester-1", key=key)

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "approval_required"
    assert body["created"] is True
    assert body["admitted"] is True
    assert body["approval_status"] == "pending"
    assert body["requires_human_approval"] is True
    assert body["execution_eligible"] is False
    assert body["payment_execution"] == "not_performed"
    assert body["provider_called"] is False
    assert PHONE not in response.text

    stored = _stored(engine, body["approval_id"])
    approval, admission = stored["approval"], stored["admission"]
    assert approval["status"] == "pending"
    assert approval["requested_by"] == "operator:human"
    # Requester identity comes only from the verified token.
    assert admission["requester_type"] == "operator"
    assert admission["requester_issuer"] == ISSUER
    assert admission["requester_subject"] == "requester-1"
    assert admission["requester_principal_type"] == "human"
    # Approval payload v2, bound to the trusted adapter's account.
    payload = approval["payment_payload"]
    assert payload["payload_version"] == 2
    assert payload["account_scope"] == scope_payload(SANDBOX_SCOPE)
    assert payload["phone_number"] == PHONE
    assert payload["amount"] == 2_500
    assert approval["payload_hash"] == canonical_payload_hash(payload)
    assert admission["payload_hash"] == approval["payload_hash"] == body["payload_hash"]
    assert admission["intent_key"] == body["intent_key"]
    assert admission["intent_key"] != key  # scoped to the requester, never the raw key

    assert _execution_rows(engine, body["approval_id"]) == dict.fromkeys(EXECUTION_TABLES, 0)
    assert no_execution == []


def test_admission_works_with_governed_execution_disabled(
    make_container: Callable[..., AppContainer],
) -> None:
    container = make_container()
    assert container.settings.governed_execution_enabled is False
    assert GOVERNED_EXECUTION_AVAILABLE is False

    assert _admit(container).status_code == 201


def test_amount_above_the_stk_limit_is_admitted_for_approval_not_executed(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()

    response = _admit(container, body=_body(amount=MAX_STK_AMOUNT + 1))

    assert response.status_code == 201, response.text
    assert response.json()["approval_status"] == "pending"
    assert _execution_rows(engine, response.json()["approval_id"]) == dict.fromkeys(
        EXECUTION_TABLES, 0
    )


def test_admitted_request_still_needs_a_different_humans_decision(
    make_container: Callable[..., AppContainer], engine: Engine, no_execution: list[str]
) -> None:
    container = make_container()
    approval_id = _admit(container, "requester-1").json()["approval_id"]
    app.dependency_overrides[get_app_container] = lambda: container
    client = TestClient(app)

    def decide(subject: str) -> httpx.Response:
        return client.post(
            f"/durable-approvals/{approval_id}/approve",
            headers={"Authorization": f"Bearer {_token(subject)}"},
        )

    self_approval = decide("requester-1")
    assert self_approval.status_code == 409, self_approval.text
    assert self_approval.json()["status"] == "requester_self_approval"

    approved = decide("approver-2")
    assert approved.status_code == 200, approved.text
    assert approved.json()["payment_execution"] == "not_performed"
    assert _stored(engine, approval_id)["approval"]["status"] == "approved"
    assert _execution_rows(engine, approval_id) == dict.fromkeys(EXECUTION_TABLES, 0)
    assert no_execution == []


# --- Idempotency, concurrency and durability -------------------------------------------------


def test_identical_replay_returns_the_existing_approval_without_creating_one(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()
    key = _key()
    first = _admit(container, key=key)
    approvals, admissions = _approval_count(engine), _admission_count(engine)

    replay = _admit(container, key=key)

    assert first.status_code == 201
    assert replay.status_code == 200, replay.text
    body = replay.json()
    assert body["status"] == "existing_approval"
    assert body["created"] is False
    assert body["approval_id"] == first.json()["approval_id"]
    assert body["payload_hash"] == first.json()["payload_hash"]
    assert (_approval_count(engine), _admission_count(engine)) == (approvals, admissions)


def test_same_key_with_a_different_payload_is_a_conflict(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()
    key = _key()
    first = _admit(container, key=key)
    approvals = _approval_count(engine)

    conflict = _admit(container, key=key, body=_body(amount=2_501))

    assert first.status_code == 201
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["status"] == "intent_conflict"
    assert "approval_id" not in conflict.json()
    assert _approval_count(engine) == approvals


def test_replay_of_a_rejected_admission_is_closed_never_reopened(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()
    key = _key()
    approval_id = _admit(container, "requester-1", key=key).json()["approval_id"]
    app.dependency_overrides[get_app_container] = lambda: container
    rejected = TestClient(app).post(
        f"/durable-approvals/{approval_id}/reject",
        headers={"Authorization": f"Bearer {_token('approver-2')}"},
    )
    assert rejected.status_code == 200, rejected.text
    approvals = _approval_count(engine)

    replay = _admit(container, "requester-1", key=key)

    assert replay.status_code == 409, replay.text
    assert replay.json()["status"] == "approval_closed"
    assert replay.json()["approval_id"] == approval_id
    assert replay.json()["approval_status"] == "rejected"
    assert replay.json()["created"] is False
    assert _approval_count(engine) == approvals


def test_concurrent_admissions_of_one_key_create_exactly_one_approval(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()
    key = _key()
    token = _token("requester-concurrent")
    app.dependency_overrides[get_app_container] = lambda: container
    workers = 6
    barrier = threading.Barrier(workers)
    responses: list[httpx.Response] = []
    lock = threading.Lock()

    def submit() -> None:
        client = TestClient(app)
        barrier.wait()
        response = client.post(
            PATH,
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
            json=_body(),
        )
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=submit) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    codes = sorted(response.status_code for response in responses)
    assert codes == [200] * (workers - 1) + [201], [r.text for r in responses]
    assert len({response.json()["approval_id"] for response in responses}) == 1
    assert sum(response.json()["created"] for response in responses) == 1
    with engine.connect() as connection:
        admitted = connection.execute(
            text("SELECT count(*) FROM payment_intent_admissions WHERE intent_key = :key"),
            {"key": responses[0].json()["intent_key"]},
        ).scalar_one()
    assert admitted == 1


def test_admission_survives_a_process_restart(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    key = _key()
    first = _admit(make_container(), "requester-restart", key=key)
    assert first.status_code == 201

    # A new container has a new engine, pool, rate limiter and service instance.
    replay = _admit(make_container(), "requester-restart", key=key)

    assert replay.status_code == 200, replay.text
    assert replay.json()["status"] == "existing_approval"
    assert replay.json()["approval_id"] == first.json()["approval_id"]
    assert replay.json()["created"] is False


def test_same_client_key_from_another_requester_is_a_separate_intent(
    make_container: Callable[..., AppContainer],
) -> None:
    container = make_container()
    key = _key()

    first = _admit(container, "requester-a", key=key)
    second = _admit(container, "requester-b", key=key, body=_body(amount=3_000))

    assert (first.status_code, second.status_code) == (201, 201)
    assert first.json()["approval_id"] != second.json()["approval_id"]
    assert first.json()["intent_key"] != second.json()["intent_key"]


# --- Storage failures ------------------------------------------------------------------------


def test_failure_between_approval_and_admission_rolls_both_back(
    make_container: Callable[..., AppContainer],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = make_container()
    approvals, admissions = _approval_count(engine), _admission_count(engine)

    def fail_admission(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("INSERT payment_intent_admissions", {}, Exception("lost"))

    monkeypatch.setattr(payment_admission, "_insert_admission", fail_admission)
    response = _admit(container)

    assert response.status_code == 503, response.text
    assert response.json()["status"] == "storage_unavailable"
    assert "approval_id" not in response.json()
    assert "lost" not in response.text and "INSERT" not in response.text
    # The approval request created in the same transaction was rolled back.
    assert (_approval_count(engine), _admission_count(engine)) == (approvals, admissions)


def test_database_unavailable_is_reported_as_unavailable(
    make_container: Callable[..., AppContainer],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = make_container()
    approvals = _approval_count(engine)

    def fail_lock(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("SET LOCAL", {}, Exception("connection refused"))

    monkeypatch.setattr(payment_admission, "_begin_locked_transaction", fail_lock)
    response = _admit(container)

    assert response.status_code == 503, response.text
    assert response.json()["status"] == "storage_unavailable"
    assert "connection refused" not in response.text
    assert _approval_count(engine) == approvals


def test_memory_storage_has_no_admission_and_fails_closed(
    make_container: Callable[..., AppContainer],
) -> None:
    container = make_container(storage_mode="memory")
    assert container.payment_admission is None

    response = _admit(container)

    assert response.status_code == 503
    assert response.json()["status"] == "payment_admission_unavailable"


def test_mock_provider_without_an_account_admits_nothing(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container(daraja_mode="mock")
    approvals = _approval_count(engine)

    response = _admit(container)

    assert response.status_code == 503, response.text
    assert response.json()["status"] == "account_scope_unavailable"
    assert _approval_count(engine) == approvals


# --- Request validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        _body(amount="2500"),
        _body(amount=2500.0),
        _body(amount=True),
        _body(phone_number=254712345678),
        _body(phone_number=" 254712345678 "),
        {"amount": 2_500, "account_reference": "INV", "description": "x"},
        [],
        "payment",
    ],
    ids=[
        "string-amount",
        "float-amount",
        "bool-amount",
        "numeric-phone",
        "untrimmed-phone",
        "missing-phone",
        "array-body",
        "string-body",
    ],
)
def test_invalid_payment_requests_are_refused_without_echoing_input(
    make_container: Callable[..., AppContainer], engine: Engine, body: Any
) -> None:
    container = make_container()
    approvals = _approval_count(engine)

    response = _admit(container, body=body)

    assert response.status_code == 422, response.text
    assert response.json()["status"] in {"invalid_request", "policy_blocked"}
    assert "254712345678" not in response.text
    assert _approval_count(engine) == approvals


@pytest.mark.parametrize("amount", [0, -5])
def test_non_positive_amounts_are_blocked_by_policy(
    make_container: Callable[..., AppContainer], engine: Engine, amount: int
) -> None:
    container = make_container()
    approvals = _approval_count(engine)

    response = _admit(container, body=_body(amount=amount))

    assert response.status_code == 422, response.text
    assert response.json()["status"] == "policy_blocked"
    assert _approval_count(engine) == approvals


def test_malformed_json_is_refused(make_container: Callable[..., AppContainer]) -> None:
    container = make_container()

    response = _post(container, token=_token("requester-1"), key=_key(), content=b"{not json")

    assert response.status_code == 422
    assert response.json()["status"] == "invalid_request"


@pytest.mark.parametrize("key", [None, "", " padded ", "has space", "x" * 129, "bad/slash"])
def test_a_valid_idempotency_key_is_required(
    make_container: Callable[..., AppContainer], engine: Engine, key: str | None
) -> None:
    container = make_container()
    approvals = _approval_count(engine)
    headers = {} if key is None else {"Idempotency-Key": key}

    response = _post(container, token=_token("requester-1"), body=_body(), headers=headers)

    assert response.status_code == 400, response.text
    assert response.json()["status"] == "invalid_idempotency_key"
    assert _approval_count(engine) == approvals


@pytest.mark.parametrize(
    "field",
    [
        {"account_scope": scope_payload(SANDBOX_SCOPE)},
        {"collection_account": "999999"},
        {"integration_account": "999999"},
        {"shortcode": "999999"},
        {"environment": "production"},
        {"provider": "daraja"},
        {"scope_hash": "0" * 64},
        {"payload_version": 2},
        {"idempotency_key": "body-key"},
    ],
    ids=lambda field: next(iter(field)),
)
def test_caller_cannot_supply_account_authority(
    make_container: Callable[..., AppContainer], engine: Engine, field: dict[str, Any]
) -> None:
    container = make_container()
    approvals = _approval_count(engine)

    response = _admit(container, body=_body(**field))

    assert response.status_code == 422, response.text
    assert response.json()["status"] == "invalid_request"
    assert _approval_count(engine) == approvals


@pytest.mark.parametrize(
    "field",
    [
        {"requester_issuer": OTHER_ISSUER},
        {"requester_subject": "someone-else"},
        {"requester": {"subject": "someone-else"}},
        {"roles": ["admin"]},
        {"principal_type": "human"},
        {"approval_id": str(uuid4())},
        {"status": "approved"},
    ],
    ids=lambda field: next(iter(field)),
)
def test_caller_cannot_supply_requester_identity_or_approval_state(
    make_container: Callable[..., AppContainer], engine: Engine, field: dict[str, Any]
) -> None:
    container = make_container()
    approvals = _approval_count(engine)

    response = _admit(container, body=_body(**field))

    assert response.status_code == 422, response.text
    assert _approval_count(engine) == approvals


# --- Authentication and authorization ----------------------------------------------------------


def test_missing_authentication_is_refused(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    approvals = _approval_count(engine)
    response = _post(make_container(), token=None, body=_body(), key=_key())

    assert response.status_code == 401
    assert _approval_count(engine) == approvals


@pytest.mark.parametrize(
    "token",
    [
        "not-a-jwt",
        _token("requester-1", issuer=OTHER_ISSUER),
        _token("requester-1", audience="another-api"),
    ],
    ids=["invalid-jwt", "wrong-issuer", "wrong-audience"],
)
def test_unverifiable_tokens_are_refused(
    make_container: Callable[..., AppContainer], engine: Engine, token: str
) -> None:
    approvals = _approval_count(engine)

    response = _post(make_container(), token=token, body=_body(), key=_key())

    assert response.status_code == 401
    assert _approval_count(engine) == approvals


def test_viewer_role_is_insufficient(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    approvals = _approval_count(engine)
    token = _token("viewer-1", groups=["finance_viewers"])

    response = _post(make_container(), token=token, body=_body(), key=_key())

    assert response.status_code == 403
    assert _approval_count(engine) == approvals


@pytest.mark.parametrize(
    "claims",
    [{"delegated": False, "idtyp": "app"}, {"delegated": False}],
    ids=["application", "unknown-principal"],
)
def test_application_and_unknown_principals_are_refused(
    make_container: Callable[..., AppContainer], engine: Engine, claims: dict[str, Any]
) -> None:
    approvals = _approval_count(engine)
    token = _token("service-principal", groups=["finance_admins"], **claims)

    response = _post(make_container(), token=token, body=_body(), key=_key())

    assert response.status_code == 403, response.text
    assert response.json()["status"] == "requester_not_authorized"
    assert _approval_count(engine) == approvals


def test_static_token_operators_are_refused(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container(auth_mode="token", operator_admin_token="admin-static-token")
    approvals = _approval_count(engine)

    response = _post(container, token="admin-static-token", body=_body(), key=_key())

    assert response.status_code == 403, response.text
    assert response.json()["status"] == "requester_not_authorized"
    assert _approval_count(engine) == approvals


def test_development_oidc_identities_are_refused(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container(oidc_provider_mode="development")
    approvals = _approval_count(engine)
    token = _token("dev-requester")

    response = _post(container, token=token, body=_body(), key=_key())

    assert response.status_code in {401, 403}, response.text
    assert _approval_count(engine) == approvals


def test_disabled_operator_auth_is_refused(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container(operator_auth_enabled=False)
    approvals = _approval_count(engine)

    response = _post(container, token=None, body=_body(), key=_key())

    assert response.status_code == 403, response.text
    assert response.json()["status"] == "requester_not_authorized"
    assert _approval_count(engine) == approvals


def test_admitted_request_is_invisible_to_another_issuer(
    make_container: Callable[..., AppContainer],
) -> None:
    home = make_container()
    approval_id = _admit(home, "requester-1").json()["approval_id"]
    other = make_container(**_oidc(OTHER_ISSUER))
    app.dependency_overrides[get_app_container] = lambda: other
    client = TestClient(app)
    foreign = {"Authorization": f"Bearer {_token('approver-x', issuer=OTHER_ISSUER)}"}

    read = client.get(f"/durable-approvals/{approval_id}", headers=foreign)
    decided = client.post(f"/durable-approvals/{approval_id}/approve", headers=foreign)

    assert read.status_code == 404, read.text
    assert decided.status_code == 404, decided.text


def test_the_same_key_under_another_issuer_never_replays_or_conflicts(
    make_container: Callable[..., AppContainer],
) -> None:
    key = _key()
    home = _admit(make_container(), "shared-subject", key=key)
    other_container = make_container(**_oidc(OTHER_ISSUER))
    other = _post(
        other_container,
        token=_token("shared-subject", issuer=OTHER_ISSUER),
        body=_body(amount=4_000),
        key=key,
    )

    assert (home.status_code, other.status_code) == (201, 201), other.text
    assert home.json()["approval_id"] != other.json()["approval_id"]


# --- Operational controls ----------------------------------------------------------------------


def test_admissions_are_rate_limited_per_requester(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container(rate_limit_max_stk_push=2)

    codes = [_admit(container, "requester-limited").status_code for _ in range(3)]
    other = _admit(container, "requester-unlimited")

    assert codes == [201, 201, 429]
    assert other.status_code == 201


def test_no_sensitive_data_or_tokens_are_logged(
    make_container: Callable[..., AppContainer], caplog: pytest.LogCaptureFixture
) -> None:
    container = make_container()
    token = _token("requester-logs")
    caplog.set_level(logging.DEBUG)

    _post(container, token=token, body=_body(), key=_key())
    _post(container, token=token, body=_body(amount="bad"), key=_key())

    logged = caplog.text + " ".join(str(record.__dict__) for record in caplog.records)
    assert PHONE not in logged
    assert token not in logged
    assert "consumer-secret" not in logged and "passkey" not in logged
    assert "payment_admission" in logged


def test_route_is_registered_once_and_reaches_no_execution_component() -> None:
    routes = [
        route
        for route in app.routes
        if getattr(route, "path", None) == PATH and "POST" in getattr(route, "methods", set())
    ]
    assert len(routes) == 1


def test_container_wires_one_admission_service_and_no_execution_component(
    make_container: Callable[..., AppContainer],
) -> None:
    container = make_container()
    services = [
        value for value in vars(container).values() if isinstance(value, PaymentAdmissionService)
    ]
    assert services == [container.payment_admission]
    for name in vars(container):
        assert not any(
            marker in name for marker in ("submission", "handoff", "worker", "execution")
        ), name


def test_admission_reads_the_account_through_a_scope_only_adapter(
    make_container: Callable[..., AppContainer],
) -> None:
    container = make_container()
    service = container.payment_admission
    assert service is not None
    source = service._payment_provider  # noqa: SLF001
    assert source is not None
    assert source.integration_account_scope() == SANDBOX_SCOPE
    assert not hasattr(source, "initiate_payment")
    assert not hasattr(source, "initiate_stk_push")
    assert not hasattr(source, "check_transaction_status")


def test_a_replaced_admission_service_is_used_for_every_request(
    make_container: Callable[..., AppContainer],
) -> None:
    """The route uses the container's service, never one it builds itself."""

    container = make_container()
    assert container.payment_admission is not None
    store = container.durable_approval_store
    assert store is not None
    scoped = replace(
        container,
        payment_admission=PaymentAdmissionService(
            store._repository._session_factory,  # noqa: SLF001
            approval_store=store,
            policy=container.payment_policy,
            trusted_requester_issuers=frozenset({ISSUER}),
            payment_provider=ScopedDaraja(None),
        ),
    )

    response = _admit(scoped)

    assert response.status_code == 503
    assert response.json()["status"] == "account_scope_unavailable"


# --- STK Push phone number contract ------------------------------------------------------------


@pytest.mark.parametrize("phone", ["254712345678", "254110000000"])
def test_canonical_phone_numbers_are_admitted_exactly_as_given(
    make_container: Callable[..., AppContainer], engine: Engine, phone: str
) -> None:
    response = _admit(make_container(), body=_body(phone_number=phone))

    assert response.status_code == 201, response.text
    stored = _stored(engine, response.json()["approval_id"])["approval"]["payment_payload"]
    assert stored["phone_number"] == phone


@pytest.mark.parametrize(
    "phone",
    [
        "0712345678",
        "+254712345678",
        "712345678",
        "00254712345678",
        "25471234567",
        "2547123456789",
        "254812345678",
        "255712345678",
        "254 712 345 678",
        "254-712-345-678",
        "２５４７１２３４５６７８",
        "",
    ],
    ids=repr,
)
def test_malformed_phone_numbers_are_refused_without_echo_or_conversion(
    make_container: Callable[..., AppContainer],
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
    phone: str,
) -> None:
    container = make_container()
    approvals = _approval_count(engine)
    caplog.set_level(logging.DEBUG)

    response = _admit(container, body=_body(phone_number=phone))

    assert response.status_code == 422, response.text
    assert response.json()["status"] == "invalid_request"
    if phone:
        assert phone not in response.text
        assert phone not in caplog.text
    assert "712345678" not in response.text
    assert _approval_count(engine) == approvals


def test_a_different_phone_under_the_same_key_is_a_conflict(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()
    key = _key()
    first = _admit(container, key=key)
    replay = _admit(container, key=key)
    approvals = _approval_count(engine)

    other = _admit(container, key=key, body=_body(phone_number="254712345679"))
    national = _admit(container, key=key, body=_body(phone_number="0712345678"))

    assert (first.status_code, replay.status_code) == (201, 200)
    assert replay.json()["approval_id"] == first.json()["approval_id"]
    assert other.status_code == 409 and other.json()["status"] == "intent_conflict"
    assert national.status_code == 422 and national.json()["status"] == "invalid_request"
    assert _approval_count(engine) == approvals


def test_concurrent_requests_admit_only_the_canonical_phone(
    make_container: Callable[..., AppContainer], engine: Engine
) -> None:
    container = make_container()
    key = _key()
    token = _token("requester-phone-race")
    phones = ["254712345678", "0712345678", "+254712345678", "254 712 345 678"]
    app.dependency_overrides[get_app_container] = lambda: container
    barrier = threading.Barrier(len(phones))
    responses: dict[str, httpx.Response] = {}
    lock = threading.Lock()

    def submit(phone: str) -> None:
        client = TestClient(app)
        barrier.wait()
        response = client.post(
            PATH,
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": key},
            json=_body(phone_number=phone),
        )
        with lock:
            responses[phone] = response

    threads = [threading.Thread(target=submit, args=(phone,)) for phone in phones]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert responses["254712345678"].status_code == 201
    for phone in phones[1:]:
        assert responses[phone].status_code == 422, responses[phone].text
    with engine.connect() as connection:
        admitted = connection.execute(
            text("SELECT count(*) FROM payment_intent_admissions WHERE intent_key = :key"),
            {"key": responses["254712345678"].json()["intent_key"]},
        ).scalar_one()
    assert admitted == 1
