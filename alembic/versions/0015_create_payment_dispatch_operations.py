"""Create durable payment dispatch operations (Slice E3.2).

A dispatch operation is the single, durable record of sending one E3.1-prepared payment
to the provider. It is unique per preparation (and therefore per payment intent),
claim, attempt and submission key, and moves through a database-enforced lifecycle:

* ``reserved`` - committed before anything else; no provider call has started, so only
  the same submission key may continue it;
* ``dispatch_started`` - committed, together with ``submission_started`` evidence,
  **before** the provider is called. From here the request may have reached the
  provider, so the operation is never dispatched again;
* ``acknowledged`` - the provider accepted the request and returned a
  ``CheckoutRequestID`` (not proof that the customer paid);
* ``provider_rejected`` - the provider returned a non-zero ``ResponseCode``;
* ``uncertain`` - the call failed or returned no usable correlation; the outcome is not
  established;
* ``refused`` - refused locally before the boundary; nothing was sent.

Why a new table: E2.1 evidence is append-only and per attempt, so it cannot hold a
mutable reservation or enforce one dispatch per preparation and submission key. Evidence
is still written for every observation; this table only adds the dispatch state.

On PostgreSQL, triggers require each row to match its E3.1 preparation and claim owner,
allow only ``reserved`` on insert, allow only the transitions above, require the
attempt's own ``submission_started`` evidence before ``dispatch_started``, keep identity
and boundary fields immutable, freeze terminal rows and forbid deletion and truncation.
No existing table changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_payment_dispatch_operations"
down_revision = "0014_payment_execution_prepare"
branch_labels = None
depends_on = None

TABLE = "payment_dispatch_operations"

POSTGRES_GUARD_FUNCTIONS = (
    """
    CREATE FUNCTION payment_dispatch_operations_guard() RETURNS trigger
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
    """,
)

POSTGRES_GUARD_TRIGGERS = (
    """
    CREATE TRIGGER trg_payment_dispatch_operations_guard
    BEFORE INSERT OR UPDATE OR DELETE ON payment_dispatch_operations
    FOR EACH ROW EXECUTE FUNCTION payment_dispatch_operations_guard()
    """,
    """
    CREATE TRIGGER trg_payment_dispatch_operations_no_truncate
    BEFORE TRUNCATE ON payment_dispatch_operations
    FOR EACH STATEMENT EXECUTE FUNCTION payment_dispatch_operations_guard()
    """,
)

STATUS_CONSISTENCY = (
    # COALESCE(..., FALSE): SQL NULL must never let a CHECK pass. Every compared column
    # is also tested explicitly for presence. Portable SQL only (migrations also run on
    # SQLite); the PostgreSQL trigger additionally requires rejection codes to be digits.
    "COALESCE("
    "(status = 'reserved' AND dispatch_started_at IS NULL AND finished_at IS NULL"
    " AND submission_evidence_id IS NULL AND outcome_evidence_id IS NULL)"
    " OR (status = 'dispatch_started' AND dispatch_started_at IS NOT NULL"
    " AND finished_at IS NULL AND submission_evidence_id IS NOT NULL)"
    " OR (status = 'acknowledged' AND dispatch_started_at IS NOT NULL"
    " AND finished_at IS NOT NULL AND submission_evidence_id IS NOT NULL"
    " AND outcome_evidence_id IS NOT NULL AND checkout_request_id IS NOT NULL"
    " AND length(checkout_request_id) > 0"
    " AND response_code IS NOT NULL AND response_code = '0')"
    " OR (status = 'provider_rejected' AND dispatch_started_at IS NOT NULL"
    " AND finished_at IS NOT NULL AND submission_evidence_id IS NOT NULL"
    " AND outcome_evidence_id IS NOT NULL AND response_code IS NOT NULL"
    " AND length(response_code) BETWEEN 1 AND 32 AND response_code <> '0')"
    " OR (status = 'uncertain' AND dispatch_started_at IS NOT NULL"
    " AND finished_at IS NOT NULL AND submission_evidence_id IS NOT NULL"
    " AND failure_classification IS NOT NULL)"
    " OR (status = 'refused' AND dispatch_started_at IS NULL AND finished_at IS NOT NULL"
    " AND submission_evidence_id IS NULL AND outcome_evidence_id IS NULL"
    " AND failure_classification IS NOT NULL)"
    ", FALSE)"
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("operation_id", sa.String(length=36), nullable=False),
        sa.Column("preparation_id", sa.String(length=36), nullable=False),
        sa.Column("intent_key", sa.String(length=128), nullable=False),
        sa.Column("approval_id", sa.String(length=36), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("claim_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_id", sa.String(length=36), nullable=False),
        sa.Column("submission_key", sa.String(length=128), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("executor_worker", sa.String(length=255), nullable=False),
        sa.Column("requested_by_issuer", sa.String(length=512), nullable=False),
        sa.Column("requested_by_subject", sa.String(length=255), nullable=False),
        sa.Column("requested_by_authentication_method", sa.String(length=32), nullable=False),
        sa.Column("requested_by_principal_type", sa.String(length=16), nullable=False),
        sa.Column(
            "reserved_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("dispatch_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submission_evidence_id", sa.String(length=36), nullable=True),
        sa.Column("outcome_evidence_id", sa.String(length=36), nullable=True),
        sa.Column("checkout_request_id", sa.String(length=128), nullable=True),
        sa.Column("merchant_request_id", sa.String(length=128), nullable=True),
        sa.Column("response_code", sa.String(length=32), nullable=True),
        sa.Column("failure_classification", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("operation_id", name="pk_payment_dispatch_operations"),
        sa.ForeignKeyConstraint(
            ["preparation_id"],
            ["payment_execution_preparations.preparation_id"],
            name="fk_payment_dispatch_operations_preparation",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["submission_evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_payment_dispatch_operations_submission_evidence",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["outcome_evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_payment_dispatch_operations_outcome_evidence",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("preparation_id", name="uq_payment_dispatch_operations_preparation"),
        sa.UniqueConstraint("intent_key", name="uq_payment_dispatch_operations_intent_key"),
        sa.UniqueConstraint("claim_id", name="uq_payment_dispatch_operations_claim_id"),
        sa.UniqueConstraint("attempt_id", name="uq_payment_dispatch_operations_attempt_id"),
        sa.UniqueConstraint("submission_key", name="uq_payment_dispatch_operations_submission_key"),
        sa.CheckConstraint(
            "status IN ('reserved', 'dispatch_started', 'acknowledged', 'provider_rejected',"
            " 'uncertain', 'refused')",
            name="ck_payment_dispatch_operations_status_allowed",
        ),
        sa.CheckConstraint(
            STATUS_CONSISTENCY, name="ck_payment_dispatch_operations_status_consistent"
        ),
        sa.CheckConstraint(
            "requested_by_principal_type = 'application'"
            " AND requested_by_authentication_method = 'oidc_jwks'"
            " AND length(requested_by_issuer) > 0 AND length(requested_by_subject) > 0",
            name="ck_payment_dispatch_operations_execution_principal",
        ),
        sa.CheckConstraint(
            "length(submission_key) > 0 AND length(executor_worker) > 0",
            name="ck_payment_dispatch_operations_keys_not_empty",
        ),
    )

    if _is_postgresql():
        for statement in (*POSTGRES_GUARD_FUNCTIONS, *POSTGRES_GUARD_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        for trigger in (
            "trg_payment_dispatch_operations_no_truncate",
            "trg_payment_dispatch_operations_guard",
        ):
            op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {TABLE}")
        op.execute("DROP FUNCTION IF EXISTS payment_dispatch_operations_guard()")
    op.drop_table(TABLE)
