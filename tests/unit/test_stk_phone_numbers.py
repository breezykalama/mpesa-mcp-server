"""The M-Pesa STK Push phone number contract for governed payments (MVP activation E2).

Daraja sends the payment's phone number verbatim as ``PartyA`` and ``PhoneNumber``. The
only format the repository documents (and every fixture uses) is the 12-digit
international form without a plus sign, ``2547XXXXXXXX`` / ``2541XXXXXXXX``. Governed
payments accept exactly that canonical form and convert nothing, so the approved
destination, the payload hash and replay comparison all use the value the requester
submitted.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.approvals.integrity import canonical_payload_hash
from app.payments.execution_preparation import PaymentIntent, _resolve_intent
from app.payments.phone_numbers import is_stk_phone_number
from tests.account_scope_fixtures import TEST_ACCOUNT_SCOPE

CANONICAL = ("254712345678", "254700000000", "254799999999", "254110000000", "254119876543")
MALFORMED: tuple[Any, ...] = (
    "0712345678",  # national form: never converted
    "+254712345678",  # plus sign: never stripped
    "712345678",  # subscriber number only
    "00254712345678",  # international dialling prefix
    "25471234567",  # 11 digits
    "2547123456789",  # 13 digits
    "254812345678",  # unsupported network prefix
    "254012345678",
    "255712345678",  # another country
    "254 712 345 678",
    "254-712-345-678",
    "(254)712345678",
    " 254712345678",
    "254712345678 ",
    "254712345678\n",
    "٢٥٤٧١٢٣٤٥٦٧٨",  # Arabic-Indic
    "２５４７１２３４５６７８",  # full-width
    "",
    "254712345678\x00",
    254712345678,
    None,
)


@pytest.mark.parametrize("value", CANONICAL)
def test_canonical_stk_phone_numbers_are_accepted(value: str) -> None:
    assert is_stk_phone_number(value)


@pytest.mark.parametrize("value", MALFORMED, ids=repr)
def test_malformed_or_ambiguous_phone_numbers_are_refused(value: Any) -> None:
    assert not is_stk_phone_number(value)


def _intent(phone: Any) -> PaymentIntent:
    return PaymentIntent(
        intent_key="isk1-" + "a" * 64,
        phone_number=phone,
        amount=100,
        account_reference="INV-1",
        description="Payment",
        account_scope=TEST_ACCOUNT_SCOPE,
    )


@pytest.mark.parametrize("value", [v for v in MALFORMED if isinstance(v, str)], ids=repr)
def test_a_payment_intent_never_holds_a_malformed_phone(value: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        _intent(value)
    # The submitted value is never echoed.
    if value.strip():
        assert value.strip() not in str(exc_info.value)


@pytest.mark.parametrize("value", CANONICAL)
def test_a_canonical_phone_is_kept_exactly_and_hashed_unchanged(value: str) -> None:
    intent = _intent(value)

    payload = intent.canonical_payload()
    assert payload["phone_number"] == value
    assert intent.payload_hash() == canonical_payload_hash(payload)


def test_a_stored_payload_with_a_malformed_phone_resolves_to_nothing() -> None:
    """Preparation and submission read the intent back through the same validation."""

    payload = _intent("254712345678").canonical_payload()
    assert _resolve_intent(payload) == _intent("254712345678")

    for value in ("0712345678", "+254712345678", "254 712 345 678"):
        assert _resolve_intent({**payload, "phone_number": value}) is None
