"""The Daraja client and adapters report and honour a frozen account scope (E3.6b.3a).

Nothing reaches a network: every HTTP exchange goes to an ``httpx.MockTransport``.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest
from app.config import Settings
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.payments.account_scope import AccountScopeMismatchError, IntegrationAccountScope
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from tests.account_scope_fixtures import OTHER_ACCOUNT_SCOPE, TEST_ACCOUNT_SCOPE
from tests.unit.test_daraja_client import production_settings, sandbox_settings

STK_PATH = "/mpesa/stkpush/v1/processrequest"
SECRETS = (
    "consumer-key",
    "consumer-secret",
    "passkey",
    "prod-consumer-key",
    "prod-consumer-secret",
    "prod-passkey",
    "encrypted-credential",
    "encrypted-production-credential",
)


class Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/oauth/v1/generate":
            return httpx.Response(200, json={"access_token": "token"})
        if request.url.path == STK_PATH:
            return httpx.Response(
                200,
                json={
                    "CheckoutRequestID": "ws_CO_scope",
                    "MerchantRequestID": "merchant_scope",
                    "ResponseCode": "0",
                    "ResponseDescription": "Accepted",
                },
            )
        return httpx.Response(404)

    def client(self, settings: Settings) -> RealDarajaClient:
        return RealDarajaClient(
            settings=settings, http_client=httpx.Client(transport=httpx.MockTransport(self.handler))
        )

    def stk_payloads(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.url.path == STK_PATH]


def _push(client: Any, **kwargs: Any) -> Any:
    return client.initiate_stk_push(
        phone_number="254700000000",
        amount=10,
        account_reference="INV-1",
        description="Scope test",
        **kwargs,
    )


def _expected(environment: str, shortcode: str) -> IntegrationAccountScope:
    return IntegrationAccountScope(
        provider="daraja",
        rail="mpesa",
        environment=environment,  # type: ignore[arg-type]
        integration_account=shortcode,
        collection_account=shortcode,
        transaction_type="CustomerPayBillOnline",
    )


@pytest.mark.parametrize(
    ("settings", "environment", "shortcode", "host"),
    [
        (sandbox_settings(), "sandbox", "174379", "sandbox.safaricom.co.ke"),
        (production_settings(), "production", "123456", "api.safaricom.co.ke"),
    ],
    ids=["sandbox", "production"],
)
def test_the_request_is_built_from_exactly_the_reported_scope(
    settings: Settings, environment: str, shortcode: str, host: str
) -> None:
    recorder = Recorder()
    client = recorder.client(settings)
    scope = client.integration_account_scope()

    assert scope == _expected(environment, shortcode)
    response = _push(client, account_scope=scope)

    assert response.checkout_request_id == "ws_CO_scope"
    [payload] = recorder.stk_payloads()
    assert scope is not None
    assert payload["BusinessShortCode"] == scope.integration_account
    assert payload["PartyB"] == scope.collection_account
    assert payload["TransactionType"] == scope.transaction_type
    stk = [r for r in recorder.requests if r.url.path == STK_PATH][0]
    assert stk.url.host == host
    # The password is derived from the same frozen shortcode.
    password = base64.b64decode(payload["Password"]).decode()
    assert password.startswith(scope.integration_account)


def test_changing_the_callers_settings_after_construction_changes_nothing() -> None:
    settings = sandbox_settings()
    recorder = Recorder()
    client = recorder.client(settings)
    before = client.integration_account_scope()

    settings.daraja_shortcode = "999999"
    settings.daraja_mode = "production"
    settings.daraja_production_shortcode = "888888"

    assert client.integration_account_scope() == before
    _push(client, account_scope=before)
    [payload] = recorder.stk_payloads()
    assert (payload["BusinessShortCode"], payload["PartyB"]) == ("174379", "174379")
    assert all(r.url.host == "sandbox.safaricom.co.ke" for r in recorder.requests)


def test_a_different_reserved_scope_sends_nothing_at_all() -> None:
    recorder = Recorder()
    client = recorder.client(sandbox_settings())

    for other in (
        OTHER_ACCOUNT_SCOPE,
        _expected("production", "174379"),
        _expected("sandbox", "174380"),
    ):
        with pytest.raises(AccountScopeMismatchError) as raised:
            _push(client, account_scope=other)
        assert "174379" not in str(raised.value)

    assert recorder.requests == []  # no OAuth and no STK Push request


def test_a_value_that_is_not_a_genuine_scope_is_a_mismatch() -> None:
    recorder = Recorder()
    client = recorder.client(sandbox_settings())
    own = client.integration_account_scope()
    assert own is not None

    own_hash = own.scope_hash

    class Lookalike:
        scope_hash = own_hash

    with pytest.raises(AccountScopeMismatchError):
        _push(client, account_scope=Lookalike())
    assert recorder.requests == []


def test_without_a_shortcode_there_is_no_scope_and_a_scoped_send_is_refused() -> None:
    settings = sandbox_settings()
    settings = settings.model_copy(update={"daraja_shortcode": None})
    recorder = Recorder()
    client = recorder.client(settings)

    assert client.integration_account_scope() is None
    with pytest.raises(AccountScopeMismatchError):
        _push(client, account_scope=TEST_ACCOUNT_SCOPE)
    assert recorder.requests == []
    # The unscoped legacy path keeps its existing configuration error.
    with pytest.raises(ValueError, match="DARAJA_SANDBOX_SHORTCODE"):
        _push(client)


def test_the_unscoped_legacy_path_is_unchanged() -> None:
    recorder = Recorder()
    client = recorder.client(sandbox_settings())

    _push(client)

    [payload] = recorder.stk_payloads()
    assert (payload["BusinessShortCode"], payload["PartyB"]) == ("174379", "174379")
    assert payload["TransactionType"] == "CustomerPayBillOnline"


def test_the_scope_never_carries_secrets() -> None:
    for settings in (sandbox_settings(), production_settings()):
        scope = RealDarajaClient(settings=settings).integration_account_scope()
        assert scope is not None
        text = scope.canonical_json() + repr(scope)
        assert not [secret for secret in SECRETS if secret in text]


def test_the_mock_client_reports_no_account_and_refuses_a_scoped_send() -> None:
    client = MockDarajaClient()

    assert client.integration_account_scope() is None
    with pytest.raises(AccountScopeMismatchError):
        _push(client, account_scope=TEST_ACCOUNT_SCOPE)
    assert _push(client).response_code == "0"


class _ScopedFake:
    def __init__(self, scope: IntegrationAccountScope | None) -> None:
        self.scope = scope
        self.calls: list[Any] = []

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        return self.scope

    def initiate_stk_push(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return MockDarajaClient().initiate_stk_push(
            *args, **{k: v for k, v in kwargs.items() if k != "account_scope"}
        )

    def check_transaction_status(self, reference: str) -> Any:
        raise AssertionError("not used")


def _pay(provider: Any, **kwargs: Any) -> Any:
    return provider.initiate_payment(
        phone_number="254700000000",
        amount=10,
        account_reference="INV-1",
        description="Scope test",
        **kwargs,
    )


def test_the_daraja_adapter_reports_and_enforces_its_clients_scope() -> None:
    fake = _ScopedFake(TEST_ACCOUNT_SCOPE)
    provider = DarajaPaymentProvider(fake)

    assert provider.integration_account_scope() == TEST_ACCOUNT_SCOPE
    _pay(provider, account_scope=TEST_ACCOUNT_SCOPE)
    assert fake.calls[-1]["account_scope"] == TEST_ACCOUNT_SCOPE

    with pytest.raises(AccountScopeMismatchError):
        _pay(provider, account_scope=OTHER_ACCOUNT_SCOPE)
    assert len(fake.calls) == 1  # the client was never called for the mismatch


def test_the_daraja_adapter_without_a_client_scope_refuses_a_scoped_payment() -> None:
    fake = _ScopedFake(None)
    provider = DarajaPaymentProvider(fake)

    assert provider.integration_account_scope() is None
    with pytest.raises(AccountScopeMismatchError):
        _pay(provider, account_scope=TEST_ACCOUNT_SCOPE)
    assert fake.calls == []


def test_the_airtel_mock_reports_no_account_and_refuses_a_scoped_payment() -> None:
    provider = AirtelMoneyMockProvider()

    assert provider.integration_account_scope() is None
    with pytest.raises(AccountScopeMismatchError):
        _pay(provider, account_scope=TEST_ACCOUNT_SCOPE)
    assert _pay(provider).provider == "airtel"
