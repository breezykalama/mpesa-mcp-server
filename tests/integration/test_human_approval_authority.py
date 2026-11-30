"""End-to-end tests for human approval authority through the operator HTTP API.

Since E3.3b the legacy ``POST /approvals/{approval_id}/approve`` route is retired: it used
to approve an in-memory request and then submit the payment. Every authenticated
approver now receives ``410 Gone`` and nothing is approved, audited as a decision,
submitted or recorded. Reject authority is unchanged and still tested here. Durable
approval authority is covered by the durable approval API tests.

Tokens are real RS256 JWTs verified by ``JWKSOIDCIdentityProvider`` against an
in-process mock discovery/JWKS endpoint. No network or provider calls leave the test.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.auth import security
from app.auth.oidc import JWKSOIDCIdentityProvider
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import MockDarajaClient
from app.main import app
from app.payments.providers import DarajaPaymentProvider
from fastapi.testclient import TestClient
from tests.identity_fixtures import verified_human
from tests.unit.test_oidc_jwks_provider import (
    AUDIENCE,
    ISSUER,
    create_key_pair,
    create_token,
)

TEST_DATABASE_URL = "postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp"
SIGNING_KEY = create_key_pair(kid="approval-authority-key")
DELEGATED: dict[str, object] = {"scp": "operator.access"}


@pytest.fixture(autouse=True)
def mock_jwks_endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={"jwks_uri": f"{ISSUER}/keys"})
        if request.url.path == "/keys":
            return httpx.Response(200, json={"keys": [SIGNING_KEY["jwk"]]})
        return httpx.Response(404)

    def provider_factory(settings: Settings) -> JWKSOIDCIdentityProvider:
        return JWKSOIDCIdentityProvider(
            settings,
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    monkeypatch.setattr(security, "JWKSOIDCIdentityProvider", provider_factory)
    yield
    app.dependency_overrides.clear()


def build_container(**overrides: Any) -> AppContainer:
    settings: dict[str, Any] = {
        "database_url": TEST_DATABASE_URL,
        "app_env": "staging",
        "auth_mode": "oidc",
        "oidc_provider_mode": "jwks",
        "oidc_issuer": ISSUER,
        "oidc_audience": AUDIENCE,
        "oidc_viewer_groups": "finance_viewers",
        "oidc_approver_groups": "finance_approvers",
        "oidc_admin_groups": "finance_admins",
    }
    settings.update(overrides)
    return AppContainer.mock(settings=Settings(**settings))


def token_for(
    subject: str,
    *,
    groups: list[str] | None = None,
    extra_claims: dict[str, object] | None = DELEGATED,
    signing_key: dict[str, Any] = SIGNING_KEY,
) -> str:
    claims: dict[str, object] = {
        "sub": subject,
        "email": f"{subject}@example.test",
        "name": subject.replace("-", " ").title(),
    }
    claims.update(extra_claims or {})
    return create_token(
        key_pair=signing_key,
        groups=groups or ["finance_approvers"],
        extra_claims=claims,
    )


PROVIDER_SUBMISSIONS: list[str] = []


@pytest.fixture(autouse=True)
def forbid_provider_submission(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test in which anything attempts a provider submission."""

    PROVIDER_SUBMISSIONS.clear()

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        PROVIDER_SUBMISSIONS.append("submission")
        raise AssertionError("unexpected provider submission")

    monkeypatch.setattr(DarajaPaymentProvider, "initiate_payment", forbidden)
    monkeypatch.setattr(MockDarajaClient, "initiate_stk_push", forbidden)


def create_agent_request(container: AppContainer, *, amount: int | None = None) -> str:
    """Create a legacy in-memory approval request directly.

    The MCP tools no longer create them (E3.3b); requests are created here so that the
    remaining legacy routes (reject, and the retired approve) can be exercised.
    """

    resolved_amount = amount or container.settings.max_stk_amount + 1
    approval = container.approval_service.create_approval_request(
        action="initiate_stk_push",
        payload={
            "phone_number": "254700000000",
            "amount": resolved_amount,
            "account_reference": f"INV-HUMAN-{len(container.audit_logger.events)}",
            "description": "Agent requested payment",
            "idempotency_key": f"human-{len(container.audit_logger.events)}-{resolved_amount}",
        },
        reason="Legacy in-memory approval",
        request_origin="mcp_agent",
    )
    return approval.approval_id


def post(
    container: AppContainer,
    path: str,
    *,
    token: str | None = None,
    json: dict[str, Any] | None = None,
) -> httpx.Response:
    app.dependency_overrides[get_app_container] = lambda: container
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return TestClient(app).post(path, headers=headers, json=json)


def approval_status(container: AppContainer, approval_id: str) -> str:
    approval = container.approval_service.get_approval_request(approval_id)
    assert approval is not None
    return approval.status


def assert_approve_retired(
    container: AppContainer, approval_id: str, response: httpx.Response
) -> None:
    """The retired approve route: 410, nothing approved, nothing submitted or audited."""

    assert response.status_code == 410
    body = response.json()
    assert body["status"] == "legacy_approval_retired"
    assert body["allowed"] is False
    assert body["payment_execution"] == "not_performed"
    assert "approval" not in body and "payment" not in body
    stored = container.approval_service.get_approval_request(approval_id)
    if stored is not None:
        assert stored.reviewer_ids == [] or stored.status != "pending"
    assert container.transaction_repository.list_transactions() == []
    assert PROVIDER_SUBMISSIONS == []
    decided = {"approval_approved", "approval_partially_approved", "approval_decision_denied"}
    assert not [e for e in container.audit_logger.events if e.event_type in decided]


def mark_approved(container: AppContainer, approval_id: str) -> None:
    """Puts a legacy request in the approved state without any HTTP route."""

    response = container.approval_service.approve_request(
        approval_id, reviewer=verified_human("alice-approver")
    )
    assert response.status == "approved"


@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize(
    "authorization",
    [None, "not-a-jwt", "signed-by-unknown-key"],
    ids=["missing", "malformed", "bad-signature"],
)
def test_missing_or_invalid_authentication_fails_closed(
    action: str,
    authorization: str | None,
) -> None:
    container = build_container()
    approval_id = create_agent_request(container)
    token = authorization
    if authorization == "signed-by-unknown-key":
        token = token_for(
            "attacker",
            signing_key=create_key_pair(kid="approval-authority-key"),
        )

    response = post(container, f"/approvals/{approval_id}/{action}", token=token)

    assert response.status_code == 401
    assert approval_status(container, approval_id) == "pending"
    assert container.transaction_repository.list_transactions() == []


def test_verified_human_approver_gets_retired_approve_and_nothing_executes() -> None:
    """Replaces the test in which a verified human's approval submitted the payment."""

    container = build_container()
    approval_id = create_agent_request(container)

    response = post(
        container,
        f"/approvals/{approval_id}/approve",
        token=token_for("alice-approver"),
    )

    assert_approve_retired(container, approval_id, response)
    assert approval_status(container, approval_id) == "pending"


def test_verified_human_approver_can_reject_and_identity_is_audited() -> None:
    container = build_container()
    approval_id = create_agent_request(container)

    response = post(
        container,
        f"/approvals/{approval_id}/reject",
        token=token_for("bob-approver"),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"
    [event] = [e for e in container.audit_logger.events if e.event_type == "approval_rejected"]
    assert event.operator_subject == "bob-approver"
    assert event.actor == "authenticated_operator"


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_request_body_identity_fields_are_ignored(action: str) -> None:
    container = build_container()
    approval_id = create_agent_request(container)

    response = post(
        container,
        f"/approvals/{approval_id}/{action}",
        token=token_for("carol-approver"),
        json={
            "operator_id": "spoofed-operator",
            "subject": "spoofed-subject",
            "reviewer": {"subject": "spoofed", "authentication_method": "oidc_jwks"},
        },
    )

    if action == "approve":
        assert_approve_retired(container, approval_id, response)
    else:
        assert response.status_code == 200
        [event] = [e for e in container.audit_logger.events if e.event_type == "approval_rejected"]
        assert event.operator_subject == "carol-approver"
    serialized_audit = "".join(e.model_dump_json() for e in container.audit_logger.events)
    assert "spoofed" not in serialized_audit


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_app_only_token_cannot_decide(action: str) -> None:
    container = build_container()
    approval_id = create_agent_request(container)

    response = post(
        container,
        f"/approvals/{approval_id}/{action}",
        token=token_for("automation-sp", extra_claims={"idtyp": "app"}),
    )

    if action == "approve":
        assert_approve_retired(container, approval_id, response)
    else:
        assert response.status_code == 403
        assert response.json()["status"] == "reviewer_not_authorized"
    assert approval_status(container, approval_id) == "pending"
    assert container.transaction_repository.list_transactions() == []


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_token_without_delegated_user_evidence_cannot_decide(action: str) -> None:
    container = build_container()
    approval_id = create_agent_request(container)

    response = post(
        container,
        f"/approvals/{approval_id}/{action}",
        token=token_for("unknown-principal", extra_claims=None),
    )

    if action == "approve":
        assert_approve_retired(container, approval_id, response)
    else:
        assert response.status_code == 403
    assert approval_status(container, approval_id) == "pending"


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_verified_viewer_cannot_decide(action: str) -> None:
    container = build_container()
    approval_id = create_agent_request(container)

    response = post(
        container,
        f"/approvals/{approval_id}/{action}",
        token=token_for("victor-viewer", groups=["finance_viewers"]),
    )

    assert response.status_code == 403
    assert approval_status(container, approval_id) == "pending"


def test_non_pending_approval_cannot_be_rejected_over_http() -> None:
    container = build_container()
    approval_id = create_agent_request(container)
    mark_approved(container, approval_id)

    response = post(
        container,
        f"/approvals/{approval_id}/reject",
        token=token_for("bob-approver"),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "blocked"
    assert approval_status(container, approval_id) == "approved"
    # An approved legacy request is still never executed.
    assert container.transaction_repository.list_transactions() == []
    assert PROVIDER_SUBMISSIONS == []


def test_repeated_http_approvals_never_create_a_payment() -> None:
    container = build_container()
    approval_id = create_agent_request(container)

    responses = [
        post(container, f"/approvals/{approval_id}/approve", token=token_for(subject))
        for subject in ("alice-approver", "alice-approver", "bob-approver")
    ]

    for response in responses:
        assert_approve_retired(container, approval_id, response)
    assert approval_status(container, approval_id) == "pending"


def test_high_risk_approvals_by_two_humans_never_create_a_payment() -> None:
    container = build_container()
    approval_id = create_agent_request(
        container,
        amount=container.settings.high_risk_amount_threshold,
    )

    first = post(container, f"/approvals/{approval_id}/approve", token=token_for("alice-approver"))
    second = post(container, f"/approvals/{approval_id}/approve", token=token_for("bob-approver"))

    assert_approve_retired(container, approval_id, first)
    assert_approve_retired(container, approval_id, second)
    assert approval_status(container, approval_id) == "pending"


@pytest.mark.parametrize(
    ("overrides", "token"),
    [
        ({"auth_mode": "token", "operator_approver_token": "approver-token"}, "approver-token"),
        (
            {"oidc_provider_mode": "development", "oidc_development_groups": "finance_approvers"},
            "any-credential",
        ),
        ({"auth_mode": "token", "operator_auth_enabled": False}, None),
    ],
    ids=["static-token", "development-oidc", "auth-disabled"],
)
def test_unverified_principals_cannot_approve_outside_development(
    overrides: dict[str, Any], token: str | None
) -> None:
    container = build_container(**overrides)
    approval_id = create_agent_request(container)

    response = post(container, f"/approvals/{approval_id}/approve", token=token)

    assert_approve_retired(container, approval_id, response)
    assert approval_status(container, approval_id) == "pending"


# --- Authorization ordering (F2) --------------------------------------------------


def request_in_state(container: AppContainer, state: str) -> str:
    approval_id = create_agent_request(container)
    if state == "approved":
        mark_approved(container, approval_id)
    elif state == "rejected":
        post(container, f"/approvals/{approval_id}/reject", token=token_for("alice-approver"))
    elif state == "expired":
        container.approval_service.expire_stale_approvals()
    return approval_id


@pytest.mark.parametrize(
    "state",
    ["pending", "expired_unmutated", "approved", "rejected", "expired"],
)
@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize(
    "ineligible_token",
    ["app-only", "no-delegation"],
)
def test_ineligible_token_never_changes_state(
    ineligible_token: str,
    action: str,
    state: str,
) -> None:
    container = build_container(
        approval_expiry_minutes=0 if state.startswith("expired") else 30,
    )
    approval_id = request_in_state(container, state)
    stored_before = container.approval_service.get_approval_request(approval_id)
    events_before = len(container.audit_logger.events)
    token = token_for(
        "ineligible-principal",
        extra_claims={"idtyp": "app"} if ineligible_token == "app-only" else None,
    )

    response = post(container, f"/approvals/{approval_id}/{action}", token=token)

    assert container.approval_service.get_approval_request(approval_id) == stored_before
    assert container.transaction_repository.list_transactions() == []
    new_events = container.audit_logger.events[events_before:]
    if action == "approve":
        # Retired: the request is never looked up, decided or audited as a decision.
        assert response.status_code == 410
        assert response.json()["status"] == "legacy_approval_retired"
        assert new_events == []
    else:
        assert response.status_code == 403
        assert response.json()["status"] == "reviewer_not_authorized"
        assert response.json()["approval"] is None
        denied = [e for e in new_events if e.event_type == "approval_decision_denied"]
        assert len(denied) == 1
        assert denied[0].operator_subject == "ineligible-principal"


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_unknown_approval_reveals_nothing(action: str) -> None:
    container = build_container()

    response = post(
        container,
        f"/approvals/does-not-exist/{action}",
        token=token_for("automation-sp", extra_claims={"idtyp": "app"}),
    )

    if action == "approve":
        assert response.status_code == 410
        assert response.json()["status"] == "legacy_approval_retired"
    else:
        assert response.status_code == 403
        assert response.json()["status"] == "reviewer_not_authorized"


def test_retired_approve_response_is_identical_for_known_and_unknown_requests() -> None:
    container = build_container()
    approval_id = create_agent_request(container)
    token = token_for("alice-approver")

    known = post(container, f"/approvals/{approval_id}/approve", token=token)
    unknown = post(container, "/approvals/does-not-exist/approve", token=token)

    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())


# --- Development exception scope (Codex P2) ---------------------------------------

DARAJA_PRODUCTION_PLACEHOLDERS: dict[str, Any] = {
    "daraja_mode": "production",
    "daraja_production_consumer_key": "placeholder-key",
    "daraja_production_consumer_secret": "placeholder-secret",
    "daraja_production_passkey": "placeholder-passkey",
    "daraja_production_shortcode": "000000",
    "daraja_production_callback_url": "https://callbacks.example.test/stk",
}

# name: (settings overrides, bearer token, expected subject, auth method, principal type)
DENIED_CASES: dict[str, tuple[dict[str, Any], str, str, str, str]] = {
    "jwks-unknown-development": (
        {"app_env": "development"},
        "jwks:unknown",
        "jwks-unclassified",
        "oidc_jwks",
        "unknown",
    ),
    "jwks-application-development": (
        {"app_env": "development"},
        "jwks:application",
        "jwks-app-only",
        "oidc_jwks",
        "application",
    ),
    "jwks-unknown-outside-development": (
        {"app_env": "staging"},
        "jwks:unknown",
        "jwks-unclassified",
        "oidc_jwks",
        "unknown",
    ),
    "development-oidc-with-production-daraja": (
        {
            "app_env": "development",
            "oidc_provider_mode": "development",
            "oidc_development_groups": "finance_approvers",
            **DARAJA_PRODUCTION_PLACEHOLDERS,
        },
        "any-development-credential",
        "development-operator",
        "oidc_development",
        "unknown",
    ),
    "static-token-with-production-daraja": (
        {
            "app_env": "development",
            "auth_mode": "token",
            "operator_approver_token": "approver-token",
            **DARAJA_PRODUCTION_PLACEHOLDERS,
        },
        "approver-token",
        "operator-approver",
        "static_token",
        "unknown",
    ),
}


def resolve_token(token: str) -> str:
    if token == "jwks:unknown":
        return token_for("jwks-unclassified", extra_claims=None)
    if token == "jwks:application":
        return token_for("jwks-app-only", extra_claims={"idtyp": "app"})
    return token


@pytest.mark.parametrize("case", list(DENIED_CASES))
def test_development_exception_does_not_cover_denied_principals(case: str) -> None:
    overrides, token, subject, method, principal_type = DENIED_CASES[case]
    container = build_container(**overrides)
    approval_id = create_agent_request(container)
    stored_before = container.approval_service.get_approval_request(approval_id)

    response = post(
        container,
        f"/approvals/{approval_id}/reject",
        token=resolve_token(token),
    )

    assert response.status_code == 403
    assert response.json()["status"] == "reviewer_not_authorized"
    assert response.json()["approval"] is None
    assert container.approval_service.get_approval_request(approval_id) == stored_before
    assert PROVIDER_SUBMISSIONS == []
    assert container.transaction_repository.list_transactions() == []
    denied = [
        e for e in container.audit_logger.events if e.event_type == "approval_decision_denied"
    ]
    assert len(denied) == 1
    assert denied[0].actor == "authenticated_operator"
    assert denied[0].operator_subject == subject
    assert denied[0].payload["decision"] == "reject"
    assert denied[0].payload["authentication_method"] == method
    assert denied[0].payload["principal_type"] == principal_type
    assert denied[0].payload["reviewer_assurance"] == "unverified"


@pytest.mark.parametrize("case", list(DENIED_CASES))
def test_retired_approve_refuses_every_development_case(case: str) -> None:
    overrides, token, _subject, _method, _principal_type = DENIED_CASES[case]
    container = build_container(**overrides)
    approval_id = create_agent_request(container)

    response = post(container, f"/approvals/{approval_id}/approve", token=resolve_token(token))

    assert_approve_retired(container, approval_id, response)


@pytest.mark.parametrize(
    ("overrides", "token", "subject"),
    [
        ({"app_env": "development"}, "jwks:verified", "dev-verified-human"),
        (
            {
                "app_env": "development",
                "auth_mode": "token",
                "operator_approver_token": "approver-token",
            },
            "approver-token",
            "operator-approver",
        ),
    ],
    ids=["jwks-verified-human-development", "static-token-development"],
)
def test_permitted_development_reviewers_can_reject_but_approval_is_retired(
    overrides: dict[str, Any],
    token: str,
    subject: str,
) -> None:
    bearer = token_for(subject) if token == "jwks:verified" else token
    container = build_container(**overrides)
    to_approve = create_agent_request(container)
    to_reject = create_agent_request(container)

    approved = post(container, f"/approvals/{to_approve}/approve", token=bearer)
    rejected = post(container, f"/approvals/{to_reject}/reject", token=bearer)

    assert_approve_retired(container, to_approve, approved)
    assert approval_status(container, to_approve) == "pending"
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    [rejected_event] = [
        e for e in container.audit_logger.events if e.event_type == "approval_rejected"
    ]
    assert rejected_event.operator_subject == subject


def test_multi_reviewer_approvals_in_development_never_execute() -> None:
    container = build_container(app_env="development")
    approval_id = create_agent_request(
        container,
        amount=container.settings.high_risk_amount_threshold,
    )

    for bearer in (token_for("human-a"), resolve_token("jwks:unknown"), token_for("human-b")):
        response = post(container, f"/approvals/{approval_id}/approve", token=bearer)
        assert_approve_retired(container, approval_id, response)
    assert approval_status(container, approval_id) == "pending"


# --- Audience isolation (E3.3c, PR #22 review) ---------------------------------------------

EXECUTION_AUDIENCE = "mpesa-payment-execution"


def _get(container: AppContainer, path: str, token: str) -> httpx.Response:
    app.dependency_overrides[get_app_container] = lambda: container
    return TestClient(app).get(path, headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize(
    "audience",
    [[AUDIENCE, EXECUTION_AUDIENCE], [EXECUTION_AUDIENCE, AUDIENCE], EXECUTION_AUDIENCE],
    ids=["operator-plus-execution", "execution-plus-operator", "execution-only"],
)
@pytest.mark.parametrize("principal", ["human", "application"])
def test_tokens_naming_the_execution_audience_get_no_operator_access(
    audience: object, principal: str
) -> None:
    container = build_container(
        execution_oidc_audience=EXECUTION_AUDIENCE, oidc_admin_groups="finance_admins"
    )
    claims: dict[str, object] = {"aud": audience}
    claims.update(DELEGATED if principal == "human" else {"idtyp": "app"})
    token = token_for("dual-audience", groups=["finance_admins"], extra_claims=claims)

    assert _get(container, "/operator/transactions", token).status_code == 401
    approval_id = create_agent_request(container)
    assert post(container, f"/approvals/{approval_id}/reject", token=token).status_code == 401
    assert approval_status(container, approval_id) == "pending"


def test_operator_only_audience_keeps_operator_access() -> None:
    container = build_container(
        execution_oidc_audience=EXECUTION_AUDIENCE, oidc_admin_groups="finance_admins"
    )
    token = token_for("alice-admin", groups=["finance_admins"])

    assert _get(container, "/operator/transactions", token).status_code == 200
    approval_id = create_agent_request(container)
    rejected = post(container, f"/approvals/{approval_id}/reject", token=token)
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
