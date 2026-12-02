"""MCP server setup."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from mcp.server.fastmcp import FastMCP

from app.bootstrap.container import AppContainer, create_app_container
from app.config import get_settings
from app.logging.config import configure_logging
from app.mcp.tools import (
    check_payment_status_tool,
    check_transaction_status_tool,
    generate_receipt_tool,
    get_failed_transactions_tool,
    get_today_summary_tool,
    initiate_payment_tool,
    initiate_stk_push_tool,
    run_reconciliation_tool,
)
from app.policy.tool_policy import AGENT_FORBIDDEN_TOOLS
from app.startup import enforce_startup_safety

MCP_SERVER_NAME = "mpesa-mcp-server"
REGISTERED_TOOL_NAMES = (
    "initiate_stk_push",
    "initiate_payment",
    "check_transaction_status",
    "check_payment_status",
    "generate_receipt",
    "get_today_summary",
    "get_failed_transactions",
    "run_reconciliation",
)

ToolHandler = Callable[..., dict[str, Any]]
McpDependencies = AppContainer
logger = logging.getLogger(__name__)


def create_mcp_dependencies(max_stk_amount: int = 10_000) -> McpDependencies:
    """Create mock-backed dependencies for the MCP server."""

    container = create_app_container()
    if container.settings.max_stk_amount == max_stk_amount:
        return container

    return AppContainer.mock(
        settings=container.settings.model_copy(update={"max_stk_amount": max_stk_amount})
    )


def create_tool_handlers(container: AppContainer) -> dict[str, ToolHandler]:
    """Create MCP tool handlers that delegate to the existing tool wrappers."""

    def initiate_stk_push(
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        # Fails closed: MCP payment initiation is unavailable (E3.3b). No payment
        # service, admission workflow or provider is reachable from this tool.
        response = initiate_stk_push_tool(
            {
                "phone_number": phone_number,
                "amount": amount,
                "account_reference": account_reference,
                "description": description,
                "idempotency_key": idempotency_key,
            },
            rate_limiter=container.rate_limiter,
            rate_limit_enabled=container.settings.rate_limit_enabled,
            rate_limit_window_seconds=container.settings.rate_limit_window_seconds,
            rate_limit_max_requests=container.settings.rate_limit_max_stk_push,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def check_transaction_status(checkout_request_id: str) -> dict[str, Any]:
        """Check a payment by STK Push CheckoutRequestID.

        For M-Pesa (Daraja) no provider request is sent: a CheckoutRequestID is not a
        supported Transaction Status identifier, so the status is `unsupported_reference`
        and the payment outcome is unknown. This is not a payment failure, completion or
        settlement, and it does not authorize any retry or resubmission.
        """
        response = check_transaction_status_tool(
            {"checkout_request_id": checkout_request_id},
            container.transaction_service,
            rate_limiter=container.rate_limiter,
            rate_limit_enabled=container.settings.rate_limit_enabled,
            rate_limit_window_seconds=container.settings.rate_limit_window_seconds,
            rate_limit_max_requests=container.settings.rate_limit_max_status_checks,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def initiate_payment(
        phone_number: str,
        amount: int,
        account_reference: str,
        description: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        # Fails closed: MCP payment initiation is unavailable (E3.3b). No payment
        # service, admission workflow or provider is reachable from this tool.
        response = initiate_payment_tool(
            {
                "phone_number": phone_number,
                "amount": amount,
                "account_reference": account_reference,
                "description": description,
                "idempotency_key": idempotency_key,
            },
            rate_limiter=container.rate_limiter,
            rate_limit_enabled=container.settings.rate_limit_enabled,
            rate_limit_window_seconds=container.settings.rate_limit_window_seconds,
            rate_limit_max_requests=container.settings.rate_limit_max_stk_push,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def check_payment_status(provider_transaction_id: str) -> dict[str, Any]:
        """Check a payment by provider reference.

        For M-Pesa (Daraja) this is currently unavailable for every reference: no
        provider request is sent. A stored CheckoutRequestID gives `unsupported_reference`;
        any other value, including a receipt-shaped one, gives `unverified_reference`,
        because it is not a verified provider transaction identifier. Either way the
        payment outcome is unknown: not a payment failure, completion or settlement, and
        no retry or resubmission is authorized.
        """
        response = check_payment_status_tool(
            {"provider_transaction_id": provider_transaction_id},
            container.transaction_service,
            rate_limiter=container.rate_limiter,
            rate_limit_enabled=container.settings.rate_limit_enabled,
            rate_limit_window_seconds=container.settings.rate_limit_window_seconds,
            rate_limit_max_requests=container.settings.rate_limit_max_status_checks,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def generate_receipt(checkout_request_id: str) -> dict[str, Any]:
        response = generate_receipt_tool(
            {"checkout_request_id": checkout_request_id},
            container.receipt_service,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def get_today_summary() -> dict[str, Any]:
        response = get_today_summary_tool(
            {},
            container.analytics_service,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def get_failed_transactions() -> dict[str, Any]:
        response = get_failed_transactions_tool(
            {},
            container.analytics_service,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    def run_reconciliation() -> dict[str, Any]:
        response = run_reconciliation_tool(
            {},
            container.reconciliation_service,
            tool_policy=container.tool_policy,
        )
        return response.model_dump(mode="json")

    return {
        "initiate_stk_push": initiate_stk_push,
        "initiate_payment": initiate_payment,
        "check_transaction_status": check_transaction_status,
        "check_payment_status": check_payment_status,
        "generate_receipt": generate_receipt,
        "get_today_summary": get_today_summary,
        "get_failed_transactions": get_failed_transactions,
        "run_reconciliation": run_reconciliation,
    }


def create_mcp_server(container: AppContainer | None = None) -> FastMCP:
    """Create the M-Pesa MCP server and register tools.

    Without an injected container, the server is built from the environment. That is
    the serving path used by ``run()``, so the startup safety gate runs first and the
    container (including any payment provider) is only built for a safe configuration.
    """

    if container is None:
        enforce_startup_safety(get_settings())
        resolved_container = create_app_container()
    else:
        resolved_container = container
    configure_logging(
        log_level=resolved_container.settings.log_level,
        log_format=resolved_container.settings.log_format,
    )
    logger.info(
        "MCP server created.",
        extra={"event_type": "mcp_server_created"},
    )
    server = FastMCP(MCP_SERVER_NAME)

    handlers = create_tool_handlers(resolved_container)
    forbidden_tools = AGENT_FORBIDDEN_TOOLS.intersection(handlers)
    if forbidden_tools:
        raise RuntimeError(
            "Approval decision tools must never be exposed to MCP agents: "
            + ", ".join(sorted(forbidden_tools))
        )

    for tool_name, handler in handlers.items():
        server.tool(name=tool_name)(handler)

    return server


def list_registered_tool_names(server: FastMCP) -> tuple[str, ...]:
    """Return tool names registered on a FastMCP server."""

    tool_manager = server._tool_manager
    tools = tool_manager._tools
    return tuple(tools.keys())


def run() -> None:
    """Run the MCP server."""

    server = create_mcp_server()
    logger.info(
        "MCP server starting.",
        extra={"event_type": "mcp_server_starting"},
    )
    server.run()
