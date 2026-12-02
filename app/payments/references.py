"""Typed provenance for provider references whose kind a caller can prove.

A bare string passed to ``check_transaction_status`` says nothing about what kind of
identifier it is. ``CheckoutRequestReference`` marks a value the caller *knows* is an
M-Pesa STK Push ``CheckoutRequestID``: the MCP ``check_transaction_status`` tool, whose
input is declared as one, and values read from a stored transaction's
``checkout_request_id`` column. It is a ``str`` subclass, so every provider that does not
care keeps treating it as an ordinary reference.

The Daraja clients refuse to send a marked value as a Transaction Status
``TransactionID`` (issue #42; see ``docs/transaction-status-contract.md``). An unmarked
value is not thereby a verified M-Pesa receipt: its kind is simply unknown.

This module imports nothing from the application, so any layer can use it.
"""

from __future__ import annotations


class CheckoutRequestReference(str):
    """A reference proven, by where it came from, to be an STK Push ``CheckoutRequestID``."""

    __slots__ = ()
