"""E3.6b.2a: transport uncertainty is never reported as a payment failure.

The Daraja Transaction Status API answers synchronously only with a *request*
acknowledgement or rejection; its transaction result goes to an asynchronous
``ResultURL`` that this repository does not ingest. So the legacy status query can
yield exactly three things, none of them a payment outcome:

* ``query_accepted``: the provider accepted the status request (acknowledgement only);
* ``request_rejected``: the provider answered and refused the request;
* ``unavailable``: no usable provider answer (timeout, network, TLS, HTTP 5xx/429/408,
  open circuit breaker, invalid or malformed response).

Since issue #45 the Daraja clients refuse every Transaction Status reference before
sending anything, so production code can no longer reach this transport. These tests
keep its semantics covered through the client's private
``_submit_transaction_status_request``: directly for the client, and through the
test-only ``_TransportSeam`` for the adapter, reconciliation, MCP tools and operator
route. The seam stands in for a future authorized query mechanism (issue #42); nothing
in ``app`` can construct it.

Every provider here is a fake transport; no real provider request is made.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, cast

import httpx
import pytest
from app.audit.logger import InMemoryAuditLogger
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import (
    DarajaClientProtocol,
    MockDarajaClient,
    RealDarajaClient,
    TransactionStatusResponse,
)
from app.main import app
from app.mcp.tools import (
    check_payment_status_tool,
    check_transaction_status_tool,
    run_reconciliation_tool,
)
from app.observability.metrics import InMemoryMetricsRecorder
from app.operator.routes import get_reconciliation_service
from app.payments.providers import DarajaPaymentProvider
from app.reconciliation.service import ReconciliationService
from app.safety.policy import PaymentPolicy
from app.services.transaction_service import TransactionService
from app.storage.repositories import InMemoryTransactionRepository
from fastapi.testclient import TestClient

SECRET_DETAIL = "SECRET-DETAIL-host.internal:8443"
NOT_A_PAYMENT_OUTCOME = {"unavailable", "request_rejected", "query_accepted"}
STATUS_PATH = "/mpesa/transactionstatus/v1/query"
STK_PUSH_PATH = "/mpesa/stkpush/v1/processrequest"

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
    def __init__(self, status_handler: Handler) -> None:
        self.paths: list[str] = []
        self._status_handler = status_handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        return self._status_handler(request)


def _client(status_handler: Handler, **settings: object) -> tuple[RealDarajaClient, _Recorder]:
    recorder = _Recorder(status_handler)
    client = RealDarajaClient(
        settings=_settings().model_copy(update=settings),
        http_client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    return client, recorder


class _TransportSeam:
    """Test-only: routes the public status call to the client's private transport.

    Production Daraja clients refuse every Transaction Status reference (issue #45). This
    seam is not importable from ``app`` and exists only so these tests can keep the
    transport semantics (PR #35) covered through the adapter and its callers.
    """

    def __init__(self, client: RealDarajaClient) -> None:
        self._client = client

    def check_transaction_status(self, reference: str) -> TransactionStatusResponse:
        return self._client._submit_transaction_status_request(str(reference))

    def initiate_stk_push(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("The transport seam never initiates a payment.")


def _seam(client: RealDarajaClient) -> DarajaClientProtocol:
    return cast(DarajaClientProtocol, _TransportSeam(client))


def _raise(exc_type: type[httpx.HTTPError]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type(SECRET_DETAIL, request=request)  # type: ignore[call-arg]

    return handler


def _http(status: int) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, request=request, json={"errorMessage": SECRET_DETAIL})

    return handler


def _body(**kwargs: object) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request, **kwargs)  # type: ignore[arg-type]

    return handler


TRANSPORT_FAILURES: dict[str, tuple[Handler, str]] = {
    "connect_timeout": (_raise(httpx.ConnectTimeout), "timeout"),
    "read_timeout": (_raise(httpx.ReadTimeout), "timeout"),
    "network_failure": (_raise(httpx.ConnectError), "provider_unavailable"),
    "dns_or_tls_failure": (_raise(httpx.ConnectError), "provider_unavailable"),
    "protocol_failure": (_raise(httpx.RemoteProtocolError), "provider_unavailable"),
    "http_500": (_http(500), "provider_unavailable"),
    "http_502": (_http(502), "provider_unavailable"),
    "http_503": (_http(503), "provider_unavailable"),
    "http_504": (_http(504), "provider_unavailable"),
    "http_429": (_http(429), "rate_limited"),
    "http_408": (_http(408), "timeout"),
    "invalid_json": (_body(content=b"not-json"), "unknown_error"),
    "non_object_json": (_body(json=["ResponseCode", "1"]), "unknown_error"),
    "missing_response_code": (_body(json={"ResponseDescription": "?"}), "unknown_error"),
    "null_response_code": (_body(json={"ResponseCode": None}), "unknown_error"),
    "malformed_response_code": (_body(json={"ResponseCode": "1.5"}), "unknown_error"),
}


@pytest.mark.parametrize("case", sorted(TRANSPORT_FAILURES))
def test_transport_failure_is_unavailable_not_payment_failure(case: str) -> None:
    handler, category = TRANSPORT_FAILURES[case]
    client, recorder = _client(handler)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.error_category == category
    assert response.result_code == ""
    assert SECRET_DETAIL not in response.result_description
    assert "unknown" in response.result_description
    assert STK_PUSH_PATH not in recorder.paths


def test_open_circuit_breaker_is_unavailable_and_sends_nothing() -> None:
    client, recorder = _client(_http(503), daraja_circuit_breaker_failure_threshold=1)
    client._submit_transaction_status_request("LKXXXX1234")
    sent = list(recorder.paths)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.error_category == "provider_unavailable"
    assert "circuit breaker" in response.result_description
    assert recorder.paths == sent


@pytest.mark.parametrize(
    ("status", "category"),
    [(400, "validation_error"), (401, "auth_error"), (403, "auth_error"), (404, "unknown_error")],
)
def test_provider_http_rejection_is_request_level(status: int, category: str) -> None:
    client, _ = _client(_http(status))

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "request_rejected"
    assert response.error_category == category
    assert SECRET_DETAIL not in response.result_description


@pytest.mark.parametrize("code", ["1", 1, "2001"])
def test_non_zero_response_code_is_a_request_rejection(code: object) -> None:
    client, _ = _client(_body(json={"ResponseCode": code, "ResponseDescription": "Rejected."}))

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "request_rejected"
    assert response.result_code == str(code)


def test_acknowledgement_is_only_query_accepted() -> None:
    client, recorder = _client(_body(json={"ResponseCode": "0", "ResponseDescription": "Ok"}))

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "query_accepted"
    assert recorder.paths.count(STATUS_PATH) == 1


def test_transport_retries_stay_bounded_and_never_initiate_payment() -> None:
    client, recorder = _client(_raise(httpx.ReadTimeout), daraja_max_retries=2)

    client._submit_transaction_status_request("LKXXXX1234")

    assert recorder.paths.count(STATUS_PATH) == 3
    assert STK_PUSH_PATH not in recorder.paths


def test_mock_client_never_claims_an_acknowledgement_or_a_completed_payment() -> None:
    response = MockDarajaClient().check_transaction_status("ws_CO_MOCK")

    # Default-deny (issue #45): mock mode refuses exactly as the real client does.
    assert response.status == "unverified_reference"
    assert response.status not in {"query_accepted", "completed", "failed"}


# --- Legacy reconciliation over a failing provider ---------------------------------------


def _seeded(status: str) -> InMemoryTransactionRepository:
    repository = InMemoryTransactionRepository()
    repository.save_pending_transaction(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-TRANSPORT",
        description="Transport uncertainty",
        checkout_request_id="ws_CO_TRANSPORT",
        merchant_request_id="mock_transport",
        # A reference of unknown kind: a row's own CheckoutRequestID is never sent as a
        # Transaction Status TransactionID (issue #42), so this exercises the request.
        provider_transaction_id="LKXXXX1234",
        provider_reference="mock_transport",
    )
    if status != "pending":
        repository.update_transaction_status(
            checkout_request_id="ws_CO_TRANSPORT",
            status=status,
            result_code=0 if status == "completed" else 1,
            result_description=status,
        )
    return repository


def _service(
    repository: InMemoryTransactionRepository, handler: Handler
) -> tuple[ReconciliationService, _Recorder]:
    client, recorder = _client(handler)
    service = ReconciliationService(
        transaction_repository=repository,
        payment_provider=DarajaPaymentProvider(_seam(client)),
        stale_pending_minutes=10_000,
    )
    return service, recorder


FAILED_LABELS = {
    "pending_local_but_provider_failed",
    "completed_local_but_provider_failed",
    "pending_local_but_provider_completed",
    "failed_local_but_provider_completed",
}


@pytest.mark.parametrize("local_status", ["pending", "completed"])
@pytest.mark.parametrize("case", ["read_timeout", "network_failure", "http_503", "http_429"])
def test_reconciliation_reports_unavailable_evidence_not_failure(
    local_status: str, case: str
) -> None:
    repository = _seeded(local_status)
    before = repository.list_transactions()
    service, recorder = _service(repository, TRANSPORT_FAILURES[case][0])

    summary = service.run_reconciliation()

    assert not {f.finding_type for f in summary.findings} & FAILED_LABELS
    assert summary.pending_local_but_provider_failed == 0
    assert summary.completed_local_but_provider_failed == 0
    (finding,) = summary.findings
    assert finding.finding_type == "provider_status_unknown"
    assert finding.provider_status == "unavailable"
    assert finding.provider_evidence == "unavailable"
    assert "not a payment failure" in finding.reason
    assert repository.list_transactions() == before
    assert STK_PUSH_PATH not in recorder.paths
    assert recorder.paths.count(STATUS_PATH) == 1


def test_reconciliation_reports_request_rejection_separately() -> None:
    service, _ = _service(_seeded("pending"), _http(400))

    (finding,) = service.run_reconciliation().findings

    assert finding.finding_type == "provider_status_unknown"
    assert finding.provider_evidence == "request_rejected"
    assert "not a payment outcome" in finding.reason


def test_reconciliation_treats_acknowledgement_as_unresolved() -> None:
    service, _ = _service(_seeded("pending"), _body(json={"ResponseCode": "0"}))

    (finding,) = service.run_reconciliation().findings

    assert finding.finding_type == "provider_status_unknown"
    assert finding.provider_evidence == "acknowledgement_only"
    assert "not ingested" in finding.reason


def test_mcp_reconciliation_never_labels_transport_failure_as_payment_failure() -> None:
    service, _ = _service(_seeded("pending"), TRANSPORT_FAILURES["read_timeout"][0])

    response = run_reconciliation_tool({}, service)

    summary = response.data["summary"]
    assert summary["pending_local_but_provider_failed"] == 0
    assert summary["findings"][0]["provider_evidence"] == "unavailable"
    assert SECRET_DETAIL not in str(response.model_dump())


def test_mcp_status_tool_returns_unavailable_without_raw_detail() -> None:
    client, _ = _client(TRANSPORT_FAILURES["network_failure"][0])
    container = AppContainer.mock(settings=_settings())
    service = container.transaction_service
    service._payment_provider = DarajaPaymentProvider(_seam(client))

    response = check_payment_status_tool({"provider_transaction_id": "LKXXXX1234"}, service)

    assert response.status == "unavailable"
    assert response.status != "failed"
    assert SECRET_DETAIL not in str(response.model_dump())


def test_operator_reconciliation_route_reports_unavailable_evidence() -> None:
    container = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            operator_auth_enabled=False,
        )
    )
    service, _ = _service(_seeded("pending"), TRANSPORT_FAILURES["read_timeout"][0])
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    try:
        response = TestClient(app).post("/operator/reconciliation/run")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    summary = response.json()["summary"]
    assert summary["pending_local_but_provider_failed"] == 0
    assert summary["findings"][0]["provider_evidence"] == "unavailable"
    assert SECRET_DETAIL not in response.text


def test_genuine_provider_reported_failure_is_still_a_mismatch() -> None:
    """An adapter that reports a transaction-level outcome is still compared."""

    class ReportingProvider:
        def initiate_payment(self, **_: object) -> object:
            raise AssertionError("Reconciliation must not initiate payments.")

        def check_transaction_status(self, reference: str) -> object:
            from app.payments.providers import PaymentStatusResponse

            return PaymentStatusResponse(
                checkout_request_id=reference,
                result_code="1032",
                result_description="Cancelled by user",
                status="failed",
            )

    service = ReconciliationService(
        transaction_repository=_seeded("pending"),
        payment_provider=ReportingProvider(),  # type: ignore[arg-type]
        stale_pending_minutes=10_000,
    )

    (finding,) = service.run_reconciliation().findings

    assert finding.finding_type == "pending_local_but_provider_failed"
    assert finding.provider_evidence == "provider_reported"


def test_reconciliation_does_not_retry_or_resubmit_after_an_exception() -> None:
    class RaisingProvider:
        calls = 0

        def initiate_payment(self, **_: object) -> object:
            raise AssertionError("Reconciliation must not initiate payments.")

        def check_transaction_status(self, reference: str) -> object:
            RaisingProvider.calls += 1
            raise RuntimeError(SECRET_DETAIL)

    service = ReconciliationService(
        transaction_repository=_seeded("pending"),
        payment_provider=RaisingProvider(),  # type: ignore[arg-type]
        stale_pending_minutes=10_000,
    )

    (finding,) = service.run_reconciliation().findings

    assert RaisingProvider.calls == 1
    assert finding.provider_evidence == "unavailable"
    assert SECRET_DETAIL not in finding.reason


def test_storage_failure_is_not_hidden() -> None:
    class BrokenRepository(InMemoryTransactionRepository):
        def list_transactions(self) -> list:
            raise RuntimeError("database unavailable")

    service, _ = _service(BrokenRepository(), _body(json={"ResponseCode": "0"}))

    with pytest.raises(RuntimeError):
        service.run_reconciliation()


# --- Provider-controlled response text never escapes ------------------------------------

REJECTED_TEXT = "Daraja rejected the transaction status request; this is not a payment outcome."
ACKNOWLEDGED_TEXT = (
    "Daraja acknowledged the transaction status request; the payment outcome is not "
    "known from this response."
)


def _described(code: object) -> Handler:
    return _body(
        json={
            "ResponseCode": code,
            "ResponseDescription": SECRET_DETAIL,
            "errorMessage": SECRET_DETAIL,
            "OriginatorConversationID": "AG_20261202_0001",
        }
    )


def _transaction_service(handler: Handler) -> tuple[TransactionService, InMemoryAuditLogger]:
    client, _ = _client(handler)
    audit_logger = InMemoryAuditLogger()
    service = TransactionService(
        policy=PaymentPolicy(max_stk_amount=10_000),
        payment_provider=DarajaPaymentProvider(_seam(client)),
        transaction_repository=InMemoryTransactionRepository(),
        audit_logger=audit_logger,
        metrics_recorder=InMemoryMetricsRecorder(),
    )
    return service, audit_logger


@pytest.mark.parametrize("code", ["1", 1, "2001"])
def test_rejection_uses_fixed_text_and_keeps_the_bounded_code(code: object) -> None:
    client, recorder = _client(_described(code))

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "request_rejected"
    assert response.result_code == str(code)
    assert response.result_description == REJECTED_TEXT
    assert SECRET_DETAIL not in str(response.model_dump())
    assert recorder.paths.count(STATUS_PATH) == 1


def test_acknowledgement_uses_fixed_text() -> None:
    client, _ = _client(_described("0"))

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "query_accepted"
    assert response.result_code == "0"
    assert response.result_description == ACKNOWLEDGED_TEXT
    assert SECRET_DETAIL not in str(response.model_dump())


@pytest.mark.parametrize(
    "code", ["9" * 9, "1" * 64, 10**20, "1 ", "-1", "1e3", "0x1", "１", "1\n2"]
)
def test_suspicious_response_code_is_unavailable_and_not_echoed(code: object) -> None:
    client, _ = _client(_described(code))

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.result_code == ""
    assert SECRET_DETAIL not in str(response.model_dump())
    assert str(code) not in response.result_description


@pytest.mark.parametrize("code", ["0", "1", "2001", "9" * 9])
@pytest.mark.parametrize("tool", [check_transaction_status_tool, check_payment_status_tool])
def test_provider_text_never_reaches_mcp_status_tools_audit_or_logs(
    code: str, tool: Callable[..., object], caplog: pytest.LogCaptureFixture
) -> None:
    service, audit_logger = _transaction_service(_described(code))
    argument = (
        {"checkout_request_id": "ws_CO_TRANSPORT"}
        if tool is check_transaction_status_tool
        else {"provider_transaction_id": "ws_CO_TRANSPORT"}
    )

    with caplog.at_level(logging.DEBUG):
        response = tool(argument, service)

    dumped = str(response.model_dump())  # type: ignore[attr-defined]
    assert SECRET_DETAIL not in dumped
    assert "failed" not in {response.status, response.data.get("status")}  # type: ignore[attr-defined]
    assert SECRET_DETAIL not in str([event.payload for event in audit_logger.events])
    assert all(SECRET_DETAIL not in str(vars(record)) for record in caplog.records)


def test_response_code_rejection_is_not_a_reconciliation_payment_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    repository = _seeded("pending")
    before = repository.list_transactions()
    service, recorder = _service(repository, _described("2001"))

    with caplog.at_level(logging.DEBUG):
        summary = service.run_reconciliation()
        mcp = run_reconciliation_tool({}, service)

    (finding,) = summary.findings
    assert finding.finding_type == "provider_status_unknown"
    assert finding.provider_evidence == "request_rejected"
    assert summary.pending_local_but_provider_failed == 0
    assert SECRET_DETAIL not in str(summary.model_dump())
    assert SECRET_DETAIL not in str(mcp.model_dump())
    assert all(SECRET_DETAIL not in str(vars(record)) for record in caplog.records)
    assert repository.list_transactions() == before
    assert STK_PUSH_PATH not in recorder.paths


def test_operator_reconciliation_route_hides_provider_rejection_text() -> None:
    container = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            operator_auth_enabled=False,
        )
    )
    service, _ = _service(_seeded("pending"), _described("1"))
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    try:
        response = TestClient(app).post("/operator/reconciliation/run")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["summary"]["findings"][0]["provider_evidence"] == "request_rejected"
    assert SECRET_DETAIL not in response.text
