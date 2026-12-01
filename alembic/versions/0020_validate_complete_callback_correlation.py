"""Validate the complete observation of every successful callback correlation (E3.5c).

Migration 0019 admitted a ``correlated`` row when the intake, the ownership registry, the
governed dispatch and an evidence row agreed on the ``CheckoutRequestID``, result code and
receipt only. Direct SQL could therefore link a retained callback that differs in its
``MerchantRequestID`` or ``ResultDesc`` (a replay conflict that was never recorded) to the
evidence of another, merely similar callback; the forged success was append-only and hid
the unrecorded conflict for good.

This migration replaces the trigger function so that a ``correlated`` row requires:

* the intake to be an M-Pesa ``stk_push_result`` observation;
* ``payment_checkout_ownership`` to register its ``CheckoutRequestID`` to exactly that
  governed dispatch, carrying the same identifier;
* the evidence to be a ``provider_callback`` ``provider_response_observed`` row on that
  dispatch's attempt whose ``CheckoutRequestID``, ``MerchantRequestID``, ``ResultCode``,
  ``ResultDesc`` and receipt all equal the retained ones (null-safe);
* the evidence's observation identity to be that callback's: either exactly the replay
  key the application derives from the identifier, result code and receipt, or a
  preserved replay conflict (``callback_conflict:``), whose full content is matched above.

A partial unique index also allows each evidence row to back at most one successful
correlation, so two different retained callbacks can never share one evidence row.

**Existing data.** The upgrade locks the correlation history and refuses, changing
nothing, if any existing ``correlated`` row fails the new rule or shares its evidence
row with another; such rows must be investigated, never repaired automatically.
Downgrade (disposable environments only) restores the 0019 rule. 0019 is not rewritten.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020_full_correlation_check"
down_revision = "0019_provider_callback_intake"
branch_labels = None
depends_on = None

CORRELATIONS = "provider_callback_correlations"
EVIDENCE_INDEX = "uq_provider_callback_correlations_evidence"

# The application's callback replay key (app.callbacks.replay.callback_replay_key):
# sha256 of the canonical JSON {"CheckoutRequestID", "MpesaReceiptNumber", "ResultCode"}.
# The adapter admits only [A-Za-z0-9_.:-] identifiers and integer result codes, so no
# JSON escaping can differ between Python and this expression.
REPLAY_KEY = (
    "'provider_callback:callback_replay:' || encode(sha256(convert_to("
    """'{"CheckoutRequestID":"' || i.provider_reference"""
    """ || '","MpesaReceiptNumber":"' || COALESCE(i.provider_transaction_id, '')"""
    """ || '","ResultCode":"' || COALESCE(i.result_code, '') || '"}'"""
    ", 'UTF8')), 'hex')"
)

COMPLETE_MATCH = f"""
    SELECT 1
    FROM provider_callback_intake AS i
    JOIN payment_checkout_ownership AS o
      ON o.checkout_request_id = i.provider_reference
    JOIN payment_dispatch_operations AS d
      ON d.operation_id = o.owner_id
     AND d.checkout_request_id = i.provider_reference
    JOIN payment_execution_evidence AS e
      ON e.evidence_id = __EVIDENCE_ID__
     AND e.attempt_id = d.attempt_id
    WHERE i.intake_id = __INTAKE_ID__
      AND i.provider = 'mpesa_daraja'
      AND i.event_type = 'stk_push_result'
      AND o.owner_type = 'governed_dispatch'
      AND o.owner_type = __OWNER_TYPE__
      AND o.owner_id = __OWNER_ID__
      AND e.evidence_source = 'provider_callback'
      AND e.evidence_type = 'provider_response_observed'
      AND e.checkout_request_id = i.provider_reference
      AND e.merchant_request_id IS NOT DISTINCT FROM i.secondary_reference
      AND e.result_code IS NOT DISTINCT FROM i.result_code
      AND e.result_description IS NOT DISTINCT FROM i.result_description
      AND e.provider_transaction_id IS NOT DISTINCT FROM i.provider_transaction_id
      AND (
          e.observation_key = {REPLAY_KEY}
          OR e.observation_key LIKE 'provider_callback:callback_conflict:%'
      )
"""


def _complete_match(evidence_id: str, intake_id: str, owner_type: str, owner_id: str) -> str:
    return (
        COMPLETE_MATCH.replace("__EVIDENCE_ID__", evidence_id)
        .replace("__INTAKE_ID__", intake_id)
        .replace("__OWNER_TYPE__", owner_type)
        .replace("__OWNER_ID__", owner_id)
    )


STRICT_FUNCTION = f"""
CREATE OR REPLACE FUNCTION provider_callback_correlations_require_owner() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.outcome <> 'correlated' THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS ({
    _complete_match("NEW.evidence_id", "NEW.intake_id", "NEW.owner_type", "NEW.owner_id")
}) THEN
        RAISE EXCEPTION 'correlation % does not match the registered owner and its evidence',
            NEW.correlation_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END;
$$
"""

# The 0019 function, restored on downgrade.
PREVIOUS_FUNCTION = """
CREATE OR REPLACE FUNCTION provider_callback_correlations_require_owner() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.outcome <> 'correlated' THEN
        RETURN NEW;
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM provider_callback_intake AS i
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
"""

UNSAFE_CORRELATIONS = (
    (
        "successful correlations whose evidence does not match the retained observation",
        f"SELECT count(*) FROM {CORRELATIONS} AS c WHERE c.outcome = 'correlated'"
        " AND NOT EXISTS ("
        + _complete_match("c.evidence_id", "c.intake_id", "c.owner_type", "c.owner_id")
        + ")",
    ),
    (
        "evidence rows backing more than one successful correlation",
        f"SELECT count(*) FROM (SELECT evidence_id FROM {CORRELATIONS}"
        " WHERE outcome = 'correlated' GROUP BY evidence_id HAVING count(*) > 1) AS shared",
    ),
)


class UnsafeCorrelationError(RuntimeError):
    """Existing successful correlations fail the complete-observation rule."""


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if _is_postgresql():
        op.execute(f"LOCK TABLE {CORRELATIONS} IN SHARE ROW EXCLUSIVE MODE")
        bind = op.get_bind()
        problems = [
            f"{count} {description}"
            for description, query in UNSAFE_CORRELATIONS
            for count in (int(bind.execute(sa.text(query)).scalar_one()),)
            if count
        ]
        if problems:
            raise UnsafeCorrelationError(
                "Existing callback correlations are inconsistent: "
                + "; ".join(problems)
                + ". Nothing is repaired automatically and no record was changed;"
                " investigate them before running this migration."
            )
        op.execute(STRICT_FUNCTION)
    op.create_index(
        EVIDENCE_INDEX,
        CORRELATIONS,
        ["evidence_id"],
        unique=True,
        postgresql_where=sa.text("outcome = 'correlated'"),
        sqlite_where=sa.text("outcome = 'correlated'"),
    )


def downgrade() -> None:
    op.drop_index(EVIDENCE_INDEX, table_name=CORRELATIONS)
    if _is_postgresql():
        op.execute(PREVIOUS_FUNCTION)
