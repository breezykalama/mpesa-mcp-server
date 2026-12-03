"""Helpers for integration tests that need a disposable PostgreSQL database.

PostgreSQL tests run only when ``MPESA_TEST_POSTGRES_URL`` names the disposable test
database; otherwise they skip. Every destructive use (schema resets, migration round
trips) is authorized by the shared guard in ``tests.integration.postgres_target`` and
runs on the very connection that guard verified. A misconfigured URL fails loudly rather
than risk touching a shared or production database.
"""

from __future__ import annotations

import os
import weakref
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from app.config import get_settings
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url
from tests.integration.postgres_target import (
    LOOPBACK_HOSTS,
    UnsafeDatabaseTargetError,
    approved_target,
    verified_connection,
)

POSTGRES_URL_ENV = "MPESA_TEST_POSTGRES_URL"
LOCAL_HOSTS = LOOPBACK_HOSTS


def alembic_config(
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    connection: Connection | None = None,
    discard_dispatch_account_scope: bool = False,
) -> Config:
    """Return an Alembic config for in-process migrations.

    For PostgreSQL, migrations run on a connection authorized by the shared target
    guard (``connection`` if given, which the caller must have obtained from
    ``verified_connection``; otherwise one is opened and verified here and lives as long
    as the config). ``alembic/env.py`` uses that connection instead of opening its own,
    so nothing can redirect the destructive work after verification. SQLite files are
    local and need no guard; any other target is refused.

    The config is built without ``alembic.ini`` as its file so that ``alembic/env.py``
    skips ``logging.config.fileConfig``, which would otherwise disable the application's
    existing loggers and break log assertions in later tests.
    """

    drivername = make_url(database_url).drivername
    if drivername.startswith("postgresql"):
        if connection is None:
            context = verified_connection(database_url)
            connection = context.__enter__()
            config_holder = Config()
            weakref.finalize(config_holder, context.__exit__, None, None, None)
        else:
            config_holder = Config()
    elif drivername.startswith("sqlite"):
        config_holder = Config()
    else:
        raise UnsafeDatabaseTargetError("migrations run only on SQLite or the test database")

    monkeypatch.setenv("DATABASE_URL", database_url)
    get_settings.cache_clear()
    config = config_holder
    config.set_main_option("script_location", "alembic")
    config.set_main_option("sqlalchemy.url", database_url)
    if connection is not None:
        config.attributes["connection"] = connection
    if discard_dispatch_account_scope:
        # Migration 0021 refuses a downgrade that would destroy recorded account scopes
        # unless the caller opts in. Only disposable-database resets and migration tests
        # do, and PostgreSQL targets reach here only after the target guard verified them.
        config.attributes["discard_dispatch_account_scope"] = True
    return config


def reset_disposable_schema(database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the disposable database to a fresh head schema, only once authorized.

    The target is validated statically before any connection exists and live on the
    connection that then runs the downgrade and upgrade; nothing destructive can run
    before, or on any other connection than, the verified one.
    """

    with verified_connection(database_url) as connection:
        config = alembic_config(
            database_url, monkeypatch, connection=connection, discard_dispatch_account_scope=True
        )
        command.downgrade(config, "base")
        command.upgrade(config, "head")


CURRENT_DISPATCH_COLUMNS = (
    ("account_scope_version", "SMALLINT"),
    ("account_provider", "VARCHAR(64)"),
    ("account_rail", "VARCHAR(64)"),
    ("account_environment", "VARCHAR(16)"),
    ("account_integration_id", "VARCHAR(64)"),
    ("account_collection_id", "VARCHAR(64)"),
    ("account_transaction_type", "VARCHAR(64)"),
    ("account_scope_hash", "VARCHAR(64)"),
)


def add_current_dispatch_columns(connection: Connection) -> None:
    """Let today's code write dispatches into a schema older than migration 0021.

    Scaffolding for the migration tests of 0017-0020 only, which create governed
    dispatches through the current application while the database is at an earlier
    revision. The columns are plain and nullable, exactly as the current ORM model maps
    them; the rules those older migrations enforce never read them, and every such test
    restores a fresh head afterwards. ``connection`` must come from
    ``verified_connection``.
    """

    for name, column_type in CURRENT_DISPATCH_COLUMNS:
        connection.execute(
            text(
                f"ALTER TABLE payment_dispatch_operations ADD COLUMN IF NOT EXISTS {name}"
                f" {column_type}"
            )
        )
    connection.commit()


def disposable_postgres_url() -> str:
    """Return the guarded disposable PostgreSQL URL, or skip when it is not configured."""

    raw_url = os.environ.get(POSTGRES_URL_ENV, "").strip()
    if not raw_url:
        # CI greps for this message to fail the build if PostgreSQL tests are skipped.
        pytest.skip(f"{POSTGRES_URL_ENV} is not set; PostgreSQL schema tests skipped")

    try:
        approved_target(raw_url)
    except UnsafeDatabaseTargetError as exc:
        pytest.fail(f"{POSTGRES_URL_ENV} is not an approved disposable test database: {exc}")
    return raw_url


VERIFIED_REQUESTER_SUBJECT = "verified-requester-e33b"
"""Requester recorded by ``link_verified_admission``; distinct from every test approver."""


def link_verified_admission(
    session_factory: object,
    approval_id: str,
    *,
    issuer: str | None = None,
    subject: str = VERIFIED_REQUESTER_SUBJECT,
    principal_type: str = "application",
    requester_type: str = "operator",
) -> None:
    """Record the admission that binds a pending approval to a verified requester.

    Since E3.3b, preparation requires the persisted admission of a verified (OIDC JWKS)
    requester who is not among the approvers. Tests that create durable approvals
    directly call this right after creating the approval, as admission would. Admission
    binds an intent key to exactly one approval, so a second approval for an already
    admitted intent is left unlinked (and is never preparable).

    Since issue #48 the admission also establishes the request's owner issuer: only a
    verified human approver of ``issuer`` (default: the verified test issuer) may read
    or decide it. ``requester_type="mcp_agent"`` records an ownerless request.
    """

    from app.storage.models import ApprovalRequestModel, PaymentIntentAdmissionModel
    from sqlalchemy import func
    from tests.identity_fixtures import VERIFIED_TEST_ISSUER

    with session_factory() as session, session.begin():  # type: ignore[operator]
        approval = session.get(ApprovalRequestModel, approval_id)
        assert approval is not None
        intent_key = approval.payment_payload["idempotency_key"]
        if session.get(PaymentIntentAdmissionModel, intent_key) is not None:
            return
        session.add(
            PaymentIntentAdmissionModel(
                intent_key=intent_key,
                approval_id=approval_id,
                payload_hash=approval.payload_hash,
                amount=approval.payment_payload["amount"],
                currency="KES",
                requester_type=requester_type,
                requester_issuer=None
                if requester_type == "mcp_agent"
                else (issuer or VERIFIED_TEST_ISSUER),
                requester_subject=None if requester_type == "mcp_agent" else subject,
                requester_principal_type=None if requester_type == "mcp_agent" else principal_type,
                admitted_at=func.clock_timestamp(),
            )
        )


def create_owned_approval(
    repository: Any, *, owner_issuer: str | None = None, **values: Any
) -> Any:
    """Create a durable approval request that carries its own owner (issue #48).

    Ownership comes only from an operator admission, whose intent key must equal the
    payload's ``idempotency_key`` and is unique. For an ownable payment request
    (``initiate_stk_push`` with a string idempotency key and an integer amount) the key
    is made unique and an admission by the verified test requester (issuer
    ``owner_issuer``, default ``VERIFIED_TEST_ISSUER``) is linked, so verified human
    approvers of that issuer may decide it. Any other request is created unchanged and
    stays ownerless.
    """

    payload = values.get("payload")
    amount = payload.get("amount") if isinstance(payload, dict) else None
    ownable = (
        values.get("action") == "initiate_stk_push"
        and isinstance(payload, dict)
        and isinstance(payload.get("idempotency_key"), str)
        and isinstance(amount, int)
        and not isinstance(amount, bool)
    )
    if ownable:
        assert isinstance(payload, dict)
        values["payload"] = {
            **payload,
            "idempotency_key": f"{payload['idempotency_key']}-{uuid4().hex[:12]}",
        }
    record = repository.create(**values)
    if ownable:
        link_verified_admission(
            repository._session_factory,  # noqa: SLF001
            record.approval.approval_id,
            issuer=owner_issuer,
        )
    return record


def approve_historically(
    session_factory: Any,
    approval_id: str,
    *,
    issuer: str | None = None,
    subject: str | None = None,
    decision: str = "approve",
) -> None:
    """Record a human approval as it could have been recorded before issue #48.

    Direct SQL, through the existing triggers (an append-only decision and the pending
    -> approved transition), bypassing today's owner check. Used only to model historical
    approvals of requests that no longer accept decisions (ownerless, cross-issuer or
    malformed), so later stages can be shown to refuse them on their own.
    """

    from app.storage.models import ApprovalDecisionModel, ApprovalRequestModel
    from sqlalchemy import func, update
    from tests.identity_fixtures import VERIFIED_TEST_ISSUER

    with session_factory() as session, session.begin():
        approval = session.get(ApprovalRequestModel, approval_id)
        assert approval is not None and approval.status == "pending"
        session.add(
            ApprovalDecisionModel(
                decision_id=str(uuid4()),
                approval_id=approval_id,
                payload_hash=approval.payload_hash,
                decision=decision,
                reviewer_issuer=issuer or VERIFIED_TEST_ISSUER,
                reviewer_subject=subject or f"historical-approver-{uuid4().hex[:8]}",
                reviewer_email=None,
                reviewer_display_name="Historical Approver",
                reviewer_roles=["approver"],
                authentication_method="oidc_jwks",
                principal_type="human",
                comment=None,
                correlation_id=None,
                decided_at=func.clock_timestamp(),
            )
        )
        session.flush()
        session.execute(
            update(ApprovalRequestModel)
            .where(ApprovalRequestModel.approval_id == approval_id)
            .values(
                status="approved" if decision == "approve" else "rejected",
                resolved_at=func.clock_timestamp(),
                version=approval.version + 1,
            )
            .execution_options(synchronize_session=False)
        )


def decide_owned_or_historically(
    repository: Any, approval_id: str, reviewer: Any, decision: str = "approve"
) -> None:
    """Decide through the repository, or historically when the request has no owner.

    Requests with a proven owner (issue #48) are decided normally, so every decision
    rule still applies. Requests that can no longer be decided (ownerless: ``mcp_agent``,
    no admission, a malformed payload, another action, or a second approval for an
    already admitted intent) get the decision recorded as before issue #48, so tests can
    show that preparation and execution refuse such historical data on their own.
    """

    from app.approvals.request_scope import owner_issuer

    with repository._session_factory() as session:  # noqa: SLF001
        owner = owner_issuer(session, approval_id)
    if owner is None:
        approve_historically(
            repository._session_factory,  # noqa: SLF001
            approval_id,
            issuer=reviewer.issuer,
            subject=reviewer.subject,
            decision=decision,
        )
        return
    repository.record_decision(approval_id, reviewer=reviewer, decision=decision)
