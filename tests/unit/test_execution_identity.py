"""Tests for the authenticated execution-service identity boundary (E3.3c).

Tokens are real RS256 JWTs verified by the existing ``JWKSOIDCIdentityProvider`` against
an in-process mock discovery/JWKS endpoint. Nothing leaves the process.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest
from app.approvals.reviewer import ReviewerNotEligibleError, VerifiedReviewer
from app.auth.execution_identity import (
    ExecutionAuthenticator,
    ExecutionPrincipal,
    VerifiedExecutionIdentity,
)
from app.auth.oidc import JWKSOIDCIdentityProvider, OperatorIdentity
from app.config import Settings
from app.payments.payment_admission import MCP_AGENT
from tests.identity_fixtures import application_principal, static_token_identity
from tests.unit.test_oidc_jwks_provider import (
    AUDIENCE,
    ISSUER,
    create_key_pair,
    create_token,
)

EXECUTION_AUDIENCE = "mpesa-payment-execution"
EXECUTOR = "svc-payment-executor"
EXECUTION_ROLE = "Payments.Execute"
KEY = create_key_pair(kid="execution-key")


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "operator_auth_enabled": True,
        "auth_mode": "oidc",
        "oidc_provider_mode": "jwks",
        "oidc_issuer": ISSUER,
        "oidc_audience": AUDIENCE,
        "oidc_approver_groups": "finance_approvers",
        "execution_oidc_audience": EXECUTION_AUDIENCE,
        "execution_allowed_subjects": EXECUTOR,
    }
    values.update(overrides)
    return Settings(**values)


class JwksEndpoint:
    """In-process discovery/JWKS endpoint that records every request."""

    def __init__(self, *, key: dict[str, Any] = KEY, status: int = 200) -> None:
        self.requests: list[str] = []
        self.key = key
        self.status = status

    def client(self) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request.url.path)
            if request.url.path == "/.well-known/openid-configuration":
                return httpx.Response(self.status, json={"jwks_uri": f"{ISSUER}/keys"})
            if request.url.path == "/keys":
                return httpx.Response(self.status, json={"keys": [self.key["jwk"]]})
            return httpx.Response(404)

        return httpx.Client(transport=httpx.MockTransport(handler))


def make_execution_authenticator(
    endpoint: JwksEndpoint | None = None, *, clock: Any = None, **overrides: Any
) -> ExecutionAuthenticator:
    settings = _settings(**overrides)
    provider = JWKSOIDCIdentityProvider(settings, http_client=(endpoint or JwksEndpoint()).client())
    extra = {} if clock is None else {"clock": clock}
    return ExecutionAuthenticator.from_settings(settings, jwks_provider=provider, **extra)


def execution_token(
    *,
    subject: str | object = EXECUTOR,
    roles: object = (EXECUTION_ROLE,),
    audience: str = EXECUTION_AUDIENCE,
    issuer: str = ISSUER,
    key: dict[str, Any] = KEY,
    expires_at: datetime | None = None,
    claims: dict[str, object] | None = None,
    app_only: bool = True,
) -> str:
    extra: dict[str, object] = {"sub": subject}
    if app_only:
        extra["idtyp"] = "app"
    if roles is not None:
        extra["roles"] = list(roles) if isinstance(roles, tuple) else roles
    extra.update(claims or {})
    return create_token(
        key_pair=key,
        issuer=issuer,
        audience=audience,
        expires_at=expires_at,
        extra_claims=extra,
    )


def _assert_denied(result: Any, status: str) -> None:
    assert result.status == status, result
    assert result.authenticated is False
    assert result.identity is None


# --- Authorized execution principal -----------------------------------------------------


def test_allowlisted_application_with_execution_role_is_authenticated() -> None:
    authenticator = make_execution_authenticator()

    result = authenticator.authenticate(execution_token())

    assert (result.status, result.authenticated) == ("authenticated", True)
    identity = result.identity
    assert isinstance(identity, VerifiedExecutionIdentity)
    assert (identity.issuer, identity.subject) == (ISSUER, EXECUTOR)
    assert authenticator.verify(identity) == ExecutionPrincipal(issuer=ISSUER, subject=EXECUTOR)


# --- Authentication failures (no valid token) --------------------------------------------


@pytest.mark.parametrize("credential", [None, "", "   ", "not-a-jwt", "static-operator-token"])
def test_missing_or_malformed_credential_fails_authentication(credential: str | None) -> None:
    _assert_denied(make_execution_authenticator().authenticate(credential), "authentication_failed")


def test_expired_token_fails_authentication() -> None:
    token = execution_token(expires_at=datetime.now(UTC) - timedelta(minutes=10))

    _assert_denied(make_execution_authenticator().authenticate(token), "authentication_failed")


@pytest.mark.parametrize("audience", [AUDIENCE, "some-other-api"], ids=["operator-api", "other"])
def test_wrong_audience_fails_authentication(audience: str) -> None:
    # An operator-API token (the audience humans use) is never an execution token.
    _assert_denied(
        make_execution_authenticator().authenticate(execution_token(audience=audience)),
        "authentication_failed",
    )


def test_wrong_issuer_fails_authentication() -> None:
    token = execution_token(issuer="https://attacker.example.test")

    _assert_denied(make_execution_authenticator().authenticate(token), "authentication_failed")


def test_invalid_signature_fails_authentication() -> None:
    forged = execution_token(key=create_key_pair(kid="execution-key"))

    _assert_denied(make_execution_authenticator().authenticate(forged), "authentication_failed")


@pytest.mark.parametrize("status", [404, 500], ids=["missing", "error"])
def test_unavailable_jwks_fails_closed(status: int) -> None:
    authenticator = make_execution_authenticator(JwksEndpoint(status=status))

    _assert_denied(authenticator.authenticate(execution_token()), "authentication_failed")


# --- Authorization failures (valid token, not the execution service) ---------------------


def test_human_delegated_token_is_not_an_executor() -> None:
    token = execution_token(app_only=False, claims={"scp": "operator.access"})

    _assert_denied(make_execution_authenticator().authenticate(token), "execution_not_authorized")


def test_token_claiming_both_app_and_delegated_is_not_an_executor() -> None:
    token = execution_token(claims={"scp": "operator.access"})

    _assert_denied(make_execution_authenticator().authenticate(token), "execution_not_authorized")


def test_unclassified_principal_is_not_an_executor() -> None:
    _assert_denied(
        make_execution_authenticator().authenticate(execution_token(app_only=False)),
        "execution_not_authorized",
    )


def test_unallowlisted_application_is_not_an_executor() -> None:
    token = execution_token(subject="svc-some-other-application")

    _assert_denied(make_execution_authenticator().authenticate(token), "execution_not_authorized")


@pytest.mark.parametrize(
    "roles",
    [None, (), ("Payments.Read",), ("payments.execute",), "Payments.Execute", 7],
    ids=["absent", "empty", "other-role", "wrong-case", "string-not-list", "integer"],
)
def test_missing_or_malformed_execution_role_is_not_authorized(roles: object) -> None:
    _assert_denied(
        make_execution_authenticator().authenticate(execution_token(roles=roles)),
        "execution_not_authorized",
    )


def test_execution_role_in_groups_claim_does_not_count() -> None:
    token = execution_token(roles=None, claims={"groups": [EXECUTION_ROLE]})

    _assert_denied(make_execution_authenticator().authenticate(token), "execution_not_authorized")


@pytest.mark.parametrize(
    "subject",
    [f"{EXECUTOR}\x00", f" {EXECUTOR}", "s" * 256, f"{EXECUTOR}\ud800"],
    ids=["nul", "untrimmed", "over-255", "surrogate"],
)
def test_malformed_subject_is_never_authorized(subject: str) -> None:
    authenticator = make_execution_authenticator(execution_allowed_subjects=EXECUTOR)
    try:
        token = execution_token(subject=subject)
    except (UnicodeEncodeError, ValueError):
        return  # cannot even be encoded as a JWT
    result = authenticator.authenticate(token)

    assert result.authenticated is False and result.identity is None
    assert result.status in {"authentication_failed", "execution_not_authorized"}


def test_non_string_subject_fails_authentication() -> None:
    result = make_execution_authenticator().authenticate(execution_token(subject=12345))

    assert result.authenticated is False and result.identity is None


# --- Deny-by-default configuration --------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"execution_allowed_subjects": ""},
        {"execution_allowed_subjects": " , "},
        {"execution_oidc_audience": None},
        {"execution_oidc_audience": "  "},
        {"execution_oidc_audience": AUDIENCE},
        {"execution_required_app_role": ""},
        {"oidc_issuer": None},
        {"oidc_provider_mode": "development"},
        {"auth_mode": "token"},
        {"operator_auth_enabled": False},
    ],
    ids=[
        "no-allowlist",
        "blank-allowlist",
        "no-execution-audience",
        "blank-execution-audience",
        "audience-shared-with-operator-api",
        "no-execution-role",
        "no-issuer",
        "development-oidc",
        "static-token-auth",
        "auth-disabled",
    ],
)
def test_incomplete_configuration_makes_execution_unavailable(overrides: dict[str, Any]) -> None:
    endpoint = JwksEndpoint()
    authenticator = make_execution_authenticator(endpoint, **overrides)

    assert authenticator.available is False
    _assert_denied(authenticator.authenticate(execution_token()), "execution_unavailable")
    assert endpoint.requests == []  # nothing is even verified
    assert authenticator.verify(object()) is None


def test_default_settings_never_enable_execution() -> None:
    authenticator = ExecutionAuthenticator.from_settings(Settings())

    assert authenticator.available is False
    _assert_denied(authenticator.authenticate(execution_token()), "execution_unavailable")


def test_default_development_oidc_settings_never_enable_execution() -> None:
    settings = Settings(
        auth_mode="oidc",
        oidc_provider_mode="development",
        oidc_development_groups="finance_admins",
        execution_oidc_audience=EXECUTION_AUDIENCE,
        execution_allowed_subjects=EXECUTOR,
    )

    assert ExecutionAuthenticator.from_settings(settings).available is False


# --- Forged, replayed or foreign identity objects ----------------------------------------


def test_identity_cannot_be_constructed_directly() -> None:
    with pytest.raises(TypeError):
        VerifiedExecutionIdentity(issuer=ISSUER, subject=EXECUTOR, expires_at=2**40)  # type: ignore[call-arg]


def test_identity_cannot_be_constructed_with_a_counterfeit_mint() -> None:
    authenticator = make_execution_authenticator()

    with pytest.raises(TypeError, match="minted only"):
        VerifiedExecutionIdentity(
            mint=object(),
            issuer=ISSUER,
            subject=EXECUTOR,
            expires_at=2**40,
            authority=authenticator,
            seal="0" * 64,
        )


def test_forged_identity_object_is_rejected() -> None:
    authenticator = make_execution_authenticator()
    genuine = authenticator.authenticate(execution_token()).identity
    assert genuine is not None

    forged = object.__new__(VerifiedExecutionIdentity)
    for name in VerifiedExecutionIdentity.__slots__:
        object.__setattr__(forged, name, object.__getattribute__(genuine, name))
    object.__setattr__(forged, "subject", "svc-some-other-application")

    assert authenticator.verify(forged) is None


def test_identity_is_immutable() -> None:
    identity = make_execution_authenticator().authenticate(execution_token()).identity
    assert identity is not None

    with pytest.raises(AttributeError):
        identity.subject = "svc-some-other-application"


def test_identity_minted_by_another_authenticator_is_rejected() -> None:
    other = make_execution_authenticator().authenticate(execution_token()).identity

    assert other is not None
    assert make_execution_authenticator().verify(other) is None


def test_identity_is_rejected_once_its_token_has_expired() -> None:
    now = [datetime.now(UTC).timestamp()]
    authenticator = make_execution_authenticator(clock=lambda: now[0])
    identity = authenticator.authenticate(
        execution_token(expires_at=datetime.now(UTC) + timedelta(minutes=2))
    ).identity
    assert identity is not None and authenticator.verify(identity) is not None

    now[0] += 3 * 60

    assert authenticator.verify(identity) is None


@pytest.mark.parametrize(
    "candidate",
    [
        None,
        MCP_AGENT,
        "svc-payment-executor",
        application_principal(EXECUTOR),
        static_token_identity(),
        OperatorIdentity(
            subject=EXECUTOR,
            display_name="Self-made executor",
            roles=["admin"],
            authentication_method="oidc_jwks",
            principal_type="application",
            issuer=ISSUER,
        ),
    ],
    ids=["none", "mcp-agent", "bare-subject", "app-principal", "static-token", "operator-id"],
)
def test_nothing_but_a_minted_identity_verifies(candidate: object) -> None:
    assert make_execution_authenticator().verify(candidate) is None


def test_result_and_identity_never_expose_the_token_or_seal() -> None:
    token = execution_token()
    result = make_execution_authenticator().authenticate(token)

    shown = repr(result) + repr(result.identity)
    assert token not in shown
    assert "seal" not in shown.lower()


# --- Role separation ----------------------------------------------------------------------


def test_execution_token_is_not_accepted_by_the_operator_api_provider() -> None:
    # The operator API verifies OIDC_AUDIENCE; an execution token (execution audience)
    # never authenticates there, so it can never reach approval or recovery routes.
    settings = _settings(oidc_admin_groups=EXECUTION_ROLE)
    operator_api = JWKSOIDCIdentityProvider(settings, http_client=JwksEndpoint().client())

    assert operator_api.authenticate(execution_token()) is None


def test_execution_identity_is_never_a_human_reviewer() -> None:
    identity = make_execution_authenticator().authenticate(execution_token()).identity
    assert identity is not None

    with pytest.raises((ReviewerNotEligibleError, AttributeError, TypeError)):
        VerifiedReviewer.from_identity(identity, trusted_issuers=frozenset({ISSUER}))  # type: ignore[arg-type]


def test_human_approver_token_never_gains_execution_authority() -> None:
    approver_token = create_token(
        key_pair=KEY,
        groups=["finance_approvers"],
        extra_claims={"sub": EXECUTOR, "scp": "operator.access", "roles": [EXECUTION_ROLE]},
    )

    result = make_execution_authenticator().authenticate(approver_token)

    assert result.authenticated is False and result.identity is None


# --- Audience isolation (PR #22 review) ---------------------------------------------------
# PyJWT checks audience *membership*. A token addressed to both the execution audience
# and the operator audience used to pass both boundaries. Execution tokens must name
# exactly the execution audience, and the operator API refuses any token that names it.


def _signed(claims: dict[str, object], *, key: dict[str, Any] = KEY) -> str:
    """Sign an arbitrary claim set (lets tests omit or malform ``aud``)."""

    now = datetime.now(UTC)
    payload: dict[str, object] = {
        "iss": ISSUER,
        "sub": EXECUTOR,
        "idtyp": "app",
        "roles": [EXECUTION_ROLE],
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    payload.update(claims)
    return jwt.encode(payload, key["private_key"], algorithm="RS256", headers={"kid": key["kid"]})


def _without(claims: dict[str, object], name: str) -> dict[str, object]:
    return {key: value for key, value in claims.items() if key != name}


def _operator_provider(**overrides: Any) -> JWKSOIDCIdentityProvider:
    settings = _settings(oidc_admin_groups="finance_admins", **overrides)
    return JWKSOIDCIdentityProvider(settings, http_client=JwksEndpoint().client())


@pytest.mark.parametrize(
    "audience",
    [EXECUTION_AUDIENCE, [EXECUTION_AUDIENCE]],
    ids=["string", "one-element-list"],
)
def test_exact_execution_audience_is_accepted(audience: object) -> None:
    result = make_execution_authenticator().authenticate(_signed({"aud": audience}))

    assert result.status == "authenticated"


@pytest.mark.parametrize(
    "audience",
    [
        [EXECUTION_AUDIENCE, AUDIENCE],
        [AUDIENCE, EXECUTION_AUDIENCE],
        [EXECUTION_AUDIENCE, "https://third-party.example.test"],
        [EXECUTION_AUDIENCE, EXECUTION_AUDIENCE],
        [],
        "",
        AUDIENCE,
        "some-other-api",
        [AUDIENCE],
        7,
        {"aud": EXECUTION_AUDIENCE},
        [EXECUTION_AUDIENCE, 7],
        [[EXECUTION_AUDIENCE]],
    ],
    ids=[
        "execution-plus-operator",
        "operator-plus-execution",
        "execution-plus-third-party",
        "duplicate-execution",
        "empty-list",
        "empty-string",
        "operator-only",
        "wrong",
        "operator-only-list",
        "integer",
        "object",
        "list-with-integer",
        "nested-list",
    ],
)
def test_non_exclusive_or_malformed_execution_audience_fails(audience: object) -> None:
    result = make_execution_authenticator().authenticate(_signed({"aud": audience}))

    _assert_denied(result, "authentication_failed")


def test_missing_audience_fails_execution_authentication() -> None:
    token = _signed(_without({"aud": EXECUTION_AUDIENCE}, "aud"))

    _assert_denied(make_execution_authenticator().authenticate(token), "authentication_failed")


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": [EXECUTION_AUDIENCE], "exp": int(datetime.now(UTC).timestamp()) - 600},
        {"aud": [EXECUTION_AUDIENCE], "iss": "https://attacker.example.test"},
    ],
    ids=["expired", "wrong-issuer"],
)
def test_exclusive_audience_never_relaxes_other_checks(claims: dict[str, object]) -> None:
    _assert_denied(
        make_execution_authenticator().authenticate(_signed(claims)), "authentication_failed"
    )


def test_exclusive_audience_with_invalid_signature_fails() -> None:
    token = _signed({"aud": EXECUTION_AUDIENCE}, key=create_key_pair(kid="execution-key"))

    _assert_denied(make_execution_authenticator().authenticate(token), "authentication_failed")


@pytest.mark.parametrize(
    "claims",
    [
        {"idtyp": None, "scp": "operator.access"},
        {"scp": "operator.access"},
    ],
    ids=["delegated-human", "app-with-delegated-scope"],
)
def test_exclusive_audience_never_admits_delegated_tokens(claims: dict[str, object]) -> None:
    token = _signed({"aud": EXECUTION_AUDIENCE, **claims})

    _assert_denied(make_execution_authenticator().authenticate(token), "execution_not_authorized")


# Operator API boundary


def test_operator_only_audience_still_authenticates_operators() -> None:
    provider = _operator_provider()
    human = create_token(
        key_pair=KEY,
        groups=["finance_admins"],
        extra_claims={"sub": "alice", "scp": "operator.access"},
    )

    identity = provider.authenticate(human)

    assert identity is not None
    assert (identity.principal_type, identity.roles) == ("human", ["viewer", "approver", "admin"])


@pytest.mark.parametrize(
    "audience",
    [
        [AUDIENCE, EXECUTION_AUDIENCE],
        [EXECUTION_AUDIENCE, AUDIENCE],
        EXECUTION_AUDIENCE,
        [EXECUTION_AUDIENCE],
        7,
        [AUDIENCE, 7],
    ],
    ids=[
        "operator-plus-execution",
        "execution-plus-operator",
        "execution-only",
        "execution-only-list",
        "integer",
        "list-with-integer",
    ],
)
@pytest.mark.parametrize("principal", ["human", "application"])
def test_operator_api_refuses_tokens_naming_the_execution_audience(
    audience: object, principal: str
) -> None:
    kind: dict[str, object] = (
        {"scp": "operator.access", "idtyp": None} if principal == "human" else {"idtyp": "app"}
    )
    token = _signed({"aud": audience, "groups": ["finance_admins"], **kind})

    assert _operator_provider().authenticate(token) is None


def test_operator_multi_audience_without_execution_audience_is_unchanged() -> None:
    # Compatibility: only the execution audience is excluded; other multi-audience
    # operator tokens behave exactly as before.
    token = _signed(
        {
            "aud": [AUDIENCE, "https://graph.example.test"],
            "groups": ["finance_admins"],
            "scp": "operator.access",
            "idtyp": None,
        }
    )

    assert _operator_provider().authenticate(token) is not None


def test_operator_api_ignores_execution_audience_when_it_is_not_configured() -> None:
    token = _signed(
        {
            "aud": [AUDIENCE, EXECUTION_AUDIENCE],
            "groups": ["finance_admins"],
            "scp": "operator.access",
            "idtyp": None,
        }
    )

    assert _operator_provider(execution_oidc_audience=None).authenticate(token) is not None


def test_dual_audience_token_authenticates_at_neither_boundary() -> None:
    """The exploit from the review: one app-only token for both audiences."""

    token = create_token(
        key_pair=KEY,
        audience=[EXECUTION_AUDIENCE, AUDIENCE],  # type: ignore[arg-type]
        groups=["finance_admins"],
        extra_claims={"sub": EXECUTOR, "idtyp": "app", "roles": [EXECUTION_ROLE]},
    )

    assert make_execution_authenticator().authenticate(token).authenticated is False
    assert _operator_provider().authenticate(token) is None


def test_genuine_execution_identity_still_seals_and_expires() -> None:
    now = [datetime.now(UTC).timestamp()]
    authenticator = make_execution_authenticator(clock=lambda: now[0])
    identity = authenticator.authenticate(_signed({"aud": [EXECUTION_AUDIENCE]})).identity
    assert identity is not None and authenticator.verify(identity) is not None

    now[0] = identity.expires_at

    assert authenticator.verify(identity) is None
