"""Inventory of every code path that can reach payment-provider submission.

Payment submission happens only in ``PaymentProviderProtocol.initiate_payment``, which
``DarajaPaymentProvider`` turns into ``DarajaClientProtocol.initiate_stk_push``. This
test pins every call site that can reach it. Adding, removing or moving a
provider-reaching path fails the test, so a new path cannot appear unreviewed. Update
``EXPECTED_CALL_SITES`` only together with a deliberate review of the new path.

Before E3.3b (the E3.3a baseline) the legacy paths were:

* MCP ``initiate_stk_push`` / ``initiate_payment`` -> ``PaymentService.initiate_stk_push``,
  which called the provider directly at or below ``MAX_STK_AMOUNT`` with no approval;
* ``POST /approvals/{approval_id}/approve`` -> ``PaymentService.execute_approved_payment``,
  which called the provider once the in-memory approval reached quorum.

E3.3b removed both. What remains is the provider adapter itself and the isolated E3.2
governed submission (``PaymentSubmissionService._call_provider``), which no route, MCP
tool, container field or worker reaches.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from app.main import app
from app.mcp.server import create_tool_handlers
from app.payments.payment_submission import PaymentSubmissionService
from app.policy.tool_policy import AGENT_FORBIDDEN_TOOLS, CURRENT_MCP_TOOLS
from app.services.payment_service import PaymentService

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SCANNED = ("app", "scripts")
PROVIDER_REACHING_CALLS = frozenset(
    {
        # The provider submission method and its Daraja implementation.
        "initiate_payment",
        "initiate_stk_push",
        # Retired legacy PaymentService paths into it (must never reappear).
        "execute_approved_payment",
        "_execute_stk_push",
        "_execute_approved_stk_push",
        # The isolated E3.2 governed submission and its entry point.
        "submit",
        "_call_provider",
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
        # E3.2 governed submission (isolated; unreachable from routes, tools or wiring).
        (
            "app/payments/payment_submission.py",
            "PaymentSubmissionService._call_provider",
            "initiate_payment",
        ),
        (
            "app/payments/payment_submission.py",
            "PaymentSubmissionService._dispatch",
            "_call_provider",
        ),
        # E3.4b.2 inactive handoff -> controlled submission (built and called by nothing).
        (
            "app/payments/execution_handoff.py",
            "ControlledExecutionHandoff.execute",
            "submit",
        ),
    }
)

RETIRED_CALL_SITES = frozenset(
    {
        ("app/services/payment_service.py", "PaymentService._execute_stk_push", "initiate_payment"),
        ("app/approvals/routes.py", "approve_payment_request", "execute_approved_payment"),
        ("app/mcp/tools.py", "initiate_stk_push_tool", "initiate_stk_push"),
        ("app/mcp/tools.py", "initiate_payment_tool", "initiate_stk_push"),
    }
)
"""E3.3a baseline paths that E3.3b removed; asserted absent."""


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
    assert found.isdisjoint(RETIRED_CALL_SITES)


def test_only_the_isolated_submission_service_calls_the_provider() -> None:
    callers = {(path, scope) for path, scope, name in _call_sites() if name == "initiate_payment"}

    assert callers == {
        ("app/payments/payment_submission.py", "PaymentSubmissionService._call_provider")
    }


def test_submission_service_is_not_reachable_from_wiring_routes_or_tools() -> None:
    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative in {
                "app/payments/payment_submission.py",
                "app/payments/execution_handoff.py",  # E3.4b.2: its only (unwired) user
            }:
                continue
            source = path.read_text(encoding="utf-8")
            assert "PaymentSubmissionService" not in source, relative
            assert "payment_submission" not in source, relative


def test_legacy_payment_service_holds_no_provider() -> None:
    service = PaymentService()
    source = (REPOSITORY_ROOT / "app/services/payment_service.py").read_text(encoding="utf-8")

    assert not any(hasattr(value, "initiate_payment") for value in vars(service).values())
    assert not hasattr(service, "execute_approved_payment")
    assert "payment_provider" not in source and "initiate_payment" not in source


def _dependency_calls(dependant: object) -> set[object]:
    calls: set[object] = set()
    for dependency in getattr(dependant, "dependencies", ()):
        calls.add(dependency.call)
        calls |= _dependency_calls(dependency)
    return calls


def test_no_http_route_depends_on_a_payment_executing_service() -> None:
    executing = (PaymentService, PaymentSubmissionService)
    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        for call in _dependency_calls(dependant) | {getattr(route, "endpoint", None)}:
            returned = getattr(call, "__annotations__", {}).get("return")
            assert not (isinstance(returned, type) and issubclass(returned, executing)), (
                getattr(route, "path", ""),
                call,
            )
            name = getattr(call, "__name__", "")
            assert name not in {"get_payment_service", "get_payment_provider"}, name


def test_payment_tools_are_registered_but_reach_no_payment_service() -> None:
    payment_tools = {"initiate_stk_push", "initiate_payment"}
    tools_source = (REPOSITORY_ROOT / "app/mcp/tools.py").read_text(encoding="utf-8")
    server_source = (REPOSITORY_ROOT / "app/mcp/server.py").read_text(encoding="utf-8")

    assert payment_tools <= CURRENT_MCP_TOOLS
    assert payment_tools.isdisjoint(AGENT_FORBIDDEN_TOOLS)
    assert payment_tools <= set(create_tool_handlers.__code__.co_varnames)
    assert "payment_service" not in tools_source
    assert "payment_service" not in server_source
    for source in (tools_source, server_source):
        assert "PaymentAdmissionService" not in source and "payment_admission" not in source


def test_dashboard_never_calls_the_retired_legacy_approve_route() -> None:
    legacy_approve = re.compile(r"/approvals/\$\{[^}]+\}/approve")
    for path in (REPOSITORY_ROOT / "frontend" / "src").rglob("*.ts*"):
        source = path.read_text(encoding="utf-8")
        assert not legacy_approve.search(source), path.relative_to(REPOSITORY_ROOT)


def test_execution_identity_boundary_is_not_wired_to_any_entry_point() -> None:
    """E3.3c: the authenticated execution boundary exists, but nothing activates it."""

    allowed = {
        "app/auth/execution_identity.py",
        "app/payments/payment_submission.py",
        "app/payments/execution_orchestration.py",
        "app/payments/execution_worker.py",
        "app/payments/execution_handoff.py",
    }
    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative in allowed:
                continue
            source = path.read_text(encoding="utf-8")
            assert "ExecutionAuthenticator" not in source, relative
            assert "execution_identity" not in source, relative
            assert "VerifiedExecutionIdentity" not in source, relative

    from app.auth.execution_identity import ExecutionAuthenticator
    from app.bootstrap.container import AppContainer

    container = AppContainer.mock()
    assert not any(isinstance(value, ExecutionAuthenticator) for value in vars(container).values())
    for route in app.routes:
        for call in _dependency_calls(getattr(route, "dependant", None)) | {
            getattr(route, "endpoint", None)
        }:
            assert getattr(call, "__module__", "") != "app.auth.execution_identity", route


def test_execution_orchestrator_is_internal_and_never_dispatches() -> None:
    """E3.4a: the orchestrator is built by nothing and reaches no submission or provider."""

    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative in {
                "app/payments/execution_orchestration.py",
                "app/payments/execution_worker.py",  # E3.4b.1: read-only user
                "app/payments/execution_handoff.py",  # E3.4b.2: inactive user
            }:
                continue
            source = path.read_text(encoding="utf-8")
            assert "PaymentExecutionOrchestrator" not in source, relative
            assert "execution_orchestration" not in source, relative

    source = (REPOSITORY_ROOT / "app/payments/execution_orchestration.py").read_text(
        encoding="utf-8"
    )
    for forbidden in ("payment_submission", "PaymentSubmissionService", "providers", "submit("):
        assert forbidden not in source, forbidden

    from app.bootstrap.container import AppContainer
    from app.payments.execution_orchestration import PaymentExecutionOrchestrator

    container = AppContainer.mock()
    assert not any(
        isinstance(value, PaymentExecutionOrchestrator) for value in vars(container).values()
    )
    for route in app.routes:
        for call in _dependency_calls(getattr(route, "dependant", None)) | {
            getattr(route, "endpoint", None)
        }:
            assert getattr(call, "__module__", "") != "app.payments.execution_orchestration"


def test_execution_worker_is_internal_inactive_and_never_dispatches() -> None:
    """E3.4b.1: the dry-run worker is built and started by nothing."""

    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative == "app/payments/execution_worker.py":
                continue
            source = path.read_text(encoding="utf-8")
            assert "ExecutionWorker" not in source, relative
            # Bare "execution_worker" is also an existing evidence-source value, so match
            # the module path instead.
            assert "payments.execution_worker" not in source, relative
            assert "import execution_worker" not in source, relative

    source = (REPOSITORY_ROOT / "app/payments/execution_worker.py").read_text(encoding="utf-8")
    for forbidden in ("payment_submission", "PaymentSubmissionService", "providers", ".submit("):
        assert forbidden not in source, forbidden

    from app.bootstrap.container import AppContainer
    from app.payments.execution_worker import ExecutionWorker

    container = AppContainer.mock()
    assert not any(isinstance(value, ExecutionWorker) for value in vars(container).values())
    for route in app.routes:
        for call in _dependency_calls(getattr(route, "dependant", None)) | {
            getattr(route, "endpoint", None)
        }:
            assert getattr(call, "__module__", "") != "app.payments.execution_worker"


def test_the_preparation_harness_is_test_only() -> None:
    """E3.4b.1: real preparation is exercised only by tests, on disposable PostgreSQL."""

    assert (REPOSITORY_ROOT / "tests/integration/preparation_harness.py").is_file()
    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            assert "preparation_harness" not in source, relative
            assert "postgres_target" not in source, relative
            assert "DisposablePreparationHarness" not in source, relative
            assert "from tests" not in source and "import tests" not in source, relative


def test_execution_handoff_is_internal_and_inactive() -> None:
    """E3.4b.2: the handoff is built and called by nothing in the application."""

    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative == "app/payments/execution_handoff.py":
                continue
            source = path.read_text(encoding="utf-8")
            assert "ControlledExecutionHandoff" not in source, relative
            assert "execution_handoff" not in source, relative

    source = (REPOSITORY_ROOT / "app/payments/execution_handoff.py").read_text(encoding="utf-8")
    called = {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert called.isdisjoint({"initiate_payment", "initiate_stk_push", "_call_provider"})
    assert "os.environ" not in source and "getenv" not in source  # no activation switch

    from app.bootstrap.container import AppContainer
    from app.payments.execution_handoff import ControlledExecutionHandoff
    from app.payments.execution_worker import ExecutionWorker

    container = AppContainer.mock()
    assert not any(
        isinstance(value, ControlledExecutionHandoff) for value in vars(container).values()
    )
    for route in app.routes:
        for call in _dependency_calls(getattr(route, "dependant", None)) | {
            getattr(route, "endpoint", None)
        }:
            assert getattr(call, "__module__", "") != "app.payments.execution_handoff"
    # The runtime worker stays inspection-only.
    assert {name for name in dir(ExecutionWorker) if not name.startswith("_")} == {
        "authenticate",
        "inspect",
    }


def test_governed_callback_evidence_is_reached_only_through_the_callback_intake() -> None:
    """E3.5b/E3.5c: the E3.5a recorder is reachable only via the STK callback intake.

    ``GovernedCallbackEvidence`` is built only by ``GovernedCallbackIntake``, which only
    the container (``postgres`` storage), ``POST /callbacks/mpesa/stk`` and the E3.5c
    correlation service (``app/callbacks/intake.py``) use. The M-Pesa adapter uses only
    the strict parser. The read-only ``assess_dispatch_verification`` is referenced only
    by the E3.6a financial outcome assessment (``app/payments/financial_outcome.py``),
    which is itself built by nothing in the application, and none of these modules
    reaches submission, handoff, provider or Daraja code.
    """

    module_users = {
        "app/callbacks/governed.py",
        "app/callbacks/routes.py",
        "app/callbacks/mpesa_adapter.py",
    }
    intake_users = module_users | {"app/bootstrap/container.py", "app/callbacks/intake.py"}
    assessment_users = {"app/payments/financial_outcome.py"}
    for directory in SCANNED:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative == "app/payments/provider_evidence.py":
                continue
            source = path.read_text(encoding="utf-8")
            # Match the module path: "unresolved_provider_evidence" is an existing status.
            if relative not in module_users | assessment_users:
                assert "payments.provider_evidence" not in source, relative
            assert "import provider_evidence" not in source, relative
            if relative != "app/callbacks/governed.py":
                assert "GovernedCallbackEvidence" not in source, relative
            if relative not in intake_users:
                assert "GovernedCallbackIntake" not in source, relative
            if relative not in assessment_users:
                assert "assess_dispatch_verification" not in source, relative
            if relative != "app/payments/financial_outcome.py":
                assert "payments.financial_outcome" not in source, relative
                assert "FinancialOutcomeAuthorityService" not in source, relative

    for module in (
        "app/callbacks/governed.py",
        "app/callbacks/intake.py",
        "app/callbacks/mpesa_adapter.py",
        "app/callbacks/provider_events.py",
        "app/operator/callback_intake_routes.py",
        "app/payments/financial_outcome.py",
    ):
        intake_tree = ast.parse((REPOSITORY_ROOT / module).read_text(encoding="utf-8"))
        imported = {
            node.module
            for node in ast.walk(intake_tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        assert not any(
            name.startswith(
                (
                    "app.payments.payment_submission",
                    "app.payments.execution_handoff",
                    "app.payments.execution_orchestration",
                    "app.payments.execution_claims",
                    "app.payments.stk_query_evidence",
                    "app.payments.providers",
                    "app.daraja",
                    "app.services",
                )
            )
            for name in imported
        ), (module, imported)
        called = {
            node.func.attr
            for node in ast.walk(intake_tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert called.isdisjoint(
            PROVIDER_REACHING_CALLS | {"query_stk_push", "prepare", "execute"}
        ), module

    from app.bootstrap.container import AppContainer
    from app.callbacks.governed import GovernedCallbackIntake
    from app.config import Settings
    from app.payments.provider_evidence import GovernedCallbackEvidence

    memory = AppContainer.mock()
    assert memory.governed_callbacks is None
    postgres = AppContainer.mock(
        settings=Settings(database_url="sqlite+pysqlite:///:memory:", storage_mode="postgres")
    )
    assert isinstance(postgres.governed_callbacks, GovernedCallbackIntake)
    for container in (memory, postgres):
        assert not any(
            isinstance(value, GovernedCallbackEvidence) for value in vars(container).values()
        )
    for route in app.routes:
        for call in _dependency_calls(getattr(route, "dependant", None)) | {
            getattr(route, "endpoint", None)
        }:
            assert getattr(call, "__module__", "") not in {
                "app.payments.provider_evidence",
                "app.callbacks.governed",
            }
