"""Persistence models."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

DocumentJSON = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")
"""JSON document column type: JSONB on PostgreSQL, generic JSON elsewhere.

``none_as_null`` stores Python ``None`` as SQL ``NULL`` (not JSON ``null``) so that
``NOT NULL`` constraints cannot be bypassed with a JSON null document.
"""


class Base(DeclarativeBase):
    """Base class for persistence models."""


class TransactionModel(Base):
    """Transaction persistence model."""

    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'completed', 'failed', 'timed_out', 'cancelled')",
            name="ck_transactions_status_allowed",
        ),
        UniqueConstraint(
            "idempotency_key",
            name="uq_transactions_idempotency_key",
        ),
        UniqueConstraint(
            "provider_transaction_id",
            name="uq_transactions_provider_transaction_id",
        ),
        Index("ix_transactions_provider_status", "provider", "status"),
    )

    transaction_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="daraja", index=True)
    rail: Mapped[str] = mapped_column(String(64), nullable=False, default="mpesa", index=True)
    provider_transaction_id: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        index=True,
    )
    provider_reference: Mapped[str | None] = mapped_column(
        String(128),
        nullable=True,
        index=True,
    )
    checkout_request_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        unique=True,
        index=True,
    )
    merchant_request_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    phone_number: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    account_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True, default="pending")
    result_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    mpesa_receipt_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        index=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )


class AuditEventModel(Base):
    """Audit event persistence model."""

    __tablename__ = "audit_events"

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(128), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        index=True,
    )
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    operator_subject: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    operator_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    operator_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    operator_roles: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)


class ApprovalRequestModel(Base):
    """Durable approval request (schema foundation; not yet wired into the runtime).

    The payment payload, its integrity hash, the policy snapshot and the reviewer quorum
    are captured once at creation. On PostgreSQL, migration ``0008_durable_approvals``
    installs triggers that reject any later change to those columns, reject reopening a
    resolved request, and reject deletion of requests.
    """

    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'expired')",
            name="ck_approval_requests_status_allowed",
        ),
        CheckConstraint(
            "required_reviewers BETWEEN 1 AND 10",
            name="ck_approval_requests_required_reviewers_range",
        ),
        CheckConstraint(
            "payload_hash_algorithm IN ('sha256')",
            name="ck_approval_requests_payload_hash_algorithm_allowed",
        ),
        CheckConstraint(
            "length(payload_hash) = 64 AND payload_hash = lower(payload_hash)",
            name="ck_approval_requests_payload_hash_format",
        ),
        CheckConstraint(
            "length(action) > 0",
            name="ck_approval_requests_action_not_empty",
        ),
        CheckConstraint(
            "length(policy_version) > 0",
            name="ck_approval_requests_policy_version_not_empty",
        ),
        CheckConstraint(
            "expires_at > created_at",
            name="ck_approval_requests_expiry_after_creation",
        ),
        CheckConstraint(
            "(status = 'pending' AND resolved_at IS NULL)"
            " OR (status <> 'pending' AND resolved_at IS NOT NULL)",
            name="ck_approval_requests_resolution_consistent",
        ),
        CheckConstraint("version >= 1", name="ck_approval_requests_version_positive"),
        UniqueConstraint(
            "approval_id",
            "payload_hash",
            name="uq_approval_requests_approval_id_payload_hash",
        ),
        Index("ix_approval_requests_status_expires_at", "status", "expires_at"),
    )

    approval_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    payment_payload: Mapped[dict[str, Any]] = mapped_column(DocumentJSON, nullable=False)
    payload_hash_algorithm: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="sha256",
    )
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_snapshot: Mapped[dict[str, Any]] = mapped_column(DocumentJSON, nullable=False)
    required_reviewers: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        index=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __mapper_args__ = {"version_id_col": version}


class ApprovalDecisionModel(Base):
    """Append-only record of one reviewer's approve or reject decision.

    Each reviewer, identified by ``(reviewer_issuer, reviewer_subject)``, may decide an
    approval at most once. The composite foreign key on ``(approval_id, payload_hash)``
    binds every decision to the exact payload hash of its approval request. On
    PostgreSQL, triggers make these rows immutable (no UPDATE or DELETE).
    """

    __tablename__ = "approval_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["approval_id", "payload_hash"],
            ["approval_requests.approval_id", "approval_requests.payload_hash"],
            name="fk_approval_decisions_approval_payload_hash",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "approval_id",
            "reviewer_issuer",
            "reviewer_subject",
            name="uq_approval_decisions_reviewer",
        ),
        CheckConstraint(
            "decision IN ('approve', 'reject')",
            name="ck_approval_decisions_decision_allowed",
        ),
        CheckConstraint(
            "length(reviewer_issuer) > 0",
            name="ck_approval_decisions_reviewer_issuer_not_empty",
        ),
        CheckConstraint(
            "length(reviewer_subject) > 0",
            name="ck_approval_decisions_reviewer_subject_not_empty",
        ),
        CheckConstraint(
            "authentication_method IN"
            " ('oidc_jwks', 'oidc_development', 'static_token', 'auth_disabled')",
            name="ck_approval_decisions_authentication_method_allowed",
        ),
        CheckConstraint(
            "principal_type IN ('human', 'application', 'unknown')",
            name="ck_approval_decisions_principal_type_allowed",
        ),
        Index(
            "ix_approval_decisions_reviewer",
            "reviewer_issuer",
            "reviewer_subject",
        ),
    )

    decision_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reviewer_issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    reviewer_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    reviewer_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    reviewer_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewer_roles: Mapped[list[str]] = mapped_column(DocumentJSON, nullable=False)
    authentication_method: Mapped[str] = mapped_column(String(32), nullable=False)
    principal_type: Mapped[str] = mapped_column(String(16), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class PaymentExecutionClaimModel(Base):
    """Durable claim granting one internal worker the right to execute one approval.

    Exactly one claim may exist per approval, bound by composite foreign key to the
    approval's stored payload hash. Only a SHA-256 hash of the claim token is stored.
    Execution state is kept here, never in ``approval_requests``. On PostgreSQL,
    migration ``0009_payment_execution_claims`` installs triggers that refuse claims
    for approvals that are not ``approved`` payment actions, keep claim identity, binding and
    attribution immutable, and reject deletion.
    """

    __tablename__ = "payment_execution_claims"
    __table_args__ = (
        ForeignKeyConstraint(
            ["approval_id", "payload_hash"],
            ["approval_requests.approval_id", "approval_requests.payload_hash"],
            name="fk_payment_execution_claims_approval_payload_hash",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("approval_id", name="uq_payment_execution_claims_approval_id"),
        UniqueConstraint(
            "claim_token_hash",
            name="uq_payment_execution_claims_claim_token_hash",
        ),
        UniqueConstraint(
            "claim_id",
            "approval_id",
            "payload_hash",
            name="uq_payment_execution_claims_identity",
        ),
        CheckConstraint(
            "status IN ('claimed')",
            name="ck_payment_execution_claims_status_allowed",
        ),
        CheckConstraint(
            "length(claim_token_hash) = 64 AND claim_token_hash = lower(claim_token_hash)",
            name="ck_payment_execution_claims_token_hash_format",
        ),
        CheckConstraint(
            "length(claimed_by) > 0",
            name="ck_payment_execution_claims_claimed_by_not_empty",
        ),
    )

    claim_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    claim_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    claimed_by: Mapped[str] = mapped_column(String(255), nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claimed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class PaymentExecutionAttemptModel(Base):
    """At most one execution attempt per claim, recorded by the claim owner (E2.1).

    Bound by composite foreign key to the claim, approval and approved payload hash.
    On PostgreSQL, migration ``0010_payment_execution_evidence`` makes attempts
    append-only and requires ``recorded_by`` to be the claim owner.
    """

    __tablename__ = "payment_execution_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["claim_id", "approval_id", "payload_hash"],
            [
                "payment_execution_claims.claim_id",
                "payment_execution_claims.approval_id",
                "payment_execution_claims.payload_hash",
            ],
            name="fk_payment_execution_attempts_claim_identity",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("claim_id", name="uq_payment_execution_attempts_claim_id"),
        UniqueConstraint(
            "attempt_id",
            "claim_id",
            "approval_id",
            "payload_hash",
            name="uq_payment_execution_attempts_identity",
        ),
        CheckConstraint(
            "length(provider) > 0 AND length(rail) > 0",
            name="ck_payment_execution_attempts_provider_not_empty",
        ),
        CheckConstraint(
            "length(recorded_by) > 0",
            name="ck_payment_execution_attempts_recorded_by_not_empty",
        ),
    )

    attempt_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    rail: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    recorded_by: Mapped[str] = mapped_column(String(255), nullable=False)
    correlation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class PaymentExecutionEvidenceModel(Base):
    """Append-only fact observed about one execution attempt (E2.1).

    Every row states its type, source and verification level. In E2.1 the only
    verification level is ``unverified``: an observed provider response is stored as
    reported and is never authoritative confirmation.
    """

    __tablename__ = "payment_execution_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["attempt_id", "claim_id", "approval_id", "payload_hash"],
            [
                "payment_execution_attempts.attempt_id",
                "payment_execution_attempts.claim_id",
                "payment_execution_attempts.approval_id",
                "payment_execution_attempts.payload_hash",
            ],
            name="fk_payment_execution_evidence_attempt_identity",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("attempt_id", "sequence", name="uq_payment_execution_evidence_sequence"),
        UniqueConstraint(
            "attempt_id",
            "observation_key",
            name="uq_payment_execution_evidence_observation_key",
        ),
        CheckConstraint("sequence >= 1", name="ck_payment_execution_evidence_sequence"),
        CheckConstraint(
            "verification_level IN ('unverified')",
            name="ck_payment_execution_evidence_verification_level",
        ),
        CheckConstraint(
            "length(evidence_hash) = 64 AND evidence_hash = lower(evidence_hash)",
            name="ck_payment_execution_evidence_hash_format",
        ),
        CheckConstraint(
            "length(observation_key) > 0",
            name="ck_payment_execution_evidence_observation_key_not_empty",
        ),
        Index("ix_payment_execution_evidence_checkout_request_id", "checkout_request_id"),
    )

    evidence_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(36), nullable=False)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    evidence_type: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence_source: Mapped[str] = mapped_column(String(32), nullable=False)
    verification_level: Mapped[str] = mapped_column(String(16), nullable=False)
    observation_key: Mapped[str] = mapped_column(String(200), nullable=False)
    evidence_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    uncertainty_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    result_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    result_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    checkout_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    merchant_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_transaction_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    provider_diagnostics: Mapped[dict[str, Any] | None] = mapped_column(DocumentJSON, nullable=True)
    """Redacted STK Push Query outcome (migration 0011); only on STK query rows."""
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )


class PaymentRecoveryCaseModel(Base):
    """Human investigation case for an uncertain or conflicting attempt (E2.3c.1).

    Statuses are investigation states, never payment states. Migration
    ``0012_payment_recovery_cases`` enforces one active case per attempt and, on
    PostgreSQL, immutability of the attempt binding and opening snapshot, no change to
    closed cases, single-step versioning and no deletion.
    """

    __tablename__ = "payment_recovery_cases"
    __table_args__ = (
        ForeignKeyConstraint(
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
        Index(
            "uq_payment_recovery_cases_active_attempt",
            "attempt_id",
            unique=True,
            postgresql_where=text("status <> 'closed'"),
            sqlite_where=text("status <> 'closed'"),
        ),
        Index("ix_payment_recovery_cases_status", "status"),
    )

    case_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(36), nullable=False)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    opening_reason: Mapped[str] = mapped_column(String(64), nullable=False)
    opening_assessment: Mapped[dict[str, Any]] = mapped_column(DocumentJSON, nullable=False)
    assigned_issuer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    assigned_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    closure_decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class PaymentRecoveryCaseEventModel(Base):
    """Append-only audit record of one recovery-case action (E2.3c.1)."""

    __tablename__ = "payment_recovery_case_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["case_id"],
            ["payment_recovery_cases.case_id"],
            name="fk_payment_recovery_case_events_case",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("case_id", "sequence", name="uq_payment_recovery_case_events_sequence"),
    )

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(36), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_issuer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    actor_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actor_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actor_authentication_method: Mapped[str | None] = mapped_column(String(32), nullable=True)
    from_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict[str, Any] | None] = mapped_column(DocumentJSON, nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class PaymentRecoveryOperationModel(Base):
    """One operator-authorized, read-only provider-status investigation (E2.3c.2).

    Reserved as ``requested`` before any provider call; moves once to ``recorded``,
    ``failed`` or ``uncertain``. Unique per case and operation key. Migration
    ``0013_payment_recovery_operations`` adds the PostgreSQL guard triggers.
    """

    __tablename__ = "payment_recovery_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["case_id"],
            ["payment_recovery_cases.case_id"],
            name="fk_payment_recovery_operations_case",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_payment_recovery_operations_evidence",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("case_id", "operation_key", name="uq_payment_recovery_operations_key"),
        Index("ix_payment_recovery_operations_case", "case_id", "requested_at"),
    )

    operation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(36), nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(36), nullable=False)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_by_issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    requested_by_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_by_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requested_by_authentication_method: Mapped[str] = mapped_column(String(32), nullable=False)
    dispatched: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    evidence_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(DocumentJSON, nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PaymentExecutionPreparationModel(Base):
    """Durable link from one payment intent to its approval, claim and attempt (E3.1).

    Written once, in the same transaction that reserves the E1 claim and records the
    E2.1 attempt, so a preparation exists only with both. One row per payment intent
    (``intent_key``, the approved payload's idempotency key), approval, claim and
    attempt. A preparation grants no dispatch: it only makes the payment eligible for a
    separate, explicitly gated submission operation that does not exist yet.

    Migration ``0014_payment_execution_prepare`` adds PostgreSQL triggers that keep
    rows append-only and require each row to match the approved request's intent key,
    amount and payload hash and the claim owner.
    """

    __tablename__ = "payment_execution_preparations"
    __table_args__ = (
        ForeignKeyConstraint(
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
        UniqueConstraint("intent_key", name="uq_payment_execution_preparations_intent_key"),
        UniqueConstraint("approval_id", name="uq_payment_execution_preparations_approval_id"),
        UniqueConstraint("claim_id", name="uq_payment_execution_preparations_claim_id"),
        UniqueConstraint("attempt_id", name="uq_payment_execution_preparations_attempt_id"),
        CheckConstraint("amount > 0", name="ck_payment_execution_preparations_amount_positive"),
        CheckConstraint(
            "currency IN ('KES')", name="ck_payment_execution_preparations_currency_allowed"
        ),
        CheckConstraint(
            "length(intent_key) > 0 AND length(prepared_by) > 0",
            name="ck_payment_execution_preparations_identity_not_empty",
        ),
    )

    preparation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    intent_key: Mapped[str] = mapped_column(String(128), nullable=False)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(36), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    prepared_by: Mapped[str] = mapped_column(String(255), nullable=False)
    prepared_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class PaymentDispatchOperationModel(Base):
    """The single durable record of sending one prepared payment to the provider (E3.2).

    ``reserved`` -> ``dispatch_started`` (committed, with ``submission_started`` evidence,
    before the provider call) -> ``acknowledged`` / ``provider_rejected`` / ``uncertain``;
    or ``reserved`` -> ``refused`` (nothing sent). Unique per preparation, intent, claim,
    attempt and submission key. Migration ``0015_payment_dispatch_operations`` adds the
    PostgreSQL guard triggers that enforce the lifecycle and bindings; migration
    ``0021_bind_dispatch_account_scope`` adds the immutable account scope.
    """

    __tablename__ = "payment_dispatch_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["preparation_id"],
            ["payment_execution_preparations.preparation_id"],
            name="fk_payment_dispatch_operations_preparation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["submission_evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_payment_dispatch_operations_submission_evidence",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["outcome_evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_payment_dispatch_operations_outcome_evidence",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("preparation_id", name="uq_payment_dispatch_operations_preparation"),
        UniqueConstraint("intent_key", name="uq_payment_dispatch_operations_intent_key"),
        UniqueConstraint("claim_id", name="uq_payment_dispatch_operations_claim_id"),
        UniqueConstraint("attempt_id", name="uq_payment_dispatch_operations_attempt_id"),
        UniqueConstraint("submission_key", name="uq_payment_dispatch_operations_submission_key"),
    )

    operation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    preparation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    intent_key: Mapped[str] = mapped_column(String(128), nullable=False)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    claim_id: Mapped[str] = mapped_column(String(36), nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(36), nullable=False)
    submission_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    executor_worker: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_by_issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    requested_by_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    requested_by_authentication_method: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_by_principal_type: Mapped[str] = mapped_column(String(16), nullable=False)
    reserved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    dispatch_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submission_evidence_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    outcome_evidence_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    checkout_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    merchant_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    response_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    failure_classification: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # E3.6b.3a (migration 0021): the provider account this reservation is bound to.
    # All NULL only for rows from before 0021 (account unknown); immutable once set.
    account_scope_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    account_provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_rail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_environment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    account_integration_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_collection_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_transaction_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_scope_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class PaymentIntentAdmissionModel(Base):
    """One durable approval request per admitted payment intent (E3.3a).

    Written in the same transaction that creates the request. The requester is
    attribution only (``mcp_agent`` carries no identity). Migration
    ``0016_payment_intent_admissions`` adds the PostgreSQL binding and append-only
    triggers.
    """

    __tablename__ = "payment_intent_admissions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["approval_id", "payload_hash"],
            ["approval_requests.approval_id", "approval_requests.payload_hash"],
            name="fk_payment_intent_admissions_approval_payload_hash",
            ondelete="RESTRICT",
        ),
        UniqueConstraint("approval_id", name="uq_payment_intent_admissions_approval_id"),
    )

    intent_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    approval_id: Mapped[str] = mapped_column(String(36), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    requester_type: Mapped[str] = mapped_column(String(16), nullable=False)
    requester_issuer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    requester_subject: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requester_principal_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    admitted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class PaymentCheckoutOwnershipModel(Base):
    """The one owner of each persisted ``CheckoutRequestID`` (E3.5b).

    ``owner_type`` is ``legacy_transaction`` (``owner_id`` = ``transactions.transaction_id``)
    or ``governed_dispatch`` (``owner_id`` = ``payment_dispatch_operations.operation_id``).
    Rows are written only by the PostgreSQL triggers that migration
    ``0017_payment_checkout_ownership`` installs on the owning tables, in the same
    statement that persists the identifier; they are append-only and never reassigned.
    """

    __tablename__ = "payment_checkout_ownership"
    __table_args__ = (
        UniqueConstraint("owner_type", "owner_id", name="uq_payment_checkout_ownership_owner"),
        CheckConstraint(
            "owner_type IN ('legacy_transaction', 'governed_dispatch')",
            name="ck_payment_checkout_ownership_owner_type",
        ),
        CheckConstraint(
            "length(checkout_request_id) > 0 AND length(owner_id) > 0",
            name="ck_payment_checkout_ownership_not_empty",
        ),
    )

    checkout_request_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_type: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class ProviderCallbackIntakeModel(Base):
    """A retained, not yet attributable provider callback observation (E3.5c).

    Provider-scoped and append-only (PostgreSQL triggers from migration
    ``0019_provider_callback_intake``). ``provider_transaction_id`` is restricted: it is
    never logged, audited, returned or listed. No raw payload, phone number or amount is
    stored.
    """

    __tablename__ = "provider_callback_intake"
    __table_args__ = (
        UniqueConstraint("provider", "fingerprint", name="uq_provider_callback_intake_fingerprint"),
        Index("ix_provider_callback_intake_reference", "provider", "provider_reference"),
    )

    intake_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    secondary_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    result_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider_transaction_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_verification: Mapped[str] = mapped_column(String(32), nullable=False)
    intake_reason: Mapped[str] = mapped_column(String(48), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )


class ProviderCallbackCorrelationModel(Base):
    """One operator-triggered correlation attempt for a retained callback (E3.5c).

    Append-only; at most one ``correlated`` row per intake row. On PostgreSQL a
    ``correlated`` row must match the registered governed owner and the evidence written
    for it (migrations ``0019_provider_callback_intake`` and ``0020_full_correlation_check``).
    """

    __tablename__ = "provider_callback_correlations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["intake_id"],
            ["provider_callback_intake.intake_id"],
            name="fk_provider_callback_correlations_intake",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["evidence_id"],
            ["payment_execution_evidence.evidence_id"],
            name="fk_provider_callback_correlations_evidence",
            ondelete="RESTRICT",
        ),
        Index(
            "uq_provider_callback_correlations_correlated",
            "intake_id",
            unique=True,
            postgresql_where=text("outcome = 'correlated'"),
            sqlite_where=text("outcome = 'correlated'"),
        ),
        Index("ix_provider_callback_correlations_intake", "intake_id"),
        Index(
            "uq_provider_callback_correlations_evidence",
            "evidence_id",
            unique=True,
            postgresql_where=text("outcome = 'correlated'"),
            sqlite_where=text("outcome = 'correlated'"),
        ),
    )

    correlation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    intake_id: Mapped[str] = mapped_column(String(36), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(48), nullable=False)
    owner_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    evidence_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actor_issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    actor_subject: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
