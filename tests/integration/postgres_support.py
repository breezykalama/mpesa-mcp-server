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

import pytest
from alembic import command
from alembic.config import Config
from app.config import get_settings
from sqlalchemy import Connection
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
    return config


def reset_disposable_schema(database_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the disposable database to a fresh head schema, only once authorized.

    The target is validated statically before any connection exists and live on the
    connection that then runs the downgrade and upgrade; nothing destructive can run
    before, or on any other connection than, the verified one.
    """

    with verified_connection(database_url) as connection:
        config = alembic_config(database_url, monkeypatch, connection=connection)
        command.downgrade(config, "base")
        command.upgrade(config, "head")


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


def link_verified_admission(session_factory: object, approval_id: str) -> None:
    """Record the admission that binds a pending approval to a verified requester.

    Since E3.3b, preparation requires the persisted admission of a verified (OIDC JWKS)
    requester who is not among the approvers. Tests that create durable approvals
    directly call this right after creating the approval, as admission would. Admission
    binds an intent key to exactly one approval, so a second approval for an already
    admitted intent is left unlinked (and is never preparable).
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
                requester_type="operator",
                requester_issuer=VERIFIED_TEST_ISSUER,
                requester_subject=VERIFIED_REQUESTER_SUBJECT,
                requester_principal_type="application",
                admitted_at=func.clock_timestamp(),
            )
        )
