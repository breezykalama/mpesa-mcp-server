"""PostgreSQL HTTP tests for the authenticated recovery-case operator API (E2.3c.3).

Requests carry real RS256 JWTs verified by ``JWKSOIDCIdentityProvider`` against an
in-process mock discovery/JWKS endpoint, so the operator, issuer and verified-human status
come only from the server-side authentication dependency. Daraja is a counting fake STK
query client; every payment-initiation path fails the test if called.

Fixtures live in ``tests/integration/conftest.py``; these tests skip unless
``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.auth import security
from app.auth.oidc import JWKSOIDCIdentityProvider
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.daraja.stk_push_query import transport_failure
from app.main import app
from app.payments.execution_claims import PostgresExecutionClaimRepository
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.providers import DarajaPaymentProvider
from app.payments.recovery_cases import PostgresRecoveryCaseRepository, RecoveryCaseService
from app.payments.recovery_operations import (
    PostgresRecoveryOperationRepository,
    RecoveryInvestigationService,
    RecoveryOperationRecord,
)
from app.payments.stk_query_evidence import StkQueryEvidenceService
from app.services.payment_service import PaymentService
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import verified_human
from tests.integration.postgres_support import create_owned_approval
from tests.integration.test_recovery_operations import (
    PAYLOAD,
    CountingClient,
    _backdated_operation,
    _operation_count,
    _reply,
    _state,
)
from tests.unit.test_oidc_jwks_provider import AUDIENCE, ISSUER, create_key_pair, create_token

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BASE = "/api/v1/operator/recovery-cases"
SIGNING_KEY = create_key_pair(kid="recovery-api-key")
OTHER_ISSUER = "https://other-organization.example.test/v2.0"
DELEGATED: dict[str, object] = {"scp": "operator.access"}
STATIC_TOKEN = "recovery-static-approver-token"
OIDC_SETTINGS: dict[str, Any] = {
    "auth_mode": "oidc",
    "oidc_provider_mode": "jwks",
    "oidc_issuer": ISSUER,
    "oidc_audience": AUDIENCE,
    "oidc_viewer_groups": "finance_viewers",
    "oidc_approver_groups": "finance_approvers",
    "oidc_admin_groups": "finance_admins",
}
NOT_FOUND = {"status": "not_found", "allowed": False, "reason": "Recovery case not found."}


@pytest.fixture(autouse=True)
def mock_jwks_endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"jwks_uri": f"{ISSUER}/keys"})
        if request.url.path == "/keys":
            return httpx.Response(200, json={"keys": [SIGNING_KEY["jwk"]]})
        return httpx.Response(404)

    def provider_factory(settings: Settings) -> JWKSOIDCIdentityProvider:
        return JWKSOIDCIdentityProvider(
            settings, http_client=httpx.Client(transport=httpx.MockTransport(handler))
        )

    monkeypatch.setattr(security, "JWKSOIDCIdentityProvider", provider_factory)
    yield
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def no_payment_initiation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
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
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


# --- Harness ---------------------------------------------------------------------------------


def _stores(sessions: sessionmaker[Session], client: Any, *, cooldown: float = 0) -> dict[str, Any]:
    trusted = frozenset({ISSUER})
    evidence = PostgresExecutionEvidenceRepository(sessions)
    cases = PostgresRecoveryCaseRepository(sessions, trusted_operator_issuers=trusted)
    approvals = PostgresApprovalRepository(
        sessions, trusted_reviewer_issuers=trusted | {OTHER_ISSUER}
    )
    operations = PostgresRecoveryOperationRepository(
        sessions, trusted_operator_issuers=trusted, investigation_cooldown_seconds=cooldown
    )
    return {
        "approvals": approvals,
        "claims": PostgresExecutionClaimRepository(sessions, worker_id="worker-e23c3"),
        "evidence": evidence,
        "cases": cases,
        "opener": RecoveryCaseService(evidence, cases),
        "client": client,
        "service": RecoveryInvestigationService(
            evidence=evidence,
            cases=cases,
            operations=operations,
            status_queries=StkQueryEvidenceService(evidence, client),
            trusted_operator_issuers=trusted,
        ),
    }


@pytest.fixture
def client() -> CountingClient:
    return CountingClient(_reply("1032"))


@pytest.fixture
def stores(session_factory: sessionmaker[Session], client: CountingClient) -> dict[str, Any]:
    return _stores(session_factory, client)


@pytest.fixture
def make_container(postgres_url: str) -> Iterator[Callable[..., AppContainer]]:
    containers: list[AppContainer] = []

    def factory(**overrides: Any) -> AppContainer:
        values: dict[str, Any] = {
            "storage_mode": "postgres",
            "database_url": postgres_url,
            **OIDC_SETTINGS,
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


@pytest.fixture
def api(make_container: Callable[..., AppContainer], stores: dict[str, Any]) -> AppContainer:
    """An OIDC/JWKS container whose recovery service uses the counting fake client."""

    return _with_service(make_container(), stores["service"])


def _with_service(container: AppContainer, service: RecoveryInvestigationService) -> AppContainer:
    return dataclasses.replace(
        container, recovery_investigations=service, recovery_status_queries_available=True
    )


def _open_case(
    stores: dict[str, Any], *, initiation: bool = True, approver_issuer: str = ISSUER
) -> tuple[str, str]:
    approvals, claims, evidence = stores["approvals"], stores["claims"], stores["evidence"]
    checkout = f"ws_CO_{uuid4().hex[:16]}"
    with approvals._session_factory() as session:  # noqa: SLF001 - database clock
        now = session.execute(text("SELECT clock_timestamp()")).scalar_one()
    record = create_owned_approval(
        approvals,
        owner_issuer=approver_issuer,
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
        approval_id,
        reviewer=verified_human(f"approver-{uuid4()}", issuer=approver_issuer),
        decision="approve",
    )
    claim = claims.claim_execution(approval_id)
    owner = claim.claim_token
    attempt = evidence.record_attempt(claim.claim.claim_id, claim_token=owner)
    evidence.record_submission_started(attempt.attempt_id, claim_token=owner)
    if initiation:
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
    opened = stores["opener"].evaluate_and_open(claim.claim.claim_id)
    assert opened.case is not None
    return opened.case.case_id, checkout


def _token(subject: str = "operator-1", *, groups: list[str] | None = None, **claims: Any) -> str:
    extra: dict[str, object] = {
        "sub": subject,
        "email": f"{subject}@example.test",
        "name": subject.replace("-", " ").title(),
        **DELEGATED,
    }
    extra.update(claims)
    return create_token(
        key_pair=SIGNING_KEY,
        groups=groups or ["finance_approvers"],
        issuer=str(extra.pop("iss", ISSUER)),
        audience=str(extra.pop("aud", AUDIENCE)),
        expires_at=extra.pop("exp", None),  # type: ignore[arg-type]
        extra_claims=extra,
    )


def _call(
    container: AppContainer,
    method: str,
    path: str,
    *,
    token: str | None = None,
    key: str | None = None,
    json: dict[str, Any] | None = None,
) -> httpx.Response:
    app.dependency_overrides[get_app_container] = lambda: container
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        headers["Idempotency-Key"] = key
    return TestClient(app).request(method, path, headers=headers, json=json)


def _investigate(container: AppContainer, case_id: str, key: str, **kwargs: Any) -> httpx.Response:
    kwargs.setdefault("token", _token())
    return _call(container, "POST", f"{BASE}/{case_id}/investigations", key=key, **kwargs)


def _requests(case_id: str, operation_id: str) -> list[tuple[str, str, str | None]]:
    return [
        ("GET", f"{BASE}/{case_id}", None),
        ("POST", f"{BASE}/{case_id}/investigations", "key-1"),
        ("GET", f"{BASE}/{case_id}/investigations/{operation_id}", None),
    ]


# --- Inspection and investigation ------------------------------------------------------------


def test_operator_inspects_and_investigates_a_case(
    api: AppContainer, stores: dict[str, Any], engine: Engine, no_payment_initiation: list[str]
) -> None:
    case_id, checkout = _open_case(stores)
    token = _token()

    before = _call(api, "GET", f"{BASE}/{case_id}", token=token)
    assert before.status_code == 200
    body = before.json()
    assert body["case"]["case_id"] == case_id and body["case"]["status"] == "open"
    assert body["assessment_changed"] is False
    assert body["opening_assessment"] == body["current_assessment"]
    assert [event["event_type"] for event in body["history"]] == ["opened"]
    assert body["operations"] == []
    assert body["payment_execution"] == "not_performed"
    assert (body["completion_established"], body["settlement_confirmed"]) == (False, False)

    state = _state(engine)
    created = _investigate(api, case_id, "inv-2026-11-30.001", token=token)
    assert created.status_code == 201
    result = created.json()
    operation = result["operation"]
    assert result["dispatched_now"] is True
    assert operation["status"] == "recorded" and operation["dispatched"] is True
    assert operation["idempotency_key"] == "inv-2026-11-30.001"
    assert operation["requested_by"] == {
        "issuer": ISSUER,
        "subject": "operator-1",
        "authentication_method": "oidc_jwks",
    }
    assert (
        operation["evidence_id"] and operation["result"]["evidence_id"] == operation["evidence_id"]
    )
    assert [r["result_code"] for r in result["assessment"]["reported_results"]][-1] == "1032"
    assert result["payment_execution"] == "not_performed"
    assert stores["client"].calls == [checkout]

    after = _call(api, "GET", f"{BASE}/{case_id}", token=token).json()
    assert after["assessment_changed"] is True
    assert after["opening_assessment"] == body["opening_assessment"]
    assert [op["operation_id"] for op in after["operations"]] == [operation["operation_id"]]

    fetched = _call(
        api, "GET", f"{BASE}/{case_id}/investigations/{operation['operation_id']}", token=token
    )
    assert fetched.status_code == 200
    assert fetched.json()["operation"] == operation
    # Investigation never changes approvals, claims, attempts or the case itself.
    assert _state(engine) == state
    assert no_payment_initiation == []


def test_responses_are_redacted(api: AppContainer, stores: dict[str, Any]) -> None:
    case_id, checkout = _open_case(stores)
    token = _token()
    created = _investigate(api, case_id, "k", token=token)
    operation_id = created.json()["operation"]["operation_id"]
    responses = [
        created,
        _call(api, "GET", f"{BASE}/{case_id}", token=token),
        _call(api, "GET", f"{BASE}/{case_id}/investigations/{operation_id}", token=token),
    ]

    for response in responses:
        assert response.status_code in {200, 201}
        raw = response.text
        for secret in (token, checkout, f"mr-{checkout}", "observation_key", "payload_hash"):
            assert secret not in raw
        for field in ("MerchantRequestID", "CheckoutRequestID", "ResultDesc", "password"):
            assert field not in raw


def test_same_key_replays_the_existing_operation(
    api: AppContainer, stores: dict[str, Any], engine: Engine
) -> None:
    case_id, _ = _open_case(stores)

    first = _investigate(api, case_id, "same")
    replay = _investigate(api, case_id, "same", token=_token("operator-2"))

    assert (first.status_code, replay.status_code) == (201, 200)
    assert replay.json()["dispatched_now"] is False
    assert replay.json()["operation"] == first.json()["operation"]
    assert len(stores["client"].calls) == 1
    assert _operation_count(engine, case_id) == 1


@pytest.mark.parametrize(
    "key",
    [None, b"", b" lead", b"has space", b"k" * 129, b"caf\xc3\xa9", b"semi;colon", b"slash/key"],
    ids=[
        "missing",
        "empty",
        "leading-space",
        "space",
        "oversized",
        "non-ascii",
        "semicolon",
        "slash",
    ],
)
def test_malformed_idempotency_keys_are_rejected(
    api: AppContainer, stores: dict[str, Any], engine: Engine, key: bytes | None
) -> None:
    case_id, _ = _open_case(stores)
    # Raw bytes, so non-ASCII keys reach the server unchanged.
    headers: dict[bytes, bytes] = {b"Authorization": f"Bearer {_token()}".encode()}
    if key is not None:
        headers[b"Idempotency-Key"] = key
    app.dependency_overrides[get_app_container] = lambda: api

    response = TestClient(app).post(f"{BASE}/{case_id}/investigations", headers=headers)

    assert response.status_code in {400, 422}, response.text
    assert stores["client"].calls == []
    assert _operation_count(engine, case_id) == 0


def test_request_body_cannot_supply_identity_or_provider_references(
    api: AppContainer, stores: dict[str, Any]
) -> None:
    case_id, _ = _open_case(stores)

    response = _investigate(
        api,
        case_id,
        "body-ignored",
        json={"checkout_request_id": "ws_CO_attacker", "operator": "someone", "iss": OTHER_ISSUER},
    )

    assert response.status_code == 201
    assert response.json()["operation"]["requested_by"]["issuer"] == ISSUER
    assert stores["client"].calls != ["ws_CO_attacker"]


# --- Authentication and authorization --------------------------------------------------------


@pytest.mark.parametrize(
    "credential",
    [
        None,
        "not-a-jwt",
        "expired",
        "wrong-audience",
        "untrusted-issuer",
        "wrong-signature",
    ],
)
def test_unauthenticated_requests_are_refused(
    api: AppContainer, stores: dict[str, Any], engine: Engine, credential: str | None
) -> None:
    case_id, _ = _open_case(stores)
    tokens: dict[str, str] = {
        "not-a-jwt": "not-a-jwt",
        "expired": _token(exp=datetime.now(UTC) - timedelta(minutes=5)),
        "wrong-audience": _token(aud="another-api"),
        "untrusted-issuer": _token(iss=OTHER_ISSUER),
        "wrong-signature": create_token(
            key_pair=create_key_pair(kid="recovery-api-key"),
            groups=["finance_approvers"],
            extra_claims={"sub": "operator-1", **DELEGATED},
        ),
    }
    token = tokens.get(credential) if credential is not None else None

    for method, path, key in _requests(case_id, str(uuid4())):
        response = _call(api, method, path, token=token, key=key)
        assert response.status_code == 401, (credential, method, path)
        assert case_id not in response.text
    assert stores["client"].calls == []
    assert _operation_count(engine, case_id) == 0


@pytest.mark.parametrize(
    ("groups", "claims"),
    [
        (["finance_viewers"], {}),
        (["finance_admins"], {"idtyp": "app", "scp": None}),
        (["finance_admins"], {"scp": None}),
    ],
    ids=["viewer", "app-only", "unknown-principal"],
)
def test_viewers_and_non_human_principals_are_forbidden(
    api: AppContainer,
    stores: dict[str, Any],
    engine: Engine,
    groups: list[str],
    claims: dict[str, Any],
) -> None:
    case_id, _ = _open_case(stores)
    extra: dict[str, object] = {"sub": "service-principal"}
    extra.update({**DELEGATED, **claims})
    token = create_token(
        key_pair=SIGNING_KEY,
        groups=groups,
        extra_claims={k: v for k, v in extra.items() if v is not None},
    )

    for method, path, key in _requests(case_id, str(uuid4())):
        response = _call(api, method, path, token=token, key=key)
        assert response.status_code == 403, (groups, claims, method, path)
    assert stores["client"].calls == []
    assert _operation_count(engine, case_id) == 0


@pytest.mark.parametrize(
    ("overrides", "credential"),
    [
        ({"auth_mode": "token", "operator_approver_token": STATIC_TOKEN}, STATIC_TOKEN),
        (
            {"oidc_provider_mode": "development", "oidc_development_groups": "finance_approvers"},
            "any-development-credential",
        ),
        ({"operator_auth_enabled": False}, None),
    ],
    ids=["static-token", "development-oidc", "auth-disabled"],
)
def test_non_jwks_identities_are_forbidden(
    make_container: Callable[..., AppContainer],
    stores: dict[str, Any],
    engine: Engine,
    overrides: dict[str, Any],
    credential: str | None,
) -> None:
    # Even with a service that trusts the JWKS issuer, these identities are refused.
    container = _with_service(make_container(**overrides), stores["service"])
    case_id, _ = _open_case(stores)

    for method, path, key in _requests(case_id, str(uuid4())):
        response = _call(container, method, path, token=credential, key=key)
        assert response.status_code == 403, (overrides, method, path)
        assert response.json()["status"] == "operator_not_authorized"
    assert stores["client"].calls == []
    assert _operation_count(engine, case_id) == 0


# --- Organizational scope --------------------------------------------------------------------


def test_out_of_scope_cases_are_indistinguishable_from_unknown(
    api: AppContainer, stores: dict[str, Any], engine: Engine
) -> None:
    foreign_id, _ = _open_case(stores, approver_issuer=OTHER_ISSUER)
    own_id, _ = _open_case(stores)
    own_operation = _investigate(api, own_id, "own").json()["operation"]["operation_id"]
    token = _token()

    for case_id in (foreign_id, str(uuid4()), "not-a-uuid"):
        for method, path, key in _requests(case_id, own_operation):
            response = _call(api, method, path, token=token, key=key)
            assert response.status_code == 404, (case_id, method, path)
            assert response.json() == NOT_FOUND
    # Another case's operation through an in-scope case path is also just "not found".
    other_own_id, _ = _open_case(stores)
    crossed = _call(
        api, "GET", f"{BASE}/{other_own_id}/investigations/{own_operation}", token=token
    )
    assert crossed.status_code == 404 and crossed.json() == NOT_FOUND
    assert _operation_count(engine, foreign_id) == 0
    assert len(stores["client"].calls) == 1


# --- Refusals --------------------------------------------------------------------------------


def test_closed_and_unqueryable_cases_are_refused(
    api: AppContainer, stores: dict[str, Any], engine: Engine
) -> None:
    closed_id, _ = _open_case(stores)
    stores["cases"].close_case(
        closed_id,
        operator=verified_human("closer", issuer=ISSUER),
        decision="investigation_complete",
        rationale="Done.",
    )
    unqueryable_id, _ = _open_case(stores, initiation=False)

    closed = _investigate(api, closed_id, "k")
    unqueryable = _investigate(api, unqueryable_id, "k")

    assert (closed.status_code, closed.json()["status"]) == (409, "case_closed")
    assert (unqueryable.status_code, unqueryable.json()["status"]) == (
        409,
        "attempt_not_queryable",
    )
    inspected = _call(api, "GET", f"{BASE}/{closed_id}", token=_token())
    assert inspected.status_code == 200 and inspected.json()["case"]["status"] == "closed"
    assert stores["client"].calls == []
    assert _operation_count(engine, closed_id) == _operation_count(engine, unqueryable_id) == 0


def test_provider_timeout_is_reported_as_unresolved(
    make_container: Callable[..., AppContainer], session_factory: sessionmaker[Session]
) -> None:
    timeout = CountingClient(lambda checkout: transport_failure(checkout, "timeout"))
    stores = _stores(session_factory, timeout)
    container = _with_service(make_container(), stores["service"])
    case_id, _ = _open_case(stores)

    response = _investigate(container, case_id, "timeout")

    assert response.status_code == 201
    body = response.json()
    assert body["operation"]["status"] == "recorded"
    assert body["operation"]["result"]["query"]["transport"] == "timeout"
    assert body["assessment"]["outcome"] == "unresolved_provider_evidence"
    assert body["assessment"]["uncertainty_reasons"]
    assert len(timeout.calls) == 1


def test_evidence_recording_failure_is_reported_as_uncertain(
    api: AppContainer, stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.infrastructure.health import InfrastructureUnavailableError

    case_id, _ = _open_case(stores)

    def unavailable(*_args: object, **_kwargs: object) -> Any:
        raise InfrastructureUnavailableError("Approval storage is unavailable.")

    monkeypatch.setattr(stores["evidence"], "record_stk_query_evidence", unavailable)
    response = _investigate(api, case_id, "uncertain")
    replay = _investigate(api, case_id, "uncertain")

    assert response.status_code == 201
    operation = response.json()["operation"]
    assert (operation["status"], operation["dispatched"], operation["failure_reason"]) == (
        "uncertain",
        None,
        "evidence_recording_unavailable",
    )
    # Never redispatched automatically: the same key returns the uncertain operation.
    assert replay.status_code == 200 and replay.json()["operation"] == operation
    assert len(stores["client"].calls) == 1


def test_unexpected_error_is_a_generic_503(
    api: AppContainer, stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id, _ = _open_case(stores)

    def explode(_checkout: str) -> Any:
        raise RuntimeError("provider exploded with secret-diagnostic-value")

    monkeypatch.setattr(stores["client"], "_respond", explode)
    response = _investigate(api, case_id, "boom")

    assert response.status_code == 503
    assert response.json()["status"] == "recovery_unavailable"
    assert "secret-diagnostic-value" not in response.text


def test_database_outage_is_a_503(make_container: Callable[..., AppContainer]) -> None:
    dead = create_engine(
        "postgresql+psycopg://nobody:nothing@127.0.0.1:1/absent_test",
        connect_args={"connect_timeout": 2},
    )
    try:
        sessions = sessionmaker(bind=dead, autoflush=False, expire_on_commit=False)
        client = CountingClient(_reply("0"))
        container = _with_service(make_container(), _stores(sessions, client)["service"])
        case_id = str(uuid4())

        for method, path, key in _requests(case_id, str(uuid4())):
            response = _call(container, method, path, token=_token(), key=key)
            assert response.status_code == 503, (method, path)
            assert response.json()["status"] == "recovery_unavailable"
            assert "nobody" not in response.text and "127.0.0.1" not in response.text
        assert client.calls == []
    finally:
        dead.dispose()


# --- Cooldown --------------------------------------------------------------------------------


def test_cooldown_returns_429_and_different_keys_cannot_bypass_it(
    make_container: Callable[..., AppContainer],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    stores = _stores(session_factory, CountingClient(_reply("0")), cooldown=300)
    container = _with_service(make_container(), stores["service"])
    case_id, _ = _open_case(stores)

    first = _investigate(container, case_id, "a")
    cooling = _investigate(container, case_id, "b")
    other_operator = _investigate(container, case_id, "c", token=_token("operator-2"))
    replay = _investigate(container, case_id, "a")

    assert first.status_code == 201
    for refused in (cooling, other_operator):
        assert refused.status_code == 429
        assert refused.json()["status"] == "investigation_cooldown"
        assert 1 <= int(refused.headers["Retry-After"]) <= 300
    assert replay.status_code == 200 and replay.json()["operation"] == first.json()["operation"]
    assert len(stores["client"].calls) == 1
    assert _operation_count(engine, case_id) == 1


def test_cooldown_expires_on_the_database_clock(
    make_container: Callable[..., AppContainer],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    stores = _stores(session_factory, CountingClient(_reply("0")), cooldown=300)
    container = _with_service(make_container(), stores["service"])
    recent_id, _ = _open_case(stores)
    expired_id, _ = _open_case(stores)
    _backdated_operation(engine, recent_id, 10)
    _backdated_operation(engine, expired_id, 301)

    cooling = _investigate(container, recent_id, "new")
    allowed = _investigate(container, expired_id, "new")

    assert cooling.status_code == 429 and 285 <= int(cooling.headers["Retry-After"]) <= 290
    assert allowed.status_code == 201
    assert len(stores["client"].calls) == 1


def test_container_uses_the_configured_cooldown(
    make_container: Callable[..., AppContainer],
) -> None:
    service = make_container(recovery_investigation_cooldown_seconds=42).recovery_investigations
    assert service is not None
    assert service._operations._cooldown_seconds == 42  # noqa: SLF001


# --- Concurrency across API workers ---------------------------------------------------------


class _RoundRobin:
    """Hands each call to the next worker service."""

    def __init__(self, services: list[RecoveryInvestigationService]) -> None:
        self._services = services
        self._next = 0
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        with self._lock:
            service = self._services[self._next % len(self._services)]
            self._next += 1
        return getattr(service, name)


def _concurrent(
    make_container: Callable[..., AppContainer],
    postgres_url: str,
    client: CountingClient,
    case_id: str,
    keys: list[str],
    *,
    cooldown: float,
) -> list[httpx.Response]:
    engines = [create_engine(postgres_url, pool_size=2) for _ in keys]
    services = [
        _stores(
            sessionmaker(bind=e, autoflush=False, expire_on_commit=False),
            client,
            cooldown=cooldown,
        )["service"]
        for e in engines
    ]
    # Each request is served by a different worker service with its own engine and pool.
    container = _with_service(make_container(), _RoundRobin(services))  # type: ignore[arg-type]
    app.dependency_overrides[get_app_container] = lambda: container
    token = _token()
    results: list[Any] = [None] * len(keys)
    barrier = threading.Barrier(len(keys))

    def run(index: int) -> None:
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": keys[index],
        }
        barrier.wait()
        try:
            results[index] = TestClient(app).post(
                f"{BASE}/{case_id}/investigations", headers=headers
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced by the caller
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(keys))]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    finally:
        for e in engines:
            e.dispose()
    failures = [r for r in results if not isinstance(r, httpx.Response)]
    assert failures == [], failures
    return results


def test_concurrent_same_key_requests_across_workers_dispatch_once(
    make_container: Callable[..., AppContainer],
    postgres_url: str,
    stores: dict[str, Any],
    engine: Engine,
) -> None:
    case_id, _ = _open_case(stores)
    shared = CountingClient(_reply("0"))

    responses = _concurrent(make_container, postgres_url, shared, case_id, ["same"] * 6, cooldown=0)

    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 200, 200, 200, 200, 201], [r.text for r in responses]
    assert len({r.json()["operation"]["operation_id"] for r in responses}) == 1
    assert len(shared.calls) == 1
    assert _operation_count(engine, case_id) == 1


def test_concurrent_different_keys_across_workers_respect_the_cooldown(
    make_container: Callable[..., AppContainer],
    postgres_url: str,
    stores: dict[str, Any],
    engine: Engine,
) -> None:
    case_id, _ = _open_case(stores)
    shared = CountingClient(_reply("0"))
    keys = [f"key-{index}" for index in range(6)]

    responses = _concurrent(make_container, postgres_url, shared, case_id, keys, cooldown=300)

    codes = sorted(r.status_code for r in responses)
    assert codes == [201, 429, 429, 429, 429, 429], [r.text for r in responses]
    assert len(shared.calls) == 1
    assert _operation_count(engine, case_id) == 1


# --- Wiring and fail-closed availability -----------------------------------------------------


def test_container_wiring_inspects_but_refuses_queries_without_a_real_client(
    make_container: Callable[..., AppContainer],
    stores: dict[str, Any],
    engine: Engine,
) -> None:
    container = make_container()  # mock Daraja: no STK Push Query transport
    assert container.recovery_investigations is not None
    assert container.recovery_status_queries_available is False
    case_id, _ = _open_case(stores)

    inspected = _call(container, "GET", f"{BASE}/{case_id}", token=_token())
    refused = _investigate(container, case_id, "k")

    assert inspected.status_code == 200 and inspected.json()["case"]["case_id"] == case_id
    assert refused.status_code == 503 and refused.json()["status"] == "recovery_unavailable"
    assert _operation_count(engine, case_id) == 0


def test_container_trust_comes_only_from_the_jwks_issuer(
    make_container: Callable[..., AppContainer], stores: dict[str, Any]
) -> None:
    # Static-token mode trusts no issuer, so even a valid JWKS-shaped identity is refused.
    container = make_container(auth_mode="token", operator_approver_token=STATIC_TOKEN)
    case_id, _ = _open_case(stores)

    response = _call(container, "GET", f"{BASE}/{case_id}", token=STATIC_TOKEN)

    assert response.status_code == 403


def test_routes_fail_closed_without_postgres(
    make_container: Callable[..., AppContainer],
) -> None:
    container = make_container(storage_mode="memory")
    assert container.recovery_investigations is None

    for method, path, key in _requests(str(uuid4()), str(uuid4())):
        response = _call(container, method, path, token=_token(), key=key)
        assert response.status_code == 503, (method, path)
        assert response.json()["status"] == "recovery_unavailable"


def test_unsupported_methods_are_not_exposed(api: AppContainer, stores: dict[str, Any]) -> None:
    case_id, _ = _open_case(stores)
    token = _token()

    for method, path in (
        ("POST", f"{BASE}/{case_id}"),
        ("PATCH", f"{BASE}/{case_id}"),
        ("DELETE", f"{BASE}/{case_id}"),
        ("POST", f"{BASE}/{case_id}/close"),
        ("POST", f"{BASE}/{case_id}/assign"),
        ("POST", f"{BASE}/{case_id}/execute"),
        ("GET", BASE),
    ):
        response = _call(api, method, path, token=token)
        assert response.status_code in {404, 405}, (method, path)
    assert stores["client"].calls == []


def test_recovery_routes_are_not_reachable_from_mcp() -> None:
    for path in (REPOSITORY_ROOT / "app" / "mcp").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                assert "recovery" not in node.module, path
            elif isinstance(node, ast.Import):
                assert all("recovery" not in alias.name for alias in node.names), path


# --- PR #17 review: scoped lookup (case-existence disclosure) --------------------------------


def _capture_statements(engine: Engine) -> tuple[list[str], Callable[[], None]]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(engine, "before_cursor_execute", record)
    return statements, lambda: event.remove(engine, "before_cursor_execute", record)


def _forbid_unscoped_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("scope must be resolved by the single scoped lookup")

    monkeypatch.setattr(PostgresApprovalRepository, "list_decisions", forbidden)
    monkeypatch.setattr(PostgresRecoveryCaseRepository, "get_case", forbidden)


def test_unknown_and_out_of_scope_cases_use_the_same_scoped_query(
    api: AppContainer,
    stores: dict[str, Any],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreign_id, _ = _open_case(stores, approver_issuer=OTHER_ISSUER)
    own_id, _ = _open_case(stores)
    token = _token()
    _forbid_unscoped_reads(monkeypatch)

    for unknown, scoped_out in zip(
        _requests(str(uuid4()), str(uuid4())), _requests(foreign_id, str(uuid4())), strict=True
    ):
        traces = []
        for method, path, key in (unknown, scoped_out):
            statements, stop = _capture_statements(engine)
            try:
                response = _call(api, method, path, token=token, key=key)
            finally:
                stop()
            assert response.status_code == 404 and response.json() == NOT_FOUND, path
            traces.append(statements)
        # Same statements in the same order: one scoped lookup and nothing else. This
        # equalizes the database work; it does not claim constant-time SQL execution.
        assert traces[0] == traces[1], traces
        assert len(traces[0]) == 1, traces[0]
        assert "approval_decisions" in traces[0][0] and "EXISTS" in traces[0][0].upper()

    assert _call(api, "GET", f"{BASE}/{own_id}", token=token).status_code == 200
    assert stores["client"].calls == []


def _insert_decision(engine: Engine, case_id: str, **values: str) -> None:
    columns = {
        "decision": "approve",
        "principal_type": "human",
        "authentication_method": "oidc_jwks",
        **values,
    }
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO approval_decisions (decision_id, approval_id, payload_hash,"
                " reviewer_issuer, reviewer_subject, decision, principal_type,"
                " authentication_method, reviewer_roles, decided_at)"
                " SELECT :id, c.approval_id, c.payload_hash, :issuer, :subject, :decision,"
                " :principal, :method, CAST('[\"approver\"]' AS jsonb), clock_timestamp()"
                " FROM payment_recovery_cases c WHERE c.case_id = :case"
            ),
            {
                "id": str(uuid4()),
                "issuer": ISSUER,
                "subject": f"late-{uuid4()}",
                "decision": columns["decision"],
                "principal": columns["principal_type"],
                "method": columns["authentication_method"],
                "case": case_id,
            },
        )


@pytest.mark.parametrize(
    "decision",
    [
        {"decision": "reject"},
        {"principal_type": "application"},
        {"authentication_method": "static_token"},
    ],
    ids=["reject", "application", "static-token"],
)
def test_only_verified_human_approvals_grant_scope(
    api: AppContainer, stores: dict[str, Any], engine: Engine, decision: dict[str, str]
) -> None:
    case_id, _ = _open_case(stores, approver_issuer=OTHER_ISSUER)
    # A same-issuer decision that is not a verified-human approval never grants scope.
    _insert_decision(engine, case_id, **decision)

    for method, path, key in _requests(case_id, str(uuid4())):
        response = _call(api, method, path, token=_token(), key=key)
        assert response.status_code == 404 and response.json() == NOT_FOUND, path
    assert stores["client"].calls == []


# --- PR #17 review: free-text disclosure -----------------------------------------------------

NOTE_SECRET = "note-secret-Bearer-eyJfakecredential"
RATIONALE_SECRET = "rationale-secret-consumer-key-fake"
NESTED_SECRET = "nested-secret-provider-diagnostic"
EVENT_FIELDS = {
    "event_id",
    "sequence",
    "event_type",
    "actor_type",
    "actor_issuer",
    "actor_subject",
    "actor_authentication_method",
    "from_status",
    "to_status",
    "has_note",
    "details",
    "recorded_at",
}


def _event_rows(engine: Engine, case_id: str) -> list[tuple[Any, ...]]:
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT event_type, note, details FROM payment_recovery_case_events"
                    " WHERE case_id = :c ORDER BY sequence"
                ),
                {"c": case_id},
            )
        ]


def _insert_event_with_nested_text(engine: Engine, case_id: str) -> None:
    """Append an event whose details carry arbitrary nested text (as a future writer might)."""

    details = {
        "closure_decision": "investigation_complete",
        "extra": {"nested": NESTED_SECRET},
        "opening_reason": {"text": NESTED_SECRET},
    }
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO payment_recovery_case_events (event_id, case_id, sequence,"
                " event_type, actor_type, actor_issuer, actor_subject,"
                " actor_authentication_method, details, recorded_at)"
                " SELECT :id, CAST(:c AS varchar), max(sequence) + 1, 'note_recorded', 'operator',"
                " :iss,"
                " 'note-author', 'oidc_jwks', CAST(:details AS jsonb), clock_timestamp()"
                " FROM payment_recovery_case_events WHERE case_id = :c"
            ),
            {"id": str(uuid4()), "c": case_id, "iss": ISSUER, "details": json.dumps(details)},
        )


def test_notes_rationales_and_detail_text_are_not_returned(
    api: AppContainer, stores: dict[str, Any], engine: Engine
) -> None:
    case_id, _ = _open_case(stores)
    operator = verified_human("note-author", issuer=ISSUER)
    stores["cases"].record_note(case_id, operator=operator, note=NOTE_SECRET)
    stores["cases"].close_case(
        case_id, operator=operator, decision="investigation_complete", rationale=RATIONALE_SECRET
    )
    _insert_event_with_nested_text(engine, case_id)

    response = _call(api, "GET", f"{BASE}/{case_id}", token=_token())
    refused = _investigate(api, case_id, "after-close")

    assert response.status_code == 200
    assert refused.status_code == 409
    assert set(refused.json()) == {"status", "allowed", "reason"}
    for secret in (NOTE_SECRET, RATIONALE_SECRET, NESTED_SECRET):
        assert secret not in response.text
        assert secret not in refused.text

    history = response.json()["history"]
    for item in history:
        assert set(item) == EVENT_FIELDS
    assert [item["event_type"] for item in history] == [
        "opened",
        "note_recorded",
        "closed",
        "note_recorded",
    ]
    opened, noted = history[0], history[1]
    assert opened["has_note"] is False and set(opened["details"]) == {"opening_reason"}
    assert noted["has_note"] is True and noted["actor_subject"] == "note-author"
    assert history[-1]["has_note"] is False
    closed = next(item for item in history if item["to_status"] == "closed")
    assert closed["has_note"] is True
    assert closed["details"] == {"closure_decision": "investigation_complete"}
    assert (closed["actor_issuer"], closed["actor_subject"]) == (ISSUER, "note-author")
    assert closed["from_status"] and closed["recorded_at"]
    assert history[-1]["details"] == {"closure_decision": "investigation_complete"}

    # The append-only database history keeps the complete original text.
    rows = _event_rows(engine, case_id)
    notes = [row[1] for row in rows]
    assert NOTE_SECRET in notes and RATIONALE_SECRET in notes
    assert rows[-1][2]["extra"] == {"nested": NESTED_SECRET}


def test_operation_and_assessment_serialization_is_an_allowlist() -> None:
    from app.operator import recovery_routes

    now = datetime.now(UTC)
    injected_assessment: dict[str, Any] = {
        "outcome": "unresolved_provider_evidence",
        "correlation_status": "correlated",
        "conflict_reasons": ["identity_mismatch", f"free text {NESTED_SECRET}"],
        "uncertainty_reasons": [],
        "notes": [f"Operator wrote: {NESTED_SECRET}"],
        "reported_results": [
            {
                "evidence_id": "e-1",
                "sequence": 1,
                "source": "provider_stk_push_query",
                "result_code": "1032",
                "classification": "reported_cancelled",
                "raw": NESTED_SECRET,
            }
        ],
        "evidence": [
            {
                "evidence_id": "e-1",
                "sequence": 1,
                "evidence_type": "provider_query_result",
                "evidence_source": "provider_stk_push_query",
                "role": "reported_result",
                "observation_key": NESTED_SECRET,
            }
        ],
        "evidence_through_sequence": 1,
        "verification_status": "not_verified",
        "verification_reasons": ["verification_policy_not_established"],
        "diagnostic": NESTED_SECRET,
        "completion_established": True,
    }
    operation = RecoveryOperationRecord(
        operation_id="op-1",
        case_id="case-1",
        attempt_id="attempt-1",
        claim_id="claim-1",
        operation_key="key-1",
        operation_type="provider_status_query",
        status="recorded",
        requested_by_issuer=ISSUER,
        requested_by_subject="operator-1",
        requested_by_display_name=NESTED_SECRET,
        requested_by_authentication_method="oidc_jwks",
        dispatched=True,
        evidence_id="e-1",
        failure_reason=NESTED_SECRET,
        result={
            "query": {
                "transport": "ok",
                "request_acceptance": "accepted",
                "provider_result": "reported_cancelled",
                "identity_matches": True,
                "reasons": ["ok", f"{NESTED_SECRET} after 3s"],
                "payload": {"ResultDesc": NESTED_SECRET},
            },
            "evidence_id": "e-1",
            "evidence_type": "provider_query_result",
            "correlated": True,
            "assessment": injected_assessment,
            "exception": NESTED_SECRET,
        },
        requested_at=now,
        finished_at=now,
    )

    serialized = recovery_routes._operation(operation)  # noqa: SLF001
    assessment = recovery_routes._assessment(injected_assessment)  # noqa: SLF001

    assert NESTED_SECRET not in repr(serialized) and NESTED_SECRET not in repr(assessment)
    assert "ResultDesc" not in repr(serialized) and "observation_key" not in repr(assessment)
    assert assessment["conflict_reasons"] == ["identity_mismatch"]
    assert assessment["notes"] == []
    assert assessment["evidence"][0]["evidence_id"] == "e-1"
    assert assessment["reported_results"][0]["result_code"] == "1032"
    assert assessment["completion_established"] is False
    assert "diagnostic" not in assessment
    assert serialized["result"]["query"]["reasons"] == ["ok"]
    assert serialized["result"]["evidence_id"] == "e-1"
    assert serialized["result"]["correlated"] is True
    assert serialized["result"]["assessment"]["conflict_reasons"] == ["identity_mismatch"]
    assert serialized["failure_reason"] == "unrecognized"
