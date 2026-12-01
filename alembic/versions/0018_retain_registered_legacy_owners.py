"""Retain legacy transactions that own a registered CheckoutRequestID (Slice E3.5b).

Migration 0017 made ``payment_checkout_ownership`` the single, append-only owner of every
persisted ``CheckoutRequestID``, but it guarded only inserts and identifier updates on
``transactions``. A direct ``DELETE`` or ``TRUNCATE`` of a legacy owner still committed
and left a registration naming a record that no longer exists; because registrations
can never be removed, that dangling row could not be repaired through SQL either.

On PostgreSQL this migration adds:

* a ``BEFORE DELETE`` row trigger that refuses to delete a transaction registered as a
  ``legacy_transaction`` owner. Row triggers also fire for deletes made by foreign-key
  actions, so a cascade cannot bypass it (no foreign key references ``transactions``
  today);
* a ``BEFORE TRUNCATE`` statement trigger. ``TRUNCATE`` fires no row triggers and cannot
  be filtered, so it is refused whenever any legacy owner is registered, including via
  ``TRUNCATE ... CASCADE`` from another table.

A refused statement raises ``restrict_violation`` and rolls back with its transaction, so
the record and its registration are both kept. Status updates and every 0017 trigger are
unchanged. 0017 registers every legacy transaction on insert (and its backfill
registered every earlier one), so in a consistent database every legacy transaction is
retained; a row without a registration could still be deleted, but none can exist.

**Existing data.** Before adding the triggers, both owner tables and the registry are
locked and the migration refuses, changing nothing, if any registration already dangles
(its owner record is missing or no longer carries the identifier), for example after a
legacy delete made while only 0017 was applied. No registration is rebuilt, guessed or
removed; the dangling records must be investigated first.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_retain_legacy_owners"
down_revision = "0017_payment_checkout_ownership"
branch_labels = None
depends_on = None

LEGACY_OWNER = "legacy_transaction"
GOVERNED_OWNER = "governed_dispatch"

POSTGRES_FUNCTIONS = (
    f"""
    CREATE FUNCTION transactions_retain_registered_owner() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'TRUNCATE' THEN
            IF EXISTS (
                SELECT 1 FROM payment_checkout_ownership WHERE owner_type = '{LEGACY_OWNER}'
            ) THEN
                RAISE EXCEPTION 'registered CheckoutRequestID owners cannot be truncated'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NULL;
        END IF;
        IF EXISTS (
            SELECT 1 FROM payment_checkout_ownership
            WHERE owner_type = '{LEGACY_OWNER}' AND owner_id = OLD.transaction_id
        ) THEN
            RAISE EXCEPTION 'transaction owning a registered CheckoutRequestID cannot be deleted'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END;
    $$
    """,
)

POSTGRES_TRIGGERS = (
    """
    CREATE TRIGGER trg_transactions_retain_registered_owner
    BEFORE DELETE ON transactions
    FOR EACH ROW EXECUTE FUNCTION transactions_retain_registered_owner()
    """,
    """
    CREATE TRIGGER trg_transactions_no_truncate_registered_owners
    BEFORE TRUNCATE ON transactions
    FOR EACH STATEMENT EXECUTE FUNCTION transactions_retain_registered_owner()
    """,
)

DANGLING_REGISTRATIONS = (
    (
        "legacy registrations whose transaction is missing or no longer carries the identifier",
        "SELECT count(*) FROM payment_checkout_ownership AS o"
        f" WHERE o.owner_type = '{LEGACY_OWNER}' AND NOT EXISTS ("
        " SELECT 1 FROM transactions AS t WHERE t.transaction_id = o.owner_id"
        " AND t.checkout_request_id = o.checkout_request_id)",
    ),
    (
        "governed registrations whose dispatch is missing or no longer carries the identifier",
        "SELECT count(*) FROM payment_checkout_ownership AS o"
        f" WHERE o.owner_type = '{GOVERNED_OWNER}' AND NOT EXISTS ("
        " SELECT 1 FROM payment_dispatch_operations AS d WHERE d.operation_id = o.owner_id"
        " AND d.checkout_request_id = o.checkout_request_id)",
    ),
)


class DanglingOwnershipError(RuntimeError):
    """A registration names a record that no longer holds it; nothing was changed."""


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _refuse_dangling_registrations() -> None:
    bind = op.get_bind()
    problems = [
        f"{count} {description}"
        for description, query in DANGLING_REGISTRATIONS
        for count in (int(bind.execute(sa.text(query)).scalar_one()),)
        if count
    ]
    if problems:
        raise DanglingOwnershipError(
            "CheckoutRequestID ownership is inconsistent: "
            + "; ".join(problems)
            + ". No registration is rebuilt or removed automatically and no record was"
            " changed; investigate the affected payments before running this migration."
        )


def upgrade() -> None:
    if _is_postgresql():
        # No owner or registration may change between the check and the new triggers.
        op.execute(
            "LOCK TABLE transactions, payment_dispatch_operations, payment_checkout_ownership"
            " IN SHARE ROW EXCLUSIVE MODE"
        )
    _refuse_dangling_registrations()
    if _is_postgresql():
        for statement in (*POSTGRES_FUNCTIONS, *POSTGRES_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        op.execute(
            "DROP TRIGGER IF EXISTS trg_transactions_no_truncate_registered_owners ON transactions"
        )
        op.execute(
            "DROP TRIGGER IF EXISTS trg_transactions_retain_registered_owner ON transactions"
        )
        op.execute("DROP FUNCTION IF EXISTS transactions_retain_registered_owner()")
