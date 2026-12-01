"""Create the authoritative CheckoutRequestID ownership registry (Slice E3.5b).

An STK callback is attributed by its ``CheckoutRequestID`` alone, and that identifier
can be persisted by two unrelated tables: a legacy ``transactions`` row and a governed
``payment_dispatch_operations`` row. Before this migration nothing stopped both tables
(or two dispatches) from holding the same identifier, and callback ownership was a set
of unlocked lookups that a concurrent writer could invalidate before the callback was
recorded.

``payment_checkout_ownership`` makes one owner per identifier a database guarantee:

* ``checkout_request_id`` is the primary key, so one identifier has exactly one owner
  across both tables; ``(owner_type, owner_id)`` is unique, so one record owns at most
  one identifier.
* Rows are append-only: no UPDATE, DELETE or TRUNCATE. Ownership never moves, and an
  identifier is never released for reuse.
* A row must reference a record that carries the identifier; a forged or dangling
  registration is refused.

On PostgreSQL, triggers on the owning tables register the identifier in the same
statement that persists it, so a committed identifier always has its ownership row and a
failed registration rolls back the write:

* ``transactions``: every insert registers ``(checkout_request_id, 'legacy_transaction',
  transaction_id)``; ``checkout_request_id`` and ``transaction_id`` become immutable.
* ``payment_dispatch_operations``: setting a non-null ``checkout_request_id`` registers
  ``(checkout_request_id, 'governed_dispatch', operation_id)``; once set it never
  changes (terminal rows were already frozen by 0015).

Registering an identifier already owned by the same record is idempotent; one owned by a
different record fails with ``unique_violation`` and nothing is written. A concurrent
registration of the same identifier waits for the first and then fails.

**Backfill.** Existing identifiers are registered from both tables after taking SHARE
ROW EXCLUSIVE locks that block concurrent writers until the migration commits. The
migration refuses (and changes nothing) when existing data cannot be attributed safely:
an identifier held by more than one legacy transaction, by more than one dispatch, by a
legacy transaction *and* a dispatch, or an empty identifier. It never chooses an owner,
deletes, rewrites or merges a financial record; an operator must resolve the conflict
first. Evidence tables are not touched.

The table is portable; the triggers (and therefore enforcement) are PostgreSQL only, as
for every other guard in this schema.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_payment_checkout_ownership"
down_revision = "0016_payment_intent_admissions"
branch_labels = None
depends_on = None

TABLE = "payment_checkout_ownership"
LEGACY_OWNER = "legacy_transaction"
GOVERNED_OWNER = "governed_dispatch"

POSTGRES_FUNCTIONS = (
    f"""
    CREATE FUNCTION payment_checkout_ownership_guard() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP <> 'INSERT' THEN
            RAISE EXCEPTION 'payment_checkout_ownership rows cannot be changed or removed'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.owner_type = '{LEGACY_OWNER}' THEN
            IF NOT EXISTS (
                SELECT 1 FROM transactions
                WHERE transaction_id = NEW.owner_id
                  AND checkout_request_id = NEW.checkout_request_id
            ) THEN
                RAISE EXCEPTION 'ownership must reference a transaction carrying the identifier'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        ELSIF NEW.owner_type = '{GOVERNED_OWNER}' THEN
            IF NOT EXISTS (
                SELECT 1 FROM payment_dispatch_operations
                WHERE operation_id = NEW.owner_id
                  AND checkout_request_id = NEW.checkout_request_id
            ) THEN
                RAISE EXCEPTION 'ownership must reference a dispatch carrying the identifier'
                    USING ERRCODE = 'restrict_violation';
            END IF;
        ELSE
            RAISE EXCEPTION 'unknown ownership type'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
    f"""
    CREATE FUNCTION payment_checkout_ownership_register(
        identifier text, kind text, owner text
    ) RETURNS void
    LANGUAGE plpgsql AS $$
    DECLARE
        existing_type text;
        existing_owner text;
    BEGIN
        INSERT INTO {TABLE} (checkout_request_id, owner_type, owner_id)
        VALUES (identifier, kind, owner)
        ON CONFLICT (checkout_request_id) DO NOTHING;
        -- A new statement: under READ COMMITTED it sees a concurrent registration that
        -- committed while the insert above waited for it.
        SELECT owner_type, owner_id INTO existing_type, existing_owner
        FROM {TABLE} WHERE checkout_request_id = identifier;
        IF existing_type IS DISTINCT FROM kind OR existing_owner IS DISTINCT FROM owner THEN
            RAISE EXCEPTION 'duplicate CheckoutRequestID: already owned by another payment'
                USING ERRCODE = 'unique_violation',
                      CONSTRAINT = 'pk_payment_checkout_ownership';
        END IF;
    END;
    $$
    """,
    f"""
    CREATE FUNCTION transactions_checkout_ownership() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'UPDATE' THEN
            IF NEW.checkout_request_id IS DISTINCT FROM OLD.checkout_request_id
                OR NEW.transaction_id IS DISTINCT FROM OLD.transaction_id
            THEN
                RAISE EXCEPTION 'transaction CheckoutRequestID ownership is immutable'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;
        PERFORM payment_checkout_ownership_register(
            NEW.checkout_request_id, '{LEGACY_OWNER}', NEW.transaction_id
        );
        RETURN NEW;
    END;
    $$
    """,
    f"""
    CREATE FUNCTION payment_dispatch_operations_checkout_ownership() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'UPDATE' AND OLD.checkout_request_id IS NOT NULL THEN
            IF NEW.checkout_request_id IS DISTINCT FROM OLD.checkout_request_id THEN
                RAISE EXCEPTION 'dispatch CheckoutRequestID ownership is immutable'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;
        IF NEW.checkout_request_id IS NOT NULL THEN
            PERFORM payment_checkout_ownership_register(
                NEW.checkout_request_id, '{GOVERNED_OWNER}', NEW.operation_id
            );
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

POSTGRES_TRIGGERS = (
    f"""
    CREATE TRIGGER trg_payment_checkout_ownership_guard
    BEFORE INSERT OR UPDATE OR DELETE ON {TABLE}
    FOR EACH ROW EXECUTE FUNCTION payment_checkout_ownership_guard()
    """,
    f"""
    CREATE TRIGGER trg_payment_checkout_ownership_no_truncate
    BEFORE TRUNCATE ON {TABLE}
    FOR EACH STATEMENT EXECUTE FUNCTION payment_checkout_ownership_guard()
    """,
    """
    CREATE TRIGGER trg_transactions_checkout_immutable
    BEFORE UPDATE ON transactions
    FOR EACH ROW EXECUTE FUNCTION transactions_checkout_ownership()
    """,
    """
    CREATE TRIGGER trg_transactions_checkout_ownership
    AFTER INSERT ON transactions
    FOR EACH ROW EXECUTE FUNCTION transactions_checkout_ownership()
    """,
    """
    CREATE TRIGGER trg_payment_dispatch_operations_checkout_ownership
    AFTER INSERT OR UPDATE ON payment_dispatch_operations
    FOR EACH ROW EXECUTE FUNCTION payment_dispatch_operations_checkout_ownership()
    """,
)

DROP_TRIGGERS = (
    ("trg_payment_dispatch_operations_checkout_ownership", "payment_dispatch_operations"),
    ("trg_transactions_checkout_ownership", "transactions"),
    ("trg_transactions_checkout_immutable", "transactions"),
    ("trg_payment_checkout_ownership_no_truncate", TABLE),
    ("trg_payment_checkout_ownership_guard", TABLE),
)
DROP_FUNCTIONS = (
    "payment_dispatch_operations_checkout_ownership()",
    "transactions_checkout_ownership()",
    "payment_checkout_ownership_register(text, text, text)",
    "payment_checkout_ownership_guard()",
)

# Each query counts existing identifiers that cannot be attributed to exactly one owner.
UNSAFE_BACKFILL_CHECKS = (
    (
        "identifiers held by more than one legacy transaction",
        "SELECT count(*) FROM (SELECT checkout_request_id FROM transactions"
        " GROUP BY checkout_request_id HAVING count(*) > 1) AS duplicated",
    ),
    (
        "identifiers held by more than one governed dispatch",
        "SELECT count(*) FROM (SELECT checkout_request_id FROM payment_dispatch_operations"
        " WHERE checkout_request_id IS NOT NULL"
        " GROUP BY checkout_request_id HAVING count(*) > 1) AS duplicated",
    ),
    (
        "identifiers held by both a legacy transaction and a governed dispatch",
        "SELECT count(DISTINCT t.checkout_request_id) FROM transactions AS t"
        " JOIN payment_dispatch_operations AS d"
        " ON d.checkout_request_id = t.checkout_request_id",
    ),
    (
        "empty identifiers",
        "SELECT (SELECT count(*) FROM transactions WHERE length(checkout_request_id) = 0)"
        " + (SELECT count(*) FROM payment_dispatch_operations"
        " WHERE checkout_request_id IS NOT NULL AND length(checkout_request_id) = 0)",
    ),
)


class UnsafeOwnershipBackfillError(RuntimeError):
    """Existing records cannot be attributed to exactly one owner; nothing was changed."""


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _refuse_unsafe_backfill() -> None:
    bind = op.get_bind()
    problems = [
        f"{count} {description}"
        for description, query in UNSAFE_BACKFILL_CHECKS
        for count in (int(bind.execute(sa.text(query)).scalar_one()),)
        if count
    ]
    if problems:
        raise UnsafeOwnershipBackfillError(
            "CheckoutRequestID ownership cannot be backfilled safely: "
            + "; ".join(problems)
            + ". No owner is chosen automatically and no record was changed; resolve the"
            " conflicting records before running this migration."
        )


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("checkout_request_id", sa.String(length=128), nullable=False),
        sa.Column("owner_type", sa.String(length=32), nullable=False),
        sa.Column("owner_id", sa.String(length=36), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("checkout_request_id", name="pk_payment_checkout_ownership"),
        sa.UniqueConstraint("owner_type", "owner_id", name="uq_payment_checkout_ownership_owner"),
        sa.CheckConstraint(
            f"owner_type IN ('{LEGACY_OWNER}', '{GOVERNED_OWNER}')",
            name="ck_payment_checkout_ownership_owner_type",
        ),
        sa.CheckConstraint(
            "length(checkout_request_id) > 0 AND length(owner_id) > 0",
            name="ck_payment_checkout_ownership_not_empty",
        ),
    )

    if _is_postgresql():
        # Block concurrent identifier writers until this migration commits.
        op.execute(
            "LOCK TABLE transactions, payment_dispatch_operations IN SHARE ROW EXCLUSIVE MODE"
        )
    _refuse_unsafe_backfill()
    op.execute(
        f"INSERT INTO {TABLE} (checkout_request_id, owner_type, owner_id)"
        f" SELECT checkout_request_id, '{LEGACY_OWNER}', transaction_id FROM transactions"
    )
    op.execute(
        f"INSERT INTO {TABLE} (checkout_request_id, owner_type, owner_id)"
        f" SELECT checkout_request_id, '{GOVERNED_OWNER}', operation_id"
        " FROM payment_dispatch_operations WHERE checkout_request_id IS NOT NULL"
    )

    if _is_postgresql():
        for statement in (*POSTGRES_FUNCTIONS, *POSTGRES_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        for trigger, table in DROP_TRIGGERS:
            op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {table}")
        for function in DROP_FUNCTIONS:
            op.execute(f"DROP FUNCTION IF EXISTS {function}")
    op.drop_table(TABLE)
