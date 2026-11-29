"""Create durable payment recovery cases and their append-only history (Slice E2.3c.1).

A recovery case records that an execution attempt needs human investigation because its
financial outcome is uncertain or contradictory (E2.3b assessment). Case statuses are
investigation states, never payment states: a ``closed`` case does not mean a payment
succeeded, failed or settled, and nothing here touches execution claims, attempts or
evidence.

``payment_recovery_cases``:

* bound by composite foreign key to the attempt's full identity
  ``(attempt_id, claim_id, approval_id, payload_hash)``;
* at most one *active* (non-closed) case per attempt (partial unique index);
* ``status`` in open / investigating / awaiting_provider_evidence / escalated / closed;
  ``closed`` requires ``closed_at`` and a closure decision, any other status forbids them;
* ``opening_reason`` is the E2.3b outcome that required investigation and
  ``opening_assessment`` the redacted assessment snapshot (reasons and evidence refs);
* the assigned operator is recorded as issuer + subject (both or neither).

``payment_recovery_case_events``: append-only audit history (one row per action), ordered
by a per-case sequence. Only ``opened`` may be recorded by the system; every other event
requires an operator issuer + subject.

On PostgreSQL, triggers keep events append-only (no UPDATE, DELETE or TRUNCATE), keep
cases undeletable, keep their identity, attempt binding, opening reason and snapshot
immutable, refuse any change to a closed case, and require ``version`` to advance by
exactly one.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012_payment_recovery_cases"
down_revision = "0011_stk_query_evidence"
branch_labels = None
depends_on = None

CASES = "payment_recovery_cases"
EVENTS = "payment_recovery_case_events"
ACTIVE_CASE_INDEX = "uq_payment_recovery_cases_active_attempt"

DOCUMENT_JSON = sa.JSON(none_as_null=True).with_variant(
    postgresql.JSONB(none_as_null=True), "postgresql"
)

STATUSES = "('open', 'investigating', 'awaiting_provider_evidence', 'escalated', 'closed')"
OPENING_REASONS = (
    "('conflicting_provider_evidence', 'unresolved_provider_evidence',"
    " 'no_financial_result_reported')"
)
CLOSURE_DECISIONS = "('investigation_complete', 'referred_externally', 'opened_in_error')"
EVENT_TYPES = "('opened', 'assigned', 'note_recorded', 'status_changed', 'escalated', 'closed')"

POSTGRES_GUARD_FUNCTIONS = (
    """
    CREATE FUNCTION payment_recovery_case_events_append_only() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'payment_recovery_case_events is append-only'
            USING ERRCODE = 'restrict_violation';
    END;
    $$
    """,
    """
    CREATE FUNCTION payment_recovery_cases_guard() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'DELETE' OR TG_OP = 'TRUNCATE' THEN
            RAISE EXCEPTION 'payment_recovery_cases rows cannot be deleted'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF OLD.status = 'closed' THEN
            RAISE EXCEPTION 'recovery case % is closed and cannot change', OLD.case_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.case_id IS DISTINCT FROM OLD.case_id
            OR NEW.attempt_id IS DISTINCT FROM OLD.attempt_id
            OR NEW.claim_id IS DISTINCT FROM OLD.claim_id
            OR NEW.approval_id IS DISTINCT FROM OLD.approval_id
            OR NEW.payload_hash IS DISTINCT FROM OLD.payload_hash
            OR NEW.opening_reason IS DISTINCT FROM OLD.opening_reason
            OR NEW.opening_assessment IS DISTINCT FROM OLD.opening_assessment
            OR NEW.created_at IS DISTINCT FROM OLD.created_at
        THEN
            RAISE EXCEPTION 'recovery case % immutable fields cannot change', OLD.case_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF NEW.version IS DISTINCT FROM OLD.version + 1 THEN
            RAISE EXCEPTION 'recovery case % update must advance version by one', OLD.case_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

POSTGRES_GUARD_TRIGGERS = (
    f"""
    CREATE TRIGGER trg_payment_recovery_case_events_append_only
    BEFORE UPDATE OR DELETE ON {EVENTS}
    FOR EACH ROW EXECUTE FUNCTION payment_recovery_case_events_append_only()
    """,
    f"""
    CREATE TRIGGER trg_payment_recovery_case_events_no_truncate
    BEFORE TRUNCATE ON {EVENTS}
    FOR EACH STATEMENT EXECUTE FUNCTION payment_recovery_case_events_append_only()
    """,
    f"""
    CREATE TRIGGER trg_payment_recovery_cases_guard
    BEFORE UPDATE OR DELETE ON {CASES}
    FOR EACH ROW EXECUTE FUNCTION payment_recovery_cases_guard()
    """,
    f"""
    CREATE TRIGGER trg_payment_recovery_cases_no_truncate
    BEFORE TRUNCATE ON {CASES}
    FOR EACH STATEMENT EXECUTE FUNCTION payment_recovery_cases_guard()
    """,
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        CASES,
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("attempt_id", sa.String(length=36), nullable=False),
        sa.Column("claim_id", sa.String(length=36), nullable=False),
        sa.Column("approval_id", sa.String(length=36), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("opening_reason", sa.String(length=64), nullable=False),
        sa.Column("opening_assessment", DOCUMENT_JSON, nullable=False),
        sa.Column("assigned_issuer", sa.String(length=512), nullable=True),
        sa.Column("assigned_subject", sa.String(length=255), nullable=True),
        sa.Column("closure_decision", sa.String(length=32), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("case_id", name="pk_payment_recovery_cases"),
        sa.ForeignKeyConstraint(
            ["attempt_id", "claim_id", "approval_id", "payload_hash"],
            [
                "payment_execution_attempts.attempt_id",
                "payment_execution_attempts.claim_id",
                "payment_execution_attempts.approval_id",
                "payment_execution_attempts.payload_hash",
            ],
            name="fk_payment_recovery_cases_attempt_identity",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(f"status IN {STATUSES}", name="ck_payment_recovery_cases_status"),
        sa.CheckConstraint(
            f"opening_reason IN {OPENING_REASONS}",
            name="ck_payment_recovery_cases_opening_reason",
        ),
        sa.CheckConstraint(
            "(status = 'closed' AND closed_at IS NOT NULL AND closure_decision IS NOT NULL"
            f"  AND closure_decision IN {CLOSURE_DECISIONS})"
            " OR (status <> 'closed' AND closed_at IS NULL AND closure_decision IS NULL)",
            name="ck_payment_recovery_cases_closure",
        ),
        sa.CheckConstraint(
            "(assigned_issuer IS NULL AND assigned_subject IS NULL)"
            " OR (assigned_issuer IS NOT NULL AND assigned_subject IS NOT NULL"
            "  AND length(assigned_issuer) > 0 AND length(assigned_subject) > 0)",
            name="ck_payment_recovery_cases_assignee",
        ),
        sa.CheckConstraint("version >= 1", name="ck_payment_recovery_cases_version"),
    )
    op.create_index(
        ACTIVE_CASE_INDEX,
        CASES,
        ["attempt_id"],
        unique=True,
        postgresql_where=sa.text("status <> 'closed'"),
        sqlite_where=sa.text("status <> 'closed'"),
    )
    op.create_index("ix_payment_recovery_cases_status", CASES, ["status"])

    op.create_table(
        EVENTS,
        sa.Column("event_id", sa.String(length=36), nullable=False),
        sa.Column("case_id", sa.String(length=36), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_issuer", sa.String(length=512), nullable=True),
        sa.Column("actor_subject", sa.String(length=255), nullable=True),
        sa.Column("actor_display_name", sa.String(length=255), nullable=True),
        sa.Column("actor_authentication_method", sa.String(length=32), nullable=True),
        sa.Column("from_status", sa.String(length=32), nullable=True),
        sa.Column("to_status", sa.String(length=32), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("details", DOCUMENT_JSON, nullable=True),
        sa.Column(
            "recorded_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("event_id", name="pk_payment_recovery_case_events"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            [f"{CASES}.case_id"],
            name="fk_payment_recovery_case_events_case",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("case_id", "sequence", name="uq_payment_recovery_case_events_sequence"),
        sa.CheckConstraint(
            f"event_type IN {EVENT_TYPES}", name="ck_payment_recovery_case_events_type"
        ),
        sa.CheckConstraint("sequence >= 1", name="ck_payment_recovery_case_events_sequence"),
        sa.CheckConstraint(
            "(actor_type = 'system' AND event_type = 'opened'"
            "  AND actor_issuer IS NULL AND actor_subject IS NULL)"
            " OR (actor_type = 'operator' AND event_type <> 'opened'"
            "  AND actor_issuer IS NOT NULL AND actor_subject IS NOT NULL"
            "  AND length(actor_issuer) > 0 AND length(actor_subject) > 0)",
            name="ck_payment_recovery_case_events_actor",
        ),
        sa.CheckConstraint(
            f"(from_status IS NULL OR from_status IN {STATUSES})"
            f" AND (to_status IS NULL OR to_status IN {STATUSES})",
            name="ck_payment_recovery_case_events_statuses",
        ),
    )

    if _is_postgresql():
        op.create_check_constraint(
            "ck_payment_recovery_cases_assessment_object",
            CASES,
            "jsonb_typeof(opening_assessment) = 'object'",
        )
        for statement in (*POSTGRES_GUARD_FUNCTIONS, *POSTGRES_GUARD_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        for table, trigger in (
            (EVENTS, "trg_payment_recovery_case_events_no_truncate"),
            (EVENTS, "trg_payment_recovery_case_events_append_only"),
            (CASES, "trg_payment_recovery_cases_no_truncate"),
            (CASES, "trg_payment_recovery_cases_guard"),
        ):
            op.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {table}")
        op.execute("DROP FUNCTION IF EXISTS payment_recovery_cases_guard()")
        op.execute("DROP FUNCTION IF EXISTS payment_recovery_case_events_append_only()")
    op.drop_table(EVENTS)
    op.drop_index("ix_payment_recovery_cases_status", table_name=CASES)
    op.drop_index(ACTIVE_CASE_INDEX, table_name=CASES)
    op.drop_table(CASES)
