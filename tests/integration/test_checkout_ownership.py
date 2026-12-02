"""PostgreSQL tests for the CheckoutRequestID ownership registry (migrations 0017-0018, E3.5b).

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
from app.callbacks.governed import GovernedCallbackIntake
from app.storage.models import TransactionModel
from app.storage.repositories import (
    DuplicateTransactionIntegrityError,
    PostgresTransactionRepository,
)
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.postgres_support import (
    add_current_dispatch_columns,
    alembic_config,
    reset_disposable_schema,
)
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

OWNERSHIP = "0017_payment_checkout_ownership"
RETENTION = "0018_retain_legacy_owners"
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
            config = alembic_config(
                postgres_url,
                monkeypatch,
                connection=connection,
                discard_dispatch_account_scope=True,
            )
            (command.downgrade if down else command.upgrade)(config, target)
            if down:
                add_current_dispatch_columns(connection)

    migrate(PREVIOUS, down=True)
    try:
        yield lambda: migrate(OWNERSHIP)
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

    assert _revision(engine) == OWNERSHIP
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

    assert _revision(engine) == OWNERSHIP


# --- Retention of registered legacy owners (migration 0018, Codex P2 on PR #27) -----------

DANGLING = (
    "SELECT count(*) FROM payment_checkout_ownership AS o WHERE NOT EXISTS ("
    " SELECT 1 FROM transactions AS t WHERE o.owner_type = 'legacy_transaction'"
    " AND t.transaction_id = o.owner_id AND t.checkout_request_id = o.checkout_request_id)"
    " AND NOT EXISTS (SELECT 1 FROM payment_dispatch_operations AS d"
    " WHERE o.owner_type = 'governed_dispatch' AND d.operation_id = o.owner_id"
    " AND d.checkout_request_id = o.checkout_request_id)"
)
UNREGISTERED_LEGACY = (
    "SELECT count(*) FROM transactions AS t WHERE NOT EXISTS ("
    " SELECT 1 FROM payment_checkout_ownership AS o"
    " WHERE o.owner_type = 'legacy_transaction' AND o.owner_id = t.transaction_id)"
)
RETENTION_TRIGGERS = {
    "trg_transactions_retain_registered_owner",
    "trg_transactions_no_truncate_registered_owners",
}


def _count(engine: Engine, query: str) -> int:
    with engine.connect() as connection:
        return int(connection.execute(text(query)).scalar_one())


def _transaction_exists(engine: Engine, transaction_id: str) -> bool:
    with engine.connect() as connection:
        return (
            connection.execute(
                text("SELECT 1 FROM transactions WHERE transaction_id = :id"),
                {"id": transaction_id},
            ).scalar()
            is not None
        )


def test_direct_delete_of_a_registered_legacy_owner_is_refused(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)

    for statement in (
        "DELETE FROM transactions WHERE transaction_id = :id",
        "DELETE FROM transactions WHERE checkout_request_id = :checkout AND :id = :id",
    ):
        assert _sqlstate(engine, statement, id=transaction_id, checkout=checkout) == (
            RESTRICT_VIOLATION
        )

    assert _transaction_exists(engine, transaction_id)
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)
    assert _count(engine, DANGLING) == 0


def test_orm_delete_of_a_registered_legacy_owner_is_refused(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)

    with session_factory() as session:
        model = session.get(TransactionModel, transaction_id)
        assert model is not None
        session.delete(model)
        with pytest.raises(DBAPIError) as refused:
            session.commit()
        session.rollback()
    assert getattr(refused.value.orig, "sqlstate", None) == RESTRICT_VIOLATION

    assert _transaction_exists(engine, transaction_id)
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)


def test_truncate_is_refused_while_any_legacy_owner_is_registered(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)
    before = _count(engine, "SELECT count(*) FROM transactions")

    assert _sqlstate(engine, "TRUNCATE transactions") == RESTRICT_VIOLATION
    assert _sqlstate(engine, "TRUNCATE transactions CASCADE") == RESTRICT_VIOLATION
    assert _sqlstate(engine, "TRUNCATE transactions, audit_events") == RESTRICT_VIOLATION

    assert _count(engine, "SELECT count(*) FROM transactions") == before
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)


def test_no_foreign_key_can_cascade_a_delete_into_transactions(engine: Engine) -> None:
    # The row trigger fires for deletes issued by foreign-key actions too; today no
    # constraint references transactions, so no cascade path exists at all.
    with engine.connect() as connection:
        referencing = connection.execute(
            text(
                "SELECT conname FROM pg_constraint"
                " WHERE contype = 'f' AND confrelid = 'transactions'::regclass"
            )
        ).all()
    assert referencing == []


def test_refused_delete_rolls_back_its_transaction_and_ownership_still_resolves(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)
    added_checkout = _checkout()
    added_id = str(uuid4())

    with pytest.raises(DBAPIError), engine.begin() as connection:
        connection.execute(text(LEGACY_INSERT), {"id": added_id, "checkout": added_checkout})
        connection.execute(
            text("DELETE FROM transactions WHERE transaction_id = :id"), {"id": transaction_id}
        )

    # The whole transaction rolled back: the new record and its registration are gone,
    # the protected record and its registration are untouched.
    assert not _transaction_exists(engine, added_id)
    assert _owner(engine, added_checkout) is None
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)
    callback = {"Body": {"stkCallback": {"CheckoutRequestID": checkout}}}
    ownership = GovernedCallbackIntake(session_factory=session_factory).resolve(callback)
    assert (ownership.owner, ownership.reason) == ("legacy", "legacy_transaction")
    updated = PostgresTransactionRepository(session_factory).update_transaction_status(
        checkout_request_id=checkout, status="completed", result_code=0, result_description="ok"
    )
    assert updated is not None and updated.status == "completed"


def test_every_legacy_transaction_is_a_registered_owner(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    # 0018 does not refuse deleting an unregistered legacy row, but 0017 registers every
    # legacy row on insert and backfilled every earlier one, so none can exist: in
    # practice every legacy transaction is now retained.
    _legacy(session_factory, _checkout())
    assert _count(engine, "SELECT count(*) FROM transactions") > 0
    assert _count(engine, UNREGISTERED_LEGACY) == 0


def test_concurrent_deletes_leave_no_dangling_registration(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    committed = _checkout()
    committed_id = _legacy(session_factory, committed)
    pending = _checkout()
    pending_id = str(uuid4())
    states: list[str | None] = []
    lock = threading.Lock()

    def delete_both() -> None:
        state = _sqlstate(
            engine,
            "DELETE FROM transactions WHERE transaction_id IN (:a, :b)",
            a=committed_id,
            b=pending_id,
        )
        with lock:
            states.append(state)

    holder = engine.connect()
    try:
        # One owner is still uncommitted while four deleters race for both rows.
        holder.execute(text(LEGACY_INSERT), {"id": pending_id, "checkout": pending})
        workers = [threading.Thread(target=delete_both) for _ in range(4)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(10)
        holder.commit()
    finally:
        holder.close()

    assert states == [RESTRICT_VIOLATION] * 4
    assert _transaction_exists(engine, committed_id) and _transaction_exists(engine, pending_id)
    assert _owner(engine, committed) == ("legacy_transaction", committed_id)
    assert _owner(engine, pending) == ("legacy_transaction", pending_id)
    assert _count(engine, DANGLING) == 0


@pytest.fixture
def at_ownership_revision(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], None]]:
    """Downgrade to 0017; yield a migrate-to-revision callable; always restore a fresh head."""

    def migrate(target: str) -> None:
        with verified_connection(postgres_url) as connection:
            config = alembic_config(
                postgres_url,
                monkeypatch,
                connection=connection,
                discard_dispatch_account_scope=True,
            )
            if target == OWNERSHIP:
                command.downgrade(config, target)
                add_current_dispatch_columns(connection)
            else:
                command.upgrade(config, target)

    migrate(OWNERSHIP)
    try:
        yield migrate
    finally:
        reset_disposable_schema(postgres_url, monkeypatch)


def _retention_triggers(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT tgname FROM pg_trigger"
                    " WHERE tgrelid = 'transactions'::regclass AND tgname = ANY(:names)"
                ),
                {"names": sorted(RETENTION_TRIGGERS)},
            ).scalars()
        )


def test_upgrade_from_0017_retains_existing_owners_and_downgrade_removes_only_retention(
    at_ownership_revision: Callable[[str], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)  # registered by 0017
    governed = _checkout()
    _dispatched(session_factory, daraja, checkout=governed)
    assert _retention_triggers(engine) == set()

    at_ownership_revision(RETENTION)

    assert _revision(engine) == RETENTION
    assert _retention_triggers(engine) == RETENTION_TRIGGERS
    statement = "DELETE FROM transactions WHERE transaction_id = :id"
    assert _sqlstate(engine, statement, id=transaction_id) == RESTRICT_VIOLATION

    at_ownership_revision(OWNERSHIP)  # disposable environment only

    assert _revision(engine) == OWNERSHIP
    assert _retention_triggers(engine) == set()
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)
    # 0017's own protections are untouched by the round trip.
    assert _sqlstate(engine, LEGACY_INSERT, id=str(uuid4()), checkout=governed) == (
        UNIQUE_VIOLATION
    )


def test_upgrade_refuses_a_registration_left_dangling_under_0017(
    at_ownership_revision: Callable[[str], None],
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    checkout = _checkout()
    transaction_id = _legacy(session_factory, checkout)
    # The P2 scenario: under 0017 alone a direct delete commits and strands the row.
    statement = "DELETE FROM transactions WHERE transaction_id = :id"
    assert _sqlstate(engine, statement, id=transaction_id) is None
    assert _count(engine, DANGLING) == 1

    with pytest.raises(Exception, match="ownership is inconsistent") as refused:
        at_ownership_revision(RETENTION)

    assert "1 legacy registrations whose transaction is missing" in str(refused.value)
    assert "No registration is rebuilt or removed automatically" in str(refused.value)
    assert _revision(engine) == OWNERSHIP
    assert _retention_triggers(engine) == set()
    assert _owner(engine, checkout) == ("legacy_transaction", transaction_id)  # not removed


def test_truncate_is_allowed_only_while_no_legacy_owner_is_registered(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    reset_disposable_schema(postgres_url, monkeypatch)  # fresh head, no owners yet

    assert _sqlstate(engine, "TRUNCATE transactions") is None
