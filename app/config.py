"""Application configuration."""

from __future__ import annotations

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

CANONICAL_MODE_FIELDS = (
    "daraja_mode",
    "payment_provider",
    "storage_mode",
    "rate_limit_mode",
    "callback_replay_mode",
    "callback_source_verification_mode",
    "auth_mode",
    "oidc_provider_mode",
)
"""Mode-like settings that are canonicalized to trimmed lower case at load time."""


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables."""

    # Unset means "not declared". Only mock Daraja may run without an explicit APP_ENV;
    # see app.deployment.classify_deployment.
    app_env: str | None = None
    database_url: str = "postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp"
    storage_mode: str = "memory"
    payment_provider: str = "daraja"
    daraja_mode: str = "mock"
    daraja_sandbox_base_url: str = "https://sandbox.safaricom.co.ke"
    daraja_production_base_url: str = "https://api.safaricom.co.ke"
    daraja_consumer_key: str | None = None
    daraja_consumer_secret: str | None = None
    daraja_passkey: str | None = None
    daraja_shortcode: str | None = None
    daraja_callback_url: str | None = None
    daraja_sandbox_consumer_key: str | None = None
    daraja_sandbox_consumer_secret: str | None = None
    daraja_sandbox_passkey: str | None = None
    daraja_sandbox_shortcode: str | None = None
    daraja_sandbox_callback_url: str | None = None
    daraja_production_consumer_key: str | None = None
    daraja_production_consumer_secret: str | None = None
    daraja_production_passkey: str | None = None
    daraja_production_shortcode: str | None = None
    daraja_production_callback_url: str | None = None
    daraja_initiator_name: str | None = None
    daraja_security_credential: str | None = None
    daraja_transaction_status_result_url: str | None = None
    daraja_transaction_status_timeout_url: str | None = None
    daraja_identifier_type: int = 4
    daraja_transaction_status_remarks: str = "Transaction status query"
    daraja_transaction_status_occasion: str = "Mpesa MCP status check"
    daraja_request_timeout_seconds: float = 10.0
    daraja_max_retries: int = 2
    daraja_retry_backoff_seconds: float = 0.5
    daraja_circuit_breaker_enabled: bool = True
    daraja_circuit_breaker_failure_threshold: int = 5
    daraja_circuit_breaker_recovery_seconds: float = 60.0
    callback_shared_secret: str | None = None
    callback_source_verification_mode: str = "development"
    trusted_proxy_shared_secret: str | None = None
    trusted_proxy_header_name: str = "X-Trusted-Callback-Proxy"
    callback_replay_protection_enabled: bool = True
    callback_replay_window_seconds: int = 600
    callback_replay_mode: str = "memory"
    max_stk_amount: int = 10000
    rate_limit_enabled: bool = True
    rate_limit_mode: str = "memory"
    rate_limit_window_seconds: int = 60
    rate_limit_max_stk_push: int = 5
    rate_limit_max_approval_actions: int = 10
    rate_limit_max_status_checks: int = 30
    enabled_mcp_tools: str = ""
    blocked_mcp_tools: str = ""
    approval_required_mcp_tools: str = ""
    reconciliation_stale_pending_minutes: int = 15
    redis_url: str = "redis://localhost:6379/0"
    log_level: str = "INFO"
    log_format: str = "json"
    auth_mode: str = "token"
    operator_auth_enabled: bool = True
    operator_viewer_token: str | None = None
    operator_approver_token: str | None = None
    operator_admin_token: str | None = None
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_provider_mode: str = "development"
    oidc_jwks_cache_seconds: int = 3600
    oidc_clock_skew_seconds: int = 60
    oidc_email_claim: str = "email"
    oidc_name_claim: str = "name"
    oidc_groups_claim: str = "groups"
    oidc_roles_claim: str = "roles"
    oidc_development_subject: str = "development-operator"
    oidc_development_email: str | None = "operator@example.test"
    oidc_development_display_name: str = "Development Operator"
    oidc_development_groups: str = ""
    oidc_viewer_groups: str = ""
    oidc_approver_groups: str = ""
    oidc_admin_groups: str = ""
    # Execution-service identity (E3.3c). Deny-by-default: execution stays unavailable
    # unless all of these are set and OIDC JWKS authentication is configured. The
    # execution audience must differ from OIDC_AUDIENCE, so operator-API tokens are never
    # execution tokens. Subjects are comma-separated OIDC application subjects.
    execution_oidc_audience: str | None = None
    execution_allowed_subjects: str = ""
    execution_required_app_role: str = "Payments.Execute"
    # MVP activation E1: an explicit operator intent, never a capability. Strictly
    # ``true``/``false`` (default false); it enables nothing by itself, and startup refuses
    # ``true`` while governed execution is not wired (``app.activation``).
    governed_execution_enabled: bool = False
    approval_expiry_minutes: int = 30
    recovery_investigation_cooldown_seconds: float = 300.0
    approval_required_reviewers: int = 1
    high_risk_approval_required_reviewers: int = 2
    high_risk_amount_threshold: int = 50_000

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator(*CANONICAL_MODE_FIELDS, mode="before")
    @classmethod
    def _canonical_mode(cls, value: object) -> object:
        """Canonicalize mode-like settings once so every consumer sees one value."""

        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("governed_execution_enabled", mode="before")
    @classmethod
    def _strict_activation_flag(cls, value: object) -> bool:
        """Accept only an explicit true/false; ambiguous values fail closed."""

        from app.activation import parse_activation_flag

        return parse_activation_flag(value)

    @field_validator("app_env", mode="before")
    @classmethod
    def _canonical_app_env(cls, value: object) -> object:
        """Canonicalize APP_ENV; a blank value means "not declared"."""

        if isinstance(value, str):
            return value.strip().lower() or None
        return value


def allows_development_approval_authority(settings: Settings) -> bool:
    """Return whether non-verified operator identities may make approval decisions.

    Development identities, shared static tokens, and disabled-auth principals are only
    accepted as single reviewers when the authoritative deployment classification is a
    contradiction-free local development tier. That is never the case for
    ``DARAJA_MODE=production``, a production Daraja host, ``APP_ENV=production``, or an
    unknown ``APP_ENV``. There is intentionally no setting that widens this.
    """

    from app.deployment import classify_deployment

    return classify_deployment(settings).allows_development_shortcuts


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""

    return Settings()
