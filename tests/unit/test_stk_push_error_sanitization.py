"""E3.6b.2b: STK Push errors never carry raw exception or provider-controlled text.

``RealDarajaClient.initiate_stk_push`` raises ``DarajaProviderError`` for OAuth and STK
Push failures. Its message must be application-controlled: never the provider's
``errorMessage``, an HTTP response body, or the text of an ``httpx`` exception (which
can carry hosts, URLs and network detail). The ``error_category`` stays the safe,
bounded signal callers classify on, and a transport failure is never presented as an
explicit rejection or as proof that a payment failed.

Every provider here is a fake transport; no real provider request is made.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from types import SimpleNamespace

import httpx
import pytest
from app.config import Settings
from app.daraja.client import DarajaProviderError, RealDarajaClient
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import DarajaPaymentProvider
from tests.account_scope_fixtures import TEST_ACCOUNT_SCOPE

MARKER = "SECRET-MARKER-10.0.0.7:8443-token=abc"
OAUTH_PATH = "/oauth/v1/generate"
STK_PUSH_PATH = "/mpesa/stkpush/v1/processrequest"
STATUS_PATH = "/mpesa/transactionstatus/v1/query"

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
        daraja_retry_backoff_seconds=0,
        daraja_max_retries=0,
    )


class _Recorder:
    def __init__(self, oauth: Handler | None, stk: Handler | None) -> None:
        self.paths: list[str] = []
        self._oauth = oauth
        self._stk = stk

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        if request.url.path == OAUTH_PATH:
            if self._oauth is None:
                return httpx.Response(200, json={"access_token": "sandbox-token"})
            return self._oauth(request)
        assert self._stk is not None
        return self._stk(request)


def _client(
    *, oauth: Handler | None = None, stk: Handler | None = None
) -> tuple[RealDarajaClient, _Recorder]:
    recorder = _Recorder(oauth, stk)
    client = RealDarajaClient(
        settings=_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(recorder)),
    )
    return client, recorder


def _raise(exc_type: type[httpx.HTTPError]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_type(MARKER, request=request)  # type: ignore[call-arg]

    return handler


def _http(status: int, **body: object) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, request=request, **body)  # type: ignore[arg-type]

    return handler


def _provider_error_json(status: int) -> Handler:
    return _http(
        status,
        json={"requestId": MARKER, "errorCode": "400.002.02", "errorMessage": MARKER},
    )


def _initiate(client: RealDarajaClient) -> DarajaProviderError:
    with pytest.raises(DarajaProviderError) as raised:
        client.initiate_stk_push(
            phone_number="254700000000",
            amount=10,
            account_reference="INV-SANITIZE",
            description="Sanitization",
        )
    return raised.value


def _assert_sanitized(error: DarajaProviderError) -> None:
    message = str(error)
    assert MARKER not in message
    assert all(MARKER not in str(arg) for arg in error.args)
    assert "://" not in message  # no request URL from an httpx exception
    assert message.startswith("Daraja ")


# (handler, expected error_category, expected outcome wording)
REJECTIONS: dict[str, tuple[Handler, str]] = {
    "http_400": (_provider_error_json(400), "validation_error"),
    "http_401": (_provider_error_json(401), "auth_error"),
    "http_403": (_provider_error_json(403), "auth_error"),
    "http_404": (_provider_error_json(404), "unknown_error"),
    "http_400_text_body": (_http(400, content=MARKER.encode()), "validation_error"),
}
UNCERTAIN_HTTP: dict[str, tuple[Handler, str]] = {
    "http_500": (_provider_error_json(500), "provider_unavailable"),
    "http_503": (_provider_error_json(503), "provider_unavailable"),
    "http_408": (_provider_error_json(408), "timeout"),
    "http_429": (_provider_error_json(429), "rate_limited"),
    "http_302": (
        _http(302, headers={"Location": f"https://example.test/{MARKER}"}),
        "unknown_error",
    ),
    "http_502_text_body": (_http(502, content=MARKER.encode()), "provider_unavailable"),
}
TRANSPORT: dict[str, tuple[Handler, str]] = {
    "connect_error": (_raise(httpx.ConnectError), "provider_unavailable"),
    "protocol_error": (_raise(httpx.RemoteProtocolError), "provider_unavailable"),
    "read_timeout": (_raise(httpx.ReadTimeout), "timeout"),
    "connect_timeout": (_raise(httpx.ConnectTimeout), "timeout"),
}
MALFORMED: dict[str, Handler] = {
    "invalid_json": _http(200, content=MARKER.encode()),
    "non_object_json": _http(200, json=[MARKER]),
}


@pytest.mark.parametrize("case", sorted(REJECTIONS))
def test_stk_push_http_rejection_is_fixed_text(case: str) -> None:
    handler, category = REJECTIONS[case]
    client, recorder = _client(stk=handler)

    error = _initiate(client)

    _assert_sanitized(error)
    assert error.error_category == category
    assert "rejected the STK push request" in str(error)
    assert "transaction status" not in str(error)
    assert recorder.paths.count(STK_PUSH_PATH) == 1


@pytest.mark.parametrize("case", sorted(UNCERTAIN_HTTP))
def test_stk_push_unavailable_http_is_uncertain_not_rejected(case: str) -> None:
    handler, category = UNCERTAIN_HTTP[case]
    client, recorder = _client(stk=handler)

    error = _initiate(client)

    _assert_sanitized(error)
    assert error.error_category == category
    assert "outcome is unknown" in str(error)
    assert "rejected" not in str(error)
    assert "failed" not in str(error)
    assert recorder.paths.count(STK_PUSH_PATH) == 1


@pytest.mark.parametrize("case", sorted(TRANSPORT))
def test_stk_push_transport_failure_is_fixed_text(case: str) -> None:
    handler, category = TRANSPORT[case]
    client, recorder = _client(stk=handler)

    error = _initiate(client)

    _assert_sanitized(error)
    assert error.error_category == category
    assert "rejected" not in str(error)
    assert recorder.paths.count(STK_PUSH_PATH) == 1  # never retried or resubmitted


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_stk_push_malformed_response_is_fixed_text(case: str) -> None:
    client, recorder = _client(stk=MALFORMED[case])

    error = _initiate(client)

    _assert_sanitized(error)
    assert error.error_category == "unknown_error"
    assert recorder.paths.count(STK_PUSH_PATH) == 1


@pytest.mark.parametrize(
    "case",
    sorted({**REJECTIONS, **UNCERTAIN_HTTP, **TRANSPORT}),
)
def test_oauth_failure_is_fixed_text_and_sends_no_stk_push(case: str) -> None:
    handler, category = {**REJECTIONS, **UNCERTAIN_HTTP, **TRANSPORT}[case]
    client, recorder = _client(oauth=handler, stk=_http(200, json={}))

    error = _initiate(client)

    _assert_sanitized(error)
    assert error.error_category == category
    assert STK_PUSH_PATH not in recorder.paths


@pytest.mark.parametrize(
    "case", ["http_400", "http_503", "connect_error", "read_timeout", "invalid_json"]
)
def test_adapter_and_logs_never_carry_provider_or_exception_text(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    handler = {**REJECTIONS, **UNCERTAIN_HTTP, **TRANSPORT}.get(case, (MALFORMED.get(case),))[0]
    client, recorder = _client(stk=handler)
    provider = DarajaPaymentProvider(client)

    with caplog.at_level(logging.DEBUG), pytest.raises(DarajaProviderError) as raised:
        provider.initiate_payment(
            phone_number="254700000000",
            amount=10,
            account_reference="INV-SANITIZE",
            description="Sanitization",
        )

    _assert_sanitized(raised.value)
    assert all(MARKER not in record.getMessage() for record in caplog.records)
    assert all(
        MARKER not in str(value)
        for record in caplog.records
        for key, value in vars(record).items()
        if key not in {"exc_info", "exc_text", "args", "msg"}
    )
    assert recorder.paths.count(STK_PUSH_PATH) == 1
    assert STATUS_PATH not in recorder.paths


@pytest.mark.parametrize(
    ("category", "classification", "reason"),
    [
        ("timeout", "timeout", "timeout"),
        ("provider_unavailable", "provider_unavailable", "connection_error"),
        ("validation_error", "provider_error", "unexpected_error"),
        ("auth_error", "provider_error", "unexpected_error"),
        ("rate_limited", "provider_error", "unexpected_error"),
        ("unknown_error", "provider_error", "unexpected_error"),
    ],
)
def test_governed_submission_classifies_by_category_only_and_stays_uncertain(
    category: str, classification: str, reason: str
) -> None:
    """The governed contract never stores the message and never reads an error as final."""

    calls: list[object] = []

    class RaisingProvider:
        def initiate_payment(self, **kwargs: object) -> object:
            calls.append(kwargs)
            raise DarajaProviderError(MARKER, error_category=category)

    service = SimpleNamespace(_provider=RaisingProvider())
    intent = SimpleNamespace(
        phone_number="254700000000",
        amount=10,
        account_reference="INV-SANITIZE",
        description="Sanitization",
    )

    outcome = PaymentSubmissionService._call_provider(
        service,  # type: ignore[arg-type]
        intent,  # type: ignore[arg-type]
        TEST_ACCOUNT_SCOPE,
    )

    assert len(calls) == 1
    assert calls[0]["account_scope"] == TEST_ACCOUNT_SCOPE  # type: ignore[index]
    assert outcome.status == "uncertain"
    assert outcome.failure_classification == classification
    assert outcome.uncertainty_reason == reason
    assert outcome.response_description is None
    assert MARKER not in repr(outcome)
