"""Tests for the contained legacy payment service (E3.3b).

Until E3.3b, ``PaymentService.initiate_stk_push`` called the provider directly at or below
``MAX_STK_AMOUNT``, replayed existing transactions by idempotency key, and created
in-memory approvals above the limit that ``execute_approved_payment`` later executed.
Those tests are replaced here by their containment counterparts: every request is
refused, nothing reaches a provider, no transaction or approval is created, and no
idempotency key or in-memory approval can trigger a submission.

Repository and provider adapter tests that never depended on ``PaymentService`` are kept.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.approvals.repository import InMemoryApprovalRepository
from app.approvals.service import ApprovalService
from app.daraja.client import StkPushResponse, TransactionStatusResponse
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from app.services.payment_service import PAYMENT_INITIATION_UNAVAILABLE_STATUS, PaymentService
from app.storage.repositories import InMemoryTransactionRepository
from tests.identity_fixtures import verified_human

MAX_STK_AMOUNT = 10_000
HIGH_RISK_THRESHOLD = 50_000


class ForbiddenDarajaClient:
    """Daraja client that fails the test on any STK push (provider submission)."""

    def __init__(self) -> None:
        self.stk_push_calls = 0

    def integration_account_scope(self) -> None:
        return None

    def initiate_stk_push(
        self,
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        *,
        account_scope: object = None,
    ) -> StkPushResponse:
        self.stk_push_calls += 1
        raise AssertionError("unexpected provider submission")

    def check_transaction_status(self, checkout_request_id: str) -> TransactionStatusResponse:
        raise AssertionError("unexpected provider status query")


@pytest.fixture
def forbid_provider(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail on any provider submission anywhere in the process; record attempts."""

    calls: list[str] = []

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("initiate_payment")
        raise AssertionError("unexpected provider submission")

    monkeypatch.setattr(DarajaPaymentProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(AirtelMoneyMockProvider, "initiate_payment", forbidden)
    return calls


def _initiate(service: PaymentService, **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "phone_number": "254700000000",
        "amount": 1_000,
        "account_reference": "INV-001",
        "description": "Invoice payment",
        "idempotency_key": None,
        "request_origin": "mcp_agent",
    }
    values.update(overrides)
    return service.initiate_stk_push(**values)


def _assert_refused(response: Any) -> None:
    assert response.status == PAYMENT_INITIATION_UNAVAILABLE_STATUS
    assert response.allowed is False
    assert response.requires_approval is True
    assert response.approval_id is None
    assert response.transaction_id is None
    assert response.checkout_request_id is None
    assert response.merchant_request_id is None


# --- Replaces: successful/approval/blocked/failed initiation and threshold tests --------


@pytest.mark.parametrize(
    "amount",
    [
        1,
        MAX_STK_AMOUNT - 1,
        MAX_STK_AMOUNT,
        MAX_STK_AMOUNT + 1,
        HIGH_RISK_THRESHOLD + 1,
        None,
        0,
        -5,
    ],
    ids=["one", "below-limit", "at-limit", "above-limit", "high-risk", "none", "zero", "neg"],
)
@pytest.mark.parametrize("idempotency_key", [None, "client-key-1"], ids=["derived", "keyed"])
def test_initiation_is_refused_at_every_amount_without_reaching_a_provider(
    forbid_provider: list[str], amount: int | None, idempotency_key: str | None
) -> None:
    service = PaymentService()

    response = _initiate(service, amount=amount, idempotency_key=idempotency_key)

    _assert_refused(response)
    assert forbid_provider == []


def test_missing_phone_number_is_refused_without_reaching_a_provider(
    forbid_provider: list[str],
) -> None:
    _assert_refused(_initiate(PaymentService(), phone_number=None))
    assert forbid_provider == []


# --- Replaces: idempotency replay and duplicate-request tests ---------------------------


def test_duplicate_and_concurrent_requests_never_submit(forbid_provider: list[str]) -> None:
    import threading

    service = PaymentService()
    results: list[Any] = []
    barrier = threading.Barrier(8)

    def run() -> None:
        barrier.wait()
        results.append(_initiate(service, idempotency_key="same-key"))

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 8
    for response in results:
        _assert_refused(response)
    assert forbid_provider == []


def test_existing_transaction_for_a_key_is_never_replayed_into_a_submission(
    forbid_provider: list[str],
) -> None:
    repository = InMemoryTransactionRepository()
    repository.save_pending_transaction(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-001",
        description="Invoice payment",
        checkout_request_id="ws_CO_EXISTING",
        merchant_request_id="merchant_existing",
        idempotency_key="replayed-key",
    )

    response = _initiate(PaymentService(), idempotency_key="replayed-key")

    # The legacy service used to return (and could resubmit) the stored transaction.
    _assert_refused(response)
    assert response.idempotency_key is None
    assert len(repository.list_transactions()) == 1
    assert forbid_provider == []


# --- Replaces: approval execution tests (execute_approved_payment) ----------------------


def test_service_exposes_no_approval_execution_path() -> None:
    service = PaymentService()

    for retired in (
        "execute_approved_payment",
        "_execute_approved_payment_locked",
        "_execute_approved_stk_push",
        "_execute_stk_push",
    ):
        assert not hasattr(service, retired), retired
    assert vars(service) == {}


def test_in_memory_approval_reaching_quorum_never_submits(forbid_provider: list[str]) -> None:
    approval_service = ApprovalService(
        approval_repository=InMemoryApprovalRepository(),
        high_risk_amount_threshold=HIGH_RISK_THRESHOLD,
        high_risk_required_reviewers=2,
    )
    approval = approval_service.create_approval_request(
        action="initiate_stk_push",
        payload={
            "phone_number": "254700000000",
            "amount": HIGH_RISK_THRESHOLD + 1,
            "account_reference": "INV-HIGH",
            "description": "High-risk payment",
            "idempotency_key": "high-risk-key",
        },
        reason="Legacy in-memory approval",
        request_origin="mcp_agent",
    )

    first = approval_service.approve_request(
        approval.approval_id, reviewer=verified_human("reviewer-1")
    )
    second = approval_service.approve_request(
        approval.approval_id, reviewer=verified_human("reviewer-2")
    )

    assert (first.status, second.status) == ("partially_approved", "approved")
    # In-memory approval state is never an input to any provider submission.
    assert forbid_provider == []


def test_initiation_creates_no_in_memory_or_durable_approval(forbid_provider: list[str]) -> None:
    approval_repository = InMemoryApprovalRepository()
    ApprovalService(approval_repository=approval_repository)

    _assert_refused(_initiate(PaymentService(), amount=MAX_STK_AMOUNT + 1))

    assert approval_repository.list_pending() == []
    assert forbid_provider == []


# --- Kept: repository and provider adapter behavior (independent of PaymentService) -----


def test_repository_finds_transaction_by_idempotency_key() -> None:
    repository = InMemoryTransactionRepository()
    transaction = repository.save_pending_transaction(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-010",
        description="Invoice payment",
        checkout_request_id="ws_CO_010",
        merchant_request_id="merchant_010",
        idempotency_key="lookup-key",
    )

    found = repository.find_by_idempotency_key("lookup-key")

    assert found is not None
    assert found.transaction_id == transaction.transaction_id


def test_in_memory_repository_defaults_provider_fields() -> None:
    repository = InMemoryTransactionRepository()

    transaction = repository.save_pending_transaction(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-DEFAULT",
        description="Invoice payment",
        checkout_request_id="ws_CO_DEFAULT",
        merchant_request_id="merchant_default",
    )

    assert transaction.provider == "daraja"
    assert transaction.rail == "mpesa"
    assert transaction.provider_transaction_id is None
    assert transaction.provider_reference is None


def test_airtel_mock_provider_reports_its_provider_and_rail() -> None:
    response = AirtelMoneyMockProvider().initiate_payment(
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-AIRTEL-001",
        description="Invoice payment",
    )

    assert (response.provider, response.rail) == ("airtel", "airtel_money")
    assert response.provider_transaction_id == response.checkout_request_id
    assert response.provider_reference == response.merchant_request_id


def test_forbidden_client_fails_on_submission() -> None:
    client = ForbiddenDarajaClient()

    with pytest.raises(AssertionError):
        DarajaPaymentProvider(client).initiate_payment(
            phone_number="254700000000",
            amount=1,
            account_reference="INV",
            description="Guard self-check",
        )
    assert client.stk_push_calls == 1
