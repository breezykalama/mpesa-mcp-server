"""Tests for the read-only Daraja STK Push Query adapter (Slice E2.2b).

All HTTP is mocked; no live Daraja endpoint is called and no payment is initiated.
"""

from __future__ import annotations

import base64
import copy
import json
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.daraja.client import DarajaCircuitBreaker, RealDarajaClient
from app.daraja.configuration import OFFICIAL_DARAJA_BASE_URLS
from app.daraja.stk_push_query import (
    STK_PUSH_QUERY_PATH,
    StkPushQueryResult,
    interpret_stk_push_query_response,
    redact_provider_payload,
)
from app.payments.provider_verification import (
    SOURCE_CAPABILITIES,
    AttemptBinding,
    AttemptCorrelationContext,
    ProviderIdentity,
    assess_attempt_correlation,
    correlate_observation,
)
from app.payments.stk_query_observation import stk_query_observation
from tests.unit.test_daraja_client import production_settings, sandbox_settings

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
CHECKOUT = "ws_CO_191220191020363925"
MERCHANT = "29115-34620561-1"
OAUTH_PATH = "/oauth/v1/generate"
ACCEPTED: dict[str, Any] = {
    "ResponseCode": "0",
    "ResponseDescription": "The service request has been accepted successsfully",
    "MerchantRequestID": MERCHANT,
    "CheckoutRequestID": CHECKOUT,
}
SECRET_VALUES = (
    "consumer-key",
    "consumer-secret",
    "passkey",
    "sandbox-token",
    "prod-consumer-secret",
    "prod-passkey",
)


class Recorder:
    """Mock Daraja transport that records every request."""

    def __init__(
        self,
        query: Callable[[httpx.Request], httpx.Response],
        *,
        oauth: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self._query = query
        self._oauth = oauth or (
            lambda request: httpx.Response(200, json={"access_token": "sandbox-token"})
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == OAUTH_PATH:
            return self._oauth(request)
        if request.url.path == STK_PUSH_QUERY_PATH:
            return self._query(request)
        return httpx.Response(404)

    @property
    def query_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == STK_PUSH_QUERY_PATH]


def _client(recorder: Recorder, settings: Any = None, **kwargs: Any) -> RealDarajaClient:
    return RealDarajaClient(
        settings=settings or sandbox_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(recorder)),
        **kwargs,
    )


def _respond(status: int = 200, **body: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(status, json=body)


def _assert_never_completion(result: StkPushQueryResult) -> None:
    assert result.completion_established is False
    assert result.settlement_confirmed is False


# --- Request construction --------------------------------------------------------------


def test_query_request_is_built_and_authorized() -> None:
    recorder = Recorder(_respond(**ACCEPTED, ResultCode="0", ResultDesc="Processed"))

    _client(recorder).query_stk_push_status(CHECKOUT)

    oauth, query = recorder.requests
    assert oauth.url.path == OAUTH_PATH
    assert oauth.url.params["grant_type"] == "client_credentials"
    expected_basic = base64.b64encode(b"consumer-key:consumer-secret").decode()
    assert oauth.headers["Authorization"] == f"Basic {expected_basic}"
    assert query.method == "POST"
    assert query.url.path == STK_PUSH_QUERY_PATH
    assert query.headers["Authorization"] == "Bearer sandbox-token"
    body = json.loads(query.content)
    assert set(body) == {"BusinessShortCode", "Password", "Timestamp", "CheckoutRequestID"}
    assert body["BusinessShortCode"] == "174379"
    assert body["CheckoutRequestID"] == CHECKOUT
    assert re.fullmatch(r"[0-9]{14}", body["Timestamp"])
    derived = base64.b64encode(f"174379passkey{body['Timestamp']}".encode()).decode()
    assert body["Password"] == derived


@pytest.mark.parametrize(
    ("settings", "mode"), [(sandbox_settings, "sandbox"), (production_settings, "production")]
)
def test_endpoint_follows_existing_environment_policy(settings: Any, mode: str) -> None:
    recorder = Recorder(_respond(**ACCEPTED))

    _client(recorder, settings()).query_stk_push_status(CHECKOUT)

    expected_host = httpx.URL(OFFICIAL_DARAJA_BASE_URLS[mode]).host
    assert {request.url.host for request in recorder.requests} == {expected_host}
    if mode == "production":
        body = json.loads(recorder.query_requests[0].content)
        assert body["BusinessShortCode"] == "123456"


def test_query_uses_the_configured_timeout() -> None:
    seen: list[Any] = []

    def query(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions.get("timeout"))
        return httpx.Response(200, json=ACCEPTED)

    settings = sandbox_settings()
    _client(Recorder(query), settings).query_stk_push_status(CHECKOUT)

    timeout = settings.daraja_request_timeout_seconds
    assert seen and seen[0] == {
        "connect": timeout,
        "read": timeout,
        "write": timeout,
        "pool": timeout,
    }


@pytest.mark.parametrize("checkout", ["", " ws_CO_1", "ws_CO_1 ", None, 7])
def test_invalid_checkout_request_id_makes_no_request(checkout: Any) -> None:
    recorder = Recorder(_respond(**ACCEPTED))

    with pytest.raises(ValueError, match="checkout_request_id"):
        _client(recorder).query_stk_push_status(checkout)
    assert recorder.requests == []


# --- Response semantics ------------------------------------------------------------------


def test_reported_success_is_not_completion_or_settlement() -> None:
    recorder = Recorder(_respond(**ACCEPTED, ResultCode="0", ResultDesc="Processed"))

    result = _client(recorder).query_stk_push_status(CHECKOUT)

    assert result.transport == "completed"
    assert result.request_acceptance == "accepted"
    assert result.provider_result == "reported_success"
    assert result.identity_matches is True
    assert (result.result_code, result.result_description) == ("0", "Processed")
    _assert_never_completion(result)


@pytest.mark.parametrize("code", ["1032", "1037", "2001", "1"])
def test_reported_non_success_codes(code: str) -> None:
    recorder = Recorder(_respond(**ACCEPTED, ResultCode=code, ResultDesc="Not completed"))

    result = _client(recorder).query_stk_push_status(CHECKOUT)

    assert result.provider_result == "reported_failure"
    assert result.result_code == code
    _assert_never_completion(result)


def test_accepted_query_without_result_is_uncertain() -> None:
    result = _client(Recorder(_respond(**ACCEPTED))).query_stk_push_status(CHECKOUT)

    assert result.request_acceptance == "accepted"
    assert result.provider_result == "not_reported"
    assert "result_code_absent" in result.reasons


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0, "reported_success"),
        (1032, "reported_failure"),
        ("abc", "unrecognized"),
        ("-1", "unrecognized"),
    ],
)
def test_result_code_values_are_classified_without_guessing(code: Any, expected: str) -> None:
    result = interpret_stk_push_query_response(
        CHECKOUT, http_status=200, payload={**ACCEPTED, "ResultCode": code}
    )

    assert result.provider_result == expected


@pytest.mark.parametrize(
    "payload",
    [{**ACCEPTED, "ResultCode": True}, {**ACCEPTED, "ResultCode": {"v": 0}}],
    ids=["bool", "object"],
)
def test_malformed_result_code_is_not_interpreted(payload: dict[str, Any]) -> None:
    result = interpret_stk_push_query_response(CHECKOUT, http_status=200, payload=payload)

    assert result.provider_result == "not_reported"
    assert result.result_code is None
    assert "malformed_ResultCode" in result.reasons


def test_query_not_accepted_reports_no_result() -> None:
    body = {**ACCEPTED, "ResponseCode": "1", "ResultCode": "0"}

    result = _client(Recorder(_respond(**body))).query_stk_push_status(CHECKOUT)

    assert result.request_acceptance == "rejected"
    assert result.provider_result == "not_reported"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (
            500,
            {
                "requestId": "r-1",
                "errorCode": "500.001.1001",
                "errorMessage": "The transaction is being processed",
            },
        ),
        (
            400,
            {
                "requestId": "r-2",
                "errorCode": "400.002.02",
                "errorMessage": "Bad Request - Invalid CheckoutRequestID",
            },
        ),
        (403, {}),
        (503, {"fault": "unavailable"}),
    ],
    ids=["500-in-progress", "400-invalid", "403-empty", "503"],
)
def test_non_2xx_responses_stay_unknown(status: int, body: dict[str, Any]) -> None:
    recorder = Recorder(_respond(status, **body))

    result = _client(recorder).query_stk_push_status(CHECKOUT)

    assert result.transport == "http_error"
    assert result.http_status == status
    assert result.request_acceptance in {"rejected", "unknown"}
    assert result.provider_result == "not_reported"
    assert result.error_code == body.get("errorCode")
    assert stk_query_observation(result) is None
    assert len(recorder.query_requests) == 1  # no automatic retry
    _assert_never_completion(result)


def test_provider_error_body_with_http_200_is_rejected() -> None:
    body = {"requestId": "r-3", "errorCode": "500.001.1001", "errorMessage": "In progress"}

    result = _client(Recorder(_respond(200, **body))).query_stk_push_status(CHECKOUT)

    assert result.transport == "completed"
    assert result.request_acceptance == "rejected"
    assert result.provider_result == "not_reported"


def test_timeout_and_connection_errors_stay_unknown() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    for handler, transport in ((timeout, "timeout"), (refused, "connection_error")):
        recorder = Recorder(handler)
        result = _client(recorder).query_stk_push_status(CHECKOUT)
        assert result.transport == transport
        assert result.request_acceptance == "unknown"
        assert result.provider_result == "not_reported"
        assert len(recorder.query_requests) == 1  # never retried
        _assert_never_completion(result)


def test_oauth_failures_stay_unknown_and_send_no_query() -> None:
    def oauth_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connect timed out", request=request)

    cases = [
        (
            lambda request: httpx.Response(401, json={"errorMessage": "Invalid credentials"}),
            "oauth_failed",
        ),
        (lambda request: httpx.Response(200, json={}), "oauth_failed"),
        (oauth_timeout, "timeout"),
    ]
    for oauth, transport in cases:
        recorder = Recorder(_respond(**ACCEPTED), oauth=oauth)
        result = _client(recorder).query_stk_push_status(CHECKOUT)
        assert result.transport == transport
        assert recorder.query_requests == []


class CountingBreaker(DarajaCircuitBreaker):
    """Circuit breaker that counts recorded outcomes."""

    def __init__(self) -> None:
        super().__init__(enabled=True, failure_threshold=5, recovery_seconds=60)
        self.failures = 0
        self.successes = 0

    def record_failure(self) -> None:
        self.failures += 1
        super().record_failure()

    def record_success(self) -> None:
        self.successes += 1
        super().record_success()


MALFORMED_OAUTH: list[Callable[[httpx.Request], httpx.Response]] = [
    lambda request: httpx.Response(200, content=b"not json; access_token=sandbox-token"),
    lambda request: httpx.Response(200, json=[{"access_token": "sandbox-token"}]),
    lambda request: httpx.Response(200, content=b"null"),
    lambda request: httpx.Response(200, json=42),
    lambda request: httpx.Response(200, json="sandbox-token"),
    lambda request: httpx.Response(200, json={}),
    lambda request: httpx.Response(200, json={"access_token": ""}),
    lambda request: httpx.Response(200, json={"access_token": None}),
    lambda request: httpx.Response(200, json={"access_token": 12345}),
]
MALFORMED_OAUTH_IDS = [
    "invalid-json",
    "array",
    "null",
    "number",
    "string",
    "empty-object",
    "empty-access",
    "null-access",
    "numeric-access",
]


@pytest.mark.parametrize("oauth", MALFORMED_OAUTH, ids=MALFORMED_OAUTH_IDS)
def test_malformed_oauth_response_is_a_structured_oauth_failure(
    oauth: Callable[[httpx.Request], httpx.Response],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    breaker = CountingBreaker()
    recorder = Recorder(_respond(**ACCEPTED, ResultCode="0"), oauth=oauth)

    result = _client(recorder, circuit_breaker=breaker).query_stk_push_status(CHECKOUT)

    assert result.transport == "oauth_failed"
    assert result.request_acceptance == "unknown"
    assert result.provider_result == "not_reported"
    assert stk_query_observation(result) is None
    assert recorder.query_requests == []
    assert len(recorder.requests) == 1  # one OAuth request, no automatic retry
    assert (breaker.failures, breaker.successes) == (1, 0)
    _assert_never_completion(result)
    rendered = result.model_dump_json()
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    for value in SECRET_VALUES:
        assert value not in rendered
        assert value not in logged


def test_valid_oauth_sends_exactly_one_query_and_records_success() -> None:
    breaker = CountingBreaker()
    recorder = Recorder(_respond(**ACCEPTED, ResultCode="0"))

    result = _client(recorder, circuit_breaker=breaker).query_stk_push_status(CHECKOUT)

    assert result.transport == "completed"
    assert len(recorder.query_requests) == 1
    assert (breaker.failures, breaker.successes) == (0, 1)


@pytest.mark.parametrize("missing", ["passkey", "shortcode", "consumer_secret"])
def test_missing_local_credentials_still_raise_before_any_request(missing: str) -> None:
    settings = sandbox_settings().model_copy(update={f"daraja_{missing}": None})
    recorder = Recorder(_respond(**ACCEPTED))

    with pytest.raises(ValueError, match="DARAJA_"):
        _client(recorder, settings).query_stk_push_status(CHECKOUT)
    assert recorder.requests == []


def test_malformed_responses_stay_unknown() -> None:
    not_json = Recorder(lambda request: httpx.Response(200, content=b"<html>oops</html>"))
    array = Recorder(lambda request: httpx.Response(200, json=[ACCEPTED]))
    empty = Recorder(_respond())

    assert _client(not_json).query_stk_push_status(CHECKOUT).transport == "invalid_json"
    array_result = _client(array).query_stk_push_status(CHECKOUT)
    assert array_result.reasons == ("response_not_an_object",)
    empty_result = _client(empty).query_stk_push_status(CHECKOUT)
    assert empty_result.request_acceptance == "unknown"
    assert {"response_code_absent", "checkout_request_id_absent"} <= set(empty_result.reasons)
    for result in (array_result, empty_result):
        assert result.provider_result == "not_reported"


@pytest.mark.parametrize(
    ("returned", "reason"),
    [(None, "checkout_request_id_absent"), ("ws_CO_other", "checkout_request_id_mismatch")],
    ids=["missing", "wrong"],
)
def test_wrong_or_missing_checkout_request_id_reports_no_result(
    returned: str | None, reason: str
) -> None:
    body = {**ACCEPTED, "ResultCode": "0"}
    body.pop("CheckoutRequestID")
    if returned is not None:
        body["CheckoutRequestID"] = returned

    result = _client(Recorder(_respond(**body))).query_stk_push_status(CHECKOUT)

    assert result.identity_matches is False
    assert result.provider_result == "not_reported"
    assert reason in result.reasons
    assert result.checkout_request_id == returned  # never corrected


# --- Secrets, side effects and isolation ---------------------------------------------------


def test_secrets_are_absent_from_results_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    body = {**ACCEPTED, "ResultCode": "0", "Password": "echoed", "access_token": "echoed"}
    caplog.set_level(logging.DEBUG)

    results = [
        _client(Recorder(_respond(**body))).query_stk_push_status(CHECKOUT),
        _client(Recorder(_respond(500, errorMessage="boom"))).query_stk_push_status(CHECKOUT),
        _client(Recorder(_respond(**body)), production_settings()).query_stk_push_status(CHECKOUT),
    ]

    assert results[0].raw_response is not None
    assert "Password" not in results[0].raw_response
    assert "access_token" not in results[0].raw_response
    rendered = " ".join(result.model_dump_json() for result in results)
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    for value in SECRET_VALUES:
        assert value not in rendered
        assert value not in logged


def test_query_never_initiates_or_retries_a_payment(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("STK Push initiation must not be called")

    monkeypatch.setattr(RealDarajaClient, "initiate_stk_push", forbidden)
    recorder = Recorder(_respond(**ACCEPTED, ResultCode="1037"))

    result = _client(recorder).query_stk_push_status(CHECKOUT)

    assert result.provider_result == "reported_failure"
    assert {request.url.path for request in recorder.requests} == {OAUTH_PATH, STK_PUSH_QUERY_PATH}
    assert len(recorder.query_requests) == 1
    assert "/mpesa/stkpush/v1/processrequest" not in {r.url.path for r in recorder.requests}


def test_open_circuit_sends_nothing() -> None:
    breaker = DarajaCircuitBreaker(enabled=True, failure_threshold=1, recovery_seconds=60)
    breaker.record_failure()
    recorder = Recorder(_respond(**ACCEPTED))

    result = _client(recorder, circuit_breaker=breaker).query_stk_push_status(CHECKOUT)

    assert result.transport == "circuit_open"
    assert recorder.requests == []


def test_query_is_not_wired_into_any_workflow_or_interface() -> None:
    for path in (REPOSITORY_ROOT / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        # E2.3a: only the internal, unwired evidence service calls the query.
        # E2.3c.3: the container's fail-closed stand-in for mock Daraja clients.
        if path.name not in {"client.py", "stk_query_evidence.py", "container.py"}:
            assert "query_stk_push_status" not in text, path
        if path.name not in {"stk_query_observation.py", "stk_query_evidence.py"}:
            assert "stk_query_observation" not in text, path


# --- Mapping to E2.2a ---------------------------------------------------------------------


BINDING = AttemptBinding(
    attempt_id="attempt-1", claim_id="claim-1", approval_id="approval-1", payload_hash="a" * 64
)
CONTEXT = AttemptCorrelationContext(
    binding=BINDING,
    identity=ProviderIdentity(),
    checkout_request_ids=frozenset({CHECKOUT}),
    merchant_request_ids=frozenset({MERCHANT}),
)


def test_reported_success_maps_to_an_unverified_query_observation() -> None:
    result = interpret_stk_push_query_response(
        CHECKOUT, http_status=200, payload={**ACCEPTED, "ResultCode": "0"}
    )

    observation = stk_query_observation(result, binding=BINDING)

    assert observation is not None
    assert observation.source == "provider_stk_push_query"
    assert observation.source != "provider_callback"
    assert observation.checkout_request_id == CHECKOUT
    assert observation.merchant_request_id == MERCHANT
    assert observation.settlement_id is None
    correlation = correlate_observation(observation, [CONTEXT])
    assert correlation.status == "correlated"
    assert correlation.eligibility.eligible is False
    assert "verification_policy_not_established" in correlation.eligibility.reasons
    assessment = assess_attempt_correlation(CONTEXT, [observation])
    assert assessment.completion_established is False
    assert assessment.settlement_ids == frozenset()
    capability = SOURCE_CAPABILITIES["provider_stk_push_query"]
    assert capability.authoritative_for_completion is False


def test_mapping_never_invents_identifiers() -> None:
    body = {"ResponseCode": "0", "CheckoutRequestID": CHECKOUT, "ResultCode": "0"}
    result = interpret_stk_push_query_response(CHECKOUT, http_status=200, payload=body)

    observation = stk_query_observation(result)

    assert observation is not None
    assert observation.merchant_request_id is None
    assert observation.settlement_id is None


def test_mismatched_query_produces_no_observation_to_correlate() -> None:
    body = {**ACCEPTED, "CheckoutRequestID": "ws_CO_other", "ResultCode": "0"}
    result = interpret_stk_push_query_response(CHECKOUT, http_status=200, payload=body)

    assert stk_query_observation(result, binding=BINDING) is None
    assert "checkout_request_id_mismatch" in result.reasons


@pytest.mark.parametrize(
    "result",
    [
        interpret_stk_push_query_response(CHECKOUT, http_status=500, payload={"errorCode": "x"}),
        interpret_stk_push_query_response(CHECKOUT, http_status=200, payload={"ResponseCode": "1"}),
        interpret_stk_push_query_response(CHECKOUT, http_status=200, payload=[]),
    ],
    ids=["http-error", "not-accepted", "malformed"],
)
def test_unaccepted_queries_produce_no_observation(result: StkPushQueryResult) -> None:
    assert stk_query_observation(result) is None


# --- Finding A: strict acceptance ---------------------------------------------------------


def _interpret(**overrides: Any) -> StkPushQueryResult:
    return interpret_stk_push_query_response(
        CHECKOUT, http_status=200, payload={**ACCEPTED, "ResultCode": "0", **overrides}
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"errorCode": {"code": "500.001.1001"}},
        {"errorCode": ["500.001.1001"]},
        {"errorCode": True},
        {"errorCode": ""},
        {"errorMessage": {"text": "In progress"}},
        {"errorMessage": ""},
        {"CheckoutRequestID": {"id": CHECKOUT}},
        {"MerchantRequestID": [MERCHANT]},
        {"ResponseCode": {"code": "0"}},
        {"ResponseCode": False},
        {"ResultCode": {"code": "0"}},
    ],
    ids=[
        "errorCode-object",
        "errorCode-list",
        "errorCode-bool",
        "errorCode-empty",
        "errorMessage-object",
        "errorMessage-empty",
        "checkout-object",
        "merchant-list",
        "responsecode-object",
        "responsecode-bool",
        "resultcode-object",
    ],
)
def test_malformed_fields_prevent_acceptance(overrides: dict[str, Any]) -> None:
    result = _interpret(**overrides)

    assert result.request_acceptance != "accepted"
    assert result.provider_result != "reported_success"
    assert result.provider_result == "not_reported"
    assert any(reason.startswith("malformed_") for reason in result.reasons)
    assert stk_query_observation(result) is None
    _assert_never_completion(result)


def test_error_free_well_formed_response_is_still_interpreted() -> None:
    result = _interpret(ResultDesc="Processed")

    assert result.request_acceptance == "accepted"
    assert result.provider_result == "reported_success"
    assert not any(reason.startswith("malformed_") for reason in result.reasons)


@pytest.mark.parametrize("result_code", ["0", "1032"])
@pytest.mark.parametrize(
    "overrides",
    [
        {"ResultDesc": {"text": "Processed"}},
        {"ResultDesc": ["Processed"]},
        {"ResultDesc": True},
        {"ResponseDescription": {"text": "Accepted"}},
        {"ResponseDescription": False},
        {"ResultDesc": {"text": "x"}, "ResponseDescription": ["y"]},
    ],
    ids=[
        "resultdesc-object",
        "resultdesc-list",
        "resultdesc-bool",
        "responsedesc-object",
        "responsedesc-bool",
        "both",
    ],
)
def test_malformed_descriptions_prevent_acceptance(
    overrides: dict[str, Any], result_code: str
) -> None:
    result = _interpret(ResultCode=result_code, **overrides)

    assert result.request_acceptance == "unknown"
    assert result.provider_result == "not_reported"
    assert "malformed_response" in result.reasons
    assert stk_query_observation(result) is None
    assert stk_query_observation(result, binding=BINDING) is None
    _assert_never_completion(result)


def test_absent_or_valid_descriptions_remain_acceptable() -> None:
    absent = dict(ACCEPTED)
    absent.pop("ResponseDescription")
    without = interpret_stk_push_query_response(
        CHECKOUT, http_status=200, payload={**absent, "ResultCode": "0"}
    )
    empty = _interpret(ResultDesc="", ResponseDescription="")
    valid = _interpret(ResultCode="1032", ResultDesc="Request cancelled by user")

    assert (without.request_acceptance, without.provider_result) == ("accepted", "reported_success")
    assert (empty.request_acceptance, empty.provider_result) == ("accepted", "reported_success")
    assert (valid.request_acceptance, valid.provider_result) == ("accepted", "reported_failure")
    assert valid.result_description == "Request cancelled by user"


# --- Finding B: no cross-payment mapping ---------------------------------------------------


OTHER_CONTEXT = AttemptCorrelationContext(
    binding=AttemptBinding(
        attempt_id="attempt-2", claim_id="claim-2", approval_id="approval-2", payload_hash="b" * 64
    ),
    identity=ProviderIdentity(),
    checkout_request_ids=frozenset({"ws_CO_other"}),
    merchant_request_ids=frozenset({MERCHANT}),
)


@pytest.mark.parametrize("returned", ["ws_CO_other", None], ids=["other-checkout", "missing"])
def test_identity_mismatched_query_produces_no_observation(returned: str | None) -> None:
    payload = {**ACCEPTED, "ResultCode": "0"}
    payload.pop("CheckoutRequestID")
    if returned is not None:
        payload["CheckoutRequestID"] = returned
    result = interpret_stk_push_query_response(CHECKOUT, http_status=200, payload=payload)

    assert result.identity_matches is False
    assert stk_query_observation(result) is None
    assert stk_query_observation(result, binding=BINDING) is None
    reason = "checkout_request_id_mismatch" if returned else "checkout_request_id_absent"
    assert reason in result.reasons
    assert result.checkout_request_id == returned
    assert result.requested_checkout_request_id == CHECKOUT


def test_query_for_one_payment_cannot_correlate_with_another() -> None:
    payload = {**ACCEPTED, "CheckoutRequestID": "ws_CO_other", "ResultCode": "0"}
    result = interpret_stk_push_query_response(CHECKOUT, http_status=200, payload=payload)

    observation = stk_query_observation(result)

    assert observation is None
    # The returned ID belongs to OTHER_CONTEXT, yet nothing can be correlated to it.
    assert assess_attempt_correlation(OTHER_CONTEXT, []).status == "unresolved"


def test_matching_query_maps_to_the_expected_observation() -> None:
    result = _interpret()

    observation = stk_query_observation(result, binding=BINDING)

    assert observation is not None
    assert observation.checkout_request_id == CHECKOUT
    assert observation.binding == BINDING
    assert correlate_observation(observation, [CONTEXT]).status == "correlated"
    assert correlate_observation(observation, [CONTEXT]).eligibility.eligible is False


# --- Finding C: recursive redaction ---------------------------------------------------------


NESTED_SECRETS: dict[str, Any] = {
    **ACCEPTED,
    "ResultCode": "0",
    "debug": {
        "access_token": "sandbox-token",
        "Password": "consumer-secret",
        "trace": [
            {"AUTHORIZATION": "Bearer sandbox-token", "step": "oauth"},
            {"Consumer_Key": "consumer-key", "consumer_secret": "consumer-secret"},
            ["list-entry", {"PassKey": "passkey"}],
        ],
    },
    "items": [{"securityCredential": "encrypted-credential", "name": "Amount", "value": 1}],
}


def test_nested_credentials_are_redacted_and_structure_kept() -> None:
    original = copy.deepcopy(NESTED_SECRETS)

    redacted = redact_provider_payload(NESTED_SECRETS)

    assert NESTED_SECRETS == original  # input never modified
    assert redacted is not None
    assert redacted["CheckoutRequestID"] == CHECKOUT
    assert redacted["debug"] == {
        "trace": [{"step": "oauth"}, {}, ["list-entry", {}]],
    }
    assert redacted["items"] == [{"name": "Amount", "value": 1}]
    assert redact_provider_payload(NESTED_SECRETS) == redacted  # deterministic


def test_nested_credentials_never_reach_results_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    recorders = [Recorder(_respond(**NESTED_SECRETS)), Recorder(_respond(500, **NESTED_SECRETS))]

    results = [_client(recorder).query_stk_push_status(CHECKOUT) for recorder in recorders]

    rendered = " ".join(result.model_dump_json() for result in results)
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    for value in (*SECRET_VALUES, "encrypted-credential", "Bearer sandbox-token"):
        assert value not in rendered
        assert value not in logged


# --- Finding E: bearer token validation ----------------------------------------------------


INVALID_TOKENS = [
    "tok\u00e9n-zz",
    "tok en-zz",
    " tokzz",
    "tokzz ",
    "tok\tzz",
    "tok\nzz",
    "tok\x00zz",
    "tok\x7fzz",
    "=tokzz",
    "tok=zz",
    "tok,zz",
    'tok"zz',
    "===",
]
INVALID_TOKEN_IDS = [
    "non-ascii",
    "inner-space",
    "leading-space",
    "trailing-space",
    "tab",
    "newline",
    "nul",
    "delete",
    "leading-equals",
    "inner-equals",
    "comma",
    "quote",
    "only-padding",
]


@pytest.mark.parametrize("token", INVALID_TOKENS, ids=INVALID_TOKEN_IDS)
def test_unusable_bearer_token_is_an_oauth_failure(
    token: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    breaker = CountingBreaker()
    oauth = _respond(200, access_token=token)
    recorder = Recorder(_respond(**ACCEPTED, ResultCode="0"), oauth=oauth)

    result = _client(recorder, circuit_breaker=breaker).query_stk_push_status(CHECKOUT)

    assert result.transport == "oauth_failed"
    assert result.provider_result == "not_reported"
    assert recorder.query_requests == []
    assert len(recorder.requests) == 1
    assert (breaker.failures, breaker.successes) == (1, 0)
    _assert_never_completion(result)
    rendered = result.model_dump_json()
    logged = " ".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)
    assert token not in rendered
    assert token not in logged


@pytest.mark.parametrize("token", ["AbC123", "a-b.c_d~e+f/g", "dG9rZW4=", "dG9r=="])
def test_valid_bearer_tokens_send_exactly_one_query(token: str) -> None:
    breaker = CountingBreaker()
    recorder = Recorder(
        _respond(**ACCEPTED, ResultCode="0"), oauth=_respond(200, access_token=token)
    )

    result = _client(recorder, circuit_breaker=breaker).query_stk_push_status(CHECKOUT)

    assert result.transport == "completed"
    assert len(recorder.query_requests) == 1
    assert recorder.query_requests[0].headers["Authorization"] == f"Bearer {token}"
    assert (breaker.failures, breaker.successes) == (0, 1)
