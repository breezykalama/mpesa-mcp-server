"""Synthetic integration-account scopes for test doubles (E3.6b.3a).

The identifiers are synthetic and never name a real merchant account.
"""

from __future__ import annotations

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
