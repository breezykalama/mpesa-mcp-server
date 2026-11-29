"""Create durable recovery investigation operations (Slice E2.3c.2).

An operation records one operator-authorized, read-only provider-status investigation
of a recovery case. It is reserved and committed **before** any provider call, so a
request can never be lost silently, and it is unique per case and operation key, so
the same key can never dispatch twice. After the call the row moves exactly once from
``requested`` to a terminal state:

* ``recorded`` - the STK Push Query outcome was stored as evidence (``evidence_id``);
  it may itself be an unresolved provider outcome;
* ``failed`` - known not to have been dispatched (e.g. the attempt was not queryable);
* ``uncertain`` - the call may or may not have reached the provider and no evidence
  could be recorded.

A row left ``requested`` (crash or database failure after reservation) is an explicit
uncertain investigation: it is never taken over or redispatched; a new investigation
needs a new, separately authorized operation key. Operations never change payment
outcomes, execution claims or evidence.

On PostgreSQL, triggers make the operation identity, case binding, requester and key
immutable, allow only ``requested`` on insert and a single ``requested`` -> terminal
transition, refuse any change to a terminal row, require the attempt and claim to be the
case's own, and forbid deletion and truncation.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013_payment_recovery_operations"
down_revision = "0012_payment_recovery_cases"
branch_labels = None
depends_on = None

TABLE = "payment_recovery_operations"
DOCUMENT_JSON = sa.JSON(none_as_null=True).with_variant(
    postgresql.JSONB(none_as_null=True), "postgresql"
)

POSTGRES_GUARD_FUNCTIONS = (
    """
    CREATE FUNCTION payment_recovery_operations_guard() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'payment_recovery_operations rows cannot be deleted'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF TG_OP = 'INSERT' THEN
            IF NEW.status <> 'requested' THEN
                RAISE EXCEPTION 'recovery operations must be inserted as requested'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM payment_recovery_cases
                WHERE case_id = NEW.case_id
                  AND attempt_id = NEW.attempt_id
                  AND claim_id = NEW.claim_id
            ) THEN
                RAISE EXCEPTION 'recovery operation % is not bound to its case attempt',
                    NEW.operation_id
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END IF;
        IF OLD.status <> 'requested' THEN
            RAISE EXCEPTION 'recovery operation % is finished and cannot change',
                OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.status = 'requested' THEN
            RAISE EXCEPTION 'recovery operation % may only move to a terminal state',
                OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.operation_id IS DISTINCT FROM OLD.operation_id
            OR NEW.case_id IS DISTINCT FROM OLD.case_id
            OR NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
            OR NEW.claim_id IS DISTINCT FROM OLD.claim_id
            OR NEW.operation_key IS DISTINCT FROM OLD.operation_key
            OR NEW.operation_type IS DISTINCT FROM OLD.operation_type
            OR NEW.requested_by_issuer IS DISTINCT FROM OLD.requested_by_issuer
            OR NEW.requested_by_subject IS DISTINCT FROM OLD.requested_by_subject
            OR NEW.requested_by_display_name IS DISTINCT FROM OLD.requested_by_display_name
            OR NEW.requested_by_authentication_method
                IS DISTINCT FROM OLD.requested_by_authentication_method
            OR NEW.requested_at IS DISTINCT FROM OLD.requested_at
        THEN
            RAISE EXCEPTION 'recovery operation % immutable fields cannot change',
                OLD.operation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

POSTGRES_GUARD_TRIGGERS = (
    f"""
    CREATE TRIGGER trg_payment_recovery_operations_guard
    BEFORE INSERT OR UPDATE OR DELETE ON {TABLE}
    FOR EACH ROW EXECUTE FUNCTION payment_recovery_operations_guard()
    """,
    f"""
    CREATE TRIGGER trg_payment_recovery_operations_no_truncate
    BEFORE TRUNCATE ON {TABLE}
    FOR EACH STATEMENT EXECUTE FUNCTION payment_recovery_operations_guard()
    """,
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("operation_id", sa.String(length=36), nullable=False),
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_id", sa.String(length=36), nullable=False),
        sa.Column("claim_id", sa.String(length=36), nullable=False),
        sa.Column("operation_key", sa.String(length=128), nullable=False),
        sa.Column("operation_type", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("requested_by_issuer", sa.String(length=512), nullable=False),
        sa.Column("requested_by_subject", sa.String(length=255), nullable=False),
        sa.Column("requested_by_display_name", sa.String(length=255), nullable=True),
        sa.Column("requested_by_authentication_method", sa.String(length=32), nullable=False),
        sa.Column("dispatched", sa.Boolean(), nullable=True),
        sa.Column("evidence_id", sa.String(length=36), nullable=True),
        sa.Column("failure_reason", sa.String(length=64), nullable=True),
        sa.Column("result", DOCUMENT_JSON, nullable=True),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("operation_id", name="pk_payment_recovery_operations"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["payment_recovery_cases.case_id"],
            name="fk_payment_recovery_operations_case",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_payment_recovery_operations_evidence",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("case_id", "operation_key", name="uq_payment_recovery_operations_key"),
        sa.CheckConstraint(
            "operation_type IN ('provider_status_query')",
            name="ck_payment_recovery_operations_type",
        ),
        sa.CheckConstraint(
            "length(operation_key) > 0", name="ck_payment_recovery_operations_key_not_empty"
        ),
        sa.CheckConstraint(
            "length(requested_by_issuer) > 0 AND length(requested_by_subject) > 0",
            name="ck_payment_recovery_operations_requester",
        ),
        sa.CheckConstraint(
            "(status = 'requested' AND finished_at IS NULL AND dispatched IS NULL"
            "  AND evidence_id IS NULL AND failure_reason IS NULL AND result IS NULL)"
            " OR (status = 'recorded' AND finished_at IS NOT NULL AND dispatched IS TRUE"
            "  AND evidence_id IS NOT NULL AND failure_reason IS NULL AND result IS NOT NULL)"
            " OR (status = 'failed' AND finished_at IS NOT NULL AND dispatched IS FALSE"
            "  AND evidence_id IS NULL AND failure_reason IS NOT NULL)"
            " OR (status = 'uncertain' AND finished_at IS NOT NULL"
            "  AND (dispatched IS NULL OR dispatched IS TRUE)"
            "  AND evidence_id IS NULL AND failure_reason IS NOT NULL)",
            name="ck_payment_recovery_operations_state",
        ),
    )
    op.create_index("ix_payment_recovery_operations_case", TABLE, ["case_id", "requested_at"])
    if _is_postgresql():
        for statement in (*POSTGRES_GUARD_FUNCTIONS, *POSTGRES_GUARD_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_payment_recovery_operations_no_truncate ON {TABLE}")
        op.execute(f"DROP TRIGGER IF EXISTS trg_payment_recovery_operations_guard ON {TABLE}")
        op.execute("DROP FUNCTION IF EXISTS payment_recovery_operations_guard()")
    op.drop_index("ix_payment_recovery_operations_case", table_name=TABLE)
    op.drop_table(TABLE)
