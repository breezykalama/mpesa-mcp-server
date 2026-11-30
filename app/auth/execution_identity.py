"""Authenticated execution-service identity (Slice E3.3c).

Only the trusted internal execution service may ever operate controlled provider
submission (E3.2). This module establishes that identity
from a bearer token, reusing the existing OIDC JWKS verification
(``JWKSOIDCIdentityProvider.verify_claims``); it adds no identity provider of its own.

Authentication (the token is genuine) and authorization (the authenticated principal is
the execution service) are separate steps. ``ExecutionAuthenticator.authenticate``
returns a ``VerifiedExecutionIdentity`` only when all of these hold:

* **Authentication.** The token's signature verifies against the issuer's JWKS, its
  issuer is ``OIDC_ISSUER``, its audience is exactly ``EXECUTION_OIDC_AUDIENCE`` and
  nothing else (which must differ from the operator API's ``OIDC_AUDIENCE``), and it is
  within its lifetime. The operator API, in turn, refuses any token that names the
  execution audience, so one token can never serve both.
* **Authorization.** The token is app-only (``idtyp=app``, no delegated ``scp``), its
  roles claim (``OIDC_ROLES_CLAIM``) contains ``EXECUTION_REQUIRED_APP_ROLE``, and its
  subject is well formed and listed in ``EXECUTION_ALLOWED_SUBJECTS``.

Everything is deny-by-default. Unless operator authentication is enabled with
``AUTH_MODE=oidc``, ``OIDC_PROVIDER_MODE=jwks``, an issuer, an execution audience distinct
from the operator audience, a required role and a non-empty subject allowlist, the
authenticator is unavailable and verifies nothing. Static tokens, the development OIDC
provider and disabled auth never produce an execution identity, and no setting enables
execution in local development automatically.

A ``VerifiedExecutionIdentity`` cannot be constructed by callers. It is sealed with a
per-authenticator secret, and ``ExecutionAuthenticator.verify`` accepts only identities
that the same authenticator minted, that are unaltered and that are still within the
token's lifetime. Caller-built ``OperatorIdentity`` objects, bare subjects, ``MCP_AGENT``
and claim tokens never establish execution authority.

The execution identity is not an operator identity: it carries no operator roles, cannot
decide approvals (durable decisions require a verified human ``OperatorIdentity``) and
cannot use the operator or recovery APIs, whose tokens are verified for
``OIDC_AUDIENCE``. Nothing in the application container, HTTP routes, MCP tools or any
worker builds this authenticator or calls payment submission.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from app.auth.oidc import JWKSOIDCIdentityProvider, _principal_type_from_claims
from app.config import Settings

MAX_EXECUTION_SUBJECT_LENGTH = 255
EXECUTION_PRINCIPAL_TYPE = "application"

ExecutionAuthenticationStatus = Literal[
    "authenticated",
    "execution_unavailable",
    "authentication_failed",
    "execution_not_authorized",
]

_MINT = object()
"""Private construction capability: only this module can create identities."""


@dataclass(frozen=True)
class ExecutionPrincipal:
    """The verified execution-service principal returned by ``verify``."""

    issuer: str
    subject: str


class VerifiedExecutionIdentity:
    """An execution-service identity minted by an ``ExecutionAuthenticator``.

    Immutable and not constructible by callers. It proves nothing on its own: only
    ``ExecutionAuthenticator.verify`` on the authenticator that minted it does.
    """

    __slots__ = ("issuer", "subject", "expires_at", "_authority", "_seal")

    issuer: str
    subject: str
    expires_at: int
    _authority: ExecutionAuthenticator
    _seal: str

    def __init__(
        self,
        *,
        mint: object,
        issuer: str,
        subject: str,
        expires_at: int,
        authority: ExecutionAuthenticator,
        seal: str,
    ) -> None:
        if mint is not _MINT:
            raise TypeError("execution identities are minted only by ExecutionAuthenticator")
        object.__setattr__(self, "issuer", issuer)
        object.__setattr__(self, "subject", subject)
        object.__setattr__(self, "expires_at", expires_at)
        object.__setattr__(self, "_authority", authority)
        object.__setattr__(self, "_seal", seal)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("execution identities are immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("execution identities are immutable")

    def __repr__(self) -> str:
        return f"VerifiedExecutionIdentity(issuer={self.issuer!r}, subject={self.subject!r})"


@dataclass(frozen=True)
class ExecutionAuthentication:
    """Result of authenticating an execution credential. Never carries the token."""

    status: ExecutionAuthenticationStatus
    identity: VerifiedExecutionIdentity | None = None

    @property
    def authenticated(self) -> bool:
        return self.status == "authenticated" and self.identity is not None


class ExecutionAuthenticator:
    """Authenticate and authorize the execution service from an OIDC JWKS bearer token."""

    def __init__(
        self,
        *,
        jwks_provider: JWKSOIDCIdentityProvider | None,
        issuer: str | None,
        audience: str | None,
        allowed_subjects: frozenset[str],
        required_app_role: str | None,
        roles_claim: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        normalized_issuer = issuer.strip().rstrip("/") if isinstance(issuer, str) else ""
        normalized_audience = audience.strip() if isinstance(audience, str) else ""
        role = required_app_role.strip() if isinstance(required_app_role, str) else ""
        self._jwks = jwks_provider
        self._issuer = normalized_issuer
        self._audience = normalized_audience
        self._allowed_subjects = frozenset(
            subject for subject in allowed_subjects if _valid_subject(subject)
        )
        self._required_role = role
        self._roles_claim = roles_claim
        self._clock = clock
        self._secret = secrets.token_bytes(32)
        self._available = bool(
            jwks_provider is not None
            and normalized_issuer
            and normalized_audience
            and role
            and self._allowed_subjects
        )

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        jwks_provider: JWKSOIDCIdentityProvider | None = None,
        clock: Callable[[], float] = time.time,
    ) -> ExecutionAuthenticator:
        """Build from settings; unavailable (deny-all) unless fully configured."""

        audience = (settings.execution_oidc_audience or "").strip()
        operator_audience = (settings.oidc_audience or "").strip()
        jwks_configured = (
            settings.operator_auth_enabled
            and settings.auth_mode == "oidc"
            and settings.oidc_provider_mode == "jwks"
            and bool((settings.oidc_issuer or "").strip())
            and bool(audience)
            and audience != operator_audience
        )
        subjects = frozenset(
            item.strip() for item in settings.execution_allowed_subjects.split(",") if item.strip()
        )
        provider = None
        if jwks_configured:
            provider = jwks_provider or JWKSOIDCIdentityProvider(settings)
        return cls(
            jwks_provider=provider,
            issuer=settings.oidc_issuer if jwks_configured else None,
            audience=audience if jwks_configured else None,
            allowed_subjects=subjects,
            required_app_role=settings.execution_required_app_role,
            roles_claim=settings.oidc_roles_claim,
            clock=clock,
        )

    @property
    def available(self) -> bool:
        """Whether execution identities can be established at all."""

        return self._available

    def authenticate(self, credential: str | None) -> ExecutionAuthentication:
        """Authenticate ``credential`` and authorize it as the execution service."""

        if not self._available or self._jwks is None:
            return ExecutionAuthentication("execution_unavailable")
        claims = self._jwks.verify_claims(credential, audience=self._audience)
        if claims is None:
            return ExecutionAuthentication("authentication_failed")
        # Verification above checked audience *membership* only. An execution token
        # must be addressed to the execution audience alone, so it can never double as
        # a token for the operator API or any other service.
        if not _is_exclusive_audience(claims.get("aud"), self._audience):
            return ExecutionAuthentication("authentication_failed")
        issuer = claims.get("iss")
        subject = claims.get("sub")
        expires_at = claims.get("exp")
        if (
            not isinstance(issuer, str)
            or issuer.rstrip("/") != self._issuer
            or not isinstance(expires_at, int)
            or isinstance(expires_at, bool)
            or not isinstance(subject, str)
        ):
            return ExecutionAuthentication("authentication_failed")
        if (
            _principal_type_from_claims(claims) != EXECUTION_PRINCIPAL_TYPE
            or "scp" in claims
            or not self._has_required_role(claims)
            or not _valid_subject(subject)
            or subject not in self._allowed_subjects
        ):
            return ExecutionAuthentication("execution_not_authorized")
        identity = VerifiedExecutionIdentity(
            mint=_MINT,
            issuer=self._issuer,
            subject=subject,
            expires_at=expires_at,
            authority=self,
            seal=self._seal(self._issuer, subject, expires_at),
        )
        return ExecutionAuthentication("authenticated", identity)

    def verify(self, identity: object) -> ExecutionPrincipal | None:
        """Return the principal if this authenticator minted ``identity``, unaltered and
        unexpired, and it is still authorized; otherwise ``None``."""

        if not self._available or not isinstance(identity, VerifiedExecutionIdentity):
            return None
        try:
            authority = object.__getattribute__(identity, "_authority")
            seal = object.__getattribute__(identity, "_seal")
            issuer = object.__getattribute__(identity, "issuer")
            subject = object.__getattribute__(identity, "subject")
            expires_at = object.__getattribute__(identity, "expires_at")
        except AttributeError:
            return None
        if authority is not self or not isinstance(seal, str):
            return None
        if not isinstance(issuer, str) or not isinstance(subject, str):
            return None
        if not isinstance(expires_at, int) or isinstance(expires_at, bool):
            return None
        if not hmac.compare_digest(seal, self._seal(issuer, subject, expires_at)):
            return None
        if issuer != self._issuer or subject not in self._allowed_subjects:
            return None
        if self._clock() >= expires_at:
            return None
        return ExecutionPrincipal(issuer=issuer, subject=subject)

    def _has_required_role(self, claims: dict[str, object]) -> bool:
        roles = claims.get(self._roles_claim)
        return (
            isinstance(roles, list)
            and all(isinstance(role, str) for role in roles)
            and self._required_role in roles
        )

    def _seal(self, issuer: str, subject: str, expires_at: int) -> str:
        material = json.dumps(
            ["execution-identity/v1", issuer, subject, expires_at],
            ensure_ascii=True,
            separators=(",", ":"),
        )
        return hmac.new(self._secret, material.encode("ascii"), hashlib.sha256).hexdigest()


def execution_owner_id(principal: ExecutionPrincipal) -> str:
    """The execution-claim owner (worker) ID bound to an authenticated principal.

    Claims, preparations and dispatch operations record their owner as a worker ID.
    Deriving it deterministically from the verified ``(issuer, subject)`` binds claim
    ownership to the execution principal: a caller cannot choose a worker ID that
    impersonates another owner, and every process authenticated as the same execution
    principal acts as the same owner. A versioned SHA-256 keeps it within the 255
    character column and never exposes the subject.
    """

    material = json.dumps(
        ["execution-owner/v1", principal.issuer, principal.subject],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return "exec-" + hashlib.sha256(material.encode("ascii")).hexdigest()


def _is_exclusive_audience(audience: object, expected: str) -> bool:
    """Whether a verified ``aud`` claim names exactly ``expected`` and nothing else.

    Accepts the string ``expected`` or the one-element list ``[expected]``. Multiple
    audiences (even duplicates of ``expected``), empty or malformed claims are refused.
    """

    if isinstance(audience, str):
        return audience == expected
    return (
        isinstance(audience, list)
        and len(audience) == 1
        and isinstance(audience[0], str)
        and audience[0] == expected
    )


def _valid_subject(subject: object) -> bool:
    if not isinstance(subject, str) or not subject.strip() or subject != subject.strip():
        return False
    if len(subject) > MAX_EXECUTION_SUBJECT_LENGTH or "\x00" in subject:
        return False
    try:
        subject.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
