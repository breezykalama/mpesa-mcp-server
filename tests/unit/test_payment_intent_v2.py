"""Approval payload v2: the approved account scope inside the hashed payload (E3.6b.3b).

v1 payloads (the original five fields) keep their exact interpretation and digest; they
stay readable but never authorize new execution. v2 adds ``payload_version: 2`` and the
complete ``account_scope``, both covered by the existing canonical payload hash.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest
from app.approvals.integrity import canonical_payload_hash
from app.payments.account_scope import IntegrationAccountScope
from app.payments.execution_preparation import PaymentIntent, _resolve_intent
from tests.account_scope_fixtures import OTHER_ACCOUNT_SCOPE, TEST_ACCOUNT_SCOPE

GOLDEN_V1_HASH = "95b1714bd1d73aec2563d6ab9253e1dcb42a05f792207632ebf065e5f15021fc"
"""SHA-256 of this v1 payload, captured on main before E3.6b.3b. It must never change."""

V1_FIELDS: dict[str, Any] = {
    "intent_key": "idem-golden-v1",
    "phone_number": "254700000001",
    "amount": 1500,
    "account_reference": "INV-GOLDEN",
    "description": "Golden payment",
}


def _v1() -> PaymentIntent:
    return PaymentIntent(**V1_FIELDS)


def _v2(scope: IntegrationAccountScope = TEST_ACCOUNT_SCOPE) -> PaymentIntent:
    return PaymentIntent(**V1_FIELDS, account_scope=scope)


def test_v1_payloads_keep_their_exact_shape_and_digest() -> None:
    intent = _v1()

    assert intent.canonical_payload() == {
        "idempotency_key": "idem-golden-v1",
        "phone_number": "254700000001",
        "amount": 1500,
        "account_reference": "INV-GOLDEN",
        "description": "Golden payment",
    }
    assert intent.payload_hash() == GOLDEN_V1_HASH
    assert intent.account_scope is None
    assert _resolve_intent(intent.canonical_payload()) == intent


def test_v2_payload_embeds_the_version_and_the_complete_scope() -> None:
    payload = _v2().canonical_payload()
    scope = TEST_ACCOUNT_SCOPE

    assert payload["payload_version"] == 2
    assert payload["account_scope"] == {
        "scope_version": scope.scope_version,
        "provider": scope.provider,
        "rail": scope.rail,
        "environment": scope.environment,
        "integration_account": scope.integration_account,
        "collection_account": scope.collection_account,
        "transaction_type": scope.transaction_type,
        "scope_hash": scope.scope_hash,
    }
    assert {k: v for k, v in payload.items() if k not in ("payload_version", "account_scope")} == (
        _v1().canonical_payload()
    )
    # The approved account is covered by the one existing payload digest.
    assert _v2().payload_hash() == canonical_payload_hash(payload)
    assert _v2().payload_hash() != GOLDEN_V1_HASH
    assert _v2(OTHER_ACCOUNT_SCOPE).payload_hash() != _v2().payload_hash()


def test_v2_payloads_round_trip_through_json() -> None:
    payload = json.loads(json.dumps(_v2().canonical_payload()))
    resolved = _resolve_intent(payload)

    assert resolved == _v2()
    assert resolved is not None and resolved.account_scope == TEST_ACCOUNT_SCOPE


def test_every_approved_scope_field_changes_the_digest() -> None:
    for changes in (
        {"provider": "other"},
        {"rail": "other"},
        {"environment": "production"},
        {"integration_account": "SYN-OTHER"},
        {"collection_account": "SYN-OTHER"},
        {"transaction_type": "Other"},
    ):
        changed = dataclasses.replace(TEST_ACCOUNT_SCOPE, **changes)  # type: ignore[arg-type]
        assert _v2(changed).payload_hash() != _v2().payload_hash(), changes


def _tampered(**changes: Any) -> dict[str, Any]:
    payload = _v2().canonical_payload()
    payload["account_scope"] = {**payload["account_scope"], **changes}
    return payload


@pytest.mark.parametrize(
    "payload",
    [
        # Tampered or inconsistent approved scope.
        _tampered(integration_account="SYN-FORGED"),
        _tampered(collection_account="SYN-FORGED"),
        _tampered(environment="production"),
        _tampered(scope_hash="0" * 64),
        _tampered(scope_version=2),
        _tampered(scope_version="1"),
        _tampered(scope_version=True),
        _tampered(environment="staging"),
        _tampered(integration_account=174379),
        {
            **_v2().canonical_payload(),
            "account_scope": {
                k: v for k, v in _v2().canonical_payload()["account_scope"].items() if k != "rail"
            },
        },
        _tampered(extra="value"),
        # Ambiguous versions or shapes.
        {**_v2().canonical_payload(), "payload_version": "2"},
        {**_v2().canonical_payload(), "payload_version": True},
        {**_v2().canonical_payload(), "payload_version": 1},
        {**_v2().canonical_payload(), "payload_version": 3},
        {**_v2().canonical_payload(), "account_scope": None},
        {**_v2().canonical_payload(), "account_scope": "SYN-ACCOUNT-A"},
        {k: v for k, v in _v2().canonical_payload().items() if k != "payload_version"},
        {k: v for k, v in _v2().canonical_payload().items() if k != "account_scope"},
        {**_v1().canonical_payload(), "payload_version": 2},
        {**_v2().canonical_payload(), "currency": "KES"},
        {**_v1().canonical_payload(), "account_scope": None},
    ],
)
def test_tampered_or_ambiguous_payloads_resolve_to_nothing(payload: dict[str, Any]) -> None:
    assert _resolve_intent(payload) is None


def test_a_scope_must_be_a_genuine_scope() -> None:
    class Lookalike:
        provider = "daraja"

    with pytest.raises(ValueError):
        PaymentIntent(**V1_FIELDS, account_scope=Lookalike())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        PaymentIntent(
            **V1_FIELDS,
            account_scope=json.loads(TEST_ACCOUNT_SCOPE.canonical_json()),
        )


def test_the_payload_carries_no_credentials() -> None:
    text = json.dumps(_v2().canonical_payload()).lower()
    for word in ("secret", "passkey", "token", "credential", "password", "consumer"):
        assert word not in text
