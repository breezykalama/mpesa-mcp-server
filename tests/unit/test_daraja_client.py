"""Tests for Daraja client implementations."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from app.config import Settings
from app.daraja.client import (
    DarajaCircuitBreaker,
    DarajaProviderError,
    RealDarajaClient,
    TransactionStatusResponse,
)


def sandbox_settings() -> Settings:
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
    )


def production_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
        daraja_mode="production",
        daraja_production_consumer_key="prod-consumer-key",
        daraja_production_consumer_secret="prod-consumer-secret",
        daraja_production_passkey="prod-passkey",
        daraja_production_shortcode="123456",
        daraja_production_callback_url="https://payments.example.test/callback",
        daraja_initiator_name="prodapi",
        daraja_security_credential="encrypted-production-credential",
        daraja_transaction_status_result_url="https://payments.example.test/status/result",
        daraja_transaction_status_timeout_url="https://payments.example.test/status/timeout",
        daraja_retry_backoff_seconds=0,
    )


def test_real_daraja_client_retrieves_oauth_token_and_initiates_stk_push() -> None:
    requests: list[httpx.Request] = []
    stk_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        if request.url.path == "/mpesa/stkpush/v1/processrequest":
            stk_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "CheckoutRequestID": "ws_CO_123",
                    "MerchantRequestID": "merchant_123",
                    "ResponseCode": "0",
                    "ResponseDescription": "Success. Request accepted for processing.",
                },
            )

        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client.initiate_stk_push(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-001",
        description="Invoice payment",
    )

    assert response.checkout_request_id == "ws_CO_123"
    assert response.merchant_request_id == "merchant_123"
    assert requests[0].url.params["grant_type"] == "client_credentials"
    assert requests[1].headers["Authorization"] == "Bearer sandbox-token"
    assert stk_payloads[0]["BusinessShortCode"] == "174379"
    assert stk_payloads[0]["PhoneNumber"] == "254700000000"
    assert stk_payloads[0]["Amount"] == 1_000
    assert stk_payloads[0]["CallBackURL"] == "https://example.test/callback"


def test_real_daraja_client_selects_sandbox_base_url() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        return httpx.Response(
            200,
            json={
                "ResponseCode": "0",
                "ResponseDescription": "Accepted.",
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "query_accepted"
    assert requests[0].url.host == "sandbox.safaricom.co.ke"
    assert requests[1].url.host == "sandbox.safaricom.co.ke"


def test_real_daraja_client_selects_production_base_url() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "production-token"})

        return httpx.Response(
            200,
            json={
                "ResponseCode": "0",
                "ResponseDescription": "Accepted.",
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=production_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "query_accepted"
    assert requests[0].url.host == "api.safaricom.co.ke"
    assert requests[1].headers["Authorization"] == "Bearer production-token"


def test_production_mode_missing_credentials_fails_cleanly_without_live_call() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))

    try:
        RealDarajaClient(
            settings=Settings(
                database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
                daraja_mode="production",
            ),
            http_client=http_client,
        )
    except ValueError as exc:
        assert "DARAJA_PRODUCTION_CONSUMER_KEY" in str(exc)
    else:
        raise AssertionError("Expected missing production credentials to raise.")

    assert requests == []


def test_real_daraja_transaction_status_sends_expected_request() -> None:
    requests: list[httpx.Request] = []
    status_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        if request.url.path == "/mpesa/transactionstatus/v1/query":
            status_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "ResponseCode": "0",
                    "ResponseDescription": "Accept the service request successfully.",
                },
            )

        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("ws_CO_123")

    assert response.checkout_request_id == "ws_CO_123"
    assert response.status == "query_accepted"
    assert response.result_code == "0"
    assert requests[1].url.path == "/mpesa/transactionstatus/v1/query"
    assert requests[1].headers["Authorization"] == "Bearer sandbox-token"
    assert status_payloads[0]["CommandID"] == "TransactionStatusQuery"
    assert status_payloads[0]["TransactionID"] == "ws_CO_123"
    assert status_payloads[0]["PartyA"] == "174379"
    assert status_payloads[0]["IdentifierType"] == 4


def test_real_daraja_transaction_status_non_zero_response_is_request_rejection() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        return httpx.Response(
            200,
            json={
                "ResponseCode": "1",
                "ResponseDescription": "Request failed.",
            },
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "request_rejected"  # a request, not a payment, outcome
    assert response.result_code == "1"
    assert response.result_description == (
        "Daraja rejected the transaction status request; this is not a payment outcome."
    )


def test_real_daraja_oauth_timeout_is_handled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("oauth timeout", request=request)

    settings = sandbox_settings().model_copy(
        update={"daraja_max_retries": 0, "daraja_retry_backoff_seconds": 0}
    )
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=settings, http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.error_category == "timeout"
    assert "timed out" in response.result_description


def test_real_daraja_transaction_status_timeout_is_handled() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        raise httpx.TimeoutException("status timeout", request=request)

    settings = sandbox_settings().model_copy(
        update={"daraja_max_retries": 0, "daraja_retry_backoff_seconds": 0}
    )
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=settings, http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.error_category == "timeout"
    assert "timed out" in response.result_description


def test_real_daraja_transaction_status_401_maps_to_auth_error() -> None:
    response = transaction_status_error_response(401)

    assert response.status == "request_rejected"
    assert response.error_category == "auth_error"


def test_real_daraja_transaction_status_429_maps_to_rate_limited() -> None:
    response = transaction_status_error_response(429)

    assert response.status == "unavailable"
    assert response.error_category == "rate_limited"


def test_real_daraja_transaction_status_503_maps_to_provider_unavailable() -> None:
    response = transaction_status_error_response(503)

    assert response.status == "unavailable"
    assert response.error_category == "provider_unavailable"


def test_real_daraja_retries_oauth_transient_failure() -> None:
    oauth_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal oauth_calls
        if request.url.path == "/oauth/v1/generate":
            oauth_calls += 1
            if oauth_calls == 1:
                return httpx.Response(503, request=request, json={"errorMessage": "Busy"})
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        return httpx.Response(
            200,
            json={
                "ResponseCode": "0",
                "ResponseDescription": "Accepted.",
            },
        )

    settings = sandbox_settings().model_copy(
        update={"daraja_max_retries": 1, "daraja_retry_backoff_seconds": 0}
    )
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=settings, http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "query_accepted"
    assert oauth_calls == 2


def test_real_daraja_transaction_status_missing_credentials_raises_cleanly() -> None:
    client = RealDarajaClient(
        settings=Settings(
            database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
            app_env="development",
            daraja_mode="sandbox",
            daraja_consumer_key="consumer-key",
            daraja_consumer_secret="consumer-secret",
            daraja_shortcode="174379",
        ),
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(500))
        ),
    )

    try:
        client._submit_transaction_status_request("LKXXXX1234")
    except ValueError as exc:
        assert "DARAJA_INITIATOR_NAME" in str(exc)
    else:
        raise AssertionError("Expected missing transaction status credentials to raise.")


def test_real_daraja_transaction_status_network_failure_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        raise httpx.ConnectError("network unavailable", request=request)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.result_code == ""
    assert "network unavailable" not in response.result_description
    assert "outcome is unknown" in response.result_description


def test_real_daraja_transaction_status_http_failure_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        return httpx.Response(500, request=request, json={"errorMessage": "Server error."})

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.result_code == ""
    assert "Server error" not in response.result_description
    assert response.result_description == (
        "Daraja returned HTTP 500; the payment outcome is unknown."
    )


def test_real_daraja_transaction_status_invalid_json_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        return httpx.Response(200, content=b"not-json")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=sandbox_settings(), http_client=http_client)

    response = client._submit_transaction_status_request("LKXXXX1234")

    assert response.status == "unavailable"
    assert response.result_code == ""
    assert response.result_description == (
        "Daraja transaction status response could not be read; the payment outcome is unknown."
    )


def test_daraja_circuit_breaker_opens_after_repeated_failures() -> None:
    status_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal status_calls
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        status_calls += 1
        return httpx.Response(503, request=request, json={"errorMessage": "Unavailable"})

    settings = sandbox_settings().model_copy(
        update={
            "daraja_max_retries": 0,
            "daraja_retry_backoff_seconds": 0,
            "daraja_circuit_breaker_failure_threshold": 2,
        }
    )
    circuit_breaker = DarajaCircuitBreaker(
        enabled=True,
        failure_threshold=2,
        recovery_seconds=60,
    )
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(
        settings=settings,
        http_client=http_client,
        circuit_breaker=circuit_breaker,
    )

    first_response = client._submit_transaction_status_request("LKXXXX1234")
    second_response = client._submit_transaction_status_request("LKXXXX1234")
    third_response = client._submit_transaction_status_request("LKXXXX1234")

    assert first_response.error_category == "provider_unavailable"
    assert second_response.error_category == "provider_unavailable"
    assert third_response.error_category == "provider_unavailable"
    assert "circuit breaker" in third_response.result_description
    assert {first_response.status, second_response.status, third_response.status} == {"unavailable"}
    assert circuit_breaker.state == "open"
    assert status_calls == 2


def test_daraja_circuit_breaker_recovers_after_window() -> None:
    now = 0.0
    status_should_succeed = False

    def clock() -> float:
        return now

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        if status_should_succeed:
            return httpx.Response(
                200,
                json={
                    "ResponseCode": "0",
                    "ResponseDescription": "Accepted.",
                },
            )

        return httpx.Response(503, request=request, json={"errorMessage": "Unavailable"})

    settings = sandbox_settings().model_copy(
        update={
            "daraja_max_retries": 0,
            "daraja_retry_backoff_seconds": 0,
            "daraja_circuit_breaker_failure_threshold": 1,
            "daraja_circuit_breaker_recovery_seconds": 30,
        }
    )
    circuit_breaker = DarajaCircuitBreaker(
        enabled=True,
        failure_threshold=1,
        recovery_seconds=30,
        clock=clock,
    )
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(
        settings=settings,
        http_client=http_client,
        circuit_breaker=circuit_breaker,
    )

    failed_response = client._submit_transaction_status_request("LKXXXX1234")
    now = 31.0
    status_should_succeed = True
    recovered_response = client._submit_transaction_status_request("LKXXXX1234")

    assert failed_response.error_category == "provider_unavailable"
    assert recovered_response.status == "query_accepted"
    assert circuit_breaker.state == "closed"


def test_real_daraja_client_requires_sandbox_credentials() -> None:
    client = RealDarajaClient(
        settings=Settings(
            database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
            app_env="development",
            daraja_mode="sandbox",
        ),
        http_client=httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(500))
        ),
    )

    try:
        client.initiate_stk_push(
            phone_number="254700000000",
            amount=1_000,
            account_reference="INV-001",
            description="Invoice payment",
        )
    except ValueError as exc:
        assert "DARAJA_CONSUMER_KEY" in str(exc)
    else:
        raise AssertionError("Expected missing sandbox credentials to raise ValueError.")


def transaction_status_error_response(status_code: int) -> TransactionStatusResponse:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})

        return httpx.Response(
            status_code,
            request=request,
            json={"errorMessage": f"HTTP {status_code}"},
        )

    settings = sandbox_settings().model_copy(
        update={"daraja_max_retries": 0, "daraja_retry_backoff_seconds": 0}
    )
    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    client = RealDarajaClient(settings=settings, http_client=http_client)

    return client._submit_transaction_status_request("LKXXXX1234")


# --- STK Push response integrity (PR #19) ----------------------------------------------

_MISSING = object()


def _stk_response(**fields: object) -> Any:
    """Initiate an STK Push against a mocked transport returning ``fields`` as JSON."""

    body: dict[str, object] = {
        "MerchantRequestID": "merchant_123",
        "CheckoutRequestID": "ws_CO_123",
        "ResponseCode": "0",
        "ResponseDescription": "Success. Request accepted for processing",
    }
    for name, value in fields.items():
        if value is _MISSING:
            body.pop(name, None)
        else:
            body[name] = value
    return _stk_with_body(body)


def _stk_with_body(body: object) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "sandbox-token"})
        if request.url.path == "/mpesa/stkpush/v1/processrequest":
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    client = RealDarajaClient(
        settings=sandbox_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return client.initiate_stk_push(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-001",
        description="Invoice payment",
    )


def _never_coerced(response: Any) -> None:
    for value in (
        response.checkout_request_id,
        response.merchant_request_id,
        response.response_code,
        response.provider_transaction_id,
        response.provider_reference,
    ):
        assert value not in ("None", "null", "True", "False")


@pytest.mark.parametrize("response_code", ["0", 0])
def test_stk_push_acknowledgement_accepts_string_or_integer_code(response_code: object) -> None:
    response = _stk_response(ResponseCode=response_code)

    assert (response.response_code, response.status, response.error_category) == (
        "0",
        "pending",
        None,
    )
    assert (response.checkout_request_id, response.merchant_request_id) == (
        "ws_CO_123",
        "merchant_123",
    )
    assert response.provider_transaction_id == "ws_CO_123"


@pytest.mark.parametrize(
    "checkout",
    [None, _MISSING, "", "   ", 12345, True, ["ws_CO_123"], {"id": "ws_CO_123"}],
    ids=["null", "missing", "empty", "blank", "integer", "boolean", "list", "object"],
)
def test_stk_push_never_manufactures_a_checkout_request_id(checkout: object) -> None:
    response = _stk_response(CheckoutRequestID=checkout)

    _never_coerced(response)
    assert response.checkout_request_id == "" and response.provider_transaction_id == ""
    # Accepted without a usable identifier is not an acknowledgement, nor a rejection.
    assert (response.status, response.error_category) == ("unknown", "unknown_error")


@pytest.mark.parametrize("merchant", [None, _MISSING, "", 99])
def test_stk_push_never_manufactures_a_merchant_request_id(merchant: object) -> None:
    response = _stk_response(MerchantRequestID=merchant)

    _never_coerced(response)
    assert response.merchant_request_id == "" and response.provider_reference == ""
    assert (response.checkout_request_id, response.status) == ("ws_CO_123", "pending")


@pytest.mark.parametrize(
    "response_code",
    [None, _MISSING, "", " 0", "abc", "0.0", 0.0, 1.5, True, False, [0], {"code": 0}, -1],
    ids=[
        "null",
        "missing",
        "empty",
        "padded",
        "text",
        "decimal-text",
        "float-zero",
        "float",
        "true",
        "false",
        "list",
        "object",
        "negative",
    ],
)
def test_stk_push_malformed_or_missing_response_code_is_unknown_not_rejected(
    response_code: object,
) -> None:
    response = _stk_response(ResponseCode=response_code)

    _never_coerced(response)
    assert response.response_code == ""
    assert (response.status, response.error_category) == ("unknown", "unknown_error")


@pytest.mark.parametrize("response_code", ["1", 1, "2001"])
def test_stk_push_explicit_non_zero_code_is_a_rejection(response_code: object) -> None:
    response = _stk_response(ResponseCode=response_code, CheckoutRequestID=None)

    assert response.response_code == str(response_code)
    assert (response.status, response.error_category) == ("failed", "unknown_error")
    assert response.checkout_request_id == ""


@pytest.mark.parametrize("body", [["ResponseCode", "0"], "accepted", 0, None])
def test_stk_push_non_object_response_is_a_provider_error(body: object) -> None:
    with pytest.raises(DarajaProviderError) as raised:
        _stk_with_body(body)
    assert raised.value.error_category == "unknown_error"


def test_stk_push_raw_response_keeps_provider_types_for_cross_checks() -> None:
    response = _stk_response(CheckoutRequestID=None, ResponseCode=0)

    assert response.raw_response is not None
    assert response.raw_response["CheckoutRequestID"] is None
    assert response.raw_response["ResponseCode"] == 0
