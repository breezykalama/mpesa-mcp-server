"""Tests for MCP tool rate limiting.

Since E3.3b the payment tool fails closed (``payment_initiation_unavailable``) and reaches
no payment service, so these tests check that rate limiting still runs first and that
nothing beyond the tool is ever called.
"""

from __future__ import annotations

from app.infrastructure.health import InfrastructureUnavailableError
from app.mcp.tools import (
    PAYMENT_INITIATION_UNAVAILABLE_STATUS,
    check_transaction_status_tool,
    initiate_stk_push_tool,
)
from app.rate_limit.limiter import InMemoryRateLimiter, RateLimitDecision
from app.services.transaction_service import TransactionStatusServiceResponse


class FailingRateLimiter:
    """Rate limiter that simulates infrastructure failure."""

    def allow(
        self,
        *,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> RateLimitDecision:
        raise InfrastructureUnavailableError("Redis unavailable.")


class CountingTransactionService:
    """Transaction service test double that counts calls."""

    def __init__(self) -> None:
        self.calls = 0

    def check_transaction_status(
        self,
        checkout_request_id: str,
    ) -> TransactionStatusServiceResponse:
        self.calls += 1
        return TransactionStatusServiceResponse(
            status="completed",
            allowed=True,
            reason="Status checked.",
            checkout_request_id=checkout_request_id,
        )


def test_stk_push_is_allowed_within_limit() -> None:
    limiter = InMemoryRateLimiter()

    response = initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )

    assert response.status == PAYMENT_INITIATION_UNAVAILABLE_STATUS


def test_rate_limiter_unavailable_rejects_payment_safely() -> None:

    response = initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=FailingRateLimiter(),
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )

    assert response.status == "infrastructure_unavailable"
    assert response.allowed is False


def test_stk_push_is_blocked_after_limit() -> None:
    limiter = InMemoryRateLimiter()

    initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )
    response = initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )

    assert response.status == "rate_limited"
    assert response.allowed is False
    assert response.reason == "Rate limit exceeded"


def test_status_check_is_blocked_after_limit() -> None:
    service = CountingTransactionService()
    limiter = InMemoryRateLimiter()

    check_transaction_status_tool(
        {"checkout_request_id": "ws_CO_123"},
        service,
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )
    response = check_transaction_status_tool(
        {"checkout_request_id": "ws_CO_123"},
        service,
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )

    assert response.status == "rate_limited"
    assert response.allowed is False
    assert service.calls == 1


def test_rate_limiting_can_be_disabled() -> None:
    limiter = InMemoryRateLimiter()

    first = initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=False,
        rate_limit_max_requests=1,
    )
    second = initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=False,
        rate_limit_max_requests=1,
    )

    assert first.status == PAYMENT_INITIATION_UNAVAILABLE_STATUS
    assert second.status == PAYMENT_INITIATION_UNAVAILABLE_STATUS


def test_mcp_tool_returns_rate_limited_cleanly() -> None:
    limiter = InMemoryRateLimiter()

    initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )
    response = initiate_stk_push_tool(
        stk_payload(),
        rate_limiter=limiter,
        rate_limit_enabled=True,
        rate_limit_max_requests=1,
    )

    assert response.model_dump(exclude={"data"}) == {
        "status": "rate_limited",
        "allowed": False,
        "reason": "Rate limit exceeded",
        "requires_approval": False,
        "errors": [],
    }
    assert response.data["limit"] == 1


def stk_payload() -> dict[str, object]:
    return {
        "phone_number": "254700000000",
        "amount": 1_000,
        "account_reference": "INV-001",
        "description": "Invoice payment",
    }
