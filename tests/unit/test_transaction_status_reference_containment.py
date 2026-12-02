"""Issue #42 P0: a known CheckoutRequestID is never sent as a Transaction Status TransactionID.

The Transaction Status request's ``TransactionID`` is an M-Pesa transaction identifier
(see ``docs/transaction-status-contract.md``; the exact requirement is UNVERIFIED). An
STK Push ``CheckoutRequestID`` is a different identifier, answered by STK Push Query.
Where a caller can *prove* that its reference is a CheckoutRequestID, the request is
refused before any network call, and the payment outcome stays unknown. Since issue
#45 a reference whose kind cannot be proven is refused too (``unverified_reference``;
see ``test_transaction_status_default_deny.py``); it is never treated as a verified
receipt. Nothing substitutes another query.

Every provider here is a fake transport; no real provider request is made.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx
import pytest
from app.audit.logger import InMemoryAuditLogger
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.main import app
from app.mcp.tools import (
    check_payment_status_tool,
    check_transaction_status_tool,
    run_reconciliation_tool,
)
from app.observability.metrics import InMemoryMetricsRecorder
from app.operator.routes import get_reconciliation_service
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from app.reconciliation.service import ReconciliationService
from app.safety.policy import PaymentPolicy
from app.services.transaction_service import TransactionService
from app.storage.repositories import InMemoryTransactionRepository
from fastapi.testclient import TestClient

CHECKOUT = "ws_CO_02122026120000000000"
UNTYPED = "LKXXXX1234"
OAUTH_PATH = "/oauth/v1/generate"
STATUS_PATH = "/mpesa/transactionstatus/v1/query"
STK_PUSH_PATH = "/mpesa/stkpush/v1/processrequest"
STK_QUERY_PATH = "/mpesa/stkpushquery/v1/query"
REFUSAL = "unsupported_reference"

Handler = Callable[[httpx.Request], httpx.Response]


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
        app_env="development",
        daraja_mode="sandbox",
        daraja_consumer_key="consumer-key",
        daraja_consumer_secret="consumer-secret",
        daraja_passkey="passkey",
        daraja_shortcode="174379",
        daraja_callback_url="https://example.test/callback",
        daraja_initiator_name="testapi",
        daraja_security_credential="encrypted-credential",
        daraja_transaction_status_result_url="https://example.test/status/result",
        daraja_transaction_status_timeout_url="https://example.test/status/timeout",
        daraja_retry_backoff_seconds=0,
        daraja_max_retries=0,
    )


class _Recorder:
    def __init__(self) -> None:
        self.paths: list[str] = []
        self.transaction_ids: list[object] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == OAUTH_PATH:
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        if request.url.path == STATUS_PATH:
            import json

            self.transaction_ids.append(json.loads(request.content)["TransactionID"])
            return httpx.Response(200, json={"ResponseCode": "0"})
        if request.url.path == STK_QUERY_PATH:
            return httpx.Response(
                200,
                json={
                    "ResponseCode": "0",
                    "ResponseDescription": "Accepted",
                    "MerchantRequestID": "mr-1",
                    "CheckoutRequestID": CHECKOUT,
                    "ResultCode": "0",
                    "ResultDesc": "Processed",
                },
            )
        raise AssertionError(f"Unexpected provider call: {request.url.path}")


def _client() -> tuple[RealDarajaClient, _Recorder]:
    recorder = _Recorder()
    client = RealDarajaClient(
        settings=_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    return client, recorder


def _repository(*, provider_transaction_id: str | None = CHECKOUT) -> InMemoryTransactionRepository:
    repository = InMemoryTransactionRepository()
    repository.save_pending_transaction(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-42",
        description="Containment",
        checkout_request_id=CHECKOUT,
        merchant_request_id="mr-1",
        provider_transaction_id=provider_transaction_id,
        provider_reference="mr-1",
    )
    return repository


def _transaction_service(
    repository: InMemoryTransactionRepository | None = None,
) -> tuple[TransactionService, _Recorder, InMemoryAuditLogger]:
    client, recorder = _client()
    audit_logger = InMemoryAuditLogger()
    service = TransactionService(
        policy=PaymentPolicy(max_stk_amount=10_000),
        payment_provider=DarajaPaymentProvider(client),
        transaction_repository=repository or InMemoryTransactionRepository(),
        audit_logger=audit_logger,
        metrics_recorder=InMemoryMetricsRecorder(),
    )
    return service, recorder, audit_logger


def _reconciliation(
    repository: InMemoryTransactionRepository,
) -> tuple[ReconciliationService, _Recorder]:
    client, recorder = _client()
    return (
        ReconciliationService(
            transaction_repository=repository,
            payment_provider=DarajaPaymentProvider(client),
            stale_pending_minutes=10_000,
        ),
        recorder,
    )


def _assert_refused_without_network(recorder: _Recorder) -> None:
    assert recorder.paths == []  # no OAuth, no Transaction Status, no substitute query


# --- MCP status tools --------------------------------------------------------------------


def test_check_transaction_status_tool_never_sends_its_checkout_request_id() -> None:
    service, recorder, audit_logger = _transaction_service()

    response = check_transaction_status_tool({"checkout_request_id": CHECKOUT}, service)

    _assert_refused_without_network(recorder)
    assert response.status == REFUSAL
    assert response.status not in {"failed", "completed", "query_accepted"}
    assert "payment outcome is unknown" in response.reason
    assert response.data["checkout_request_id"] == CHECKOUT
    (event,) = audit_logger.events
    assert event.event_type == "transaction_status_checked"
    assert event.payload == {
        "checkout_request_id": CHECKOUT,
        "status": REFUSAL,
        "local_transaction_id": None,
        "reference_kind": "checkout_request_id",
        "reference_provenance": "declared_checkout_request_id",
        "reference_verification": "unverified",
    }


def test_check_payment_status_refuses_a_reference_proven_to_be_a_checkout_request_id() -> None:
    repository = _repository()
    service, recorder, audit_logger = _transaction_service(repository)

    response = check_payment_status_tool({"provider_transaction_id": CHECKOUT}, service)

    _assert_refused_without_network(recorder)
    assert response.status == REFUSAL
    assert response.data["local_transaction"]["checkout_request_id"] == CHECKOUT
    assert audit_logger.events[0].payload["local_transaction_id"] is not None


def test_check_payment_status_refuses_an_unproven_reference() -> None:
    """Issue #45: a reference of unknown kind is refused, never treated as a receipt."""

    service, recorder, _ = _transaction_service()

    response = check_payment_status_tool({"provider_transaction_id": UNTYPED}, service)

    _assert_refused_without_network(recorder)
    assert response.status == "unverified_reference"
    assert recorder.transaction_ids == []


def test_blocked_request_is_still_a_refusal() -> None:
    client, recorder = _client()
    service = TransactionService(
        policy=PaymentPolicy(max_stk_amount=10_000),
        payment_provider=DarajaPaymentProvider(client),
        transaction_repository=InMemoryTransactionRepository(),
        audit_logger=InMemoryAuditLogger(),
        metrics_recorder=InMemoryMetricsRecorder(),
    )

    response = check_transaction_status_tool({"checkout_request_id": ""}, service)

    assert response.allowed is False
    assert response.status == "blocked"
    assert recorder.paths == []


def test_mock_mode_refuses_without_fabricating_an_outcome() -> None:
    container = AppContainer.mock(settings=_settings())

    response = check_transaction_status_tool(
        {"checkout_request_id": CHECKOUT}, container.transaction_service
    )

    assert response.status == REFUSAL
    assert response.status not in {"completed", "failed"}


# --- Legacy reconciliation, MCP and operator ---------------------------------------------


def test_reconciliation_does_not_send_a_rows_checkout_request_id() -> None:
    repository = _repository()
    before = repository.list_transactions()
    service, recorder = _reconciliation(repository)

    summary = service.run_reconciliation()

    _assert_refused_without_network(recorder)
    (finding,) = summary.findings
    assert finding.finding_type == "provider_status_unknown"
    assert finding.provider_status == REFUSAL
    assert finding.provider_evidence == "not_queried"
    assert "payment outcome is unknown" in finding.reason
    assert summary.pending_local_but_provider_failed == 0
    assert summary.pending_local_but_provider_completed == 0
    assert repository.list_transactions() == before


def test_reconciliation_without_provider_transaction_id_uses_and_refuses_the_checkout() -> None:
    service, recorder = _reconciliation(_repository(provider_transaction_id=None))

    (finding,) = service.run_reconciliation().findings

    _assert_refused_without_network(recorder)
    assert finding.provider_evidence == "not_queried"


def test_reconciliation_refuses_an_unproven_provider_reference() -> None:
    service, recorder = _reconciliation(_repository(provider_transaction_id=UNTYPED))

    (finding,) = service.run_reconciliation().findings

    _assert_refused_without_network(recorder)
    assert finding.provider_status == "unverified_reference"
    assert finding.provider_evidence == "not_queried"


def test_mcp_reconciliation_reports_not_queried() -> None:
    service, recorder = _reconciliation(_repository())

    response = run_reconciliation_tool({}, service)

    _assert_refused_without_network(recorder)
    summary = response.data["summary"]
    assert summary["findings"][0]["provider_evidence"] == "not_queried"
    assert summary["pending_local_but_provider_failed"] == 0


def test_operator_reconciliation_reports_not_queried_and_keeps_authorization() -> None:
    service, recorder = _reconciliation(_repository())
    open_container = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            operator_auth_enabled=False,
        )
    )
    app.dependency_overrides[get_app_container] = lambda: open_container
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    try:
        response = TestClient(app).post("/operator/reconciliation/run")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["summary"]["findings"][0]["provider_evidence"] == "not_queried"
    _assert_refused_without_network(recorder)

    secured = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            operator_auth_enabled=True,
        )
    )
    app.dependency_overrides[get_app_container] = lambda: secured
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    try:
        refused = TestClient(app).post("/operator/reconciliation/run")
    finally:
        app.dependency_overrides.clear()
    assert refused.status_code in {401, 403}


# --- Adapter and clients -----------------------------------------------------------------


def test_adapter_refuses_a_typed_checkout_reference_without_any_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.payments.references import CheckoutRequestReference

    client, recorder = _client()

    with caplog.at_level(logging.DEBUG):
        response = DarajaPaymentProvider(client).check_transaction_status(
            CheckoutRequestReference(CHECKOUT)
        )

    _assert_refused_without_network(recorder)
    assert response.status == REFUSAL
    assert response.result_code == ""
    assert response.error_category == "validation_error"


def test_mock_client_refuses_a_typed_checkout_reference() -> None:
    from app.payments.references import CheckoutRequestReference

    response = MockDarajaClient().check_transaction_status(CheckoutRequestReference(CHECKOUT))

    assert response.status == REFUSAL


def test_other_providers_ignore_the_checkout_marker() -> None:
    from app.payments.references import CheckoutRequestReference

    response = AirtelMoneyMockProvider().check_transaction_status(
        CheckoutRequestReference("airtel_txn_1")
    )

    assert response.status == "query_accepted"


def test_stk_push_query_is_unchanged_and_never_substituted() -> None:
    client, recorder = _client()

    result = client.query_stk_push_status(CHECKOUT)

    assert recorder.paths.count(STK_QUERY_PATH) == 1
    assert STATUS_PATH not in recorder.paths
    assert result.completion_established is False
