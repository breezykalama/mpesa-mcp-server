"""Create the durable provider callback intake and its correlation history (Slice E3.5c).

Until now a callback that could not be attributed when it arrived was answered and kept
only as an audit event: an early callback (before its dispatch recorded the provider's
identifier), an unknown identifier, an inconsistent owner, or a governed callback whose
evidence write or ownership lookup failed. ``provider_callback_intake`` retains such an
observation durably so that it can be correlated once ownership is authoritative.

``provider_callback_intake`` (append-only):

* provider-scoped identity: ``provider``, ``event_type``, ``provider_reference`` (for
  M-Pesa the ``CheckoutRequestID``) and ``secondary_reference``;
* the provider's own ``result_code`` and ``result_description``, verbatim, and the
  restricted ``provider_transaction_id`` (for M-Pesa the receipt). No phone number,
  amount, date or raw payload is stored;
* ``fingerprint``, a SHA-256 of every retained field, unique per provider: an identical
  redelivery is one row, a materially different observation another;
* ``source_verification`` (the transport check the delivery passed) and
  ``intake_reason`` (why it was retained), and ``received_at``.

``provider_callback_correlations`` (append-only) is the audit history of every
operator-triggered correlation attempt: ``correlated`` (with the owner and the evidence
row written for it) or ``unresolved`` (with the reason), and the verified operator. At
most one ``correlated`` row exists per intake row.

On PostgreSQL, triggers make both tables append-only (no UPDATE, DELETE or TRUNCATE) and
admit a ``correlated`` row only when it is consistent with the authoritative records:
the intake is an M-Pesa observation, ``payment_checkout_ownership`` registers its
``CheckoutRequestID`` to exactly that governed dispatch, and the referenced evidence is
a callback observation on that dispatch's attempt with the same identifier, result code
and receipt. Correlation therefore can never invent, choose or transfer an owner, and
another provider's identifier can never be correlated through the M-Pesa registry. No
existing table changes.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_provider_callback_intake"
down_revision = "0018_retain_legacy_owners"
branch_labels = None
depends_on = None

INTAKE = "provider_callback_intake"
CORRELATIONS = "provider_callback_correlations"
INTAKE_REASONS = (
    "unregistered_identifier",
    "ownership_unavailable",
    "ownership_inconsistent",
    "evidence_unavailable",
)
CORRELATION_REASONS = (
    "evidence_recorded",
    "evidence_recorded_conflicting",
    "evidence_duplicate",
    "evidence_conflict_recorded",
    "unregistered_identifier",
    "legacy_owner",
    "ownership_inconsistent",
    "unsupported_provider",
    "integrity_failure",
)


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


POSTGRES_FUNCTIONS = (
    """
    CREATE FUNCTION provider_callback_append_only() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% rows cannot be changed or removed', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END;
    $$
    """,
    f"""
    CREATE FUNCTION provider_callback_correlations_require_owner() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.outcome <> 'correlated' THEN
            RETURN NEW;
        END IF;
        IF NOT EXISTS (
            SELECT 1
            FROM {INTAKE} AS i
            JOIN payment_checkout_ownership AS o
              ON o.checkout_request_id = i.provider_reference
            JOIN payment_dispatch_operations AS d
              ON d.operation_id = o.owner_id
             AND d.checkout_request_id = i.provider_reference
            JOIN payment_execution_evidence AS e
              ON e.evidence_id = NEW.evidence_id
             AND e.attempt_id = d.attempt_id
            WHERE i.intake_id = NEW.intake_id
              AND i.provider = 'mpesa_daraja'
              AND o.owner_type = 'governed_dispatch'
              AND o.owner_type = NEW.owner_type
              AND o.owner_id = NEW.owner_id
              AND e.evidence_source = 'provider_callback'
              AND e.checkout_request_id = i.provider_reference
              AND e.result_code IS NOT DISTINCT FROM i.result_code
              AND e.provider_transaction_id IS NOT DISTINCT FROM i.provider_transaction_id
        ) THEN
            RAISE EXCEPTION 'correlation % does not match the registered owner and its evidence',
                NEW.correlation_id
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END;
    $$
    """,
)

POSTGRES_TRIGGERS = tuple(
    statement
    for table in (INTAKE, CORRELATIONS)
    for statement in (
        f"""
        CREATE TRIGGER trg_{table}_append_only
        BEFORE UPDATE OR DELETE ON {table}
        FOR EACH ROW EXECUTE FUNCTION provider_callback_append_only()
        """,
        f"""
        CREATE TRIGGER trg_{table}_no_truncate
        BEFORE TRUNCATE ON {table}
        FOR EACH STATEMENT EXECUTE FUNCTION provider_callback_append_only()
        """,
    )
) + (
    f"""
    CREATE TRIGGER trg_{CORRELATIONS}_require_owner
    BEFORE INSERT ON {CORRELATIONS}
    FOR EACH ROW EXECUTE FUNCTION provider_callback_correlations_require_owner()
    """,
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        INTAKE,
        sa.Column("intake_id", sa.String(length=36), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("provider_reference", sa.String(length=128), nullable=False),
        sa.Column("secondary_reference", sa.String(length=128), nullable=True),
        sa.Column("result_code", sa.String(length=32), nullable=True),
        sa.Column("result_description", sa.String(length=255), nullable=True),
        sa.Column("provider_transaction_id", sa.String(length=128), nullable=True),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("source_verification", sa.String(length=32), nullable=False),
        sa.Column("intake_reason", sa.String(length=48), nullable=False),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("intake_id", name="pk_provider_callback_intake"),
        sa.UniqueConstraint(
            "provider", "fingerprint", name="uq_provider_callback_intake_fingerprint"
        ),
        sa.CheckConstraint(
            f"intake_reason IN ({_in(INTAKE_REASONS)})",
            name="ck_provider_callback_intake_reason",
        ),
        sa.CheckConstraint(
            "length(provider) > 0 AND length(event_type) > 0"
            " AND length(provider_reference) > 0 AND length(source_verification) > 0"
            " AND length(fingerprint) = 64",
            name="ck_provider_callback_intake_not_empty",
        ),
    )
    op.create_index(
        "ix_provider_callback_intake_reference",
        INTAKE,
        ["provider", "provider_reference"],
    )
    op.create_table(
        CORRELATIONS,
        sa.Column("correlation_id", sa.String(length=36), nullable=False),
        sa.Column("intake_id", sa.String(length=36), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=48), nullable=False),
        sa.Column("owner_type", sa.String(length=32), nullable=True),
        sa.Column("owner_id", sa.String(length=36), nullable=True),
        sa.Column("evidence_id", sa.String(length=36), nullable=True),
        sa.Column("actor_issuer", sa.String(length=512), nullable=False),
        sa.Column("actor_subject", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("correlation_id", name="pk_provider_callback_correlations"),
        sa.ForeignKeyConstraint(
            ["intake_id"],
            [f"{INTAKE}.intake_id"],
            name="fk_provider_callback_correlations_intake",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_provider_callback_correlations_evidence",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            f"reason IN ({_in(CORRELATION_REASONS)})",
            name="ck_provider_callback_correlations_reason",
        ),
        sa.CheckConstraint(
            "COALESCE((outcome = 'correlated' AND owner_type IS NOT NULL"
            " AND owner_id IS NOT NULL AND evidence_id IS NOT NULL"
            " AND reason LIKE 'evidence_%')"
            " OR (outcome = 'unresolved' AND owner_type IS NULL AND owner_id IS NULL"
            " AND evidence_id IS NULL AND reason NOT LIKE 'evidence_%'), FALSE)",
            name="ck_provider_callback_correlations_outcome",
        ),
        sa.CheckConstraint(
            "length(actor_issuer) > 0 AND length(actor_subject) > 0",
            name="ck_provider_callback_correlations_actor",
        ),
    )
    op.create_index(
        "uq_provider_callback_correlations_correlated",
        CORRELATIONS,
        ["intake_id"],
        unique=True,
        postgresql_where=sa.text("outcome = 'correlated'"),
        sqlite_where=sa.text("outcome = 'correlated'"),
    )
    op.create_index("ix_provider_callback_correlations_intake", CORRELATIONS, ["intake_id"])

    if _is_postgresql():
        for statement in (*POSTGRES_FUNCTIONS, *POSTGRES_TRIGGERS):
            op.execute(statement)


def downgrade() -> None:
    if _is_postgresql():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{CORRELATIONS}_require_owner ON {CORRELATIONS}")
        for table in (CORRELATIONS, INTAKE):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
        op.execute("DROP FUNCTION IF EXISTS provider_callback_correlations_require_owner()")
        op.execute("DROP FUNCTION IF EXISTS provider_callback_append_only()")
    op.drop_table(CORRELATIONS)
    op.drop_table(INTAKE)
