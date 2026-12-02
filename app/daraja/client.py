"""Daraja API client interfaces and test doubles."""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, TypeVar
from uuid import uuid4

import httpx
from pydantic import BaseModel

from app.config import Settings
from app.daraja.configuration import (
    CREDENTIAL_NAMES,
    OFFICIAL_DARAJA_BASE_URLS,
    ResolvedCredential,
    legacy_credentials_permitted,
    legacy_setting_name,
    mode_setting_name,
    resolve_base_url,
    resolve_credential,
    setting_value,
)
from app.daraja.stk_push_query import (
    STK_PUSH_QUERY_PATH,
    StkPushQueryResult,
    interpret_stk_push_query_response,
    transport_failure,
)
from app.payments.account_scope import AccountScopeMismatchError, IntegrationAccountScope
from app.payments.references import CheckoutRequestReference

logger = logging.getLogger(__name__)

SAFARICOM_SANDBOX_BASE_URL = OFFICIAL_DARAJA_BASE_URLS["sandbox"]
SAFARICOM_PRODUCTION_BASE_URL = OFFICIAL_DARAJA_BASE_URLS["production"]
OAUTH_TOKEN_PATH = "/oauth/v1/generate"
STK_PUSH_PATH = "/mpesa/stkpush/v1/processrequest"
TRANSACTION_STATUS_PATH = "/mpesa/transactionstatus/v1/query"
# HTTP statuses that say nothing about the request itself: the provider was busy,
# timed out or throttled us. Treated as unavailable evidence, never a rejection.
TRANSPORT_HTTP_STATUSES = frozenset({408, 429})
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9\-._~+/]+=*")
"""RFC 6750 ``b64token`` syntax for an OAuth access token used as a Bearer credential."""
STK_PUSH_ACCEPTED_CODE = "0"
DARAJA_PROVIDER = "daraja"
MPESA_RAIL = "mpesa"
STK_PUSH_TRANSACTION_TYPE = "CustomerPayBillOnline"
"""The only STK Push transaction type this client sends (``BusinessShortCode`` = ``PartyB``)."""
_NUMERIC_RESPONSE_CODE = re.compile(r"[0-9]+")

# A Transaction Status ResponseCode is a short numeric code. A longer one is treated as a
# malformed answer (outcome unknown) rather than echoed back as a rejection code.
MAX_TRANSACTION_STATUS_CODE_DIGITS = 8
TRANSACTION_STATUS_REJECTED_DESCRIPTION = (
    "Daraja rejected the transaction status request; this is not a payment outcome."
)
TRANSACTION_STATUS_ACKNOWLEDGED_DESCRIPTION = (
    "Daraja acknowledged the transaction status request; the payment outcome is not "
    "known from this response."
)


def stk_push_response_code(value: object) -> str:
    """Return an STK Push ``ResponseCode`` as digits, or ``""`` when absent or malformed.

    Daraja documents ``ResponseCode`` as a numeric string; a non-negative integer is
    accepted as the same code. ``bool`` is never a code (``True`` is an ``int`` in
    Python), and null, empty, padded, fractional or other values are not guessed at.
    """

    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value) if value >= 0 else ""
    if isinstance(value, str) and _NUMERIC_RESPONSE_CODE.fullmatch(value):
        return value
    return ""


def provider_identifier(value: object) -> str:
    """Return a provider correlation identifier, or ``""`` unless it is a non-empty string.

    Null, missing, blank and non-string values are absent; nothing is ever synthesized.
    """

    if isinstance(value, str) and value.strip():
        return value
    return ""


class StkPushResponse(BaseModel):
    """Response returned by a Daraja STK push request."""

    provider: str = "daraja"
    rail: str = "mpesa"
    checkout_request_id: str
    merchant_request_id: str
    provider_transaction_id: str | None = None
    provider_reference: str | None = None
    response_code: str
    response_description: str
    status: str = "pending"
    error_category: str | None = None
    raw_response: dict[str, object] | None = None


class TransactionStatusResponse(BaseModel):
    """Response returned by a Daraja transaction status request."""

    provider: str = "daraja"
    rail: str = "mpesa"
    checkout_request_id: str | None = None
    provider_transaction_id: str | None = None
    provider_reference: str | None = None
    result_code: str
    result_description: str
    status: str
    error_category: str | None = None
    raw_response: dict[str, object] | None = None


TRANSACTION_STATUS_UNSUPPORTED_REFERENCE = "unsupported_reference"
TRANSACTION_STATUS_UNSUPPORTED_REFERENCE_DESCRIPTION = (
    "A Transaction Status request was not sent: a CheckoutRequestID is not a supported "
    "Transaction Status identifier; the payment outcome is unknown."
)
TRANSACTION_STATUS_UNVERIFIED_REFERENCE = "unverified_reference"
TRANSACTION_STATUS_UNVERIFIED_REFERENCE_DESCRIPTION = (
    "A Transaction Status request was not sent: the reference is not a verified, "
    "provider-supported Transaction Status identifier; the payment outcome is unknown."
)
TRANSACTION_STATUS_REFUSED_STATUSES = frozenset(
    {TRANSACTION_STATUS_UNSUPPORTED_REFERENCE, TRANSACTION_STATUS_UNVERIFIED_REFERENCE}
)


def refused_transaction_status(reference: str) -> TransactionStatusResponse:
    """Refuse a Transaction Status request: the boundary is default-deny (issues #42, #45).

    No reference is currently eligible to be sent as a Transaction Status
    ``TransactionID``: the identifier contract is unverified, and nothing in this
    repository authenticates a provider transaction identifier (callback receipts are
    unsigned, and the asynchronous result is not ingested). So every reference is refused
    before anything is sent: no OAuth token, no Transaction Status request and no
    substitute query (STK Push Query is never invoked implicitly).

    The decision does not depend on the reference's type, attributes or format. The
    ``CheckoutRequestReference`` marker only selects the label: ``unsupported_reference``
    for a reference proven to be a CheckoutRequestID, ``unverified_reference`` for
    anything else, including a marked value whose type was lost. Both mean the payment
    outcome is unknown; neither is a provider rejection or a payment outcome.
    ``error_category`` is ``validation_error`` because the reference, not the provider,
    is the problem. The refused value is never echoed as a provider identity.
    """

    known_checkout = isinstance(reference, CheckoutRequestReference)
    status = (
        TRANSACTION_STATUS_UNSUPPORTED_REFERENCE
        if known_checkout
        else TRANSACTION_STATUS_UNVERIFIED_REFERENCE
    )
    logger.warning(
        "Transaction Status request refused before sending.",
        extra={"event_type": "daraja_transaction_status_refused", "status": status},
    )
    return TransactionStatusResponse(
        checkout_request_id=str(reference) if known_checkout else None,
        provider_transaction_id=None,
        provider_reference=None,
        result_code="",
        result_description=(
            TRANSACTION_STATUS_UNSUPPORTED_REFERENCE_DESCRIPTION
            if known_checkout
            else TRANSACTION_STATUS_UNVERIFIED_REFERENCE_DESCRIPTION
        ),
        status=status,
        error_category="validation_error",
    )


class DarajaProviderError(RuntimeError):
    """Normalized Daraja provider failure."""

    def __init__(self, message: str, *, error_category: str = "unknown_error") -> None:
        super().__init__(message)
        self.error_category = error_category


class CircuitBreakerOpenError(DarajaProviderError):
    """Raised when the Daraja circuit breaker is open."""

    def __init__(self) -> None:
        super().__init__(
            "Daraja provider circuit breaker is open.",
            error_category="provider_unavailable",
        )


class DarajaCircuitBreaker:
    """Small deterministic circuit breaker for Daraja provider calls."""

    def __init__(
        self,
        *,
        enabled: bool,
        failure_threshold: int,
        recovery_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._enabled = enabled
        self._failure_threshold = max(1, failure_threshold)
        self._recovery_seconds = recovery_seconds
        self._clock = clock
        self._state = "closed"
        self._failure_count = 0
        self._opened_at: float | None = None

    @property
    def state(self) -> str:
        """Return current circuit state."""

        if not self._enabled:
            return "disabled"
        if self._state == "open" and self._opened_at is not None:
            if self._clock() - self._opened_at >= self._recovery_seconds:
                self._state = "half_open"
        return self._state

    def before_call(self) -> None:
        """Reject calls while the circuit is open."""

        if not self._enabled:
            return
        if self.state == "open":
            raise CircuitBreakerOpenError()

    def record_success(self) -> None:
        """Close the circuit after a successful provider call."""

        if not self._enabled:
            return
        self._state = "closed"
        self._failure_count = 0
        self._opened_at = None

    def record_failure(self) -> None:
        """Track provider failures and open after the configured threshold."""

        if not self._enabled:
            return
        self._failure_count += 1
        if self._failure_count >= self._failure_threshold:
            self._state = "open"
            self._opened_at = self._clock()


T = TypeVar("T")


class DarajaClientProtocol(Protocol):
    """Interface for Daraja API clients."""

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """The frozen account this client sends STK Push requests through, if known."""

    def initiate_stk_push(
        self,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        *,
        account_scope: IntegrationAccountScope | None = None,
    ) -> StkPushResponse:
        """Initiate an STK push request.

        With ``account_scope``, the request is sent only if it would be built from
        exactly that scope; otherwise ``AccountScopeMismatchError`` is raised before
        any OAuth or STK Push request.
        """

    def check_transaction_status(self, checkout_request_id: str) -> TransactionStatusResponse:
        """Check transaction status by checkout request ID."""


class MockDarajaClient:
    """Mock Daraja client for local tests and development."""

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """Mock mode has no provider account, so nothing is attributable to one."""

        return None

    def initiate_stk_push(
        self,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        *,
        account_scope: IntegrationAccountScope | None = None,
    ) -> StkPushResponse:
        """Return a fake successful STK push response (never for a scoped request)."""

        if account_scope is not None:
            raise AccountScopeMismatchError()
        return StkPushResponse(
            checkout_request_id=f"ws_CO_{uuid4().hex}",
            merchant_request_id=f"mock_{uuid4().hex}",
            response_code="0",
            response_description="Success. Request accepted for processing.",
        )

    def check_transaction_status(self, checkout_request_id: str) -> TransactionStatusResponse:
        """Refuse exactly as the real client does (default-deny; issues #42 and #45).

        No reference is eligible for a Transaction Status request, so mock mode never
        fabricates an acknowledgement or a payment outcome either.
        """

        return refused_transaction_status(checkout_request_id)


class RealDarajaClient:
    """Safaricom Daraja sandbox/production client."""

    def __init__(
        self,
        *,
        settings: Settings,
        http_client: httpx.Client | None = None,
        circuit_breaker: DarajaCircuitBreaker | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # A private snapshot: the endpoint, the credentials and the account scope are
        # resolved once from it, so later changes to the caller's settings object can
        # never alter this client.
        settings = settings.model_copy(deep=True)
        self._settings = settings
        # Redirects are never followed: a 3xx from Daraja is treated as a failed call, so
        # traffic cannot be steered from the trusted endpoint to another host.
        self._http_client = http_client or httpx.Client(
            timeout=settings.daraja_request_timeout_seconds,
            follow_redirects=False,
        )
        # The endpoint comes only from the trust policy; there is no override.
        self._base_url = resolve_base_url(settings)
        self._allow_legacy_credentials = legacy_credentials_permitted(settings)
        self._credentials: dict[str, ResolvedCredential] = {
            name: resolve_credential(settings, name, allow_legacy=self._allow_legacy_credentials)
            for name in CREDENTIAL_NAMES
        }
        self._account_scope = self._resolve_account_scope()
        self._sleep = sleep
        self._circuit_breaker = circuit_breaker or DarajaCircuitBreaker(
            enabled=settings.daraja_circuit_breaker_enabled,
            failure_threshold=settings.daraja_circuit_breaker_failure_threshold,
            recovery_seconds=settings.daraja_circuit_breaker_recovery_seconds,
        )
        if settings.daraja_mode == "production":
            self._validate_production_credentials()

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """The account every STK Push from this client uses, frozen at construction.

        ``None`` when no valid shortcode is configured: such a client can never send a
        scoped (governed) request. The scope holds no credential.
        """

        return self._account_scope

    def initiate_stk_push(
        self,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        *,
        account_scope: IntegrationAccountScope | None = None,
    ) -> StkPushResponse:
        """Initiate a Safaricom Daraja sandbox STK push request.

        With ``account_scope`` (governed dispatch), the account part of the request is
        built first from this client's frozen scope and compared with it; on any
        difference nothing is sent, not even the OAuth request.
        """

        account_fields: dict[str, str] | None = None
        if account_scope is not None:
            account_fields = self._scoped_account_fields(account_scope)
        logger.info(
            "Daraja STK push request started.",
            extra={"event_type": "daraja_request_started", "amount": amount},
        )
        self._circuit_breaker.before_call()
        try:
            token = self._get_oauth_token()
        except httpx.HTTPStatusError as exc:
            self._circuit_breaker.record_failure()
            raise self._stk_push_http_error("oauth", exc.response.status_code) from exc
        except httpx.TimeoutException as exc:
            self._circuit_breaker.record_failure()
            raise DarajaProviderError(
                "Daraja OAuth token request timed out.",
                error_category="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            self._circuit_breaker.record_failure()
            raise DarajaProviderError(
                "Daraja OAuth token request could not be completed; no STK push request was sent.",
                error_category="provider_unavailable",
            ) from exc
        timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        if account_fields is None:
            account_fields = self._unscoped_account_fields()
        request_payload = {
            "BusinessShortCode": account_fields["BusinessShortCode"],
            "Password": self._build_stk_password(
                timestamp, shortcode=account_fields["BusinessShortCode"]
            ),
            "Timestamp": timestamp,
            "TransactionType": account_fields["TransactionType"],
            "Amount": amount,
            "PartyA": phone_number,
            "PartyB": account_fields["PartyB"],
            "PhoneNumber": phone_number,
            "CallBackURL": self._required_credential("callback_url"),
            "AccountReference": account_reference,
            "TransactionDesc": description,
        }

        try:
            response = self._http_client.post(
                f"{self._base_url}{STK_PUSH_PATH}",
                headers={"Authorization": f"Bearer {token}"},
                json=request_payload,
                timeout=self._settings.daraja_request_timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPStatusError as exc:
            self._circuit_breaker.record_failure()
            raise self._stk_push_http_error("stk_push", exc.response.status_code) from exc
        except httpx.TimeoutException as exc:
            self._circuit_breaker.record_failure()
            raise DarajaProviderError(
                "Daraja STK push request timed out.",
                error_category="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            self._circuit_breaker.record_failure()
            raise DarajaProviderError(
                "Daraja STK push request could not be completed; "
                "the submission outcome is unknown.",
                error_category="provider_unavailable",
            ) from exc
        except ValueError as exc:
            self._circuit_breaker.record_failure()
            raise DarajaProviderError(
                "Daraja STK push response was not valid JSON.",
                error_category="unknown_error",
            ) from exc

        if not isinstance(payload, dict):
            self._circuit_breaker.record_failure()
            raise DarajaProviderError(
                "Daraja STK push response was not a JSON object.",
                error_category="unknown_error",
            )

        self._circuit_breaker.record_success()
        # Fields are never coerced with str(): JSON null, missing, empty or mistyped values
        # become "" (absent) instead of text such as "None". Correlation identifiers are
        # accepted only as provider-supplied non-empty strings.
        response_code = stk_push_response_code(payload.get("ResponseCode"))
        checkout_request_id = provider_identifier(payload.get("CheckoutRequestID"))
        merchant_request_id = provider_identifier(payload.get("MerchantRequestID"))
        response_description = payload.get("ResponseDescription")
        logger.info(
            "Daraja STK push request completed.",
            extra={"event_type": "daraja_request_completed", "status": response_code},
        )

        status: str
        if response_code == STK_PUSH_ACCEPTED_CODE and checkout_request_id:
            status = "pending"  # accepted for processing; not proof of payment
        elif response_code and response_code != STK_PUSH_ACCEPTED_CODE:
            status = "failed"  # explicit provider rejection
        else:
            status = "unknown"  # missing or malformed code, or no usable identifier
        return StkPushResponse(
            checkout_request_id=checkout_request_id,
            merchant_request_id=merchant_request_id,
            provider_transaction_id=checkout_request_id,
            provider_reference=merchant_request_id,
            response_code=response_code,
            response_description=(
                response_description if isinstance(response_description, str) else ""
            ),
            status=status,
            error_category=None if status == "pending" else "unknown_error",
            raw_response=self._safe_raw_response(payload),
        )

    def check_transaction_status(self, checkout_request_id: str) -> TransactionStatusResponse:
        """Refuse every Transaction Status request (default-deny; issues #42 and #45).

        The eligible reference set is empty: no reference this application holds is a
        verified, provider-supported ``TransactionID``. The answer is
        ``unsupported_reference`` (a proven CheckoutRequestID) or ``unverified_reference``
        (anything else), sent nowhere, with an unknown payment outcome. See
        ``refused_transaction_status``.
        """

        return refused_transaction_status(checkout_request_id)

    def _submit_transaction_status_request(self, transaction_id: str) -> TransactionStatusResponse:
        """Send one Daraja Transaction Status request. Not reachable from production code.

        Kept unchanged as the transport a future authorized mechanism would use once a
        verified reference and result intake exist (issue #42). No application code calls
        it; tests exercise it directly so the transport semantics stay covered.

        The synchronous answer only acknowledges or rejects the *request*; Daraja sends
        the transaction result asynchronously to ``ResultURL``, which this repository
        does not ingest. So this never reports a payment outcome. ``status`` is one of:

        * ``query_accepted``: ``ResponseCode`` ``"0"``, acknowledgement only;
        * ``request_rejected``: the provider answered and refused the request (an
          explicit non-zero ``ResponseCode``, or an HTTP 4xx other than 408 and 429);
        * ``unavailable``: no usable provider answer (timeout, network or TLS failure,
          HTTP 5xx, 408 or 429, an unexpected redirect, open circuit breaker, invalid or
          malformed response).
          The payment outcome is unknown, never failed.

        Descriptions for rejected and unavailable requests are fixed text: no raw
        exception or provider error message is returned.
        """

        checkout_request_id = transaction_id
        payload = self._transaction_status_payload(checkout_request_id)

        try:
            self._circuit_breaker.before_call()
            logger.info(
                "Daraja transaction status request started.",
                extra={"event_type": "daraja_transaction_status_query"},
            )
            token = self._get_oauth_token()
            response = self._request_with_retries(
                "POST",
                f"{self._base_url}{TRANSACTION_STATUS_PATH}",
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
                retry_http_statuses={502, 503, 504},
            )
            response.raise_for_status()
            response_payload = response.json()
        except httpx.HTTPStatusError as exc:
            self._circuit_breaker.record_failure()
            code = exc.response.status_code
            category = self._error_category_for_status(code)
            if not 400 <= code < 500 or code in TRANSPORT_HTTP_STATUSES:
                return self._unavailable_transaction_status(
                    checkout_request_id,
                    f"Daraja returned HTTP {code}; the payment outcome is unknown.",
                    category,
                )
            return self._rejected_transaction_status(
                checkout_request_id,
                result_code="",
                description=(
                    f"Daraja rejected the transaction status request (HTTP {code}); "
                    "this is not a payment outcome."
                ),
                error_category=category,
            )
        except CircuitBreakerOpenError as exc:
            return self._unavailable_transaction_status(
                checkout_request_id,
                "Daraja requests are suspended by the circuit breaker; "
                "the payment outcome is unknown.",
                exc.error_category,
            )
        except httpx.TimeoutException:
            self._circuit_breaker.record_failure()
            return self._unavailable_transaction_status(
                checkout_request_id,
                "Daraja transaction status request timed out; the payment outcome is unknown.",
                "timeout",
            )
        except httpx.HTTPError:
            self._circuit_breaker.record_failure()
            return self._unavailable_transaction_status(
                checkout_request_id,
                "Daraja transaction status request could not be completed; "
                "the payment outcome is unknown.",
                "provider_unavailable",
            )
        except ValueError:
            self._circuit_breaker.record_failure()
            return self._unavailable_transaction_status(
                checkout_request_id,
                "Daraja transaction status response could not be read; "
                "the payment outcome is unknown.",
                "unknown_error",
            )

        response_code = (
            stk_push_response_code(response_payload.get("ResponseCode"))
            if isinstance(response_payload, dict)
            else ""
        )
        if (
            not isinstance(response_payload, dict)
            or response_code == ""
            or len(response_code) > MAX_TRANSACTION_STATUS_CODE_DIGITS
        ):
            self._circuit_breaker.record_failure()
            return self._unavailable_transaction_status(
                checkout_request_id,
                "Daraja transaction status response was malformed; the payment outcome is unknown.",
                "unknown_error",
            )
        self._circuit_breaker.record_success()

        # The provider's ResponseDescription is never returned, logged or stored: it is
        # provider-controlled text, and the synchronous answer is not a payment outcome.
        if response_code != "0":
            return self._rejected_transaction_status(
                checkout_request_id,
                result_code=response_code,
                description=TRANSACTION_STATUS_REJECTED_DESCRIPTION,
                error_category="unknown_error",
            )

        logger.info(
            "Daraja transaction status request completed.",
            extra={"event_type": "daraja_transaction_status_query", "status": "query_accepted"},
        )
        return TransactionStatusResponse(
            checkout_request_id=checkout_request_id,
            provider_transaction_id=checkout_request_id,
            provider_reference=checkout_request_id,
            result_code=response_code,
            result_description=TRANSACTION_STATUS_ACKNOWLEDGED_DESCRIPTION,
            status="query_accepted",
            error_category=None,
        )

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        """Query Daraja for an existing STK Push request's status (read-only).

        One authenticated ``POST /mpesa/stkpushquery/v1/query`` with the configured
        shortcode, the derived password and the given ``CheckoutRequestID``. The query is
        sent at most once (no automatic retries; the OAuth token request keeps its
        existing transport retries) and never initiates or retries a payment. Transport,
        OAuth and provider failures are returned as a structured result with an unknown
        outcome rather than raised; missing configuration still raises ``ValueError``.
        The result never establishes completion or settlement.
        """

        if (
            not isinstance(checkout_request_id, str)
            or not checkout_request_id
            or checkout_request_id != checkout_request_id.strip()
        ):
            raise ValueError("checkout_request_id must be a non-empty, trimmed string.")

        # Local configuration is validated before any request, so a missing credential
        # raises ValueError instead of being reported as a provider failure.
        for credential_name in ("consumer_key", "consumer_secret", "shortcode", "passkey"):
            self._required_credential(credential_name)

        try:
            self._circuit_breaker.before_call()
        except CircuitBreakerOpenError:
            return transport_failure(checkout_request_id, "circuit_open")

        logger.info(
            "Daraja STK push query started.",
            extra={"event_type": "daraja_stk_push_query_started"},
        )
        try:
            token = self._stk_query_access_token()
        except httpx.HTTPStatusError as exc:
            self._circuit_breaker.record_failure()
            return self._stk_query_failed(
                checkout_request_id, "oauth_failed", http_status=exc.response.status_code
            )
        except httpx.TimeoutException:
            self._circuit_breaker.record_failure()
            return self._stk_query_failed(checkout_request_id, "timeout")
        except httpx.HTTPError:
            self._circuit_breaker.record_failure()
            return self._stk_query_failed(checkout_request_id, "connection_error")
        if token is None:
            self._circuit_breaker.record_failure()
            return self._stk_query_failed(checkout_request_id, "oauth_failed")

        timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        request_payload = {
            "BusinessShortCode": self._required_credential("shortcode"),
            "Password": self._build_stk_password(timestamp),
            "Timestamp": timestamp,
            "CheckoutRequestID": checkout_request_id,
        }
        try:
            response = self._http_client.post(
                f"{self._base_url}{STK_PUSH_QUERY_PATH}",
                headers={"Authorization": f"Bearer {token}"},
                json=request_payload,
                timeout=self._settings.daraja_request_timeout_seconds,
            )
        except httpx.TimeoutException:
            self._circuit_breaker.record_failure()
            return self._stk_query_failed(checkout_request_id, "timeout")
        except httpx.HTTPError:
            self._circuit_breaker.record_failure()
            return self._stk_query_failed(checkout_request_id, "connection_error")

        if response.status_code >= 500:
            self._circuit_breaker.record_failure()
        else:
            self._circuit_breaker.record_success()
        try:
            payload = response.json()
        except ValueError:
            return self._stk_query_failed(
                checkout_request_id, "invalid_json", http_status=response.status_code
            )

        result = interpret_stk_push_query_response(
            checkout_request_id, http_status=response.status_code, payload=payload
        )
        logger.info(
            "Daraja STK push query completed.",
            extra={
                "event_type": "daraja_stk_push_query_completed",
                "status": f"{result.transport}/{result.request_acceptance}",
            },
        )
        return result

    def _stk_query_access_token(self) -> str | None:
        """Acquire an OAuth token for the STK query; ``None`` if the body is unusable.

        Same request as ``_get_oauth_token`` (existing endpoint, credentials, timeout and
        transport retries), but a 2xx body that is not JSON, not a JSON object, or has no
        non-empty string ``access_token`` is reported as ``None`` instead of raising, so
        the query can return a structured ``oauth_failed`` result. Transport and HTTP
        status errors still raise ``httpx`` exceptions for the caller to classify. The
        response body is never logged. ``_get_oauth_token`` is unchanged.
        """

        response = self._request_with_retries(
            "GET",
            f"{self._base_url}{OAUTH_TOKEN_PATH}",
            params={"grant_type": "client_credentials"},
            auth=(
                self._required_credential("consumer_key"),
                self._required_credential("consumer_secret"),
            ),
            retry_http_statuses={502, 503, 504},
        )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            return None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        # Only an RFC 6750 b64token is usable in a Bearer header; anything else
        # (non-ASCII, whitespace, controls, stray "=") is an OAuth failure, never sent.
        if not isinstance(token, str) or _BEARER_TOKEN.fullmatch(token) is None:
            return None
        return token

    def _stk_query_failed(
        self,
        checkout_request_id: str,
        transport: Literal["timeout", "connection_error", "invalid_json", "oauth_failed"],
        *,
        http_status: int | None = None,
    ) -> StkPushQueryResult:
        logger.warning(
            "Daraja STK push query failed.",
            extra={"event_type": "daraja_request_failed", "status": transport},
        )
        return transport_failure(checkout_request_id, transport, http_status=http_status)

    def _get_oauth_token(self) -> str:
        logger.info(
            "Daraja OAuth token request started.",
            extra={"event_type": "daraja_request_started"},
        )
        response = self._request_with_retries(
            "GET",
            f"{self._base_url}{OAUTH_TOKEN_PATH}",
            params={"grant_type": "client_credentials"},
            auth=(
                self._required_credential("consumer_key"),
                self._required_credential("consumer_secret"),
            ),
            retry_http_statuses={502, 503, 504},
        )
        response.raise_for_status()
        access_token = response.json().get("access_token")
        if not isinstance(access_token, str) or access_token == "":
            logger.warning(
                "Daraja OAuth response did not include token.",
                extra={"event_type": "daraja_request_failed", "status": "failed"},
            )
            raise ValueError("Daraja OAuth response did not include an access token.")
        logger.info(
            "Daraja OAuth token request completed.",
            extra={"event_type": "daraja_request_completed"},
        )
        return access_token

    def _build_stk_password(self, timestamp: str, *, shortcode: str | None = None) -> str:
        raw_password = (
            (shortcode if shortcode is not None else self._required_credential("shortcode"))
            + self._required_credential("passkey")
            + timestamp
        )
        return base64.b64encode(raw_password.encode("utf-8")).decode("utf-8")

    def _resolve_account_scope(self) -> IntegrationAccountScope | None:
        """Build the account scope once, from the same resolved values the request uses."""

        environment = self._settings.daraja_mode
        shortcode = self._credentials["shortcode"].value
        if (
            shortcode is None
            or environment not in OFFICIAL_DARAJA_BASE_URLS
            or OFFICIAL_DARAJA_BASE_URLS[environment] != self._base_url
        ):
            return None
        try:
            return IntegrationAccountScope(
                provider=DARAJA_PROVIDER,
                rail=MPESA_RAIL,
                environment=environment,  # type: ignore[arg-type]
                integration_account=shortcode,
                collection_account=shortcode,
                transaction_type=STK_PUSH_TRANSACTION_TYPE,
            )
        except ValueError:
            # A shortcode outside the scope alphabet cannot be attributed, so this
            # client can never send a governed request (fail closed).
            return None

    def _unscoped_account_fields(self) -> dict[str, str]:
        shortcode = self._required_credential("shortcode")
        return {
            "BusinessShortCode": shortcode,
            "PartyB": shortcode,
            "TransactionType": STK_PUSH_TRANSACTION_TYPE,
        }

    def _scoped_account_fields(self, expected: object) -> dict[str, str]:
        """The account part of the request, only if it is built from ``expected``.

        The fields are derived from the frozen scope, then the scope implied by those
        very fields (with this client's environment and endpoint) is compared with
        ``expected``. Any difference, or a client without a scope, raises
        ``AccountScopeMismatchError`` before anything is sent.
        """

        own = self._account_scope
        if own is None or not isinstance(expected, IntegrationAccountScope) or expected != own:
            raise AccountScopeMismatchError()
        fields = {
            "BusinessShortCode": own.integration_account,
            "PartyB": own.collection_account,
            "TransactionType": own.transaction_type,
        }
        try:
            constructed = IntegrationAccountScope(
                provider=DARAJA_PROVIDER,
                rail=MPESA_RAIL,
                environment=self._settings.daraja_mode,  # type: ignore[arg-type]
                integration_account=fields["BusinessShortCode"],
                collection_account=fields["PartyB"],
                transaction_type=fields["TransactionType"],
            )
        except ValueError:
            raise AccountScopeMismatchError() from None
        if (
            constructed.scope_hash != expected.scope_hash
            or OFFICIAL_DARAJA_BASE_URLS.get(constructed.environment) != self._base_url
            or self._credentials["shortcode"].value != constructed.integration_account
        ):
            raise AccountScopeMismatchError()
        return fields

    def _transaction_status_payload(self, checkout_request_id: str) -> dict[str, str | int]:
        # TODO: Daraja Transaction Status expects an M-Pesa transaction ID or suitable
        # Daraja transaction reference. For compatibility, this method currently accepts
        # the existing checkout_request_id argument and sends it as TransactionID.
        return {
            "Initiator": self._required_setting("daraja_initiator_name"),
            "SecurityCredential": self._required_setting("daraja_security_credential"),
            "CommandID": "TransactionStatusQuery",
            "TransactionID": checkout_request_id,
            "PartyA": self._required_credential("shortcode"),
            "IdentifierType": self._settings.daraja_identifier_type,
            "ResultURL": self._required_setting("daraja_transaction_status_result_url"),
            "QueueTimeOutURL": self._required_setting("daraja_transaction_status_timeout_url"),
            "Remarks": self._settings.daraja_transaction_status_remarks,
            "Occasion": self._settings.daraja_transaction_status_occasion,
        }

    def _unavailable_transaction_status(
        self,
        checkout_request_id: str,
        description: str,
        error_category: str,
    ) -> TransactionStatusResponse:
        logger.warning(
            "Daraja transaction status evidence unavailable.",
            extra={
                "event_type": "daraja_request_failed",
                "status": "unavailable",
                "error_category": error_category,
            },
        )
        return TransactionStatusResponse(
            checkout_request_id=checkout_request_id,
            provider_transaction_id=checkout_request_id,
            provider_reference=checkout_request_id,
            result_code="",
            result_description=description,
            status="unavailable",
            error_category=error_category,
        )

    def _rejected_transaction_status(
        self,
        checkout_request_id: str,
        *,
        result_code: str,
        description: str,
        error_category: str,
    ) -> TransactionStatusResponse:
        logger.warning(
            "Daraja rejected the transaction status request.",
            extra={
                "event_type": "daraja_request_failed",
                "status": "request_rejected",
                "error_category": error_category,
            },
        )
        return TransactionStatusResponse(
            checkout_request_id=checkout_request_id,
            provider_transaction_id=checkout_request_id,
            provider_reference=checkout_request_id,
            result_code=result_code,
            result_description=description,
            status="request_rejected",
            error_category=error_category,
        )

    def _stk_push_http_error(
        self, stage: Literal["oauth", "stk_push"], status_code: int
    ) -> DarajaProviderError:
        """An application-controlled error for an HTTP error status during STK Push.

        The provider's response body (``errorMessage`` and the rest) and the ``httpx``
        exception text (which carries the request URL) are never used; only the numeric
        status, which ``httpx`` has already parsed, is reported. A 4xx other than 408 and
        429 is an explicit refusal of the request; any other status leaves the outcome
        unknown and is never described as a payment failure.
        """

        category = self._error_category_for_status(status_code)
        rejected = 400 <= status_code < 500 and status_code not in TRANSPORT_HTTP_STATUSES
        logger.warning(
            "Daraja STK push HTTP error.",
            extra={
                "event_type": "daraja_request_failed",
                "status": "request_rejected" if rejected else "unavailable",
                "error_category": category,
            },
        )
        if stage == "oauth":
            message = (
                f"Daraja rejected the OAuth token request (HTTP {status_code}); "
                "no STK push request was sent."
                if rejected
                else f"Daraja OAuth token request returned HTTP {status_code}; "
                "no STK push request was sent."
            )
        elif rejected:
            message = f"Daraja rejected the STK push request (HTTP {status_code})."
        else:
            message = (
                f"Daraja STK push request returned HTTP {status_code}; "
                "the submission outcome is unknown."
            )
        return DarajaProviderError(message, error_category=category)

    def _required_setting(self, name: str) -> str:
        value = setting_value(self._settings, name)
        if value is None:
            raise ValueError(
                f"{name.upper()} is required for Daraja {self._settings.daraja_mode} mode."
            )
        return value

    def _required_credential(self, credential_name: str) -> str:
        resolved = self._credentials.get(credential_name) or resolve_credential(
            self._settings,
            credential_name,
            allow_legacy=self._allow_legacy_credentials,
        )
        if resolved.value is not None:
            return resolved.value

        mode = self._settings.daraja_mode
        specific = mode_setting_name(mode, credential_name)
        if self._allow_legacy_credentials:
            raise ValueError(
                f"{specific} or {legacy_setting_name(credential_name)} is required "
                f"for Daraja {mode} mode."
            )
        raise ValueError(
            f"{specific} is required for Daraja {mode} mode; legacy unprefixed "
            "credentials are only permitted in local development."
        )

    def _validate_production_credentials(self) -> None:
        for credential_name in (
            "consumer_key",
            "consumer_secret",
            "passkey",
            "shortcode",
            "callback_url",
        ):
            self._required_credential(credential_name)

    def _request_with_retries(
        self,
        method: str,
        url: str,
        *,
        retry_http_statuses: set[int],
        **kwargs: Any,
    ) -> httpx.Response:
        attempts = max(0, self._settings.daraja_max_retries) + 1
        last_exc: httpx.HTTPError | None = None
        for attempt in range(attempts):
            try:
                response = self._http_client.request(
                    method,
                    url,
                    timeout=self._settings.daraja_request_timeout_seconds,
                    **kwargs,
                )
            except (httpx.TimeoutException, httpx.ConnectError) as exc:
                last_exc = exc
                if attempt < attempts - 1:
                    self._sleep_between_retries()
                    continue
                raise

            if response.status_code in retry_http_statuses and attempt < attempts - 1:
                self._sleep_between_retries()
                continue

            return response

        if last_exc is not None:
            raise last_exc
        raise DarajaProviderError("Daraja request failed.", error_category="unknown_error")

    def _sleep_between_retries(self) -> None:
        backoff_seconds = self._settings.daraja_retry_backoff_seconds
        if backoff_seconds > 0:
            self._sleep(backoff_seconds)

    def _error_category_for_status(self, status_code: int) -> str:
        if status_code == 400:
            return "validation_error"
        if status_code in {401, 403}:
            return "auth_error"
        if status_code == 408:
            return "timeout"
        if status_code == 429:
            return "rate_limited"
        if status_code in {500, 502, 503, 504}:
            return "provider_unavailable"
        return "unknown_error"

    def _safe_raw_response(self, payload: object) -> dict[str, object] | None:
        if not isinstance(payload, dict):
            return None

        unsafe_keys = {
            "access_token",
            "Password",
            "SecurityCredential",
            "password",
            "securityCredential",
        }
        return {str(key): value for key, value in payload.items() if str(key) not in unsafe_keys}
