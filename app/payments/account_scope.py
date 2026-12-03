"""Provider-independent integration-account scope (Slice E3.6b.3a).

An ``IntegrationAccountScope`` records *which provider account* a governed payment was
sent through: the provider, the rail, the provider environment, the account the request
authenticated as (``integration_account``), the account the funds were directed to
(``collection_account``) and the provider's transaction type. For M-Pesa (Daraja) these
are ``BusinessShortCode``, ``PartyB`` and ``TransactionType`` of the STK Push request.

The scope is bound to the dispatch reservation (``payment_dispatch_operations``) and is
immutable there; migration ``0021_bind_dispatch_account_scope`` enforces it in the
database. Historical dispatches carry no scope; their account is **unknown** and is
never reconstructed from current configuration.

What the scope is not:

* It holds no credential, passkey, token, security credential or private key.
* ``scope_hash`` is an identity for comparison only. It is computed from the fields
  (never supplied by a caller) and proves neither merchant ownership of the account nor
  provider authentication of anything.
* A matching scope is necessary for future reconciliation but never sufficient for
  financial completion or settlement.

Every text field is restricted to ``[A-Za-z0-9_.:-]`` (1-64 characters), so the canonical
JSON needs no escaping and the database trigger can recompute the hash exactly.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

SCOPE_VERSION = 1
"""The only scope version this code defines."""

ScopeEnvironment = Literal["mock", "sandbox", "production"]
SCOPE_ENVIRONMENTS: frozenset[str] = frozenset(get_args(ScopeEnvironment))
MAX_SCOPE_FIELD_LENGTH = 64
SCOPE_FIELD_PATTERN = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")
SCOPE_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SCOPE_TEXT_FIELDS = (
    "provider",
    "rail",
    "integration_account",
    "collection_account",
    "transaction_type",
)


class AccountScopeIntegrityError(ValueError):
    """A persisted scope does not match its recorded hash (never repaired)."""


class AccountScopeMismatchError(RuntimeError):
    """The account a provider request would use differs from the reserved scope.

    Raised before any provider contact. The message is fixed and never carries an
    account identifier.
    """

    error_category = "integration_account_mismatch"

    def __init__(self) -> None:
        super().__init__(
            "The provider account differs from the reserved account scope; nothing was sent."
        )


@dataclass(frozen=True, slots=True)
class IntegrationAccountScope:
    """The provider account one governed payment is bound to. Immutable.

    ``scope_hash`` is derived in ``__post_init__`` and cannot be passed in; use
    ``from_persisted`` to rebuild a stored scope, which verifies the stored hash.
    """

    provider: str
    rail: str
    environment: ScopeEnvironment
    integration_account: str = field(repr=False)
    collection_account: str = field(repr=False)
    transaction_type: str
    scope_version: int = SCOPE_VERSION
    scope_hash: str = field(init=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.scope_version, int)
            or isinstance(self.scope_version, bool)
            or self.scope_version != SCOPE_VERSION
        ):
            raise ValueError("scope_version is not supported")
        if self.environment not in SCOPE_ENVIRONMENTS:
            raise ValueError("environment is not a permitted provider environment")
        for name in SCOPE_TEXT_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, str) or not SCOPE_FIELD_PATTERN.fullmatch(value):
                # The value itself is never echoed: it may be an account identifier.
                raise ValueError(f"{name} must match [A-Za-z0-9_.:-] and be 1-64 characters")
        object.__setattr__(self, "scope_hash", _hash(self.canonical_json()))

    def canonical_json(self) -> str:
        """Deterministic serialization of every identity-bearing field (sorted keys)."""

        return json.dumps(
            {
                "collection_account": self.collection_account,
                "environment": self.environment,
                "integration_account": self.integration_account,
                "provider": self.provider,
                "rail": self.rail,
                "scope_version": self.scope_version,
                "transaction_type": self.transaction_type,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )

    @classmethod
    def from_persisted(
        cls,
        *,
        scope_version: int,
        provider: str,
        rail: str,
        environment: str,
        integration_account: str,
        collection_account: str,
        transaction_type: str,
        scope_hash: str,
    ) -> IntegrationAccountScope:
        """Rebuild a stored scope; refuse it if the stored hash does not match."""

        if environment not in SCOPE_ENVIRONMENTS:
            raise AccountScopeIntegrityError("Stored account scope is not valid.")
        try:
            scope = cls(
                provider=provider,
                rail=rail,
                environment=environment,  # type: ignore[arg-type]
                integration_account=integration_account,
                collection_account=collection_account,
                transaction_type=transaction_type,
                scope_version=scope_version,
            )
        except ValueError:
            raise AccountScopeIntegrityError("Stored account scope is not valid.") from None
        if scope.scope_hash != scope_hash:
            raise AccountScopeIntegrityError("Stored account scope does not match its hash.")
        return scope


STORED_SCOPE_COLUMNS = (
    "account_scope_version",
    "account_provider",
    "account_rail",
    "account_environment",
    "account_integration_id",
    "account_collection_id",
    "account_transaction_type",
    "account_scope_hash",
)
"""The ``payment_dispatch_operations`` columns that hold a scope (migration 0021)."""


def stored_account_scope(row: object) -> IntegrationAccountScope | None:
    """The scope stored on a dispatch row, or ``None`` when it has none (unknown).

    A row from before migration 0021 has every scope column NULL: its account is
    unknown and is never inferred from current configuration. A partial or
    inconsistent stored scope raises ``AccountScopeIntegrityError``; it is never
    repaired or treated as unknown.
    """

    values = {name: getattr(row, name, None) for name in STORED_SCOPE_COLUMNS}
    if all(value is None for value in values.values()):
        return None
    if any(value is None for value in values.values()):
        raise AccountScopeIntegrityError("Stored account scope is incomplete.")
    return IntegrationAccountScope.from_persisted(
        scope_version=values["account_scope_version"],  # type: ignore[arg-type]
        provider=values["account_provider"],  # type: ignore[arg-type]
        rail=values["account_rail"],  # type: ignore[arg-type]
        environment=values["account_environment"],  # type: ignore[arg-type]
        integration_account=values["account_integration_id"],  # type: ignore[arg-type]
        collection_account=values["account_collection_id"],  # type: ignore[arg-type]
        transaction_type=values["account_transaction_type"],  # type: ignore[arg-type]
        scope_hash=values["account_scope_hash"],  # type: ignore[arg-type]
    )


SCOPE_PAYLOAD_KEYS = frozenset(
    {
        "scope_version",
        "provider",
        "rail",
        "environment",
        "integration_account",
        "collection_account",
        "transaction_type",
        "scope_hash",
    }
)
"""The keys of an approved scope embedded in an approval payload (E3.6b.3b)."""


def scope_payload(scope: IntegrationAccountScope) -> dict[str, Any]:
    """The JSON object that embeds ``scope`` in an approval payload (v2)."""

    return {
        "scope_version": scope.scope_version,
        "provider": scope.provider,
        "rail": scope.rail,
        "environment": scope.environment,
        "integration_account": scope.integration_account,
        "collection_account": scope.collection_account,
        "transaction_type": scope.transaction_type,
        "scope_hash": scope.scope_hash,
    }


def scope_from_payload(value: object) -> IntegrationAccountScope | None:
    """The approved scope embedded in a payload, or ``None`` if it is not exactly valid.

    The object must have exactly the scope keys, an integer version (never a bool or a
    string), text fields, and a ``scope_hash`` equal to the hash of its own fields.
    Anything else, including a forged or inconsistent hash, is ``None``: it never
    approves an account.
    """

    if not isinstance(value, dict) or set(value) != SCOPE_PAYLOAD_KEYS:
        return None
    version = value["scope_version"]
    if not isinstance(version, int) or isinstance(version, bool):
        return None
    if not all(isinstance(value[key], str) for key in SCOPE_PAYLOAD_KEYS - {"scope_version"}):
        return None
    try:
        return IntegrationAccountScope.from_persisted(
            scope_version=version,
            provider=value["provider"],
            rail=value["rail"],
            environment=value["environment"],
            integration_account=value["integration_account"],
            collection_account=value["collection_account"],
            transaction_type=value["transaction_type"],
            scope_hash=value["scope_hash"],
        )
    except AccountScopeIntegrityError:
        return None


def _hash(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_account_scope(value: object) -> bool:
    """Whether ``value`` is a genuine, internally consistent scope instance."""

    return isinstance(value, IntegrationAccountScope)


__all__ = [
    "SCOPE_ENVIRONMENTS",
    "SCOPE_VERSION",
    "AccountScopeIntegrityError",
    "AccountScopeMismatchError",
    "IntegrationAccountScope",
    "ScopeEnvironment",
    "SCOPE_PAYLOAD_KEYS",
    "STORED_SCOPE_COLUMNS",
    "is_account_scope",
    "scope_from_payload",
    "scope_payload",
    "stored_account_scope",
]
