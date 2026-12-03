"""Bind every new dispatch to the account the human approved (E3.6b.3b).

Since E3.6b.3b an approval payload (v2) embeds the approved ``IntegrationAccountScope``
under the existing payload digest. This migration replaces the dispatch guard function
(0021's, not rewritten) with the same function plus two additions:

* INSERT: the reservation's approval must have ``payload_hash`` equal to the row's, a
  v2 payload (``payload_version`` the JSON number 2) and an ``account_scope`` object of
  exactly eight keys whose every field, with its JSON type, equals the row's scope
  column. A matching hash alone is not enough; a v1 approval covers no account.
* ``reserved`` -> ``dispatch_started``: the same rule, so a reservation made under 0021
  for an approval that does not cover its account can never cross the boundary.

Every 0021 rule is kept verbatim (``tests`` compare the two bodies). No column, table or
row changes: approval payloads are already immutable (0008), and nothing is backfilled.
The downgrade restores the 0021 function exactly.
"""

from __future__ import annotations

from alembic import op

revision = "0022_approved_account_binding"
down_revision = "0021_bind_dispatch_account_scope"
branch_labels = None
depends_on = None

TABLE = "payment_dispatch_operations"

# The 0021 canonical scope-hash expression, verbatim.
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
            -- 0022: the account must be exactly the one the human approved: the
            -- approval payload is v2 and every embedded scope field (typed) equals the
            -- row's. A matching hash alone is not enough; a v1 approval covers none.
            IF NOT EXISTS (
                SELECT 1 FROM approval_requests AS a
                WHERE a.approval_id = NEW.approval_id
                  AND a.payload_hash = NEW.payload_hash
                  AND jsonb_typeof(a.payment_payload) = 'object'
                  AND jsonb_typeof(a.payment_payload->'payload_version') = 'number'
                  AND a.payment_payload->>'payload_version' = '2'
                  AND jsonb_typeof(a.payment_payload->'account_scope') = 'object'
                  AND (SELECT count(*) FROM jsonb_object_keys(
                      a.payment_payload->'account_scope')) = 8
                  AND jsonb_typeof(a.payment_payload->'account_scope'->'scope_version')
                      = 'number'
                  AND a.payment_payload->'account_scope'->>'scope_version'
                      = NEW.account_scope_version::text
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'provider') = 'string'
                  AND a.payment_payload->'account_scope'->>'provider'
                      = NEW.account_provider
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'rail') = 'string'
                  AND a.payment_payload->'account_scope'->>'rail'
                      = NEW.account_rail
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'environment') = 'string'
                  AND a.payment_payload->'account_scope'->>'environment'
                      = NEW.account_environment
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'integration_account') = 'string'
                  AND a.payment_payload->'account_scope'->>'integration_account'
                      = NEW.account_integration_id
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'collection_account') = 'string'
                  AND a.payment_payload->'account_scope'->>'collection_account'
                      = NEW.account_collection_id
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'transaction_type') = 'string'
                  AND a.payment_payload->'account_scope'->>'transaction_type'
                      = NEW.account_transaction_type
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'scope_hash') = 'string'
                  AND a.payment_payload->'account_scope'->>'scope_hash'
                      = NEW.account_scope_hash
            ) THEN
                RAISE EXCEPTION 'dispatch operation % account was not approved',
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
            -- 0022: a reservation whose account the approval does not cover (for
            -- example one made under 0021 for a v1 approval) never crosses either.
            IF NOT EXISTS (
                SELECT 1 FROM approval_requests AS a
                WHERE a.approval_id = NEW.approval_id
                  AND a.payload_hash = NEW.payload_hash
                  AND jsonb_typeof(a.payment_payload) = 'object'
                  AND jsonb_typeof(a.payment_payload->'payload_version') = 'number'
                  AND a.payment_payload->>'payload_version' = '2'
                  AND jsonb_typeof(a.payment_payload->'account_scope') = 'object'
                  AND (SELECT count(*) FROM jsonb_object_keys(
                      a.payment_payload->'account_scope')) = 8
                  AND jsonb_typeof(a.payment_payload->'account_scope'->'scope_version')
                      = 'number'
                  AND a.payment_payload->'account_scope'->>'scope_version'
                      = NEW.account_scope_version::text
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'provider') = 'string'
                  AND a.payment_payload->'account_scope'->>'provider'
                      = NEW.account_provider
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'rail') = 'string'
                  AND a.payment_payload->'account_scope'->>'rail'
                      = NEW.account_rail
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'environment') = 'string'
                  AND a.payment_payload->'account_scope'->>'environment'
                      = NEW.account_environment
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'integration_account') = 'string'
                  AND a.payment_payload->'account_scope'->>'integration_account'
                      = NEW.account_integration_id
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'collection_account') = 'string'
                  AND a.payment_payload->'account_scope'->>'collection_account'
                      = NEW.account_collection_id
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'transaction_type') = 'string'
                  AND a.payment_payload->'account_scope'->>'transaction_type'
                      = NEW.account_transaction_type
                  AND jsonb_typeof(
                      a.payment_payload->'account_scope'->'scope_hash') = 'string'
                  AND a.payment_payload->'account_scope'->>'scope_hash'
                      = NEW.account_scope_hash
            ) THEN
                RAISE EXCEPTION 'dispatch operation % account was not approved',
                    OLD.operation_id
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

# The 0021 function, verbatim, restored on downgrade.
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


def _is_postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if _is_postgresql():
        op.execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
        op.execute(STRICT_FUNCTION)


def downgrade() -> None:
    if _is_postgresql():
        op.execute(f"LOCK TABLE {TABLE} IN SHARE ROW EXCLUSIVE MODE")
        op.execute(PREVIOUS_FUNCTION)
