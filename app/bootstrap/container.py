"""Application dependency container."""

from __future__ import annotations

from dataclasses import dataclass

from app.analytics.service import AnalyticsService
from app.approvals.durable_decisions import (
    DurableApprovalDecisionService,
    trusted_reviewer_issuers_from_settings,
)
from app.approvals.durable_store import DurableApprovalStore
from app.approvals.repository import InMemoryApprovalRepository
from app.approvals.service import ApprovalService
from app.audit.logger import InMemoryAuditLogger
from app.audit.repository import (
    AuditRepositoryProtocol,
    InMemoryAuditRepository,
    PostgresAuditRepository,
)
from app.callbacks.governed import GovernedCallbackIntake
from app.callbacks.intake import CallbackCorrelationService, ProviderCallbackIntakeRepository
from app.callbacks.replay import (
    InMemoryReplayProtection,
    RedisReplayProtection,
    ReplayProtectionProtocol,
)
from app.callbacks.source_verifier import (
    CallbackSourceVerifierProtocol,
    DevelopmentCallbackSourceVerifier,
    StrictBlockCallbackSourceVerifier,
    TrustedProxyCallbackSourceVerifier,
)
from app.config import Settings, allows_development_approval_authority, get_settings
from app.daraja.client import DarajaClientProtocol, MockDarajaClient, RealDarajaClient
from app.daraja.stk_push_query import StkPushQueryResult
from app.observability.metrics import InMemoryMetricsRecorder
from app.payments.account_scope import IntegrationAccountScope
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository
from app.payments.payment_admission import PaymentAdmissionService
from app.payments.providers import (
    AirtelMoneyMockProvider,
    DarajaPaymentProvider,
    PaymentProviderProtocol,
)
from app.payments.recovery_cases import PostgresRecoveryCaseRepository
from app.payments.recovery_operations import (
    PostgresRecoveryOperationRepository,
    RecoveryInvestigationService,
)
from app.payments.stk_query_evidence import StkQueryEvidenceService
from app.policy.tool_policy import ToolPolicyEngine
from app.rate_limit.limiter import InMemoryRateLimiter, RateLimiterProtocol, RedisRateLimiter
from app.receipts.generator import ReceiptGenerator
from app.reconciliation.service import ReconciliationService
from app.safety.policy import PaymentPolicy
from app.services.payment_service import PaymentService
from app.services.receipt_service import ReceiptService
from app.services.transaction_service import TransactionService
from app.storage.database import SessionFactory, create_database_engine, create_session_factory
from app.storage.repositories import (
    InMemoryTransactionRepository,
    PostgresTransactionRepository,
    TransactionRepositoryProtocol,
)

DEFAULT_MOCK_DATABASE_URL = "postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp"


@dataclass(frozen=True)
class AppContainer:
    """Application dependency container."""

    settings: Settings
    payment_policy: PaymentPolicy
    daraja_client: DarajaClientProtocol
    payment_provider: PaymentProviderProtocol
    transaction_repository: TransactionRepositoryProtocol
    approval_repository: InMemoryApprovalRepository
    audit_repository: AuditRepositoryProtocol
    audit_logger: InMemoryAuditLogger
    metrics_recorder: InMemoryMetricsRecorder
    tool_policy: ToolPolicyEngine
    rate_limiter: RateLimiterProtocol
    replay_protection: ReplayProtectionProtocol
    callback_source_verifier: CallbackSourceVerifierProtocol
    receipt_generator: ReceiptGenerator
    payment_service: PaymentService
    approval_service: ApprovalService
    transaction_service: TransactionService
    receipt_service: ReceiptService
    analytics_service: AnalyticsService
    reconciliation_service: ReconciliationService
    durable_approval_store: DurableApprovalStore | None = None
    """Shared PostgreSQL approval creation/retrieval (``STORAGE_MODE=postgres`` only).

    Isolated and non-executing: no live service receives it, it exposes no decision
    operation, and the live in-memory approval workflow is unchanged. See
    ``app.approvals.durable_store``.
    """
    durable_approval_decisions: DurableApprovalDecisionService | None = None
    """Verified human decisions on durable approvals (``STORAGE_MODE=postgres`` only).

    Non-executing: reaching quorum never initiates a payment. No live service receives
    it. See ``app.approvals.durable_decisions``.
    """
    recovery_investigations: RecoveryInvestigationService | None = None
    """Operator recovery inspection and read-only investigations (E2.3c.3).

    Built only with ``STORAGE_MODE=postgres`` (no in-memory fallback). Used only by the
    authenticated ``/api/v1/operator/recovery-cases`` routes; never initiates, retries
    or completes a payment.
    """
    recovery_status_queries_available: bool = False
    """``True`` only when the configured Daraja client can send an STK Push Query."""
    governed_callbacks: GovernedCallbackIntake | None = None
    """Governed STK callback ownership and evidence intake (E3.5b, ``postgres`` only).

    Used only by ``POST /callbacks/mpesa/stk``: it records a callback whose identifier
    is registered to a governed dispatch as ``unverified`` evidence. It never calls a
    provider, never submits, queries or retries, and never completes a payment.
    """
    callback_intake: ProviderCallbackIntakeRepository | None = None
    """Durable retention of callbacks that cannot be attributed yet (E3.5c, ``postgres``)."""
    callback_correlations: CallbackCorrelationService | None = None
    """Operator-triggered correlation of retained callbacks (E3.5c, ``postgres``)."""
    payment_admission: PaymentAdmissionService | None = None
    """Governed payment admission (MVP activation E2, ``STORAGE_MODE=postgres`` only).

    Used only by ``POST /api/v1/operator/payments``. It creates the durable, account-bound
    approval request a verified human must decide, through the shared durable approval
    store. It reads the trusted adapter's account scope through a scope-only view and
    never prepares, claims, dispatches or sends a payment.
    """

    @classmethod
    def mock(cls, settings: Settings | None = None) -> AppContainer:
        """Build a mock-backed container for local development and tests."""

        resolved_settings = settings or Settings(database_url=DEFAULT_MOCK_DATABASE_URL)
        session_factory = cls._create_session_factory(resolved_settings)
        transaction_repository = cls._create_transaction_repository(
            resolved_settings,
            session_factory,
        )
        approval_repository = InMemoryApprovalRepository()
        durable_approval_store = (
            DurableApprovalStore.from_settings(resolved_settings, session_factory)
            if session_factory is not None
            else None
        )
        durable_approval_decisions = (
            DurableApprovalDecisionService.from_settings(resolved_settings, session_factory)
            if session_factory is not None
            else None
        )
        audit_repository = cls._create_audit_repository(resolved_settings, session_factory)
        audit_logger = InMemoryAuditLogger(repository=audit_repository)
        metrics_recorder = InMemoryMetricsRecorder()
        tool_policy = ToolPolicyEngine.from_settings(resolved_settings)
        rate_limiter = cls._create_rate_limiter(resolved_settings)
        replay_protection = cls._create_replay_protection(resolved_settings)
        callback_source_verifier = cls._create_callback_source_verifier(resolved_settings)
        daraja_client = cls._create_daraja_client(resolved_settings)
        payment_provider = cls._create_payment_provider(resolved_settings, daraja_client)
        recovery_investigations = (
            cls._create_recovery_investigations(resolved_settings, session_factory, daraja_client)
            if session_factory is not None
            else None
        )
        payment_policy = PaymentPolicy(max_stk_amount=resolved_settings.max_stk_amount)
        payment_admission = (
            PaymentAdmissionService(
                session_factory,
                approval_store=durable_approval_store,
                policy=payment_policy,
                trusted_requester_issuers=trusted_reviewer_issuers_from_settings(resolved_settings),
                payment_provider=_AccountScopeView(payment_provider),
            )
            if session_factory is not None and durable_approval_store is not None
            else None
        )
        receipt_generator = ReceiptGenerator()
        approval_service = ApprovalService(
            approval_repository=approval_repository,
            audit_logger=audit_logger,
            expiry_minutes=resolved_settings.approval_expiry_minutes,
            required_reviewers=resolved_settings.approval_required_reviewers,
            high_risk_required_reviewers=(resolved_settings.high_risk_approval_required_reviewers),
            high_risk_amount_threshold=resolved_settings.high_risk_amount_threshold,
            allow_development_reviewers=allows_development_approval_authority(resolved_settings),
        )

        return cls(
            settings=resolved_settings,
            payment_policy=payment_policy,
            daraja_client=daraja_client,
            payment_provider=payment_provider,
            transaction_repository=transaction_repository,
            approval_repository=approval_repository,
            audit_repository=audit_repository,
            audit_logger=audit_logger,
            metrics_recorder=metrics_recorder,
            tool_policy=tool_policy,
            rate_limiter=rate_limiter,
            replay_protection=replay_protection,
            callback_source_verifier=callback_source_verifier,
            receipt_generator=receipt_generator,
            approval_service=approval_service,
            # Contained legacy entry point (E3.3b): holds no provider, never submits.
            payment_service=PaymentService(),
            transaction_service=TransactionService(
                policy=payment_policy,
                payment_provider=payment_provider,
                transaction_repository=transaction_repository,
                audit_logger=audit_logger,
                metrics_recorder=metrics_recorder,
            ),
            receipt_service=ReceiptService(
                transaction_repository=transaction_repository,
                receipt_generator=receipt_generator,
                audit_logger=audit_logger,
                metrics_recorder=metrics_recorder,
            ),
            analytics_service=AnalyticsService(transaction_repository=transaction_repository),
            reconciliation_service=ReconciliationService(
                transaction_repository=transaction_repository,
                payment_provider=payment_provider,
                stale_pending_minutes=resolved_settings.reconciliation_stale_pending_minutes,
            ),
            durable_approval_store=durable_approval_store,
            durable_approval_decisions=durable_approval_decisions,
            recovery_investigations=recovery_investigations,
            recovery_status_queries_available=(
                recovery_investigations is not None and isinstance(daraja_client, RealDarajaClient)
            ),
            governed_callbacks=(
                GovernedCallbackIntake(session_factory=session_factory)
                if session_factory is not None
                else None
            ),
            callback_intake=(
                ProviderCallbackIntakeRepository(session_factory)
                if session_factory is not None
                else None
            ),
            callback_correlations=(
                CallbackCorrelationService(
                    session_factory,
                    trusted_operator_issuers=trusted_reviewer_issuers_from_settings(
                        resolved_settings
                    ),
                )
                if session_factory is not None
                else None
            ),
            payment_admission=payment_admission,
        )

    @classmethod
    def from_environment(cls) -> AppContainer:
        """Build the application container from environment settings, fail closed.

        This is the only environment-backed constructor, and it is a serving path: the
        authoritative configuration gate runs before any repository, client, or payment
        provider is built. It performs configuration validation only; network
        dependency checks stay in the startup entry points. Tests that need a container
        for explicit settings use ``AppContainer.mock(settings=...)``.
        """

        from app.startup import enforce_startup_safety

        settings = get_settings()
        enforce_startup_safety(settings, check_dependencies=False)
        return cls.mock(settings=settings)

    @staticmethod
    def _create_recovery_investigations(
        settings: Settings,
        session_factory: SessionFactory,
        daraja_client: DarajaClientProtocol,
    ) -> RecoveryInvestigationService:
        """Durable recovery services; trust comes only from the JWKS issuer setting."""

        trusted = trusted_reviewer_issuers_from_settings(settings)
        evidence = PostgresExecutionEvidenceRepository(session_factory)
        query_client = (
            daraja_client
            if isinstance(daraja_client, RealDarajaClient)
            else _UnavailableStkQueryClient()
        )
        return RecoveryInvestigationService(
            evidence=evidence,
            cases=PostgresRecoveryCaseRepository(session_factory, trusted_operator_issuers=trusted),
            operations=PostgresRecoveryOperationRepository(
                session_factory,
                trusted_operator_issuers=trusted,
                investigation_cooldown_seconds=settings.recovery_investigation_cooldown_seconds,
            ),
            status_queries=StkQueryEvidenceService(evidence, query_client),
            trusted_operator_issuers=trusted,
        )

    @staticmethod
    def _create_daraja_client(settings: Settings) -> DarajaClientProtocol:
        if settings.daraja_mode == "mock":
            return MockDarajaClient()

        if settings.daraja_mode in {"sandbox", "production"}:
            return RealDarajaClient(settings=settings)

        raise ValueError("DARAJA_MODE must be one of: mock, sandbox, production.")

    @staticmethod
    def _create_payment_provider(
        settings: Settings,
        daraja_client: DarajaClientProtocol,
    ) -> PaymentProviderProtocol:
        if settings.payment_provider == "daraja":
            return DarajaPaymentProvider(daraja_client)

        if settings.payment_provider == "airtel_mock":
            return AirtelMoneyMockProvider()

        raise ValueError("PAYMENT_PROVIDER must be one of: daraja, airtel_mock.")

    @staticmethod
    def _create_rate_limiter(settings: Settings) -> RateLimiterProtocol:
        if settings.rate_limit_mode == "memory":
            return InMemoryRateLimiter()

        if settings.rate_limit_mode == "redis":
            return RedisRateLimiter(redis_url=settings.redis_url)

        raise ValueError("RATE_LIMIT_MODE must be one of: memory, redis.")

    @staticmethod
    def _create_replay_protection(settings: Settings) -> ReplayProtectionProtocol:
        if settings.callback_replay_mode == "memory":
            return InMemoryReplayProtection()

        if settings.callback_replay_mode == "redis":
            return RedisReplayProtection(redis_url=settings.redis_url)

        raise ValueError("CALLBACK_REPLAY_MODE must be one of: memory, redis.")

    @staticmethod
    def _create_callback_source_verifier(
        settings: Settings,
    ) -> CallbackSourceVerifierProtocol:
        if settings.callback_source_verification_mode == "development":
            return DevelopmentCallbackSourceVerifier()

        if settings.callback_source_verification_mode == "strict_block":
            return StrictBlockCallbackSourceVerifier()

        if settings.callback_source_verification_mode == "trusted_proxy":
            if settings.trusted_proxy_shared_secret is None:
                raise ValueError("TRUSTED_PROXY_SHARED_SECRET is required for trusted_proxy mode.")
            return TrustedProxyCallbackSourceVerifier(
                header_name=settings.trusted_proxy_header_name,
                shared_secret=settings.trusted_proxy_shared_secret,
            )

        raise ValueError(
            "CALLBACK_SOURCE_VERIFICATION_MODE must be one of: "
            "development, trusted_proxy, strict_block."
        )

    @staticmethod
    def _create_session_factory(settings: Settings) -> SessionFactory | None:
        if settings.storage_mode != "postgres":
            return None

        engine = create_database_engine(settings)
        return create_session_factory(engine)

    @staticmethod
    def _create_transaction_repository(
        settings: Settings,
        session_factory: SessionFactory | None,
    ) -> TransactionRepositoryProtocol:
        if settings.storage_mode == "memory":
            return InMemoryTransactionRepository()

        if settings.storage_mode == "postgres":
            if session_factory is None:
                raise ValueError("Postgres storage requires a session factory.")
            return PostgresTransactionRepository(session_factory)

        raise ValueError("STORAGE_MODE must be one of: memory, postgres.")

    @staticmethod
    def _create_audit_repository(
        settings: Settings,
        session_factory: SessionFactory | None,
    ) -> AuditRepositoryProtocol:
        if settings.storage_mode == "memory":
            return InMemoryAuditRepository()

        if settings.storage_mode == "postgres":
            if session_factory is None:
                raise ValueError("Postgres audit storage requires a session factory.")
            return PostgresAuditRepository(session_factory)

        raise ValueError("STORAGE_MODE must be one of: memory, postgres.")


def create_app_container() -> AppContainer:
    """Create the default application container from environment settings."""

    return AppContainer.from_environment()


class _UnavailableStkQueryClient:
    """Stand-in when the configured Daraja client cannot query (mock mode).

    The recovery routes refuse investigations before reserving anything when
    ``recovery_status_queries_available`` is false, so this is never called in practice;
    if it were, it fails closed without any network call.
    """

    def query_stk_push_status(self, checkout_request_id: str) -> StkPushQueryResult:
        raise RuntimeError("STK Push Query is not available with the configured Daraja client.")


class _AccountScopeView:
    """The only part of the payment adapter that admission may use: its account scope.

    Admission approves the account every payment through the configured adapter is sent
    to. It receives this view instead of the adapter, so it holds no payment, status or
    provider operation. Reading the scope never contacts the provider.
    """

    __slots__ = ("_read_scope",)

    def __init__(self, provider: PaymentProviderProtocol) -> None:
        self._read_scope = provider.integration_account_scope

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        return self._read_scope()
