"""Tests for MCP tool wrappers.

Since E3.3b both MCP payment tools fail closed with ``payment_initiation_unavailable``:
MCP callers have no authenticated requester identity, so durable admission cannot keep
their intent keys apart, and the tools reach no payment service, admission workflow or
provider. The former delegation tests are replaced by their containment counterparts;
input validation and tool-policy tests are unchanged in substance.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.bootstrap.container import AppContainer
from app.config import Settings
from app.daraja.client import MockDarajaClient
from app.mcp.tools import (
    MCP_PAYMENT_INITIATION_UNAVAILABLE_REASON,
    PAYMENT_INITIATION_UNAVAILABLE_STATUS,
    initiate_payment_tool,
    initiate_stk_push_tool,
)
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from app.policy.tool_policy import ToolPolicyEngine
from app.services.payment_service import PaymentService

TOOLS = {"initiate_stk_push": initiate_stk_push_tool, "initiate_payment": initiate_payment_tool}


@pytest.fixture(autouse=True)
def forbid_provider_and_service(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail on any provider submission or legacy service call during these tests."""

    calls: list[str] = []

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        calls.append("called")
        raise AssertionError("unexpected payment submission or service call")

    monkeypatch.setattr(DarajaPaymentProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(AirtelMoneyMockProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(MockDarajaClient, "initiate_stk_push", forbidden)
    monkeypatch.setattr(PaymentService, "initiate_stk_push", forbidden)
    return calls


def _input(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "phone_number": "254700000000",
        "amount": 1_000,
        "account_reference": "INV-001",
        "description": "Invoice payment",
    }
    values.update(overrides)
    return values


def _assert_unavailable(response: Any) -> None:
    assert response.status == PAYMENT_INITIATION_UNAVAILABLE_STATUS
    assert response.allowed is False
    assert response.requires_approval is True
    assert response.reason == MCP_PAYMENT_INITIATION_UNAVAILABLE_REASON
    assert response.data == {}
    assert response.errors == []


# --- Replaces: successful, approval-required and delegation tests ------------------------


@pytest.mark.parametrize("tool", list(TOOLS))
@pytest.mark.parametrize(
    "amount", [1, 9_999, 10_000, 10_001, 50_001], ids=["1", "below", "at", "above", "high"]
)
@pytest.mark.parametrize("idempotency_key", [None, "mcp-key"], ids=["no-key", "key"])
def test_payment_tools_fail_closed_at_every_amount(
    tool: str, amount: int, idempotency_key: str | None, forbid_provider_and_service: list[str]
) -> None:
    container = AppContainer.mock()

    response = TOOLS[tool](_input(amount=amount, idempotency_key=idempotency_key))

    _assert_unavailable(response)
    assert forbid_provider_and_service == []
    assert container.transaction_repository.list_transactions() == []


@pytest.mark.parametrize("tool", list(TOOLS))
def test_repeated_and_replayed_requests_never_submit(
    tool: str, forbid_provider_and_service: list[str]
) -> None:
    responses = [TOOLS[tool](_input(idempotency_key="replayed-key")) for _ in range(3)]

    for response in responses:
        _assert_unavailable(response)
    assert forbid_provider_and_service == []


@pytest.mark.parametrize(
    "payment_provider", ["daraja", "airtel_mock"], ids=["daraja", "airtel-mock"]
)
def test_generic_payment_tool_fails_closed_for_every_provider(
    payment_provider: str, forbid_provider_and_service: list[str]
) -> None:
    container = AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://user:pass@localhost:5432/test",
            payment_provider=payment_provider,
        )
    )

    response = initiate_payment_tool(_input(account_reference="INV-GENERIC-001"))

    _assert_unavailable(response)
    assert container.transaction_repository.list_transactions() == []
    assert forbid_provider_and_service == []


def test_tools_accept_no_payment_service_argument() -> None:
    for tool in TOOLS.values():
        with pytest.raises(TypeError):
            tool(_input(), AppContainer.mock().payment_service)  # type: ignore[misc, arg-type]


# --- Kept: input validation and tool policy run before the refusal ---------------------


@pytest.mark.parametrize("tool", list(TOOLS))
def test_invalid_input_handled_cleanly(tool: str) -> None:
    response = TOOLS[tool](
        {"amount": 1_000, "account_reference": "INV-003", "description": "Invoice payment"}
    )

    assert response.status == "invalid_input"
    assert response.allowed is False
    assert response.errors != []


def test_blocked_tool_denied_by_policy() -> None:
    policy = ToolPolicyEngine(blocked_tools={"initiate_stk_push"})

    response = initiate_stk_push_tool(_input(account_reference="INV-005"), tool_policy=policy)

    assert response.status == "blocked"
    assert response.allowed is False
    assert response.reason == "Tool disabled by policy"


def test_approval_required_tool_returns_policy_approval_required() -> None:
    policy = ToolPolicyEngine(approval_required_tools={"initiate_stk_push"})

    response = initiate_stk_push_tool(_input(account_reference="INV-006"), tool_policy=policy)

    assert response.status == "approval_required"
    assert response.allowed is False
    assert response.requires_approval is True
    assert response.reason == "Tool requires approval by policy"
