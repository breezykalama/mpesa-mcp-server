"""Inventory of every code path that can reach payment-provider submission (E3.3a).

Payment submission happens only in ``PaymentProviderProtocol.initiate_payment``, which
``DarajaPaymentProvider`` turns into ``DarajaClientProtocol.initiate_stk_push``. This
test pins every call site that can reach it, and every HTTP route that depends on the
legacy ``PaymentService``. Adding, removing or moving a provider-reaching path fails
the test, so the E3.3b cutover cannot overlook one. Update ``EXPECTED_CALL_SITES`` only
together with a deliberate review of the new path.

Current legacy paths (to be replaced by governed admission, preparation and controlled
submission in E3.3b):

* MCP ``initiate_stk_push`` / ``initiate_payment`` -> ``PaymentService.initiate_stk_push``.
  At or below ``MAX_STK_AMOUNT`` this calls the provider directly with no approval.
* ``POST /approvals/{approval_id}/approve`` -> ``PaymentService.execute_approved_payment``,
  which calls the provider once the in-memory approval reaches quorum.

The isolated governed path is ``PaymentSubmissionService._call_provider`` (E3.2), which
no route, tool or container field reaches.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.approvals.routes import get_payment_service
from app.main import app
from app.mcp.server import create_tool_handlers
from app.policy.tool_policy import AGENT_FORBIDDEN_TOOLS, CURRENT_MCP_TOOLS

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("app", "scripts")
PROVIDER_REACHING_CALLS = frozenset(
    {
        # The provider submission method and its Daraja implementation.
        "initiate_payment",
        "initiate_stk_push",
        # Legacy PaymentService paths into it.
        "execute_approved_payment",
        "_execute_stk_push",
        "_execute_approved_stk_push",
        # MCP tool wrappers delegating to PaymentService.initiate_stk_push.
        "initiate_stk_push_tool",
        "initiate_payment_tool",
    }
)

EXPECTED_CALL_SITES = frozenset(
    {
        # Provider adapter -> Daraja client (the actual STK Push request).
        (
            "app/payments/providers.py",
            "DarajaPaymentProvider.initiate_payment",
            "initiate_stk_push",
        ),
        # Legacy PaymentService: the only live caller of the provider.
        ("app/services/payment_service.py", "PaymentService._execute_stk_push", "initiate_payment"),
        (
            "app/services/payment_service.py",
            "PaymentService.initiate_stk_push",
            "_execute_stk_push",
        ),
        (
            "app/services/payment_service.py",
            "PaymentService._execute_approved_stk_push",
            "_execute_stk_push",
        ),
        (
            "app/services/payment_service.py",
            "PaymentService._execute_approved_payment_locked",
            "_execute_approved_stk_push",
        ),
        # HTTP: in-memory approval decision that executes the payment.
        ("app/approvals/routes.py", "approve_payment_request", "execute_approved_payment"),
        # MCP tools.
        ("app/mcp/tools.py", "initiate_stk_push_tool", "initiate_stk_push"),
        ("app/mcp/tools.py", "initiate_payment_tool", "initiate_stk_push"),
        ("app/mcp/server.py", "create_tool_handlers.initiate_stk_push", "initiate_stk_push_tool"),
        ("app/mcp/server.py", "create_tool_handlers.initiate_payment", "initiate_payment_tool"),
        # E3.2 governed submission (isolated; unreachable from routes, tools or wiring).
        (
            "app/payments/payment_submission.py",
            "PaymentSubmissionService._call_provider",
            "initiate_payment",
        ),
        # Mock-mode smoke demo script (in-memory container, mock Daraja client).
        ("scripts/smoke_mcp_tools.py", "run_legacy_mpesa_flow", "initiate_stk_push_tool"),
        ("scripts/smoke_mcp_tools.py", "run_generic_payment_flow", "initiate_payment_tool"),
    }
)


class _CallSites(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.scope: list[str] = []
        self.found: set[tuple[str, str, str]] = set()

    def _scoped(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_ClassDef = _scoped  # noqa: N815 - ast.NodeVisitor protocol
    visit_FunctionDef = _scoped  # noqa: N815
    visit_AsyncFunctionDef = _scoped  # noqa: N815

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802 - ast.NodeVisitor protocol
        name = None
        if isinstance(node.func, ast.Attribute):
            name = node.func.attr
        elif isinstance(node.func, ast.Name):
            name = node.func.id
        if name in PROVIDER_REACHING_CALLS:
            self.found.add((self.path, ".".join(self.scope), name))
        self.generic_visit(node)


def _call_sites() -> set[tuple[str, str, str]]:
    found: set[tuple[str, str, str]] = set()
    for directory in SCANNED:
        for path in sorted((REPOSITORY_ROOT / directory).rglob("*.py")):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            visitor = _CallSites(relative)
            visitor.visit(ast.parse(path.read_text(encoding="utf-8")))
            found |= visitor.found
    return found


def test_every_provider_reaching_call_site_is_inventoried() -> None:
    found = _call_sites()

    assert found - EXPECTED_CALL_SITES == set(), "new provider-reaching path; review it"
    assert EXPECTED_CALL_SITES - found == set(), "inventoried path moved or was removed"


def _depends_on(dependant: object, target: object) -> bool:
    for dependency in getattr(dependant, "dependencies", ()):
        if dependency.call is target or _depends_on(dependency, target):
            return True
    return False


def test_only_the_legacy_approval_route_reaches_the_payment_service() -> None:
    reaching = {
        (method, getattr(route, "path", ""))
        for route in app.routes
        if _depends_on(getattr(route, "dependant", None), get_payment_service)
        for method in getattr(route, "methods", ()) or ()
    }

    assert reaching == {("POST", "/approvals/{approval_id}/approve")}


def test_only_the_two_payment_tools_reach_the_payment_service() -> None:
    payment_tools = {"initiate_stk_push", "initiate_payment"}

    assert payment_tools <= CURRENT_MCP_TOOLS
    assert payment_tools.isdisjoint(AGENT_FORBIDDEN_TOOLS)
    assert payment_tools <= set(create_tool_handlers.__code__.co_varnames)
