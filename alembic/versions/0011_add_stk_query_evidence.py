"""Allow durable STK Push Query evidence on execution attempts (Slice E2.3a).

E2.1 evidence could not represent an STK Push Query: its source vocabulary had no
``provider_stk_push_query``, every provider observation required a result code (so an
uncertain query could not be recorded), and there was nowhere to keep the redacted
provider response for investigation. This migration makes the smallest compatible
change:

* adds a nullable ``provider_diagnostics`` document (JSONB on PostgreSQL) holding the
  redacted query outcome: transport, acceptance, provider-reported result, reasons and
  the redacted response;
* widens ``ck_payment_execution_evidence_type_source`` with two STK query branches:

  - ``provider_response_observed`` from ``provider_stk_push_query``: a correlated query
    result with a result code and the attempt's ``CheckoutRequestID``, never a
    settlement identifier;
  - ``provider_query_unresolved`` from ``provider_stk_push_query``: a query whose
    outcome is uncertain (timeout, error, malformed, mismatched or inconclusive), with
    no identifiers or result code in the indexed columns; details live only in the
    diagnostics;

* requires diagnostics on, and only on, STK query rows.

Existing rows and all E2.1 rules (append-only triggers, submission-first, ownership,
``verification_level = 'unverified'``) are unchanged.

Downgrade never fails on, deletes or rewrites existing evidence. On PostgreSQL it
restores the E2.1 CHECK as ``NOT VALID``. SQLite has no ``NOT VALID``, so when STK query
rows exist its downgrade keeps the widened source CHECK (a superset of E2.1's) instead
of the E2.1 one. In both cases dropping ``provider_diagnostics`` necessarily loses that
column's data; the rows themselves are kept. Re-upgrading SQLite with such rows skips
the diagnostics-required CHECK, because those rows no longer have diagnostics
(PostgreSQL adds it ``NOT VALID``, enforcing it for new rows only).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_stk_query_evidence"
down_revision = "0010_payment_execution_evidence"
branch_labels = None
depends_on = None

TABLE = "payment_execution_evidence"
TYPE_SOURCE_CHECK = "ck_payment_execution_evidence_type_source"
DIAGNOSTICS_CHECK = "ck_payment_execution_evidence_stk_query_diagnostics"
DIAGNOSTICS_OBJECT_CHECK = "ck_payment_execution_evidence_diagnostics_object"

DOCUMENT_JSON = sa.JSON(none_as_null=True).with_variant(
    postgresql.JSONB(none_as_null=True), "postgresql"
)

E21_TYPE_SOURCE = (
    "(evidence_type = 'submission_started' AND evidence_source = 'execution_worker'"
    "  AND uncertainty_reason IS NULL AND result_code IS NULL)"
    " OR (evidence_type = 'outcome_unknown' AND evidence_source = 'execution_worker'"
    "  AND uncertainty_reason IS NOT NULL AND uncertainty_reason IN"
    "   ('timeout', 'connection_error', 'unexpected_error', 'worker_interrupted')"
    "  AND result_code IS NULL)"
    " OR (evidence_type = 'provider_response_observed'"
    "  AND evidence_source IN"
    "   ('provider_initiation_response', 'provider_callback', 'provider_status_query')"
    "  AND uncertainty_reason IS NULL AND result_code IS NOT NULL)"
)
STK_QUERY_TYPE_SOURCE = (
    E21_TYPE_SOURCE + " OR (evidence_type = 'provider_response_observed'"
    "  AND evidence_source = 'provider_stk_push_query'"
    "  AND uncertainty_reason IS NULL AND result_code IS NOT NULL"
    "  AND checkout_request_id IS NOT NULL AND provider_transaction_id IS NULL)"
    " OR (evidence_type = 'provider_query_unresolved'"
    "  AND evidence_source = 'provider_stk_push_query'"
    "  AND uncertainty_reason IS NULL AND result_code IS NULL"
    "  AND checkout_request_id IS NULL AND merchant_request_id IS NULL"
    "  AND provider_transaction_id IS NULL)"
)
STK_QUERY_DIAGNOSTICS = (
    "(evidence_source = 'provider_stk_push_query' AND provider_diagnostics IS NOT NULL)"
    " OR (evidence_source <> 'provider_stk_push_query' AND provider_diagnostics IS NULL)"
)


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _has_stk_query_rows() -> bool:
    count = (
        op.get_bind()
        .execute(
            sa.text(
                f"SELECT count(*) FROM {TABLE} WHERE evidence_source = 'provider_stk_push_query'"
            )
        )
        .scalar_one()
    )
    return bool(count)


def upgrade() -> None:
    if _is_postgresql():
        op.add_column(TABLE, sa.Column("provider_diagnostics", DOCUMENT_JSON, nullable=True))
        op.drop_constraint(TYPE_SOURCE_CHECK, TABLE, type_="check")
        op.create_check_constraint(TYPE_SOURCE_CHECK, TABLE, STK_QUERY_TYPE_SOURCE)
        # NOT VALID: enforced for every new row; STK query rows kept by an earlier
        # downgrade (whose diagnostics were dropped) are never rejected or rewritten.
        op.execute(
            f"ALTER TABLE {TABLE} ADD CONSTRAINT {DIAGNOSTICS_CHECK} "
            f"CHECK ({STK_QUERY_DIAGNOSTICS}) NOT VALID"
        )
        op.create_check_constraint(
            DIAGNOSTICS_OBJECT_CHECK,
            TABLE,
            "provider_diagnostics IS NULL OR jsonb_typeof(provider_diagnostics) = 'object'",
        )
        return
    # SQLite rebuilds the table and re-checks every row; STK query rows kept by an earlier
    # downgrade have no diagnostics, so the diagnostics CHECK is only added without them.
    keep_existing = _has_stk_query_rows()
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("provider_diagnostics", DOCUMENT_JSON, nullable=True))
        batch.drop_constraint(TYPE_SOURCE_CHECK, type_="check")
        batch.create_check_constraint(TYPE_SOURCE_CHECK, STK_QUERY_TYPE_SOURCE)
        if not keep_existing:
            batch.create_check_constraint(DIAGNOSTICS_CHECK, STK_QUERY_DIAGNOSTICS)


def downgrade() -> None:
    if _is_postgresql():
        op.drop_constraint(DIAGNOSTICS_OBJECT_CHECK, TABLE, type_="check")
        op.drop_constraint(DIAGNOSTICS_CHECK, TABLE, type_="check")
        op.drop_constraint(TYPE_SOURCE_CHECK, TABLE, type_="check")
        # NOT VALID: existing (append-only) STK query rows are kept, never rejected.
        op.execute(
            f"ALTER TABLE {TABLE} ADD CONSTRAINT {TYPE_SOURCE_CHECK} "
            f"CHECK ({E21_TYPE_SOURCE}) NOT VALID"
        )
        op.drop_column(TABLE, "provider_diagnostics")
        return
    # SQLite has no NOT VALID: with STK query rows present the widened (superset) source
    # CHECK is kept so the rebuilt table never rejects existing evidence.
    keep_widened = _has_stk_query_rows()
    with op.batch_alter_table(TABLE) as batch:
        if _has_check(DIAGNOSTICS_CHECK):
            batch.drop_constraint(DIAGNOSTICS_CHECK, type_="check")
        if not keep_widened:
            batch.drop_constraint(TYPE_SOURCE_CHECK, type_="check")
            batch.create_check_constraint(TYPE_SOURCE_CHECK, E21_TYPE_SOURCE)
        batch.drop_column("provider_diagnostics")


def _has_check(name: str) -> bool:
    return any(
        check.get("name") == name
        for check in sa.inspect(op.get_bind()).get_check_constraints(TABLE)
    )
