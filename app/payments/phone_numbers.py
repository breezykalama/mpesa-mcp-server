"""The M-Pesa STK Push phone number contract for governed payments (MVP activation E2).

Daraja STK Push sends the payment's phone number verbatim as both ``PartyA`` (the payer)
and ``PhoneNumber`` (the number that receives the PIN prompt); no adapter reformats it.
The repository documents one form for it: the 12-digit Kenyan international number
without a plus sign, ``2547XXXXXXXX`` or ``2541XXXXXXXX``.

Governed payments accept exactly that canonical form and convert nothing. A national
(``07…``), ``+254``, ``00254``, spaced, punctuated, non-ASCII-digit or other-country
number is refused, never rewritten. So the destination a human approves, the canonical
payload hash, replay and conflict comparison, and an eventual provider request all use
the one value the requester submitted.
"""

from __future__ import annotations

import re
from typing import Final

STK_PHONE_NUMBER_FORMAT: Final = "2547XXXXXXXX or 2541XXXXXXXX"
# ASCII digits only ([0-9], never \d), matched in full (no trailing newline).
_STK_PHONE_NUMBER: Final = re.compile(r"254[17][0-9]{8}")


def is_stk_phone_number(value: object) -> bool:
    """Whether ``value`` is a canonical M-Pesa STK Push phone number, exactly as given."""

    return isinstance(value, str) and _STK_PHONE_NUMBER.fullmatch(value) is not None


__all__ = ["STK_PHONE_NUMBER_FORMAT", "is_stk_phone_number"]
