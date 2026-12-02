"""Bind every new dispatch reservation to an immutable account scope (E3.6b.3a).

A governed payment must record *which provider account* it was sent through, so that
reconciliation never reconstructs it from configuration that may have changed since.
This migration adds the ``IntegrationAccountScope`` (``app/payments/account_scope.py``)
to ``payment_dispatch_operations``:

* ``account_scope_version``, ``account_provider``, ``account_rail``,
  ``account_environment``, ``account_integration_id``, ``account_collection_id``,
  ``account_transaction_type`` and ``account_scope_hash``. No credential of any kind.
* A portable CHECK: either every scope column is NULL (a row from before this
  migration, whose account is **unknown**) or all are present and well formed.
* A partial index for future reconciliation lookups. No uniqueness: one account serves
  many payments.

On PostgreSQL the existing guard function (migration 0015, not rewritten) is replaced
by the same function with the smallest additions:

* INSERT requires a complete scope whose fields match ``[A-Za-z0-9_.:-]{1,64}``, whose
  hash equals the SHA-256 of its canonical JSON (recomputed here), and whose provider
  and rail equal the execution attempt's;
* the scope columns join the immutable identity, so no update can change them, including
  NULL to a value;
* a reservation without a scope can never move to ``dispatch_started``.

Every other check of 0015 is kept verbatim (``tests`` compare the two bodies).

**Existing rows.** Nothing is backfilled: rows from before this migration keep NULL and
stay unknown. Current configuration is never used to infer their account.

**Downgrade** restores the 0015 function exactly and drops the columns, which would
destroy attribution. It therefore refuses while any row has a scope, unless the caller
explicitly sets ``config.attributes["discard_dispatch_account_scope"] = True``; only the
test harness does so, after its target guard verified a disposable database.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "0021_bind_dispatch_account_scope"
down_revision = "0020_full_correlation_check"
branch_labels = None
depends_on = None

TABLE = "payment_dispatch_operations"
SCOPE_CHECK = "ck_payment_dispatch_operations_account_scope"
SCOPE_INDEX = "ix_payment_dispatch_operations_account_scope"
DISCARD_SCOPE_ATTRIBUTE = "discard_dispatch_account_scope"
SCOPE_COLUMNS = (
    "account_scope_version",
    "account_provider",
    "account_rail",
    "account_environment",
    "account_integration_id",
    "account_collection_id",
    "account_transaction_type",
    "account_scope_hash",
)
_TEXT_COLUMNS = (
    "account_provider",
    "account_rail",
    "account_integration_id",
    "account_collection_id",
    "account_transaction_type",
)

# The canonical JSON of app.payments.account_scope.IntegrationAccountScope (sorted keys,
# no spaces). Every text field is limited to [A-Za-z0-9_.:-], so no JSON escaping can
# differ between Python and this expression.
SCOPE_HASH = (
    "encode(sha256(convert_to("
    """'{"collection_account":"' || NEW.account_collection_id"""
    """ || '","environment":"' || NEW.account_environment"""
    """ || '","integration_account":"' || NEW.account_integration_id"""
    """ || '","provider":"' || NEW.account_provider"""
    """ || '","rail":"' || NEW.account_rail"""
    """ || '","scope_version":' || NEW.account_scope_version::text"""
    """ || ',"transaction_type":"' || NEW.account_transaction_type || '"}'"""
    ", 'UTF8')), 'hex')"
)

SCOPE_COMPLETE = (
    # Portable SQL (migrations also run on SQLite); COALESCE so NULL never passes.
    "COALESCE("
    "(" + " AND ".join(f"{c} IS NULL" for c in SCOPE_COLUMNS) + ")"
    " OR ("
    + " AND ".join(f"{c} IS NOT NULL" for c in SCOPE_COLUMNS)
    + " AND account_scope_version = 1"
    " AND account_environment IN ('mock', 'sandbox', 'production')"
    + "".join(f" AND length({c}) BETWEEN 1 AND 64" for c in _TEXT_COLUMNS)
    + " AND length(account_scope_hash) = 64)"
    ", FALSE)"
)

STRICT_FUNCTION = """
    CREATE OR REPLACE FUNCTION payment_dispatch_operations_guard() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'payment_dispatch_operations rows cannot be deleted'
                USING ERRCODE = 'restrict_violation';
        END IF;

        IF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'reserved' THEN
                RAISE EXCEPTION 'dispatch operations must be inserted as reserved'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_preparations
                WHERE preparation_id = NEW.preparation_id
                  AND intent_key = NEW.intent_key
                  AND approval_id = NEW.approval_id
                  AND payload_hash = NEW.payload_hash
                  AND claim_id = NEW.claim_id
                  AND attempt_id = NEW.attempt_id
            ) THEN
                RAISE EXCEPTION 'dispatch operation % does not match its preparation',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_claims
                WHERE claim_id = NEW.claim_id AND claimed_by = NEW.executor_worker
            ) THEN
                RAISE EXCEPTION 'dispatch operation % must be reserved by the claim owner',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            -- 0021: every new reservation is bound to one complete, valid account
            -- scope whose hash is recomputed here, for the attempt's own provider and rail.
            IF NEW.account_scope_hash IS NULL
                OR NEW.account_scope_version IS DISTINCT FROM 1
                OR NEW.account_environment IS NULL
                OR NEW.account_environment NOT IN ('mock', 'sandbox', 'production')
                OR NEW.account_provider IS NULL
                OR NEW.account_provider !~ '^[A-Za-z0-9_.:-]{1,64}$'
                OR NEW.account_rail IS NULL
                OR NEW.account_rail !~ '^[A-Za-z0-9_.:-]{1,64}$'
                OR NEW.account_integration_id IS NULL
                OR NEW.account_integration_id !~ '^[A-Za-z0-9_.:-]{1,64}$'
                OR NEW.account_collection_id IS NULL
                OR NEW.account_collection_id !~ '^[A-Za-z0-9_.:-]{1,64}$'
                OR NEW.account_transaction_type IS NULL
                OR NEW.account_transaction_type !~ '^[A-Za-z0-9_.:-]{1,64}$'
            THEN
                RAISE EXCEPTION 'dispatch operation % needs a complete account scope',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.account_scope_hash IS DISTINCT FROM __SCOPE_HASH__ THEN
                RAISE EXCEPTION 'dispatch operation % account scope hash does not match',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_attempts
                WHERE attempt_id = NEW.attempt_id
                  AND provider = NEW.account_provider
                  AND rail = NEW.account_rail
            ) THEN
                RAISE EXCEPTION 'dispatch operation % account scope is not for its attempt',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        IF OLD.status IN ('acknowledged', 'provider_rejected', 'uncertain', 'refused') THEN
            RAISE EXCEPTION 'dispatch operation % is final and cannot change',
                OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
            OR NEW.preparation_id IS DISTINCT FROM OLD.preparation_id
            OR NEW.intent_key IS DISTINCT FROM OLD.intent_key
            OR NEW.approval_id IS DISTINCT FROM OLD.approval_id
            OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
            OR NEW.claim_id IS DISTINCT FROM OLD.claim_id
            OR NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
            OR NEW.submission_key IS DISTINCT FROM OLD.submission_key
            OR NEW.executor_worker IS DISTINCT FROM OLD.executor_worker
            OR NEW.requested_by_issuer IS DISTINCT FROM OLD.requested_by_issuer
            OR NEW.requested_by_subject IS DISTINCT FROM OLD.requested_by_subject
            OR NEW.requested_by_authentication_method
                IS DISTINCT FROM OLD.requested_by_authentication_method
            OR NEW.requested_by_principal_type IS DISTINCT FROM OLD.requested_by_principal_type
            OR NEW.reserved_at IS DISTINCT FROM OLD.reserved_at
            OR NEW.account_scope_version IS DISTINCT FROM OLD.account_scope_version
            OR NEW.account_provider IS DISTINCT FROM OLD.account_provider
            OR NEW.account_rail IS DISTINCT FROM OLD.account_rail
            OR NEW.account_environment IS DISTINCT FROM OLD.account_environment
            OR NEW.account_integration_id IS DISTINCT FROM OLD.account_integration_id
            OR NEW.account_collection_id IS DISTINCT FROM OLD.account_collection_id
            OR NEW.account_transaction_type IS DISTINCT FROM OLD.account_transaction_type
            OR NEW.account_scope_hash IS DISTINCT FROM OLD.account_scope_hash
        THEN
            RAISE EXCEPTION 'dispatch operation % identity cannot change', OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;

        IF OLD.status = 'reserved' AND NEW.status = 'dispatch_started' THEN
            -- 0021: a reservation without an account scope (from before 0021) can
            -- never cross the provider boundary; its account stays unknown.
            IF OLD.account_scope_hash IS NULL THEN
                RAISE EXCEPTION 'dispatch operation % has no account scope', OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_evidence
                WHERE evidence_id = NEW.submission_evidence_id
                  AND attempt_id = NEW.attempt_id
                  AND evidence_type = 'submission_started'
            ) THEN
                RAISE EXCEPTION 'dispatch operation % needs its submission_started evidence',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT COALESCE(NEW.dispatch_started_at IS NOT NULL AND NEW.finished_at IS NULL, FALSE)
            THEN
                RAISE EXCEPTION 'dispatch operation % boundary time is required',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.outcome_evidence_id IS NOT NULL
                OR NEW.checkout_request_id IS NOT NULL
                OR NEW.merchant_request_id IS NOT NULL
                OR NEW.response_code IS NOT NULL
                OR NEW.failure_classification IS NOT NULL
            THEN
                RAISE EXCEPTION 'dispatch operation % has no outcome before dispatch',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        IF OLD.status = 'reserved' AND NEW.status = 'refused' THEN
            IF NOT COALESCE(
                NEW.finished_at IS NOT NULL
                AND NEW.failure_classification IS NOT NULL
                AND NEW.dispatch_started_at IS NULL
                AND NEW.submission_evidence_id IS NULL
                AND NEW.outcome_evidence_id IS NULL,
                FALSE
            ) THEN
                RAISE EXCEPTION 'dispatch operation % refusal is incomplete', OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        IF OLD.status = 'dispatch_started'
            AND NEW.status IN ('acknowledged', 'provider_rejected', 'uncertain')
        THEN
            IF NEW.dispatch_started_at IS DISTINCT FROM OLD.dispatch_started_at
                OR NEW.submission_evidence_id IS DISTINCT FROM OLD.submission_evidence_id
            THEN
                RAISE EXCEPTION 'dispatch operation % boundary cannot change',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.outcome_evidence_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM payment_execution_evidence
                WHERE evidence_id = NEW.outcome_evidence_id
                  AND attempt_id = NEW.attempt_id
            ) THEN
                RAISE EXCEPTION 'dispatch operation % outcome evidence is not its own',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            -- Null-safe: a NULL anywhere makes the requirement fail, never pass.
            IF NOT COALESCE(
                NEW.finished_at IS NOT NULL
                AND CASE NEW.status
                    WHEN 'acknowledged' THEN
                        NEW.response_code IS NOT NULL
                        AND NEW.response_code = '0'
                        AND NEW.checkout_request_id IS NOT NULL
                        AND length(NEW.checkout_request_id) > 0
                        AND NEW.outcome_evidence_id IS NOT NULL
                    WHEN 'provider_rejected' THEN
                        NEW.response_code IS NOT NULL
                        AND NEW.response_code ~ '^[0-9]{1,32}$'
                        AND NEW.response_code <> '0'
                        AND NEW.outcome_evidence_id IS NOT NULL
                    WHEN 'uncertain' THEN
                        NEW.failure_classification IS NOT NULL
                    ELSE FALSE
                END,
                FALSE
            ) THEN
                RAISE EXCEPTION 'dispatch operation % is missing values required for %',
                    OLD.operation_id, NEW.status
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        RAISE EXCEPTION 'dispatch operation % cannot move from % to %',
            OLD.operation_id, OLD.status, NEW.status
            USING ERRCODE = 'restrict_violation';
    END;
    $$
    """.replace("__SCOPE_HASH__", SCOPE_HASH)

# The 0015 function, verbatim (CREATE OR REPLACE), restored on downgrade.
PREVIOUS_FUNCTION = """
    CREATE OR REPLACE FUNCTION payment_dispatch_operations_guard() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'payment_dispatch_operations rows cannot be deleted'
                USING ERRCODE = 'restrict_violation';
        END IF;

        IF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'reserved' THEN
                RAISE EXCEPTION 'dispatch operations must be inserted as reserved'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_preparations
                WHERE preparation_id = NEW.preparation_id
                  AND intent_key = NEW.intent_key
                  AND approval_id = NEW.approval_id
                  AND payload_hash = NEW.payload_hash
                  AND claim_id = NEW.claim_id
                  AND attempt_id = NEW.attempt_id
            ) THEN
                RAISE EXCEPTION 'dispatch operation % does not match its preparation',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_claims
                WHERE claim_id = NEW.claim_id AND claimed_by = NEW.executor_worker
            ) THEN
                RAISE EXCEPTION 'dispatch operation % must be reserved by the claim owner',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        IF OLD.status IN ('acknowledged', 'provider_rejected', 'uncertain', 'refused') THEN
            RAISE EXCEPTION 'dispatch operation % is final and cannot change',
                OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
            OR NEW.preparation_id IS DISTINCT FROM OLD.preparation_id
            OR NEW.intent_key IS DISTINCT FROM OLD.intent_key
            OR NEW.approval_id IS DISTINCT FROM OLD.approval_id
            OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
            OR NEW.claim_id IS DISTINCT FROM OLD.claim_id
            OR NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
            OR NEW.submission_key IS DISTINCT FROM OLD.submission_key
            OR NEW.executor_worker IS DISTINCT FROM OLD.executor_worker
            OR NEW.requested_by_issuer IS DISTINCT FROM OLD.requested_by_issuer
            OR NEW.requested_by_subject IS DISTINCT FROM OLD.requested_by_subject
            OR NEW.requested_by_authentication_method
                IS DISTINCT FROM OLD.requested_by_authentication_method
            OR NEW.requested_by_principal_type IS DISTINCT FROM OLD.requested_by_principal_type
            OR NEW.reserved_at IS DISTINCT FROM OLD.reserved_at
        THEN
            RAISE EXCEPTION 'dispatch operation % identity cannot change', OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;

        IF OLD.status = 'reserved' AND NEW.status = 'dispatch_started' THEN
            IF NOT EXISTS (
                SELECT 1 FROM payment_execution_evidence
                WHERE evidence_id = NEW.submission_evidence_id
                  AND attempt_id = NEW.attempt_id
                  AND evidence_type = 'submission_started'
            ) THEN
                RAISE EXCEPTION 'dispatch operation % needs its submission_started evidence',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT COALESCE(NEW.dispatch_started_at IS NOT NULL AND NEW.finished_at IS NULL, FALSE)
            THEN
                RAISE EXCEPTION 'dispatch operation % boundary time is required',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.outcome_evidence_id IS NOT NULL
                OR NEW.checkout_request_id IS NOT NULL
                OR NEW.merchant_request_id IS NOT NULL
                OR NEW.response_code IS NOT NULL
                OR NEW.failure_classification IS NOT NULL
            THEN
                RAISE EXCEPTION 'dispatch operation % has no outcome before dispatch',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        IF OLD.status = 'reserved' AND NEW.status = 'refused' THEN
            IF NOT COALESCE(
                NEW.finished_at IS NOT NULL
                AND NEW.failure_classification IS NOT NULL
                AND NEW.dispatch_started_at IS NULL
                AND NEW.submission_evidence_id IS NULL
                AND NEW.outcome_evidence_id IS NULL,
                FALSE
            ) THEN
                RAISE EXCEPTION 'dispatch operation % refusal is incomplete', OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        IF OLD.status = 'dispatch_started'
            AND NEW.status IN ('acknowledged', 'provider_rejected', 'uncertain')
        THEN
            IF NEW.dispatch_started_at IS DISTINCT FROM OLD.dispatch_started_at
                OR NEW.submission_evidence_id IS DISTINCT FROM OLD.submission_evidence_id
            THEN
                RAISE EXCEPTION 'dispatch operation % boundary cannot change',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NEW.outcome_evidence_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM payment_execution_evidence
                WHERE evidence_id = NEW.outcome_evidence_id
                  AND attempt_id = NEW.attempt_id
            ) THEN
                RAISE EXCEPTION 'dispatch operation % outcome evidence is not its own',
                    OLD.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            -- Null-safe: a NULL anywhere makes the requirement fail, never pass.
            IF NOT COALESCE(
                NEW.finished_at IS NOT NULL
                AND CASE NEW.status
                    WHEN 'acknowledged' THEN
                        NEW.response_code IS NOT NULL
                        AND NEW.response_code = '0'
                        AND NEW.checkout_request_id IS NOT NULL
                        AND length(NEW.checkout_request_id) > 0
                        AND NEW.outcome_evidence_id IS NOT NULL
                    WHEN 'provider_rejected' THEN
                        NEW.response_code IS NOT NULL
                        AND NEW.response_code ~ '^[0-9]{1,32}$'
                        AND NEW.response_code <> '0'
                        AND NEW.outcome_evidence_id IS NOT NULL
                    WHEN 'uncertain' THEN
                        NEW.failure_classification IS NOT NULL
                    ELSE FALSE
                END,
                FALSE
            ) THEN
                RAISE EXCEPTION 'dispatch operation % is missing values required for %',
                    OLD.operation_id, NEW.status
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;

        RAISE EXCEPTION 'dispatch operation % cannot move from % to %',
            OLD.operation_id, OLD.status, NEW.status
            USING ERRCODE = 'restrict_violation';
    END;
    $$
    """


class AccountScopeDowngradeRefusedError(RuntimeError):
    """Reservations carry an account scope that a downgrade would destroy."""


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _discard_permitted() -> bool:
    attributes = getattr(context.config, "attributes", {})
    return attributes.get(DISCARD_SCOPE_ATTRIBUTE) is True


def upgrade() -> None:
    if _is_postgresql():
        op.execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("account_scope_version", sa.SmallInteger(), nullable=True))
        batch.add_column(sa.Column("account_provider", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("account_rail", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("account_environment", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("account_integration_id", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("account_collection_id", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("account_transaction_type", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("account_scope_hash", sa.String(length=64), nullable=True))
        batch.create_check_constraint(SCOPE_CHECK, SCOPE_COMPLETE)
    op.create_index(
        SCOPE_INDEX,
        TABLE,
        ["account_provider", "account_environment", "account_integration_id"],
        postgresql_where=sa.text("account_scope_hash IS NOT NULL"),
        sqlite_where=sa.text("account_scope_hash IS NOT NULL"),
    )
    if _is_postgresql():
        op.execute(STRICT_FUNCTION)


def downgrade() -> None:
    if _is_postgresql():
        op.execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
    scoped = int(
        op.get_bind()
        .execute(sa.text(f"SELECT count(*) FROM {TABLE} WHERE account_scope_hash IS NOT NULL"))
        .scalar_one()
    )
    if scoped and not _discard_permitted():
        raise AccountScopeDowngradeRefusedError(
            f"{scoped} dispatch reservations record the provider account they were bound to;"
            " downgrading would destroy that attribution. Nothing was changed."
        )
    if _is_postgresql():
        op.execute(PREVIOUS_FUNCTION)
    op.drop_index(SCOPE_INDEX, table_name=TABLE)
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint(SCOPE_CHECK, type_="check")
        for column in reversed(SCOPE_COLUMNS):
            batch.drop_column(column)
