"""Synthetic integration-account scopes for test doubles (E3.6b.3a).

The identifiers are synthetic and never name a real merchant account.
"""

from __future__ import annotations

from app.daraja.client import StkPushResponse, TransactionStatusResponse
from app.payments.account_scope import IntegrationAccountScope

TEST_ACCOUNT_SCOPE = IntegrationAccountScope(
    provider="daraja",
    rail="mpesa",
    environment="mock",
    integration_account="SYN-ACCOUNT-A",
    collection_account="SYN-ACCOUNT-A",
    transaction_type="CustomerPayBillOnline",
)
"""The account every fake Daraja client reports unless a test changes it."""

OTHER_ACCOUNT_SCOPE = IntegrationAccountScope(
    provider="daraja",
    rail="mpesa",
    environment="mock",
    integration_account="SYN-ACCOUNT-B",
    collection_account="SYN-ACCOUNT-B",
    transaction_type="CustomerPayBillOnline",
)
"""A different account under the same provider: the configuration-change case."""

SANDBOX_SCOPE = IntegrationAccountScope(
    provider="daraja",
    rail="mpesa",
    environment="sandbox",
    integration_account="174379",
    collection_account="174379",
    transaction_type="CustomerPayBillOnline",
)
"""The account of the sandbox test settings (``tests.unit.test_daraja_client``)."""


class ScopedDaraja:
    """A Daraja client double that only reports an account: it can never send anything.

    Admission reads the trusted adapter's account scope and never contacts the provider.
    """

    def __init__(self, scope: IntegrationAccountScope | None = TEST_ACCOUNT_SCOPE) -> None:
        self.scope = scope

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        return self.scope

    def initiate_stk_push(
        self,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        *,
        account_scope: IntegrationAccountScope | None = None,
    ) -> StkPushResponse:
        raise AssertionError("an account-reporting double never sends a payment")

    def check_transaction_status(self, checkout_request_id: str) -> TransactionStatusResponse:
        raise AssertionError("an account-reporting double never queries")
