"""Create durable payment intent admissions (Slice E3.3a).

An admission is the single durable link between one payment intent (the idempotency
key of its canonical payload) and the one durable approval request created for it.

Why a new table: approval requests have no uniqueness per payment intent, so two
admissions of the same intent could otherwise create two independently decidable
requests. The ``intent_key`` primary key makes one approval request per admitted
intent a database guarantee. It is written in the same transaction that creates the
request, so a request created by admission always has its link and a failed admission
leaves neither. No existing table, row or constraint changes.

The requester is recorded for attribution only. ``mcp_agent`` requests carry no
identity, because MCP has no authenticated caller, and an ``operator`` requester is an
OIDC JWKS-verified identity from a trusted issuer. Admission never approves anything:
human decisions are made only through the existing durable decision path.

On PostgreSQL, triggers refuse any row whose approval is not a *pending*
``initiate_stk_push`` request with the same payload hash, intent key and amount, and
keep admissions append-only (no UPDATE, DELETE or TRUNCATE).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_payment_intent_admissions"
down_revision = "0015_payment_dispatch_operations"
branch_labels = None
depends_on = None

TABLE = "payment_intent_admissions"

POSTGRES_GUARD_FUNCTIONS = (
    """
    CREATE FUNCTION payment_intent_admissions_require_binding() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM approval_requests
            WHERE approval_id = NEW.approval_id
              AND payload_hash = NEW.payload_hash
              AND status = 'pending'
              AND action = 'initiate_stk_push'
              AND jsonb_typeof(payment_payload -> 'idempotency_key') = 'string'
              AND payment_payload ->> 'idempotency_key' = NEW.intent_key
              AND jsonb_typeof(payment_payload -> 'amount') = 'number'
              AND payment_payload ->> 'amount' = NEW.amount::text
        ) THEN
            RAISE EXCEPTION 'admission % does not match a pending approval for its intent',
                NEW.intent_key
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

POSTGRES_GUARD_TRIGGERS = (
    """
    CREATE TRIGGER trg_payment_intent_admissions_require_binding
    BEFORE INSERT ON payment_intent_admissions
    FOR EACH ROW EXECUTE FUNCTION payment_intent_admissions_require_binding()
    """,
    # payment_execution_append_only() is owned by migration 0010.
    """
    CREATE TRIGGER trg_payment_intent_admissions_append_only
    BEFORE UPDATE OR DELETE ON payment_intent_admissions
    FOR EACH ROW EXECUTE FUNCTION payment_execution_append_only()
    """,
    """
    CREATE TRIGGER trg_payment_intent_admissions_no_truncate
    BEFORE TRUNCATE ON payment_intent_admissions
    FOR EACH STATEMENT EXECUTE FUNCTION payment_execution_append_only()
    """,
)

REQUESTER_CONSISTENCY = (
    # COALESCE(..., FALSE): SQL NULL must never let a CHECK pass. Portable SQL only.
    "COALESCE("
    "(requester_type = 'mcp_agent' AND requester_issuer IS NULL"
    " AND requester_subject IS NULL AND requester_principal_type IS NULL)"
    " OR (requester_type = 'operator' AND requester_issuer IS NOT NULL"
    " AND length(requester_issuer) > 0 AND requester_subject IS NOT NULL"
    " AND length(requester_subject) > 0 AND requester_principal_type IS NOT NULL"
    " AND requester_principal_type IN ('human', 'application'))"
    ", FALSE)"
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("intent_key", sa.String(length=128), nullable=False),
        sa.Column("approval_id", sa.String(length=36), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("requester_type", sa.String(length=16), nullable=False),
        sa.Column("requester_issuer", sa.String(length=512), nullable=True),
        sa.Column("requester_subject", sa.String(length=255), nullable=True),
        sa.Column("requester_principal_type", sa.String(length=16), nullable=True),
        sa.Column(
            "admitted_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("intent_key", name="pk_payment_intent_admissions"),
        sa.ForeignKeyConstraint(
            ["approval_id", "payload_hash"],
            ["approval_requests.approval_id", "approval_requests.payload_hash"],
            name="fk_payment_intent_admissions_approval_payload_hash",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("approval_id", name="uq_payment_intent_admissions_approval_id"),
        sa.CheckConstraint(
            "COALESCE(amount > 0 AND currency = 'KES' AND length(intent_key) > 0, FALSE)",
            name="ck_payment_intent_admissions_intent_valid",
        ),
        sa.CheckConstraint(
            REQUESTER_CONSISTENCY, name="ck_payment_intent_admissions_requester_consistent"
        ),
    )

    if _is_postgresql():
        for statement in (*POSTGRES_GUARD_FUNCTIONS, *POSTGRES_GUARD_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        for trigger in (
            "trg_payment_intent_admissions_no_truncate",
            "trg_payment_intent_admissions_append_only",
            "trg_payment_intent_admissions_require_binding",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {TABLE}")
        op.execute("DROP FUNCTION IF EXISTS payment_intent_admissions_require_binding()")
    op.drop_table(TABLE)
