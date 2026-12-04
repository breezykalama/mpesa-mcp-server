"""MVP activation E1: the production startup gate and ``GOVERNED_EXECUTION_ENABLED``.

The former unconditional ``APPROVAL_PERSISTENCE`` blocker is replaced by explicit checks:

* durable approval authority must actually be available (PostgreSQL storage, verified
  OIDC JWKS reviewers, no development approval authority), otherwise
  ``APPROVAL_PERSISTENCE`` is still reported;
* ``GOVERNED_EXECUTION_ENABLED`` (strict ``true``/``false``, default false) may not be
  true while this release does not wire governed payment execution: startup is refused
  rather than claiming activation readiness.

Every other production control is unchanged, legacy and MCP payment initiation stay
closed, and nothing in the application builds an execution path.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from app import activation
from app.config import Settings
from app.config_validation import (
    APPROVAL_PERSISTENCE_ISSUE,
    GOVERNED_EXECUTION_ISSUE,
    StartupConfigValidationError,
    collect_config_issues,
    validate_startup_settings,
)
from pydantic import ValidationError
from tests.unit.test_production_config_gate import HARDENED_PRODUCTION, hardened

REPOSITORY = Path(__file__).resolve().parents[2]


def _rejected(settings: Settings) -> set[str]:
    with pytest.raises(StartupConfigValidationError) as exc_info:
        validate_startup_settings(settings)
    return set(exc_info.value.settings)


# --- Production startup with execution disabled ------------------------------------------


def test_hardened_production_with_execution_disabled_is_accepted() -> None:
    settings = hardened()

    assert settings.governed_execution_enabled is False
    validate_startup_settings(settings)  # no APPROVAL_PERSISTENCE, no other issue
    assert collect_config_issues(settings) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"storage_mode": "memory"}, {"STORAGE_MODE", APPROVAL_PERSISTENCE_ISSUE}),
        ({"auth_mode": "token"}, {"AUTH_MODE", APPROVAL_PERSISTENCE_ISSUE}),
        (
            {"oidc_provider_mode": "development"},
            {"OIDC_PROVIDER_MODE", APPROVAL_PERSISTENCE_ISSUE},
        ),
        ({"oidc_issuer": None}, {"OIDC_ISSUER", APPROVAL_PERSISTENCE_ISSUE}),
    ],
    ids=["memory-storage", "static-token-auth", "development-oidc", "no-oidc-issuer"],
)
def test_production_without_durable_approval_authority_is_still_blocked(
    overrides: dict[str, Any], expected: set[str]
) -> None:
    assert expected <= _rejected(hardened(**overrides))


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"app_env": "development"}, {"APP_ENV"}),
        ({"operator_auth_enabled": False}, {"OPERATOR_AUTH_ENABLED"}),
        (
            {"operator_approver_token": "static-operator-token-8Hf3Kd9Lm2Qp7Rx4"},
            {"OPERATOR_APPROVER_TOKEN"},
        ),
        ({"oidc_issuer": "http://login.example.test/v2.0"}, {"OIDC_ISSUER"}),
        (
            {"database_url": "postgresql+psycopg://mpesa:mpesa@db.internal.test:5432/x"},
            {"DATABASE_URL"},
        ),
        ({"rate_limit_mode": "memory"}, {"RATE_LIMIT_MODE"}),
        ({"rate_limit_enabled": False}, {"RATE_LIMIT_ENABLED"}),
        ({"callback_replay_mode": "memory"}, {"CALLBACK_REPLAY_MODE"}),
        ({"callback_replay_protection_enabled": False}, {"CALLBACK_REPLAY_PROTECTION_ENABLED"}),
        (
            {"callback_source_verification_mode": "development"},
            {"CALLBACK_SOURCE_VERIFICATION_MODE"},
        ),
        ({"callback_shared_secret": "short"}, {"CALLBACK_SHARED_SECRET"}),
    ],
    ids=[
        "contradictory-app-env",
        "operator-auth-off",
        "static-token",
        "insecure-oidc-issuer",
        "default-db-credentials",
        "memory-rate-limit",
        "rate-limit-off",
        "memory-replay",
        "replay-off",
        "development-callback-source",
        "weak-callback-secret",
    ],
)
def test_every_existing_production_control_still_rejects(
    overrides: dict[str, Any], expected: set[str]
) -> None:
    rejected = _rejected(hardened(**overrides))
    assert expected <= rejected, rejected


# --- GOVERNED_EXECUTION_ENABLED semantics -------------------------------------------------


def test_the_flag_defaults_to_false_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOVERNED_EXECUTION_ENABLED", raising=False)
    assert Settings(_env_file=None).governed_execution_enabled is False  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("raw", "expected"), [("true", True), ("false", False), ("TRUE", True), ("False", False)]
)
def test_the_flag_accepts_only_explicit_true_or_false(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool
) -> None:
    monkeypatch.setenv("GOVERNED_EXECUTION_ENABLED", raw)
    assert Settings(_env_file=None).governed_execution_enabled is expected  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "raw", ["", " ", "1", "0", "yes", "no", "on", "off", "enabled", " true", "true ", "t", "maybe"]
)
def test_ambiguous_or_invalid_flag_values_fail_closed(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("GOVERNED_EXECUTION_ENABLED", raw)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("value", [1, 0, None, "true\n"])
def test_non_boolean_programmatic_values_fail_closed(value: object) -> None:
    with pytest.raises(ValidationError):
        Settings(governed_execution_enabled=value)  # type: ignore[arg-type]


def test_flag_true_is_refused_in_production_because_execution_is_not_wired() -> None:
    assert activation.GOVERNED_EXECUTION_AVAILABLE is False
    assert _rejected(hardened(governed_execution_enabled=True)) == {GOVERNED_EXECUTION_ISSUE}
    [issue] = [
        issue
        for issue in collect_config_issues(hardened(governed_execution_enabled=True))
        if issue.setting == GOVERNED_EXECUTION_ISSUE
    ]
    assert "not available" in issue.reason


def test_flag_true_is_refused_in_every_deployment_tier() -> None:
    development = Settings(
        app_env="development",
        operator_auth_enabled=False,
        governed_execution_enabled=True,
    )
    assert GOVERNED_EXECUTION_ISSUE in _rejected(development)


def test_flag_true_builds_no_execution_capability() -> None:
    from app.bootstrap.container import AppContainer

    container = AppContainer.mock(
        settings=Settings(app_env="development", governed_execution_enabled=True)
    )
    names = set(vars(container))
    assert not [name for name in names if "handoff" in name or "worker" in name]
    assert not [name for name in names if "submission" in name or "execution" in name]


# --- Legacy and MCP initiation stay closed; nothing wires execution ----------------------


def test_legacy_and_mcp_payment_initiation_remain_unavailable() -> None:
    from app.bootstrap.container import AppContainer
    from app.mcp.tools import initiate_payment_tool, initiate_stk_push_tool

    request = {
        "phone_number": "254700000001",
        "amount": 1,
        "account_reference": "INV-E1",
        "description": "E1",
    }
    for tool in (initiate_stk_push_tool, initiate_payment_tool):
        response = tool(request)
        assert response.status == "payment_initiation_unavailable"
        assert response.allowed is False
    legacy = AppContainer.mock(settings=Settings(governed_execution_enabled=True)).payment_service
    refused = legacy.initiate_stk_push(
        phone_number="254700000001", amount=1, account_reference="INV-E1", description="E1"
    )
    assert refused.status == "payment_initiation_unavailable"


def test_the_retired_legacy_approval_route_never_executes() -> None:
    source = (REPOSITORY / "app/approvals/routes.py").read_text(encoding="utf-8")
    assert "HTTP_410_GONE" in source
    assert "payment_service" not in source


EXECUTION_COMPONENTS = ("ControlledExecutionHandoff", "PaymentSubmissionService", "ExecutionWorker")
EXECUTION_MODULES = {
    "app/payments/execution_handoff.py",
    "app/payments/payment_submission.py",
    "app/payments/execution_worker.py",
}


def _constructions() -> list[str]:
    found: list[str] = []
    for path in sorted((REPOSITORY / "app").rglob("*.py")):
        relative = path.relative_to(REPOSITORY).as_posix()
        if relative in EXECUTION_MODULES:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if name in EXECUTION_COMPONENTS:
                    found.append(f"{relative}:{name}")
    for path in sorted((REPOSITORY / "scripts").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        found.extend(f"scripts:{name}" for name in EXECUTION_COMPONENTS if name in text)
    return found


def test_no_application_code_builds_an_execution_path_while_unavailable() -> None:
    """Wiring execution must flip ``GOVERNED_EXECUTION_AVAILABLE`` with its own checks."""

    assert activation.GOVERNED_EXECUTION_AVAILABLE is False
    assert _constructions() == []


def test_the_worker_exposes_no_dispatch_operation() -> None:
    from app.payments.execution_worker import ExecutionWorker

    public = {name for name in vars(ExecutionWorker) if not name.startswith("_")}
    assert not public & {"prepare", "submit", "dispatch", "execute", "run"}


def test_startup_validation_makes_no_provider_call(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from app.startup import enforce_startup_safety

    calls: list[str] = []

    def forbidden(*_args: object, **_kwargs: object) -> Any:
        calls.append("http")
        raise AssertionError("startup validation must not contact any provider")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    enforce_startup_safety(hardened(), check_dependencies=False)
    with pytest.raises(StartupConfigValidationError):
        enforce_startup_safety(hardened(governed_execution_enabled=True), check_dependencies=False)
    assert calls == []


def test_hardened_baseline_is_unchanged() -> None:
    assert "governed_execution_enabled" not in HARDENED_PRODUCTION
