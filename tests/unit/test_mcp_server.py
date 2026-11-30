"""Tests for MCP server setup."""

from __future__ import annotations

from typing import Any

from app.bootstrap.container import AppContainer
from app.mcp.schemas import McpToolResponse
from app.mcp.server import (
    REGISTERED_TOOL_NAMES,
    create_mcp_server,
    create_tool_handlers,
    list_registered_tool_names,
)
from pytest import MonkeyPatch


def test_server_can_be_created() -> None:
    server = create_mcp_server(container=AppContainer.mock())

    assert server is not None


def test_expected_tools_are_registered() -> None:
    server = create_mcp_server(container=AppContainer.mock())

    assert set(list_registered_tool_names(server)) == set(REGISTERED_TOOL_NAMES)


def test_registered_handler_delegates_to_stk_push_wrapper(monkeypatch: MonkeyPatch) -> None:
    dependencies = AppContainer.mock()
    calls: list[dict[str, Any]] = []

    def fake_initiate_stk_push_tool(
        input_data: dict[str, Any],
        *args: object,
        **kwargs: object,
    ) -> McpToolResponse:
        calls.append(
            {
                "input_data": input_data,
                "args": args,
                "kwargs": kwargs,
            }
        )
        return McpToolResponse(status="ok", allowed=True, reason="delegated")

    monkeypatch.setattr(
        "app.mcp.server.initiate_stk_push_tool",
        fake_initiate_stk_push_tool,
    )

    handlers = create_tool_handlers(dependencies)
    response = handlers["initiate_stk_push"](
        phone_number="254700000000",
        amount=1_000,
        account_reference="INV-001",
        description="Invoice payment",
    )

    assert response["status"] == "ok"
    assert calls[0]["input_data"]["phone_number"] == "254700000000"
    # E3.3b: no payment service (or other executing dependency) is handed to the tool.
    assert calls[0]["args"] == ()
    assert dependencies.payment_service not in calls[0]["kwargs"].values()
    assert calls[0]["kwargs"]["rate_limiter"] is dependencies.rate_limiter


def test_registered_handler_delegates_to_today_summary_wrapper(monkeypatch: MonkeyPatch) -> None:
    dependencies = AppContainer.mock()
    calls: list[object] = []

    def fake_get_today_summary_tool(
        input_data: dict[str, Any],
        analytics_service: object,
        **kwargs: object,
    ) -> McpToolResponse:
        calls.append({"analytics_service": analytics_service, "kwargs": kwargs})
        return McpToolResponse(
            status="ok",
            allowed=True,
            reason="delegated",
            data={"summary": {"total_revenue": 0}},
        )

    monkeypatch.setattr(
        "app.mcp.server.get_today_summary_tool",
        fake_get_today_summary_tool,
    )

    handlers = create_tool_handlers(dependencies)
    response = handlers["get_today_summary"]()

    assert response["data"]["summary"]["total_revenue"] == 0
    assert calls == [
        {
            "analytics_service": dependencies.analytics_service,
            "kwargs": {"tool_policy": dependencies.tool_policy},
        }
    ]
