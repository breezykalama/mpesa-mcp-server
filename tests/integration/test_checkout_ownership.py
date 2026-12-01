"""PostgreSQL tests for the CheckoutRequestID ownership registry (migration 0017, E3.5b).

``payment_checkout_ownership`` gives every persisted ``CheckoutRequestID`` exactly one
immutable owner across legacy ``transactions`` and governed
``payment_dispatch_operations``. These tests drive the real triggers: repository writes,
direct SQL that bypasses every repository, concurrent writers on separate connections,
and the migration's backfill and refusal rules. Governed dispatches come from the
inactive E3.4b.2 handoff with a fake Daraja client; nothing reaches a network.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from alembic import command
from app.storage.repositories import (
    DuplicateTransactionIntegrityError,
    PostgresTransactionRepository,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.postgres_support import alembic_config, reset_disposable_schema
from tests.integration.postgres_target import verified_connection
from tests.integration.test_execution_handoff import (
    FakeDaraja,
    _accepted,
    _approved,
    _executor,
    _handoff,
    _key,
)
from tests.integration.test_provider_evidence import _dispatched

HEAD = "0017_payment_checkout_ownership"
PREVIOUS = "0016_payment_intent_admissions"
RESTRICT_VIOLATION = "23001"
UNIQUE_VIOLATION = "23505"
COLLISION = "provider_identifier_collision"


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


def _checkout() -> str:
    return f"ws_CO_own_{uuid4().hex}"


def _legacy(session_factory: sessionmaker[Session], checkout: str) -> str:
    return (
        PostgresTransactionRepository(session_factory)
        .save_pending_transaction(
            phone_number="254700000017",
            amount=1_700,
            account_reference="INV-OWNERSHIP",
            description="Legacy payment",
            checkout_request_id=checkout,
            merchant_request_id="legacy-merchant-request",
        )
        .transaction_id
    )


LEGACY_INSERT = (
    "INSERT INTO transactions (transaction_id, provider, rail, checkout_request_id,"
    " merchant_request_id, phone_number, amount, account_reference, description, status,"
    " created_at, updated_at) VALUES (:id, 'daraja', 'mpesa', :checkout, 'direct-merchant',"
    " '254700000017', 1700, 'INV-DIRECT', 'Direct write', 'pending', now(), now())"
)


def _owner(engine: Engine, checkout: str) -> tuple[str, str] | None:
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT owner_type, owner_id FROM payment_checkout_ownership"
                " WHERE checkout_request_id = :checkout"
            ),
            {"checkout": checkout},
        ).one_or_none()
    return None if row is None else (row[0], row[1])


def _dispatch(engine: Engine, approval_id: str) -> dict[str, Any]:
    with engine.connect() as connection:
        return dict(
            connection.execute(
                text(
                    "SELECT operation_id, status, checkout_request_id, failure_classification"
                    " FROM payment_dispatch_operations WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
            .mappings()
            .one()
        )


def _sqlstate(engine: Engine, statement: str, **params: object) -> str | None:
    """Run ``statement`` in its own transaction; return the SQLSTATE it failed with."""

    try:
        with engine.begin() as connection:
            connection.execute(text(statement), params)
    except DBAPIError as exc:
        return getattr(exc.orig, "sqlstate", None)
    return None


# --- Registration through every writer ----------------------------------------------------


def test_every_persisted_identifier_is_registered_to_its_record(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    legacy_checkout = _checkout()
    transaction_id = _legacy(session_factory, legacy_checkout)
    governed_checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=governed_checkout)

    assert _owner(engine, legacy_checkout) == ("legacy_transaction", transaction_id)
    operation = _dispatch(engine, approval_id)
    assert _owner(engine, governed_checkout) == ("governed_dispatch", operation["operation_id"])


def test_dispatch_without_an_identifier_registers_nothing(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    with engine.connect() as connection:
        before = connection.execute(
            text("SELECT count(*) FROM payment_checkout_ownership")
        ).scalar_one()

    approval_id = _dispatched(session_factory, daraja, behavior=lambda: _accepted(""))

    assert _dispatch(engine, approval_id)["status"] == "uncertain"
    with engine.connect() as connection:
        after = connection.execute(
            text("SELECT count(*) FROM payment_checkout_ownership")
        ).scalar_one()
    assert after == before


def test_legacy_repository_cannot_take_a_governed_identifier(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)

    with pytest.raises(DuplicateTransactionIntegrityError):
        _legacy(session_factory, checkout)

    owner = _owner(engine, checkout)
    assert owner == ("governed_dispatch", _dispatch(engine, approval_id)["operation_id"])
    assert PostgresTransactionRepository(session_factory).find_by_checkout_request_id(checkout) is (
        None
    )


def test_dispatch_cannot_take_a_legacy_identifier_and_is_left_for_investigation(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)

    approval_id = _dispatched(session_factory, daraja, checkout=checkout)

    operation = _dispatch(engine, approval_id)
    assert (operation["status"], operation["checkout_request_id"]) == ("uncertain", None)
    assert operation["failure_classification"] == COLLISION
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)
    assert len(daraja.calls) == 1  # nothing resubmitted


# --- Direct writes that bypass every repository -------------------------------------------


def test_direct_legacy_insert_of_a_governed_identifier_is_refused(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout = _checkout()
    _dispatched(session_factory, daraja, checkout=checkout)

    state = _sqlstate(engine, LEGACY_INSERT, id=str(uuid4()), checkout=checkout)

    assert state == UNIQUE_VIOLATION
    assert _owner(engine, checkout) is not None
    assert _owner(engine, checkout)[0] == "governed_dispatch"  # type: ignore[index]


def test_direct_identifier_changes_are_refused(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    legacy_checkout = _checkout()
    transaction_id = _legacy(session_factory, legacy_checkout)
    governed_checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=governed_checkout)

    assert (
        _sqlstate(
            engine,
            "UPDATE transactions SET checkout_request_id = :new WHERE transaction_id = :id",
            new=_checkout(),
            id=transaction_id,
        )
        == RESTRICT_VIOLATION
    )
    assert (
        _sqlstate(
            engine,
            "UPDATE payment_dispatch_operations SET checkout_request_id = :new"
            " WHERE approval_id = :id",
            new=_checkout(),
            id=approval_id,
        )
        == RESTRICT_VIOLATION
    )
    # An ordinary legacy status update is unaffected.
    PostgresTransactionRepository(session_factory).update_transaction_status(
        checkout_request_id=legacy_checkout,
        status="completed",
        result_code=0,
        result_description="ok",
    )
    assert _owner(engine, legacy_checkout) == ("legacy_transaction", transaction_id)
    assert _owner(engine, governed_checkout) == (
        "governed_dispatch",
        _dispatch(engine, approval_id)["operation_id"],
    )


def test_registry_rows_cannot_be_forged_moved_or_removed(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    operation_id = _dispatch(engine, approval_id)["operation_id"]
    other_checkout = _checkout()
    other_transaction = _legacy(session_factory, other_checkout)
    insert = (
        "INSERT INTO payment_checkout_ownership (checkout_request_id, owner_type, owner_id)"
        " VALUES (:checkout, :kind, :owner)"
    )

    # A registration must reference a record that carries the identifier.
    unused = _checkout()
    assert (
        _sqlstate(engine, insert, checkout=unused, kind="governed_dispatch", owner=str(uuid4()))
        == RESTRICT_VIOLATION
    )
    assert (
        _sqlstate(engine, insert, checkout=unused, kind="governed_dispatch", owner=operation_id)
        == RESTRICT_VIOLATION
    )
    assert (
        _sqlstate(engine, insert, checkout=unused, kind="legacy_transaction", owner="missing")
        == RESTRICT_VIOLATION
    )
    # An identifier cannot be registered to a second owner, even one that carries it.
    assert (
        _sqlstate(
            engine, insert, checkout=checkout, kind="legacy_transaction", owner=other_transaction
        )
        == RESTRICT_VIOLATION
    )
    # Registrations never move and are never released.
    for statement in (
        "UPDATE payment_checkout_ownership SET owner_id = :owner WHERE checkout_request_id = :c",
        "UPDATE payment_checkout_ownership SET checkout_request_id = :owner"
        " WHERE checkout_request_id = :c",
        "DELETE FROM payment_checkout_ownership WHERE checkout_request_id = :c AND :owner = :owner",
    ):
        assert _sqlstate(engine, statement, c=checkout, owner=other_transaction) == (
            RESTRICT_VIOLATION
        )
    assert _sqlstate(engine, "TRUNCATE payment_checkout_ownership") == RESTRICT_VIOLATION
    assert _owner(engine, checkout) == ("governed_dispatch", operation_id)
    assert _owner(engine, other_checkout) == ("legacy_transaction", other_transaction)


def test_repeated_registration_is_idempotent_and_another_owner_is_refused(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)
    register = "SELECT payment_checkout_ownership_register(:checkout, :kind, :owner)"

    assert (
        _sqlstate(
            engine, register, checkout=checkout, kind="legacy_transaction", owner=transaction_id
        )
        is None
    )
    # No other record can carry an owned identifier, so a second owner is refused by the
    # registry's own guard before the conflict check. (A genuine competing owner, one
    # whose row carries the identifier, fails with unique_violation: see the concurrency
    # tests, where the application recognises it as an identifier collision.)
    assert (
        _sqlstate(engine, register, checkout=checkout, kind="legacy_transaction", owner="other")
        == RESTRICT_VIOLATION
    )
    assert (
        _sqlstate(
            engine, register, checkout=checkout, kind="governed_dispatch", owner=transaction_id
        )
        == RESTRICT_VIOLATION
    )
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)


# --- Concurrent writers on separate connections --------------------------------------------


def _wait_for_lock_wait(engine: Engine, timeout: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout
    with engine.connect() as connection:
        while time.monotonic() < deadline:
            waiting = connection.execute(
                text("SELECT count(*) FROM pg_locks WHERE NOT granted AND pid <> pg_backend_pid()")
            ).scalar_one()
            if waiting:
                return True
            time.sleep(0.02)
            connection.rollback()
    return False


def _in_thread(target: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    results: list[Any] = []
    thread = threading.Thread(target=lambda: results.append(target()))
    thread.start()
    return thread, results


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_dispatch_registration_waits_for_an_uncommitted_legacy_owner(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja, finish: str
) -> None:
    checkout = _checkout()
    transaction_id = str(uuid4())
    holder: Connection = engine.connect()
    try:
        holder.execute(text(LEGACY_INSERT), {"id": transaction_id, "checkout": checkout})
        thread, results = _in_thread(
            lambda: _dispatched(session_factory, daraja, checkout=checkout)
        )
        # The dispatch cannot record its outcome while another transaction holds the
        # identifier, uncommitted.
        assert _wait_for_lock_wait(engine)
        assert thread.is_alive()
        holder.commit() if finish == "commit" else holder.rollback()
    finally:
        holder.close()
    thread.join(10)
    (approval_id,) = results

    operation = _dispatch(engine, approval_id)
    if finish == "commit":
        assert (operation["status"], operation["checkout_request_id"]) == ("uncertain", None)
        assert operation["failure_classification"] == COLLISION
        assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)
    else:
        # The failed legacy write released nothing it never owned: the dispatch owns it.
        assert (operation["status"], operation["checkout_request_id"]) == (
            "acknowledged",
            checkout,
        )
        assert _owner(engine, checkout) == ("governed_dispatch", operation["operation_id"])
    assert len(daraja.calls) == 1


def test_concurrent_dispatches_given_one_identifier_have_exactly_one_owner(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout = _checkout()
    approvals = [_approved(session_factory), _approved(session_factory)]
    daraja.behavior = lambda: _accepted(checkout)
    daraja.gate = threading.Event()

    def dispatch(approval_id: str) -> Callable[[], Any]:
        return lambda: _handoff(session_factory, daraja).execute(
            approval_id, executor=_executor(), submission_key=_key()
        )

    threads = [_in_thread(dispatch(approval_id))[0] for approval_id in approvals]
    deadline = time.monotonic() + 10
    while len(daraja.calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(daraja.calls) == 2
    daraja.gate.set()  # both provider responses return at once
    for thread in threads:
        thread.join(10)

    operations = [_dispatch(engine, approval_id) for approval_id in approvals]
    assert sorted(operation["status"] for operation in operations) == [
        "acknowledged",
        "uncertain",
    ]
    (winner,) = [operation for operation in operations if operation["status"] == "acknowledged"]
    (loser,) = [operation for operation in operations if operation["status"] == "uncertain"]
    assert winner["checkout_request_id"] == checkout
    assert (loser["checkout_request_id"], loser["failure_classification"]) == (None, COLLISION)
    assert _owner(engine, checkout) == ("governed_dispatch", winner["operation_id"])
    assert len(daraja.calls) == 2  # neither payment is resubmitted


# --- Migration backfill ------------------------------------------------------------------


@pytest.fixture
def at_previous_revision(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], None]]:
    """Downgrade to 0016; yield an upgrade-to-0017 callable; always restore a fresh head."""

    def migrate(target: str, *, down: bool = False) -> None:
        with verified_connection(postgres_url) as connection:
            config = alembic_config(postgres_url, monkeypatch, connection=connection)
            (command.downgrade if down else command.upgrade)(config, target)

    migrate(PREVIOUS, down=True)
    try:
        yield lambda: migrate(HEAD)
    finally:
        reset_disposable_schema(postgres_url, monkeypatch)


def _revision(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.execute(text("SELECT version_num FROM alembic_version")).scalar())


def _registry_exists(engine: Engine) -> bool:
    with engine.connect() as connection:
        return bool(
            connection.execute(
                text("SELECT to_regclass('payment_checkout_ownership') IS NOT NULL")
            ).scalar()
        )


def _refused(upgrade: Callable[[], None], engine: Engine, problem: str) -> None:
    with pytest.raises(Exception, match="cannot be backfilled safely") as refused:
        upgrade()
    assert problem in str(refused.value)
    assert "No owner is chosen automatically" in str(refused.value)
    assert _revision(engine) == PREVIOUS
    assert not _registry_exists(engine)


def test_backfill_registers_valid_historical_records(
    at_previous_revision: Callable[[], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    legacy_checkout = _checkout()
    transaction_id = _legacy(session_factory, legacy_checkout)
    governed_checkout = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=governed_checkout)
    uncertain = _dispatched(session_factory, daraja, behavior=lambda: _accepted(""))

    at_previous_revision()

    assert _revision(engine) == HEAD
    assert _owner(engine, legacy_checkout) == ("legacy_transaction", transaction_id)
    assert _owner(engine, governed_checkout) == (
        "governed_dispatch",
        _dispatch(engine, approval_id)["operation_id"],
    )
    with engine.connect() as connection:
        registered, holders = connection.execute(
            text(
                "SELECT (SELECT count(*) FROM payment_checkout_ownership),"
                " (SELECT count(*) FROM transactions)"
                " + (SELECT count(*) FROM payment_dispatch_operations"
                " WHERE checkout_request_id IS NOT NULL)"
            )
        ).one()
    assert registered == holders  # every historical identifier, and nothing else
    assert _dispatch(engine, uncertain)["checkout_request_id"] is None
    # Enforcement applies to backfilled identifiers.
    with pytest.raises(DuplicateTransactionIntegrityError):
        _legacy(session_factory, governed_checkout)


def test_backfill_refuses_an_identifier_held_by_two_dispatches(
    at_previous_revision: Callable[[], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    shared = _checkout()
    first = _dispatched(session_factory, daraja, checkout=shared)
    second = _dispatched(session_factory, daraja, checkout=shared)  # allowed before 0017
    before = (_dispatch(engine, first), _dispatch(engine, second))

    _refused(at_previous_revision, engine, "1 identifiers held by more than one governed dispatch")

    assert (_dispatch(engine, first), _dispatch(engine, second)) == before


def test_backfill_refuses_an_identifier_shared_across_domains(
    at_previous_revision: Callable[[], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    shared = _checkout()
    approval_id = _dispatched(session_factory, daraja, checkout=shared)
    _legacy(session_factory, shared)  # allowed before 0017
    before = _dispatch(engine, approval_id)

    _refused(
        at_previous_revision,
        engine,
        "1 identifiers held by both a legacy transaction and a governed dispatch",
    )

    assert _dispatch(engine, approval_id) == before
    repository = PostgresTransactionRepository(session_factory)
    assert repository.find_by_checkout_request_id(shared) is not None


def test_backfill_refuses_an_empty_identifier(
    at_previous_revision: Callable[[], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    transaction_id = _legacy(session_factory, "")

    _refused(at_previous_revision, engine, "1 empty identifiers")

    assert PostgresTransactionRepository(session_factory).get_transaction(transaction_id)


def test_duplicate_legacy_identifiers_were_already_impossible(
    at_previous_revision: Callable[[], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    # The backfill also refuses duplicate legacy identifiers, but the unique constraint
    # on transactions.checkout_request_id (since 0001) means none can exist.
    checkout = _checkout()
    _legacy(session_factory, checkout)
    with pytest.raises(DuplicateTransactionIntegrityError):
        _legacy(session_factory, checkout)

    at_previous_revision()

    assert _revision(engine) == HEAD
