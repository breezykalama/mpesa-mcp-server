"""Payment provider abstractions and adapters."""

from __future__ import annotations

from typing import Protocol
from uuid import uuid4

from pydantic import BaseModel

from app.daraja.client import TRANSACTION_STATUS_REFUSED_STATUSES, DarajaClientProtocol
from app.payments.account_scope import AccountScopeMismatchError, IntegrationAccountScope


class PaymentInitiationResponse(BaseModel):
    """Generic payment initiation response."""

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


class PaymentStatusResponse(BaseModel):
    """Generic payment status response.

    ``checkout_request_id`` is ``None`` when the provider refused a reference whose kind
    is not a proven CheckoutRequestID (issue #45).
    """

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


class PaymentProviderProtocol(Protocol):
    """Generic payment provider interface."""

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """The exact, immutable provider account this adapter sends payments through.

        ``None`` when the adapter cannot attribute its requests to an account; governed
        dispatch then refuses to reserve. Must never contact the provider.
        """

    def initiate_payment(
        self,
        *,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        account_scope: IntegrationAccountScope | None = None,
    ) -> PaymentInitiationResponse:
        """Initiate a payment request.

        With ``account_scope`` (governed dispatch), the adapter raises
        ``AccountScopeMismatchError`` before any provider contact unless the request
        would be sent through exactly that account.
        """

    def check_transaction_status(self, transaction_reference: str) -> PaymentStatusResponse:
        """Check payment status by provider transaction reference."""


class DarajaPaymentProvider:
    """Payment provider adapter backed by an existing Daraja client."""

    def __init__(self, daraja_client: DarajaClientProtocol) -> None:
        self._daraja_client = daraja_client

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """The Daraja client's frozen account scope; ``None`` unless it is genuine."""

        report = getattr(self._daraja_client, "integration_account_scope", None)
        scope = report() if callable(report) else None
        return scope if isinstance(scope, IntegrationAccountScope) else None

    def initiate_payment(
        self,
        *,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        account_scope: IntegrationAccountScope | None = None,
    ) -> PaymentInitiationResponse:
        """Initiate payment through Daraja STK Push.

        A scoped request is checked here against the client's reported scope and again
        by the client against the request it builds; nothing is sent on a mismatch.
        """

        if account_scope is None:
            response = self._daraja_client.initiate_stk_push(
                phone_number=phone_number,
                amount=amount,
                account_reference=account_reference,
                description=description,
            )
        else:
            own = self.integration_account_scope()
            if (
                own is None
                or not isinstance(account_scope, IntegrationAccountScope)
                or account_scope != own
            ):
                raise AccountScopeMismatchError()
            response = self._daraja_client.initiate_stk_push(
                phone_number=phone_number,
                amount=amount,
                account_reference=account_reference,
                description=description,
                account_scope=account_scope,
            )
        return PaymentInitiationResponse(
            provider="daraja",
            rail="mpesa",
            checkout_request_id=response.checkout_request_id,
            merchant_request_id=response.merchant_request_id,
            provider_transaction_id=response.checkout_request_id,
            provider_reference=response.merchant_request_id,
            response_code=response.response_code,
            response_description=response.response_description,
            status=response.status,
            error_category=response.error_category,
            raw_response=response.raw_response,
        )

    def check_transaction_status(self, transaction_reference: str) -> PaymentStatusResponse:
        """Check transaction status through Daraja.

        The reference is passed through untouched. The Daraja clients currently refuse
        every reference (issue #45); a refused reference is never echoed back as a
        ``provider_transaction_id`` or ``provider_reference``, since it is not an
        authenticated provider identity.
        """

        response = self._daraja_client.check_transaction_status(transaction_reference)
        if response.status in TRANSACTION_STATUS_REFUSED_STATUSES:
            return PaymentStatusResponse(
                provider="daraja",
                rail="mpesa",
                checkout_request_id=response.checkout_request_id,
                result_code=response.result_code,
                result_description=response.result_description,
                status=response.status,
                error_category=response.error_category,
            )
        return PaymentStatusResponse(
            provider="daraja",
            rail="mpesa",
            checkout_request_id=response.checkout_request_id,
            provider_transaction_id=response.checkout_request_id,
            provider_reference=transaction_reference,
            result_code=response.result_code,
            result_description=response.result_description,
            status=response.status,
            error_category=response.error_category,
            raw_response=response.raw_response,
        )


class AirtelMoneyMockProvider:
    """Mock Airtel Money provider proving the multi-rail provider abstraction."""

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """The mock has no configured account, so it cannot be used for governed dispatch."""

        return None

    def initiate_payment(
        self,
        *,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        account_scope: IntegrationAccountScope | None = None,
    ) -> PaymentInitiationResponse:
        """Return a fake Airtel Money payment initiation response (never scoped)."""

        if account_scope is not None:
            raise AccountScopeMismatchError()

        provider_transaction_id = f"airtel_txn_{uuid4().hex}"
        provider_reference = f"airtel_ref_{uuid4().hex}"
        return PaymentInitiationResponse(
            provider="airtel",
            rail="airtel_money",
            checkout_request_id=provider_transaction_id,
            merchant_request_id=provider_reference,
            provider_transaction_id=provider_transaction_id,
            provider_reference=provider_reference,
            response_code="0",
            response_description="Airtel Money mock payment accepted for processing.",
        )

    def check_transaction_status(self, transaction_reference: str) -> PaymentStatusResponse:
        """Return a fake Airtel Money transaction status response."""

        return PaymentStatusResponse(
            provider="airtel",
            rail="airtel_money",
            checkout_request_id=transaction_reference,
            provider_transaction_id=transaction_reference,
            provider_reference=transaction_reference,
            result_code="0",
            result_description="Airtel Money mock status query accepted.",
            status="query_accepted",
        )


# TODO: Add real AirtelMoneyPaymentProvider when Airtel Money API credentials and flows are scoped.
# TODO: Add MTNMoMoPaymentProvider when MTN MoMo API credentials and flows are scoped.
# TODO: Add BankTransferProvider when bank rails and reconciliation requirements are scoped.
