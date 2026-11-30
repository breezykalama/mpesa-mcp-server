"""Integration tests for operator approval routes."""

from __future__ import annotations

from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.main import app
from fastapi.testclient import TestClient
from httpx import Response
from tests.identity_fixtures import verified_human


def test_pending_approvals_list() -> None:
    container = build_approval_container()
    pending_approval_id = create_pending_approval(container)
    rejected_approval_id = create_pending_approval(container)
    container.approval_service.reject_request(
        rejected_approval_id,
        reviewer=verified_human(),
    )

    response = request_with_container(container, "GET", "/approvals/pending")

    assert response.status_code == 200
    body = response.json()
    assert [approval["approval_id"] for approval in body["approvals"]] == [
        pending_approval_id
    ]


def test_get_approval_by_id() -> None:
    container = build_approval_container()
    approval_id = create_pending_approval(container)

    response = request_with_container(container, "GET", f"/approvals/{approval_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["approval_id"] == approval_id
    assert body["status"] == "pending"
    assert body["payload"]["amount"] == 10_001


def test_approve_is_retired_and_never_executes_a_payment() -> None:
    # Replaces test_approve_executes_payment: the legacy route used to approve and then
    # submit the payment. Since E3.3b it fails closed and changes nothing.
    container = build_approval_container()
    approval_id = create_pending_approval(container)

    response = request_with_container(
        container,
        "POST",
        f"/approvals/{approval_id}/approve",
    )

    assert response.status_code == 410
    body = response.json()
    assert body["status"] == "legacy_approval_retired"
    assert body["allowed"] is False
    assert body["payment_execution"] == "not_performed"
    approval = container.approval_service.get_approval_request(approval_id)
    assert approval is not None and approval.status == "pending"
    assert approval.reviewer_ids == []
    assert container.transaction_repository.list_transactions() == []


def test_reject_blocks_execution() -> None:
    container = build_approval_container()
    approval_id = create_pending_approval(container)

    reject_response = request_with_container(
        container,
        "POST",
        f"/approvals/{approval_id}/reject",
    )
    approve_response = request_with_container(
        container,
        "POST",
        f"/approvals/{approval_id}/approve",
    )

    assert reject_response.status_code == 200
    assert reject_response.json()["status"] == "rejected"
    assert approve_response.status_code == 410
    assert approve_response.json()["status"] == "legacy_approval_retired"
    assert container.transaction_repository.list_transactions() == []


def test_missing_approval_returns_404() -> None:
    container = build_approval_container()

    get_response = request_with_container(container, "GET", "/approvals/missing")
    approve_response = request_with_container(
        container,
        "POST",
        "/approvals/missing/approve",
    )
    reject_response = request_with_container(
        container,
        "POST",
        "/approvals/missing/reject",
    )

    assert get_response.status_code == 404
    assert get_response.json()["status"] == "not_found"
    # The retired approve route never looks the request up, so it reveals nothing.
    assert approve_response.status_code == 410
    assert approve_response.json()["status"] == "legacy_approval_retired"
    assert reject_response.status_code == 404
    assert reject_response.json()["status"] == "not_found"


def test_expire_stale_endpoint_expires_pending_approvals() -> None:
    container = build_approval_container(approval_expiry_minutes=0)
    create_pending_approval(container)

    expire_response = request_with_container(container, "POST", "/approvals/expire-stale")
    pending_response = request_with_container(container, "GET", "/approvals/pending")

    assert expire_response.status_code == 200
    assert expire_response.json() == {"status": "ok", "expired_count": 1}
    assert pending_response.status_code == 200
    assert pending_response.json()["approvals"] == []


def test_approval_routes_are_secret_free() -> None:
    container = build_approval_container(callback_shared_secret="local-callback-secret")
    approval_id = create_pending_approval(container)

    response = request_with_container(container, "GET", f"/approvals/{approval_id}")

    assert response.status_code == 200
    assert "local-callback-secret" not in response.text
    assert "consumer_secret" not in response.text
    assert "passkey" not in response.text


def test_reject_writes_audit_event() -> None:
    container = build_approval_container()
    approval_id = create_pending_approval(container)

    response = request_with_container(
        container,
        "POST",
        f"/approvals/{approval_id}/reject",
    )

    assert response.status_code == 200
    assert container.audit_logger.events[-1].event_type == "approval_rejected"
    assert container.audit_logger.events[-1].payload["approval_id"] == approval_id


def build_approval_container(
    *,
    callback_shared_secret: str | None = None,
    approval_expiry_minutes: int = 30,
) -> AppContainer:
    return AppContainer.mock(
        settings=Settings(
            database_url="postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp",
            callback_shared_secret=callback_shared_secret,
            operator_auth_enabled=False,
            approval_expiry_minutes=approval_expiry_minutes,
        )
    )


def create_pending_approval(container: AppContainer) -> str:
    """Create a legacy in-memory request directly (MCP no longer creates them)."""

    approval = container.approval_service.create_approval_request(
        action="initiate_stk_push",
        payload={
            "phone_number": "254700000000",
            "amount": 10_001,
            "account_reference": "INV-APPROVAL-001",
            "description": "Approval route test payment",
            "idempotency_key": f"approval-route-{len(container.audit_logger.events)}",
        },
        reason="Legacy in-memory approval",
        request_origin="mcp_agent",
    )
    return approval.approval_id


def request_with_container(
    container: AppContainer,
    method: str,
    path: str,
) -> Response:
    app.dependency_overrides[get_app_container] = lambda: container
    try:
        client = TestClient(app)
        return client.request(method, path)
    finally:
        app.dependency_overrides.clear()
