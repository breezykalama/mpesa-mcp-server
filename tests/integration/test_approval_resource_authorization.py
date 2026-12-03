"""PostgreSQL tests: durable approvals are readable and decidable only within their owner (#48).

A durable approval request is owned by the issuer of the verified operator who requested
it (``payment_intent_admissions``: the same record preparation already requires). Only a
verified human approver of that issuer may read it, approve it or reject it. Requests
with no proven owner (``mcp_agent``, or no admission at all) are inaccessible: a
configured issuer never establishes ownership retroactively. Out-of-scope requests are
indistinguishable from unknown ones, refused decisions change nothing, and authorized
reads and every refusal are audited without payloads or customer data.

Synthetic principals only; nothing reaches a network. Fixtures live in
``tests/integration/conftest.py``; these tests skip unless ``MPESA_TEST_POSTGRES_URL``
points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from app.approvals.durable_decisions import DurableApprovalDecisionService
from app.approvals.durable_routes import (
    get_durable_approval_audit,
    get_durable_approval_decisions,
    get_durable_approval_store,
)
from app.approvals.durable_store import DurableApprovalStore
from app.approvals.postgres_repository import (
    ApprovalRequestNotFoundError,
    PostgresApprovalRepository,
)
from app.approvals.reviewer import ReviewerNotEligibleError
from app.audit.repository import PostgresAuditRepository
from app.auth.security import get_operator_principal
from app.bootstrap.container import AppContainer
from app.callbacks.routes import get_app_container
from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker
from tests.identity_fixtures import application_principal, verified_human
from tests.integration.postgres_support import link_verified_admission
from tests.integration.test_execution_handoff import _settings

ISSUER_A = "https://login.example.test/issuer-a/v2.0"
ISSUER_B = "https://login.example.test/issuer-b/v2.0"
TRUSTED = frozenset({ISSUER_A, ISSUER_B})
PHONE = "254700000048"
APPROVER_A = verified_human("approver-a", issuer=ISSUER_A)
APPROVER_B = verified_human("approver-b", issuer=ISSUER_B)


@pytest.fixture
def repository(session_factory: sessionmaker[Session]) -> PostgresApprovalRepository:
    return PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)


@pytest.fixture
def client(
    session_factory: sessionmaker[Session], repository: PostgresApprovalRepository
) -> Iterator[Callable[[Any], TestClient]]:
    store = DurableApprovalStore.from_settings(_settings(), session_factory)
    store._repository = repository  # noqa: SLF001 - the repository under test
    store._reader = repository  # noqa: SLF001
    decisions = DurableApprovalDecisionService(repository)
    audit = PostgresAuditRepository(session_factory)
    container = AppContainer.mock()
    app.dependency_overrides[get_app_container] = lambda: container
    app.dependency_overrides[get_durable_approval_store] = lambda: store
    app.dependency_overrides[get_durable_approval_decisions] = lambda: decisions
    app.dependency_overrides[get_durable_approval_audit] = lambda: audit
    test_client = TestClient(app)

    def as_(principal: Any) -> TestClient:
        if principal is None:
            app.dependency_overrides.pop(get_operator_principal, None)
        else:
            app.dependency_overrides[get_operator_principal] = lambda: principal
        return test_client

    try:
        yield as_
    finally:
        app.dependency_overrides.clear()


def _create(
    repository: PostgresApprovalRepository,
    engine: Engine,
    *,
    owner: str | None = ISSUER_A,
    requester: str = "requester-a",
    requester_principal: str = "human",
    reviewers: int = 1,
    admitted: bool = True,
) -> str:
    with engine.connect() as connection:
        now = connection.execute(text("SELECT clock_timestamp()")).scalar_one()
    approval_id = repository.create(
        action="initiate_stk_push",
        payload={
            "idempotency_key": f"issue48-{uuid4()}",
            "phone_number": PHONE,
            "amount": 100,
            "account_reference": "INV-48",
            "description": "Synthetic",
        },
        reason="Issue 48 authorization",
        created_at=now - timedelta(minutes=1),
        expires_at=now + timedelta(minutes=30),
        required_reviewers=reviewers,
        policy_version="issue-48",
        policy_snapshot={"required_reviewers": reviewers},
        requested_by="synthetic",
    ).approval.approval_id
    if admitted:
        link_verified_admission(
            repository._session_factory,  # noqa: SLF001
            approval_id,
            issuer=owner,
            subject=requester,
            principal_type=requester_principal,
            requester_type="operator" if owner is not None else "mcp_agent",
        )
    return approval_id


def _state(engine: Engine, approval_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT status, version FROM approval_requests WHERE approval_id = :a"),
            {"a": approval_id},
        ).one()
        decisions = connection.execute(
            text("SELECT count(*) FROM approval_decisions WHERE approval_id = :a"),
            {"a": approval_id},
        ).scalar_one()
    return (row.status, row.version, decisions)


def _audit(engine: Engine, approval_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT event_type, payload, actor, operator_subject, correlation_id"
                " FROM audit_events WHERE event_type LIKE 'durable_approval_%'"
                " ORDER BY created_at"
            )
        ).mappings()
        return [
            dict(row) for row in rows if (row["payload"] or {}).get("approval_id") == approval_id
        ]


def _not_found(response: Any) -> None:
    assert response.status_code == 404, response.text
    assert response.json() == {
        "status": "not_found",
        "allowed": False,
        "reason": "Approval request was not found.",
    }
    assert PHONE not in response.text


# --- Reads ------------------------------------------------------------------------------------


def test_a_same_issuer_human_approver_reads_the_request(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A)

    response = client(APPROVER_A).get(f"/durable-approvals/{approval_id}")

    assert response.status_code == 200, response.text
    assert response.json()["approval"]["approval"]["approval_id"] == approval_id
    [event] = _audit(engine, approval_id)
    assert event["event_type"] == "durable_approval_read"
    assert event["payload"]["outcome"] == "allowed"
    assert event["payload"]["operator_issuer"] == ISSUER_A
    assert event["operator_subject"] == "approver-a"
    assert PHONE not in json.dumps(event["payload"])


def test_a_cross_issuer_read_is_indistinguishable_from_an_unknown_id(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A)

    out_of_scope = client(APPROVER_B).get(f"/durable-approvals/{approval_id}")
    unknown = client(APPROVER_B).get(f"/durable-approvals/{uuid4()}")

    _not_found(out_of_scope)
    _not_found(unknown)
    assert out_of_scope.json() == unknown.json()
    [event] = _audit(engine, approval_id)
    assert (event["event_type"], event["payload"]["outcome"]) == ("durable_approval_read", "denied")
    assert event["payload"]["reason"] == "not_found"


@pytest.mark.parametrize(
    "principal",
    [
        application_principal(),
        verified_human("viewer-a", issuer=ISSUER_A, roles=["viewer"]),
        None,
    ],
    ids=["application", "viewer", "unauthenticated"],
)
def test_non_human_non_approver_and_anonymous_reads_are_refused(
    client: Callable[[Any], TestClient],
    repository: PostgresApprovalRepository,
    engine: Engine,
    principal: Any,
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A)
    if principal is not None and principal.principal_type == "application":
        principal = principal.model_copy(update={"issuer": ISSUER_A})

    response = client(principal).get(f"/durable-approvals/{approval_id}")

    assert response.status_code in (401, 403), response.text
    assert PHONE not in response.text and approval_id not in response.text


# --- Decisions --------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_cross_issuer_decisions_are_refused_and_change_nothing(
    client: Callable[[Any], TestClient],
    repository: PostgresApprovalRepository,
    engine: Engine,
    action: str,
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A)
    before = _state(engine, approval_id)

    response = client(APPROVER_B).post(f"/durable-approvals/{approval_id}/{action}", json={})
    unknown = client(APPROVER_B).post(f"/durable-approvals/{uuid4()}/{action}", json={})

    _not_found(response)
    _not_found(unknown)
    assert _state(engine, approval_id) == before
    [event] = _audit(engine, approval_id)
    assert event["event_type"] == "durable_approval_decision_refused"
    assert (event["payload"]["decision"], event["payload"]["reason"]) == (action, "not_found")


def test_the_repository_refuses_a_cross_issuer_decision_under_its_lock(
    repository: PostgresApprovalRepository, engine: Engine
) -> None:
    """Every caller of the decision path is bound, not only the route."""

    approval_id = _create(repository, engine, owner=ISSUER_A)
    before = _state(engine, approval_id)
    for decision in ("approve", "reject"):
        with pytest.raises(ApprovalRequestNotFoundError):
            repository.record_decision(approval_id, reviewer=APPROVER_B, decision=decision)
    assert _state(engine, approval_id) == before
    assert repository.get_for_reviewer(approval_id, reviewer=APPROVER_B) is None
    assert repository.get_for_reviewer(approval_id, reviewer=APPROVER_A) is not None
    with pytest.raises(ReviewerNotEligibleError):
        repository.get_for_reviewer(approval_id, reviewer=application_principal())


def test_a_same_issuer_approver_decides_and_the_decision_is_unchanged(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A)

    response = client(APPROVER_A).post(f"/durable-approvals/{approval_id}/approve", json={})

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"
    assert _state(engine, approval_id) == ("approved", 2, 1)


def test_application_and_viewer_decisions_are_refused(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A)
    before = _state(engine, approval_id)
    application = application_principal().model_copy(update={"issuer": ISSUER_A})
    viewer = verified_human("viewer-a", issuer=ISSUER_A, roles=["viewer"])

    for principal in (application, viewer, None):
        for action in ("approve", "reject"):
            response = client(principal).post(f"/durable-approvals/{approval_id}/{action}", json={})
            assert response.status_code in (401, 403), response.text
    assert _state(engine, approval_id) == before


def test_the_requester_cannot_approve_but_may_still_withdraw(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A, requester="requester-a")
    requester = verified_human("requester-a", issuer=ISSUER_A)
    before = _state(engine, approval_id)

    approve = client(requester).post(f"/durable-approvals/{approval_id}/approve", json={})
    assert approve.status_code == 409 and approve.json()["status"] == "requester_self_approval"
    assert _state(engine, approval_id) == before

    withdraw = client(requester).post(f"/durable-approvals/{approval_id}/reject", json={})
    assert withdraw.status_code == 200 and withdraw.json()["status"] == "rejected"
    assert _state(engine, approval_id) == ("rejected", 2, 1)


def test_quorum_counts_distinct_subjects_and_one_subject_once(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A, reviewers=2)
    first = verified_human("approver-q", issuer=ISSUER_A, email="one@example.test")
    alias = verified_human(
        "approver-q", issuer=ISSUER_A, email="two@example.test", display_name="Alias"
    )
    second = verified_human("approver-r", issuer=ISSUER_A)
    outsider = verified_human("approver-q", issuer=ISSUER_B)  # same subject, other issuer

    assert (
        client(first).post(f"/durable-approvals/{approval_id}/approve", json={}).json()["status"]
        == "partially_approved"
    )
    duplicate = client(alias).post(f"/durable-approvals/{approval_id}/approve", json={})
    assert duplicate.status_code == 409 and duplicate.json()["status"] == "duplicate_decision"
    _not_found(client(outsider).post(f"/durable-approvals/{approval_id}/approve", json={}))
    assert _state(engine, approval_id) == ("pending", 2, 1)

    done = client(second).post(f"/durable-approvals/{approval_id}/approve", json={})
    assert done.json()["status"] == "approved"
    assert _state(engine, approval_id) == ("approved", 3, 2)


# --- Ownerless and historical requests -------------------------------------------------------


@pytest.mark.parametrize("trusted", [frozenset({ISSUER_A}), TRUSTED], ids=["single", "multi"])
@pytest.mark.parametrize("admitted", [True, False], ids=["mcp-agent", "no-admission"])
def test_ownerless_requests_are_inaccessible_whatever_the_trust_configuration(
    session_factory: sessionmaker[Session],
    engine: Engine,
    trusted: frozenset[str],
    admitted: bool,
) -> None:
    repository = PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=trusted)
    approval_id = _create(repository, engine, owner=None, admitted=admitted)
    before = _state(engine, approval_id)

    assert repository.get_for_reviewer(approval_id, reviewer=APPROVER_A) is None
    for decision in ("approve", "reject"):
        with pytest.raises(ApprovalRequestNotFoundError):
            repository.record_decision(approval_id, reviewer=APPROVER_A, decision=decision)
    assert _state(engine, approval_id) == before


def test_ownership_comes_only_from_the_recorded_operator_requester(
    repository: PostgresApprovalRepository, engine: Engine
) -> None:
    by_application = _create(
        repository, engine, owner=ISSUER_B, requester="service-b", requester_principal="application"
    )
    assert repository.get_for_reviewer(by_application, reviewer=APPROVER_B) is not None
    assert repository.get_for_reviewer(by_application, reviewer=APPROVER_A) is None


# --- Audit privacy and durability ------------------------------------------------------------


def test_refusal_audit_survives_the_rolled_back_decision_and_holds_no_payload(
    client: Callable[[Any], TestClient], repository: PostgresApprovalRepository, engine: Engine
) -> None:
    approval_id = _create(repository, engine, owner=ISSUER_A, requester="requester-a")
    requester = verified_human("requester-a", issuer=ISSUER_A)

    response = client(requester).post(
        f"/durable-approvals/{approval_id}/approve",
        json={"comment": "secret comment"},
        headers={"X-Correlation-ID": "corr-issue48"},
    )

    assert response.status_code == 409
    assert _state(engine, approval_id)[2] == 0  # the decision transaction rolled back
    [event] = _audit(engine, approval_id)  # ...but its refusal was recorded
    assert event["event_type"] == "durable_approval_decision_refused"
    assert event["payload"]["reason"] == "requester_self_approval"
    assert event["operator_subject"] == "requester-a"
    text_ = json.dumps(event, default=str)
    for secret in (PHONE, "INV-48", "secret comment", "Synthetic"):
        assert secret not in text_


def test_audit_never_records_an_arbitrary_path_value(
    client: Callable[[Any], TestClient], engine: Engine
) -> None:
    client(APPROVER_A).get("/durable-approvals/not-a-uuid-" + "x" * 300)
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT payload FROM audit_events WHERE event_type = 'durable_approval_read'")
        ).scalars()
        assert not [row for row in rows if "x" * 50 in json.dumps(row)]


def test_an_audit_failure_never_changes_the_outcome(
    client: Callable[[Any], TestClient],
    repository: PostgresApprovalRepository,
    engine: Engine,
) -> None:
    class BrokenAudit:
        def save_event(self, **_kwargs: object) -> Any:
            raise RuntimeError("audit storage down")

    approval_id = _create(repository, engine, owner=ISSUER_A)
    app.dependency_overrides[get_durable_approval_audit] = lambda: BrokenAudit()

    read = client(APPROVER_A).get(f"/durable-approvals/{approval_id}")
    approve = client(APPROVER_A).post(f"/durable-approvals/{approval_id}/approve", json={})

    assert read.status_code == 200
    assert approve.status_code == 200 and approve.json()["status"] == "approved"


def test_the_route_uses_only_the_scoped_read() -> None:
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "app/approvals/durable_routes.py").read_text(
        encoding="utf-8"
    )
    assert "get_approval_request_for(" in source
    assert "get_approval_request(" not in source
