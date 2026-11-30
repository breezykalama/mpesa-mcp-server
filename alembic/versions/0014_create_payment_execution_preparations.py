"""Create durable payment execution preparations (Slice E3.1).

A preparation is the single durable link between one payment intent and the durable
approval, E1 execution claim and E2.1 execution attempt that authorize it. It is written
in the same transaction that reserves the claim and records the attempt, so a
preparation never exists without both, and a failed preparation leaves neither.

Why a new table: claims are unique per approval, not per payment intent, so two approval
requests for the same intent could otherwise each receive an execution right. The unique
``intent_key`` (the approved payload's idempotency key) makes one execution right per
intent a database guarantee. No existing table, row or constraint is changed, and
existing claims and attempts stay valid without a preparation.

A preparation grants no dispatch. Nothing calls a payment provider in E3.1; a separate,
explicitly gated submission operation is a later slice.

On PostgreSQL, triggers keep preparations append-only (no UPDATE, DELETE or TRUNCATE)
and refuse any row whose approval is not ``approved`` for ``initiate_stk_push`` with the
same payload hash, intent key and amount, or whose ``prepared_by`` is not the claim
owner.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_payment_execution_prepare"
down_revision = "0013_payment_recovery_operations"
branch_labels = None
depends_on = None

TABLE = "payment_execution_preparations"

POSTGRES_GUARD_FUNCTIONS = (
    """
    CREATE FUNCTION payment_execution_preparations_require_binding() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM approval_requests
            WHERE approval_id = NEW.approval_id
              AND payload_hash = NEW.payload_hash
              AND status = 'approved'
              AND action = 'initiate_stk_push'
              AND jsonb_typeof(payment_payload -> 'idempotency_key') = 'string'
              AND payment_payload ->> 'idempotency_key' = NEW.intent_key
              AND jsonb_typeof(payment_payload -> 'amount') = 'number'
              AND payment_payload ->> 'amount' = NEW.amount::text
        ) THEN
            RAISE EXCEPTION 'preparation % does not match its approved payment intent',
                NEW.preparation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM payment_execution_claims
            WHERE claim_id = NEW.claim_id AND claimed_by = NEW.prepared_by
        ) THEN
            RAISE EXCEPTION 'preparation % must be recorded by the claim owner',
                NEW.preparation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

POSTGRES_GUARD_TRIGGERS = (
    """
    CREATE TRIGGER trg_payment_execution_preparations_require_binding
    BEFORE INSERT ON payment_execution_preparations
    FOR EACH ROW EXECUTE FUNCTION payment_execution_preparations_require_binding()
    """,
    # payment_execution_append_only() is owned by migration 0010.
    """
    CREATE TRIGGER trg_payment_execution_preparations_append_only
    BEFORE UPDATE OR DELETE ON payment_execution_preparations
    FOR EACH ROW EXECUTE FUNCTION payment_execution_append_only()
    """,
    """
    CREATE TRIGGER trg_payment_execution_preparations_no_truncate
    BEFORE TRUNCATE ON payment_execution_preparations
    FOR EACH STATEMENT EXECUTE FUNCTION payment_execution_append_only()
    """,
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("preparation_id", sa.String(length=36), nullable=False),
        sa.Column("intent_key", sa.String(length=128), nullable=False),
        sa.Column("approval_id", sa.String(length=36), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("claim_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_id", sa.String(length=36), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("prepared_by", sa.String(length=255), nullable=False),
        sa.Column(
            "prepared_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("preparation_id", name="pk_payment_execution_preparations"),
        sa.ForeignKeyConstraint(
            ["attempt_id", "claim_id", "approval_id", "payload_hash"],
            [
                "payment_execution_attempts.attempt_id",
                "payment_execution_attempts.claim_id",
                "payment_execution_attempts.approval_id",
                "payment_execution_attempts.payload_hash",
            ],
            name="fk_payment_execution_preparations_attempt_identity",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("intent_key", name="uq_payment_execution_preparations_intent_key"),
        sa.UniqueConstraint("approval_id", name="uq_payment_execution_preparations_approval_id"),
        sa.UniqueConstraint("claim_id", name="uq_payment_execution_preparations_claim_id"),
        sa.UniqueConstraint("attempt_id", name="uq_payment_execution_preparations_attempt_id"),
        sa.CheckConstraint("amount > 0", name="ck_payment_execution_preparations_amount_positive"),
        sa.CheckConstraint(
            "currency IN ('KES')", name="ck_payment_execution_preparations_currency_allowed"
        ),
        sa.CheckConstraint(
            "length(intent_key) > 0 AND length(prepared_by) > 0",
            name="ck_payment_execution_preparations_identity_not_empty",
        ),
    )

    if _is_postgresql():
        for statement in (*POSTGRES_GUARD_FUNCTIONS, *POSTGRES_GUARD_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        for trigger in (
            "trg_payment_execution_preparations_no_truncate",
            "trg_payment_execution_preparations_append_only",
            "trg_payment_execution_preparations_require_binding",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {TABLE}")
        op.execute("DROP FUNCTION IF EXISTS payment_execution_preparations_require_binding()")
    op.drop_table(TABLE)
