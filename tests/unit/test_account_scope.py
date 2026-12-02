"""Unit tests for the provider-independent integration-account scope (E3.6b.3a)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from typing import Any

import pytest
from app.payments.account_scope import (
    SCOPE_VERSION,
    STORED_SCOPE_COLUMNS,
    AccountScopeIntegrityError,
    AccountScopeMismatchError,
    IntegrationAccountScope,
    is_account_scope,
    stored_account_scope,
)

FIELDS: dict[str, Any] = {
    "provider": "daraja",
    "rail": "mpesa",
    "environment": "sandbox",
    "integration_account": "SYN-174379",
    "collection_account": "SYN-174379",
    "transaction_type": "CustomerPayBillOnline",
}


def _scope(**overrides: Any) -> IntegrationAccountScope:
    return IntegrationAccountScope(**{**FIELDS, **overrides})


def test_hash_is_sha256_of_the_sorted_canonical_json_of_every_field() -> None:
    scope = _scope()
    expected = json.dumps(
        {**FIELDS, "scope_version": SCOPE_VERSION}, sort_keys=True, separators=(",", ":")
    )

    assert scope.canonical_json() == expected
    assert scope.scope_hash == hashlib.sha256(expected.encode()).hexdigest()
    assert scope == _scope()
    assert scope.scope_hash == _scope().scope_hash


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("provider", "airtel"),
        ("rail", "airtel_money"),
        ("environment", "production"),
        ("integration_account", "SYN-600000"),
        ("collection_account", "SYN-600001"),
        ("transaction_type", "CustomerBuyGoodsOnline"),
    ],
)
def test_every_identity_field_changes_the_hash(name: str, value: str) -> None:
    assert _scope(**{name: value}).scope_hash != _scope().scope_hash


def test_the_hash_cannot_be_supplied_or_forged() -> None:
    with pytest.raises(TypeError):
        IntegrationAccountScope(**FIELDS, scope_hash="0" * 64)  # type: ignore[call-arg]
    scope = _scope()
    with pytest.raises(dataclasses.FrozenInstanceError):
        scope.scope_hash = "0" * 64  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        scope.integration_account = "SYN-OTHER"  # type: ignore[misc]
    # replace() recomputes the hash from the new fields; it never keeps the old one.
    replaced = dataclasses.replace(scope, integration_account="SYN-OTHER")
    assert replaced.scope_hash == _scope(integration_account="SYN-OTHER").scope_hash
    assert replaced.scope_hash != scope.scope_hash


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("environment", "staging"),
        ("environment", "Production"),
        ("provider", ""),
        ("rail", " mpesa"),
        ("integration_account", "x" * 65),
        ("integration_account", "174 379"),
        ("collection_account", 'a"b'),
        ("transaction_type", "Customer\\PayBill"),
        ("integration_account", None),
        ("collection_account", 174379),
        ("scope_version", 2),
        ("scope_version", True),
    ],
)
def test_invalid_fields_are_refused_without_echoing_them(name: str, value: Any) -> None:
    with pytest.raises(ValueError) as raised:
        _scope(**{name: value})
    if isinstance(value, str) and value:
        assert value not in str(raised.value)


def test_repr_never_shows_account_identifiers() -> None:
    text = repr(_scope(integration_account="SYN-SECRETISH", collection_account="SYN-PAYEE"))
    assert "SYN-SECRETISH" not in text and "SYN-PAYEE" not in text


def test_the_scope_has_no_credential_fields() -> None:
    names = {f.name for f in dataclasses.fields(IntegrationAccountScope)}
    assert names == {
        "provider",
        "rail",
        "environment",
        "integration_account",
        "collection_account",
        "transaction_type",
        "scope_version",
        "scope_hash",
    }
    forbidden = ("key", "secret", "passkey", "token", "credential", "password", "private")
    assert not [name for name in names for word in forbidden if word in name]


def test_from_persisted_verifies_the_stored_hash() -> None:
    scope = _scope()
    stored: dict[str, Any] = {
        "scope_version": scope.scope_version,
        "provider": scope.provider,
        "rail": scope.rail,
        "environment": scope.environment,
        "integration_account": scope.integration_account,
        "collection_account": scope.collection_account,
        "transaction_type": scope.transaction_type,
        "scope_hash": scope.scope_hash,
    }
    assert IntegrationAccountScope.from_persisted(**stored) == scope

    for name, value in (
        ("scope_hash", "0" * 64),
        ("integration_account", "SYN-OTHER"),
        ("environment", "staging"),
        ("scope_version", 2),
    ):
        with pytest.raises(AccountScopeIntegrityError):
            IntegrationAccountScope.from_persisted(**{**stored, name: value})


def test_only_genuine_instances_count_as_scopes() -> None:
    class Lookalike:
        provider = "daraja"
        scope_hash = _scope().scope_hash

    assert is_account_scope(_scope())
    assert not is_account_scope(Lookalike())
    assert not is_account_scope(None)
    assert not is_account_scope(_scope().scope_hash)


def test_mismatch_error_is_fixed_text_with_a_category() -> None:
    error = AccountScopeMismatchError()
    assert error.error_category == "integration_account_mismatch"
    assert "SYN" not in str(error)


def _row(scope: IntegrationAccountScope | None = None, **overrides: Any) -> Any:
    from types import SimpleNamespace

    values: dict[str, Any] = dict.fromkeys(STORED_SCOPE_COLUMNS)
    if scope is not None:
        values.update(
            account_scope_version=scope.scope_version,
            account_provider=scope.provider,
            account_rail=scope.rail,
            account_environment=scope.environment,
            account_integration_id=scope.integration_account,
            account_collection_id=scope.collection_account,
            account_transaction_type=scope.transaction_type,
            account_scope_hash=scope.scope_hash,
        )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_a_row_without_a_scope_is_unknown_never_inferred() -> None:
    assert stored_account_scope(_row()) is None


def test_a_stored_scope_is_rebuilt_and_verified() -> None:
    scope = _scope()
    assert stored_account_scope(_row(scope)) == scope
    for name in STORED_SCOPE_COLUMNS:  # partial: never treated as unknown, never repaired
        with pytest.raises(AccountScopeIntegrityError):
            stored_account_scope(_row(scope, **{name: None}))
    with pytest.raises(AccountScopeIntegrityError):
        stored_account_scope(_row(scope, account_integration_id="SYN-FORGED"))
