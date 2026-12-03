"""PostgreSQL tests for querying Daraja and recording STK query evidence (Slice E2.3a).

Daraja is always mocked (a fake client, or ``RealDarajaClient`` over
``httpx.MockTransport``); no live endpoint is called and no payment is initiated.
Fixtures live in ``tests/integration/conftest.py``; tests skip unless
``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from app.approvals.postgres_repository import PostgresApprovalRepository
from app.bootstrap.container import AppContainer
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.daraja.stk_push_query import (
    STK_PUSH_QUERY_PATH,
    StkPushQueryResult,
    interpret_stk_push_query_response,
    transport_failure,
)
from app.infrastructure.health import InfrastructureUnavailableError
from app.main import app
from app.payments.execution_claims import ClaimOutcome, PostgresExecutionClaimRepository
from app.payments.execution_evidence import (
    ExecutionAttemptNotFoundError,
    ExecutionAttemptRecord,
    PostgresExecutionEvidenceRepository,
)
from app.payments.providers import DarajaPaymentProvider
from app.payments.stk_query_evidence import AttemptNotQueryableError, StkQueryEvidenceService
from app.policy.tool_policy import AGENT_FORBIDDEN_TOOLS, CURRENT_MCP_TOOLS
from app.services.payment_service import PaymentService
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import VERIFIED_TEST_ISSUER, verified_human
from tests.integration.postgres_support import create_owned_approval
from tests.unit.test_daraja_client import sandbox_settings

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PAYLOAD: dict[str, Any] = {
    "phone_number": "254700000000",
    "amount": 75_000,
    "account_reference": "INV-E23A-S",
    "description": "Supplier settlement",
    "idempotency_key": "idem-e23a-s",
}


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
        (PaymentService, "initiate_stk_push"),
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


class FakeQueryClient:
    """Returns a prepared query result and records what was asked."""

    def __init__(self, respond: Callable[[str], StkPushQueryResult]) -> None:
        self.calls: list[str] = []
        self._respond = respond

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        self.calls.append(checkout_request_id)
        return self._respond(checkout_request_id)


def _reply(**body: Any) -> Callable[[str], StkPushQueryResult]:
    def respond(checkout: str) -> StkPushQueryResult:
        payload = {
            "ResponseCode": "0",
            "ResponseDescription": "Accepted",
            "MerchantRequestID": f"mr-{checkout}",
            "CheckoutRequestID": checkout,
            **body,
        }
        return interpret_stk_push_query_response(checkout, http_status=200, payload=payload)

    return respond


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
        PostgresExecutionClaimRepository(session_factory, worker_id="worker-e23a-s"),
        PostgresExecutionEvidenceRepository(session_factory),
    )


def _attempt(
    repositories: tuple[Any, Any, Any],
    *,
    initiation: list[str] | None = None,
    submitted: bool = True,
) -> tuple[ClaimOutcome, ExecutionAttemptRecord]:
    approvals, claims, evidence = repositories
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
    if submitted:
        evidence.record_submission_started(attempt.attempt_id, claim_token=owner)
    for index, checkout in enumerate(initiation or []):
        evidence.record_provider_observation(
            attempt.attempt_id,
            source="provider_initiation_response",
            observation_key=f"initiation-{index}",
            result_code="0",
            checkout_request_id=checkout,
            merchant_request_id=f"mr-{checkout}",
            provider_transaction_id=checkout,
            claim_token=owner,
        )
    return claim, attempt


def _checkout() -> str:
    return f"ws_CO_{uuid4().hex[:16]}"


def _stk_rows(engine: Engine, attempt_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT * FROM payment_execution_evidence WHERE attempt_id = :a"
                    " AND evidence_source = 'provider_stk_push_query' ORDER BY sequence"
                ),
                {"a": attempt_id},
            ).mappings()
        ]


# --- Correlated results -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("code", "provider_result"), [("0", "reported_success"), ("1032", "reported_failure")]
)
def test_correlated_query_result_is_recorded_without_completion(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    code: str,
    provider_result: str,
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim, attempt = _attempt(repositories, initiation=[checkout])
    client = FakeQueryClient(_reply(ResultCode=code, ResultDesc="Provider description"))

    recording = StkQueryEvidenceService(evidence, client).query_and_record(claim.claim.claim_id)

    assert client.calls == [checkout]  # only the attempt's own identifier, exactly once
    assert recording.correlated is True and recording.created is True
    assert recording.completion_established is False
    assert recording.settlement_confirmed is False
    row = recording.evidence
    assert row.evidence_type == "provider_response_observed"
    assert row.evidence_source == "provider_stk_push_query"
    assert (row.result_code, row.checkout_request_id) == (code, checkout)
    assert row.provider_transaction_id is None
    assert row.verification_level == "unverified"
    assert row.provider_diagnostics is not None
    assert row.provider_diagnostics["provider_result"] == provider_result
    assert row.provider_diagnostics["classification"] == "correlated_provider_result"
    assert row.provider_diagnostics["completion_established"] is False
    assert evidence.assess(claim.claim.claim_id).confirmed is False
    assert len(_stk_rows(engine, attempt.attempt_id)) == 1


# --- Uncertain outcomes -------------------------------------------------------------------


UNCERTAIN: dict[str, Callable[[str], StkPushQueryResult]] = {
    "timeout": lambda c: transport_failure(c, "timeout"),
    "connection-error": lambda c: transport_failure(c, "connection_error"),
    "oauth-failed": lambda c: transport_failure(c, "oauth_failed", http_status=401),
    "circuit-open": lambda c: transport_failure(c, "circuit_open"),
    "invalid-json": lambda c: transport_failure(c, "invalid_json", http_status=200),
    "http-500": lambda c: interpret_stk_push_query_response(
        c,
        http_status=500,
        payload={"requestId": "r", "errorCode": "500.001.1001", "errorMessage": "In progress"},
    ),
    "query-rejected": lambda c: interpret_stk_push_query_response(
        c, http_status=200, payload={"ResponseCode": "1", "CheckoutRequestID": c}
    ),
    "no-result": _reply(),
    "unrecognized-result": _reply(ResultCode="abc"),
    "malformed": _reply(ResultCode="0", ResultDesc={"x": 1}),
    "missing-identifier": lambda c: interpret_stk_push_query_response(
        c, http_status=200, payload={"ResponseCode": "0", "ResultCode": "0"}
    ),
    "merchant-mismatch": _reply(ResultCode="0", MerchantRequestID="mr-someone-else"),
}


@pytest.mark.parametrize("respond", list(UNCERTAIN.values()), ids=list(UNCERTAIN))
def test_uncertain_outcomes_are_recorded_as_unresolved(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    respond: Callable[[str], StkPushQueryResult],
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim, attempt = _attempt(repositories, initiation=[checkout])
    stage_before = evidence.assess(claim.claim.claim_id)
    client = FakeQueryClient(respond)

    recording = StkQueryEvidenceService(evidence, client).query_and_record(claim.claim.claim_id)

    assert client.calls == [checkout]
    assert recording.correlated is False
    row = recording.evidence
    assert row.evidence_type == "provider_query_unresolved"
    assert (row.result_code, row.checkout_request_id, row.merchant_request_id) == (None, None, None)
    assert row.provider_diagnostics is not None
    assert row.provider_diagnostics["classification"] == "unresolved"
    assert row.provider_diagnostics["transport"] == recording.query.transport
    assert evidence.assess(claim.claim.claim_id) == stage_before  # never becomes success
    assert len(_stk_rows(engine, attempt.attempt_id)) == 1


def test_mismatched_response_is_quarantined_on_the_queried_attempt_only(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    checkout_a, checkout_b = _checkout(), _checkout()
    claim_a, attempt_a = _attempt(repositories, initiation=[checkout_a])
    claim_b, attempt_b = _attempt(repositories, initiation=[checkout_b])
    before_b = evidence.list_evidence(claim_b.claim.claim_id)

    def answer_for_b(checkout: str) -> StkPushQueryResult:
        payload = {"ResponseCode": "0", "CheckoutRequestID": checkout_b, "ResultCode": "0"}
        return interpret_stk_push_query_response(checkout, http_status=200, payload=payload)

    client = FakeQueryClient(answer_for_b)
    recording = StkQueryEvidenceService(evidence, client).query_and_record(claim_a.claim.claim_id)

    assert client.calls == [checkout_a]
    row = recording.evidence
    assert row.attempt_id == attempt_a.attempt_id
    assert row.evidence_type == "provider_query_unresolved"
    assert row.provider_diagnostics is not None
    assert row.provider_diagnostics["returned_checkout_request_id"] == checkout_b
    assert "checkout_request_id_mismatch" in row.provider_diagnostics["reasons"]
    assert evidence.list_evidence(claim_b.claim.claim_id) == before_b
    assert _stk_rows(engine, attempt_b.attempt_id) == []


# --- Structured-field validation (PR #13 finding 1) ----------------------------------------


def _attempt_without_initiation_merchant(
    repositories: tuple[Any, Any, Any], checkout: str
) -> ClaimOutcome:
    """An attempt whose owner-recorded initiation response carried no MerchantRequestID."""

    approvals, claims, evidence = repositories
    claim, attempt = _attempt(repositories, initiation=[])
    evidence.record_provider_observation(
        attempt.attempt_id,
        source="provider_initiation_response",
        observation_key="initiation-no-merchant",
        result_code="0",
        checkout_request_id=checkout,
        provider_transaction_id=checkout,
        claim_token=claim.claim_token,
    )
    del approvals, claims
    return claim


UNSTOREABLE: dict[str, dict[str, Any]] = {
    "padded-resultdesc-trailing": {"ResultCode": "0", "ResultDesc": "Success "},
    "padded-resultdesc-leading": {"ResultCode": "1032", "ResultDesc": " Cancelled"},
    "whitespace-resultdesc": {"ResultCode": "0", "ResultDesc": "   "},
    "padded-merchant": {"ResultCode": "0", "MerchantRequestID": "mr-padded "},
    "overlength-resultdesc": {"ResultCode": "0", "ResultDesc": "d" * 256},
    "overlength-merchant": {"ResultCode": "0", "MerchantRequestID": "m" * 129},
    "overlength-resultcode": {"ResultCode": "9" * 33},
    "nul-resultdesc": {"ResultCode": "0", "ResultDesc": "ok\x00"},
    "nul-merchant": {"ResultCode": "0", "MerchantRequestID": "mr\x00x"},
}


@pytest.mark.parametrize("body", list(UNSTOREABLE.values()), ids=list(UNSTOREABLE))
def test_unstoreable_provider_fields_are_recorded_as_unresolved(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    no_payment_initiation: list[str],
    body: dict[str, Any],
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim = _attempt_without_initiation_merchant(repositories, checkout)
    attempt = evidence.get_attempt(claim.claim.claim_id)
    client = FakeQueryClient(
        lambda c: interpret_stk_push_query_response(
            c, http_status=200, payload={"ResponseCode": "0", "CheckoutRequestID": c, **body}
        )
    )

    recording = StkQueryEvidenceService(evidence, client).query_and_record(claim.claim.claim_id)

    assert client.calls == [checkout]  # one query, no retry
    assert recording.correlated is False
    row = recording.evidence
    assert row.evidence_type == "provider_query_unresolved"
    assert (row.result_code, row.checkout_request_id, row.merchant_request_id) == (None, None, None)
    assert row.provider_diagnostics is not None
    assert "structured_field_invalid" in row.provider_diagnostics["reasons"]
    assert row.provider_diagnostics["unstorable_fields"]
    response = row.provider_diagnostics["response"]
    for key, value in body.items():  # original values kept, never trimmed or altered
        assert response[key] == value.replace("\x00", "\ufffd")
    assert recording.completion_established is False
    assert recording.settlement_confirmed is False
    assert no_payment_initiation == []
    assert len(_stk_rows(engine, attempt.attempt_id)) == 1


def test_padded_result_code_is_never_a_provider_result(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim = _attempt_without_initiation_merchant(repositories, checkout)
    service = StkQueryEvidenceService(evidence, FakeQueryClient(_reply(ResultCode=" 0")))

    recording = service.query_and_record(claim.claim.claim_id)

    assert recording.evidence.evidence_type == "provider_query_unresolved"
    assert recording.query.provider_result == "unrecognized"


def test_valid_provider_result_without_initiation_merchant_is_still_observed(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim = _attempt_without_initiation_merchant(repositories, checkout)
    service = StkQueryEvidenceService(
        evidence, FakeQueryClient(_reply(ResultCode="0", ResultDesc="Processed"))
    )

    recording = service.query_and_record(claim.claim.claim_id)

    assert recording.correlated is True
    assert recording.evidence.evidence_type == "provider_response_observed"
    assert recording.evidence.result_description == "Processed"
    diagnostics = recording.evidence.provider_diagnostics
    assert diagnostics is not None
    assert "structured_field_invalid" not in diagnostics["reasons"]


# --- Refusals before any query ------------------------------------------------------------


def test_attempts_without_a_safe_target_are_never_queried(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    client = FakeQueryClient(_reply(ResultCode="0"))
    service = StkQueryEvidenceService(evidence, client)
    no_initiation, _ = _attempt(repositories, initiation=[])
    conflicting, _ = _attempt(repositories, initiation=[_checkout(), _checkout()])
    approvals, claims, _ = repositories

    for claim in (no_initiation, conflicting):
        with pytest.raises(AttemptNotQueryableError):
            service.query_and_record(claim.claim.claim_id)
    with pytest.raises(ExecutionAttemptNotFoundError):
        service.query_and_record(str(uuid4()))
    assert client.calls == []
    del approvals, claims


def test_unreachable_database_fails_before_any_query() -> None:
    unreachable = create_engine(
        "postgresql+psycopg://nobody:nobody@127.0.0.1:1/unreachable_test",
        connect_args={"connect_timeout": 2},
    )
    client = FakeQueryClient(_reply(ResultCode="0"))
    try:
        repository = PostgresExecutionEvidenceRepository(sessionmaker(bind=unreachable))
        with pytest.raises(InfrastructureUnavailableError):
            StkQueryEvidenceService(repository, client).query_and_record(str(uuid4()))
    finally:
        unreachable.dispose()
    assert client.calls == []


# --- Idempotency and repeated queries -----------------------------------------------------


def test_explicit_query_key_is_idempotent_and_new_queries_append(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim, attempt = _attempt(repositories, initiation=[checkout])
    service = StkQueryEvidenceService(evidence, FakeQueryClient(_reply(ResultCode="1032")))

    first = service.query_and_record(claim.claim.claim_id, query_key="q-1")
    again = service.query_and_record(claim.claim.claim_id, query_key="q-1")
    later = service.query_and_record(claim.claim.claim_id)

    assert first.created is True and again.created is False
    assert again.evidence == first.evidence
    assert later.created is True
    assert len(_stk_rows(engine, attempt.attempt_id)) == 2


# --- Real adapter over mocked HTTP --------------------------------------------------------


def test_real_adapter_end_to_end_redacts_and_never_initiates(
    repositories: tuple[Any, Any, Any],
    engine: Engine,
    no_payment_initiation: list[str],
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim, attempt = _attempt(repositories, initiation=[checkout])
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "ResponseCode": "0",
                "CheckoutRequestID": body["CheckoutRequestID"],
                "MerchantRequestID": f"mr-{checkout}",
                "ResultCode": "1037",
                "ResultDesc": "Timeout",
                "debug": {"access_token": "sandbox-token", "Password": "consumer-secret"},
            },
        )

    client = RealDarajaClient(
        settings=sandbox_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    recording = StkQueryEvidenceService(evidence, client).query_and_record(claim.claim.claim_id)

    assert recording.evidence.result_code == "1037"
    assert [r.url.path for r in requests] == ["/oauth/v1/generate", STK_PUSH_QUERY_PATH]
    stored = json.dumps(_stk_rows(engine, attempt.attempt_id), default=str)
    for secret in ("sandbox-token", "consumer-secret", "consumer-key", "passkey"):
        assert secret not in stored
    assert no_payment_initiation == []


def test_provider_http_error_is_sent_once_and_stays_unresolved(
    repositories: tuple[Any, Any, Any],
) -> None:
    _, _, evidence = repositories
    checkout = _checkout()
    claim, _ = _attempt(repositories, initiation=[checkout])
    queries: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        queries.append(request)
        return httpx.Response(503, json={"fault": "unavailable"})

    client = RealDarajaClient(
        settings=sandbox_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    recording = StkQueryEvidenceService(evidence, client).query_and_record(claim.claim.claim_id)

    assert len(queries) == 1  # no automatic query retry
    assert recording.evidence.evidence_type == "provider_query_unresolved"
    assert recording.query.transport == "http_error"


# --- Isolation ----------------------------------------------------------------------------


def test_service_is_not_wired_into_any_interface() -> None:
    tool_names = {*CURRENT_MCP_TOOLS, *AGENT_FORBIDDEN_TOOLS}
    assert not any("query" in name and "stk" in name for name in tool_names)
    paths = [getattr(route, "path", "") for route in app.routes]
    # The existing STK callback route is unrelated; no query or evidence route exists.
    assert not any("query" in path or "evidence" in path for path in paths)
    assert not any("stk" in name or "query" in name for name in AppContainer.__dataclass_fields__)
    module = "app.payments.stk_query_evidence"
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        # E2.3c.2: the internal, unwired investigation service reuses this service.
        # E2.3c.3: the authenticated recovery API (container wiring and its routes).
        if path.name in {
            "stk_query_evidence.py",
            "recovery_operations.py",
            "container.py",
            "recovery_routes.py",
        }:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != module, path
                assert not (
                    node.module == "app.payments"
                    and any(alias.name == "stk_query_evidence" for alias in node.names)
                ), path
            elif isinstance(node, ast.Import):
                assert all(alias.name != module for alias in node.names), path
            elif isinstance(node, ast.Name | ast.Attribute):
                name = node.id if isinstance(node, ast.Name) else node.attr
                assert name not in {"StkQueryEvidenceService", "query_and_record"}, path
