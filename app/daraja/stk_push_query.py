"""Daraja STK Push Query (M-Pesa Express Query) result model and interpretation (E2.2b).

Read-only. The query asks Daraja for the status of an existing STK Push request by its
``CheckoutRequestID``; it never initiates or retries a payment.

Request contract (``POST /mpesa/stkpushquery/v1/query``): ``BusinessShortCode``,
``Password`` = base64(shortcode + passkey + timestamp), ``Timestamp`` (YYYYMMDDHHMMSS)
and ``CheckoutRequestID``. This matches the STK Push initiation password already used by
``RealDarajaClient`` and Safaricom's ``mpesa-node-library`` sample; the official
Daraja documentation could not be retrieved when this was written.

Response semantics that could **not** be confirmed from official documentation are
handled conservatively:

* Field names (``ResponseCode``, ``ResponseDescription``, ``MerchantRequestID``,
  ``CheckoutRequestID``, ``ResultCode``, ``ResultDesc``; error shape ``requestId``,
  ``errorCode``, ``errorMessage``) follow the existing STK Push and Daraja error
  handling in this codebase. Missing or non-text fields are recorded, never guessed.
* ``ResponseCode == "0"`` only means Daraja *accepted the query*. It says nothing about
  the payment.
* ``ResultCode == "0"`` is the provider *reporting* a successful STK transaction; any
  other all-digit ``ResultCode`` is the provider reporting a non-success. Neither is
  verified completion and neither is settlement: the query response carries no
  ``MpesaReceiptNumber``. Any other value is ``unrecognized``.
* Error responses (including in-progress style errors) are kept as reported, with the
  provider result ``not_reported``.

Five concepts stay separate: transport outcome, Daraja request acceptance, the
provider-reported STK result, verified completion and settlement. The last two are
always ``False`` here.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

STK_PUSH_QUERY_PATH = "/mpesa/stkpushquery/v1/query"
QUERY_ACCEPTED_CODE = "0"
REPORTED_SUCCESS_CODE = "0"
_NUMERIC_CODE = re.compile(r"[0-9]+")

QueryTransport = Literal[
    "completed",
    "timeout",
    "connection_error",
    "http_error",
    "invalid_json",
    "oauth_failed",
    "circuit_open",
]
RequestAcceptance = Literal["accepted", "rejected", "unknown"]
ProviderReportedResult = Literal[
    "reported_success",
    "reported_failure",
    "not_reported",
    "unrecognized",
]

SENSITIVE_RESPONSE_KEYS = frozenset(
    {
        "access_token",
        "authorization",
        "password",
        "passkey",
        "consumer_key",
        "consumer_secret",
        "securitycredential",
    }
)
"""Credential-bearing keys, compared case-insensitively at every nesting level."""
CORE_FIELDS = ("CheckoutRequestID", "MerchantRequestID", "ResponseCode", "ResultCode")
"""Fields whose malformation makes a response unusable (no acceptance, no result)."""
ERROR_FIELDS = ("errorCode", "errorMessage")


class StkPushQueryResult(BaseModel):
    """Structured STK Push Query outcome. Never a payment confirmation."""

    model_config = ConfigDict(frozen=True)

    requested_checkout_request_id: str
    transport: QueryTransport
    http_status: int | None = None
    request_acceptance: RequestAcceptance = "unknown"
    provider_result: ProviderReportedResult = "not_reported"
    identity_matches: bool = False
    checkout_request_id: str | None = None
    merchant_request_id: str | None = None
    response_code: str | None = None
    response_description: str | None = None
    result_code: str | None = None
    result_description: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    raw_response: dict[str, object] | None = None
    reasons: tuple[str, ...] = ()
    completion_established: Literal[False] = False
    settlement_confirmed: Literal[False] = False


def transport_failure(
    requested_checkout_request_id: str,
    transport: QueryTransport,
    *,
    http_status: int | None = None,
) -> StkPushQueryResult:
    """A query that produced no usable provider response; the outcome stays unknown."""

    return StkPushQueryResult(
        requested_checkout_request_id=requested_checkout_request_id,
        transport=transport,
        http_status=http_status,
        reasons=(f"transport_{transport}",),
    )


def redact_provider_payload(payload: object) -> dict[str, object] | None:
    """Return a redacted deep copy of a JSON object; the input is never modified.

    Keys in ``SENSITIVE_RESPONSE_KEYS`` (case-insensitive) are removed from every
    dictionary, including those nested in dictionaries and lists. Other values are
    kept so the response stays usable for investigation.
    """

    if not isinstance(payload, dict):
        return None
    redacted = _redact(payload)
    assert isinstance(redacted, dict)
    return redacted


def _redact(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): _redact(item)
            for key, item in value.items()
            if str(key).lower() not in SENSITIVE_RESPONSE_KEYS
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def interpret_stk_push_query_response(
    requested_checkout_request_id: str,
    *,
    http_status: int,
    payload: object,
) -> StkPushQueryResult:
    """Interpret a decoded STK Push Query response without guessing."""

    reasons: list[str] = []
    transport: QueryTransport = "completed" if 200 <= http_status < 300 else "http_error"
    if transport == "http_error":
        reasons.append("http_status_not_success")

    if not isinstance(payload, dict):
        reasons.append("response_not_an_object")
        return StkPushQueryResult(
            requested_checkout_request_id=requested_checkout_request_id,
            transport=transport,
            http_status=http_status,
            reasons=tuple(reasons),
        )

    malformed: set[str] = set()

    def text(name: str) -> str | None:
        value = payload.get(name)
        if value is None:
            return None
        if isinstance(value, str) and value != "":
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        if isinstance(value, str) and name not in ERROR_FIELDS:
            return None  # an empty informational field is treated as absent
        # Present but unusable (wrong type, or an empty error field): never guessed.
        malformed.add(name)
        reasons.append(f"malformed_{name}")
        return None

    fields = {
        "checkout_request_id": text("CheckoutRequestID"),
        "merchant_request_id": text("MerchantRequestID"),
        "response_code": text("ResponseCode"),
        "response_description": text("ResponseDescription"),
        "result_code": text("ResultCode"),
        "result_description": text("ResultDesc"),
        "error_code": text("errorCode"),
        "error_message": text("errorMessage"),
    }

    acceptance: RequestAcceptance
    if malformed & {*CORE_FIELDS, *ERROR_FIELDS}:
        # A malformed core or error field makes the whole response unusable.
        acceptance = "unknown"
        reasons.append("malformed_response")
    elif fields["error_code"] is not None or fields["error_message"] is not None:
        acceptance = "rejected"
        reasons.append("provider_error_response")
    elif fields["response_code"] == QUERY_ACCEPTED_CODE and transport == "completed":
        acceptance = "accepted"
    elif fields["response_code"] is not None:
        acceptance = "rejected"
        reasons.append("query_not_accepted")
    else:
        acceptance = "unknown"
        reasons.append("response_code_absent")

    returned_id = fields["checkout_request_id"]
    identity_matches = returned_id == requested_checkout_request_id
    if returned_id is None:
        reasons.append("checkout_request_id_absent")
    elif not identity_matches:
        reasons.append("checkout_request_id_mismatch")

    provider_result: ProviderReportedResult = "not_reported"
    if acceptance == "accepted" and identity_matches:
        code = fields["result_code"]
        if code is None:
            reasons.append("result_code_absent")
        elif code == REPORTED_SUCCESS_CODE:
            provider_result = "reported_success"
        elif _NUMERIC_CODE.fullmatch(code):
            provider_result = "reported_failure"
        else:
            provider_result = "unrecognized"
            reasons.append("result_code_unrecognized")

    return StkPushQueryResult(
        requested_checkout_request_id=requested_checkout_request_id,
        transport=transport,
        http_status=http_status,
        request_acceptance=acceptance,
        provider_result=provider_result,
        identity_matches=identity_matches,
        raw_response=redact_provider_payload(payload),
        reasons=tuple(reasons),
        checkout_request_id=fields["checkout_request_id"],
        merchant_request_id=fields["merchant_request_id"],
        response_code=fields["response_code"],
        response_description=fields["response_description"],
        result_code=fields["result_code"],
        result_description=fields["result_description"],
        error_code=fields["error_code"],
        error_message=fields["error_message"],
    )
