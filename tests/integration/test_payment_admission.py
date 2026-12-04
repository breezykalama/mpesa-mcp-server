"""PostgreSQL tests for governed, non-dispatching payment admission (Slice E3.3a).

Admission turns a validated payment request into one canonical payment intent and the
single durable approval request that a verified human must decide before the payment
can ever be prepared or dispatched. These tests prove that every amount requires human
approval, that repeated and concurrent admissions resolve to one request, that a
conflicting payload for the same intent fails closed, that requester identity never
becomes approval authority, and that admission never reaches a provider, creates an
execution claim or dispatch operation, or changes the production gate.

Fixtures live in ``tests/integration/conftest.py``; these tests skip unless
``MPESA_TEST_POSTGRES_URL`` points at a local disposable ``*_test`` database.
"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.approvals import postgres_repository
from app.approvals.durable_decisions import DurableApprovalDecisionService
from app.approvals.durable_store import DurableApprovalStore
from app.approvals.integrity import NonCanonicalPayloadError, canonical_payload_hash
from app.approvals.postgres_repository import (
    ApprovalRequestNotFoundError,
    PostgresApprovalRepository,
    RequesterSelfApprovalError,
)
from app.approvals.reviewer import ReviewerNotEligibleError
from app.auth.oidc import OperatorIdentity
from app.bootstrap.container import AppContainer
from app.config import Settings
from app.config_validation import APPROVAL_PERSISTENCE_ISSUE, collect_config_issues
from app.daraja.client import MockDarajaClient, RealDarajaClient
from app.payments import payment_admission
from app.payments.account_scope import scope_payload
from app.payments.execution_preparation import (
    PaymentExecutionPreparationService,
    PaymentIntent,
)
from app.payments.payment_admission import (
    MCP_AGENT,
    AdmissionResult,
    PaymentAdmissionRequest,
    PaymentAdmissionService,
)
from app.payments.payment_submission import PaymentSubmissionService
from app.payments.providers import DarajaPaymentProvider
from app.policy.tool_policy import CURRENT_MCP_TOOLS
from app.safety.policy import PaymentPolicy
from app.services.payment_service import PaymentService
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.account_scope_fixtures import TEST_ACCOUNT_SCOPE, ScopedDaraja
from tests.identity_fixtures import (
    VERIFIED_TEST_ISSUER,
    application_principal,
    development_identity,
    static_token_identity,
    verified_human,
)
from tests.integration.postgres_support import decide_owned_or_historically

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TRUSTED = frozenset({VERIFIED_TEST_ISSUER})
OTHER_ISSUER = "https://login.example.test/other-tenant/v2.0"
MAX_STK_AMOUNT = 10_000
HIGH_RISK_THRESHOLD = 50_000
RESTRICT_VIOLATION = "23001"
CHECK_VIOLATION = "23514"
EXECUTION_TABLES = (
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_preparations",
    "payment_dispatch_operations",
)


@pytest.fixture(autouse=True)
def no_provider(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fail the test if admission reaches any provider, payment or dispatch path."""

    calls: list[str] = []

    def forbidden(name: str) -> Callable[..., Any]:
        def _call(*_args: object, **_kwargs: object) -> Any:
            calls.append(name)
            raise AssertionError(f"admission must not call {name}")

        return _call

    for owner, attribute in (
        (DarajaPaymentProvider, "initiate_payment"),
        (MockDarajaClient, "initiate_stk_push"),
        (RealDarajaClient, "initiate_stk_push"),
        (PaymentService, "initiate_stk_push"),
        (PaymentSubmissionService, "submit"),
    ):
        monkeypatch.setattr(owner, attribute, forbidden(f"{owner.__name__}.{attribute}"))
    return calls


def _settings() -> Settings:
    return Settings(
        approval_expiry_minutes=30,
        approval_required_reviewers=1,
        high_risk_approval_required_reviewers=2,
        high_risk_amount_threshold=HIGH_RISK_THRESHOLD,
        max_stk_amount=MAX_STK_AMOUNT,
    )


def _service(
    session_factory: sessionmaker[Session], *, trusted: frozenset[str] = TRUSTED
) -> PaymentAdmissionService:
    return PaymentAdmissionService(
        session_factory,
        approval_store=DurableApprovalStore.from_settings(_settings(), session_factory),
        policy=PaymentPolicy(max_stk_amount=MAX_STK_AMOUNT),
        trusted_requester_issuers=trusted,
        payment_provider=DarajaPaymentProvider(ScopedDaraja()),
    )


@pytest.fixture
def service(session_factory: sessionmaker[Session]) -> PaymentAdmissionService:
    return _service(session_factory)


@pytest.fixture
def make_service(postgres_url: str) -> Iterator[Callable[..., PaymentAdmissionService]]:
    """Build services on independent engines (separate processes' connection pools)."""

    engines: list[Engine] = []

    def factory(**kwargs: Any) -> PaymentAdmissionService:
        database_engine = create_engine(postgres_url, pool_size=2)
        engines.append(database_engine)
        return _service(
            sessionmaker(bind=database_engine, autoflush=False, expire_on_commit=False),
            **kwargs,
        )

    yield factory
    for database_engine in engines:
        database_engine.dispose()


def _request(**overrides: Any) -> PaymentAdmissionRequest:
    values: dict[str, Any] = {
        "phone_number": "254700000033",
        "amount": 4_500,
        "account_reference": "INV-E33",
        "description": "Supplier settlement",
        "idempotency_key": f"idem-e33-{uuid4()}",
    }
    values.update(overrides)
    return PaymentAdmissionRequest(**values)


def _key(request: PaymentAdmissionRequest, requester: Any = MCP_AGENT) -> str:
    """The stored, requester-scoped intent key of ``request`` (explicit client key)."""

    assert request.idempotency_key is not None
    return payment_admission.scoped_intent_key(requester, request.idempotency_key)


def _approvals_for(engine: Engine, intent_key: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT approval_id, status, requested_by, payment_payload, payload_hash,"
                    " required_reviewers FROM approval_requests"
                    " WHERE payment_payload ->> 'idempotency_key' = :k"
                ),
                {"k": intent_key},
            ).mappings()
        ]


def _admission_row(engine: Engine, intent_key: str) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = (
            connection.execute(
                text("SELECT * FROM payment_intent_admissions WHERE intent_key = :k"),
                {"k": intent_key},
            )
            .mappings()
            .one_or_none()
        )
    return None if row is None else dict(row)


def _execution_rows(engine: Engine, approval_id: str) -> list[int]:
    with engine.connect() as connection:
        counts = [
            connection.execute(
                text(f"SELECT count(*) FROM {table} WHERE approval_id = :id"),  # noqa: S608
                {"id": approval_id},
            ).scalar_one()
            for table in EXECUTION_TABLES
        ]
        counts.append(
            connection.execute(
                text("SELECT count(*) FROM approval_decisions WHERE approval_id = :id"),
                {"id": approval_id},
            ).scalar_one()
        )
    return counts


def _never_executable(result: AdmissionResult) -> None:
    assert result.execution_eligible is False
    assert result.provider_called is False
    assert result.requires_human_approval is True


def _refused(result: AdmissionResult, status: str) -> None:
    assert result.status == status, result
    assert result.admitted is False and result.approval_id is None
    _never_executable(result)


# --- New admission ----------------------------------------------------------------------


def test_new_admission_creates_one_pending_durable_approval_and_nothing_else(
    service: PaymentAdmissionService, engine: Engine, no_provider: list[str]
) -> None:
    request = _request()

    result = service.admit(request, requester=MCP_AGENT)

    assert (result.status, result.admitted, result.created) == ("approval_required", True, True)
    assert result.approval_status == "pending"
    _never_executable(result)
    assert result.intent_key == _key(request) != request.idempotency_key
    approvals = _approvals_for(engine, result.intent_key)
    assert len(approvals) == 1
    approval = approvals[0]
    assert approval["approval_id"] == result.approval_id
    assert (approval["status"], approval["requested_by"]) == ("pending", "mcp_agent")
    assert approval["payment_payload"] == {
        "phone_number": request.phone_number,
        "amount": request.amount,
        "account_reference": request.account_reference,
        "description": request.description,
        # The stored key is the requester-scoped intent key, never the raw client key.
        "idempotency_key": result.intent_key,
        # E3.6b.3b: payload v2 approves the trusted adapter's account.
        "payload_version": 2,
        "account_scope": scope_payload(TEST_ACCOUNT_SCOPE),
    }
    assert approval["payload_hash"] == result.payload_hash
    admission = _admission_row(engine, result.intent_key)
    assert admission is not None
    assert (admission["approval_id"], admission["payload_hash"]) == (
        result.approval_id,
        result.payload_hash,
    )
    assert (admission["amount"], admission["currency"], admission["requester_type"]) == (
        request.amount,
        "KES",
        "mcp_agent",
    )
    assert admission["requester_subject"] is None and admission["requester_issuer"] is None
    # No decision, claim, attempt, preparation or dispatch operation; no provider call.
    assert result.approval_id is not None
    assert _execution_rows(engine, result.approval_id) == [0, 0, 0, 0, 0]
    with engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT count(*) FROM transactions WHERE idempotency_key = :k"),
                {"k": result.intent_key},
            ).scalar_one()
            == 0
        )
    assert no_provider == []


@pytest.mark.parametrize(
    ("amount", "reviewers"),
    [(1, 1), (MAX_STK_AMOUNT, 1), (MAX_STK_AMOUNT + 1, 1), (HIGH_RISK_THRESHOLD + 1, 2)],
    ids=["minimum", "at-limit", "above-limit", "high-risk"],
)
def test_every_amount_requires_durable_human_approval(
    service: PaymentAdmissionService, engine: Engine, amount: int, reviewers: int
) -> None:
    result = service.admit(_request(amount=amount), requester=MCP_AGENT)

    assert (result.status, result.admitted) == ("approval_required", True)
    _never_executable(result)
    approvals = _approvals_for(engine, result.intent_key)
    assert [(row["status"], row["required_reviewers"]) for row in approvals] == [
        ("pending", reviewers)
    ]
    expected_policy = "approval_required" if amount > MAX_STK_AMOUNT else "allowed"
    assert result.policy_status == expected_policy


@pytest.mark.parametrize(
    ("overrides", "status"),
    [
        ({"amount": 0}, "policy_blocked"),
        ({"amount": -5}, "policy_blocked"),
        ({"amount": None}, "policy_blocked"),
        ({"phone_number": None}, "policy_blocked"),
        ({"phone_number": ""}, "invalid_request"),
        ({"phone_number": " 254700000033"}, "invalid_request"),
        ({"idempotency_key": " padded"}, "invalid_request"),
        ({"idempotency_key": "k" * 129}, "invalid_request"),
        ({"account_reference": 7}, "invalid_request"),
    ],
    ids=[
        "zero",
        "negative",
        "no-amount",
        "no-phone",
        "empty-phone",
        "padded-phone",
        "padded-key",
        "long-key",
        "non-text-reference",
    ],
)
def test_invalid_or_policy_blocked_requests_create_nothing(
    service: PaymentAdmissionService,
    engine: Engine,
    overrides: dict[str, Any],
    status: str,
) -> None:
    request = _request(**overrides)

    _refused(service.admit(request, requester=MCP_AGENT), status)
    key = request.idempotency_key if isinstance(request.idempotency_key, str) else ""
    assert _approvals_for(engine, key) == [] and _admission_row(engine, key) is None


# --- Idempotency and intent conflicts ---------------------------------------------------


def test_repeated_identical_request_resolves_to_the_existing_approval(
    service: PaymentAdmissionService, engine: Engine
) -> None:
    request = _request()
    first = service.admit(request, requester=MCP_AGENT)

    for _ in range(3):
        again = service.admit(request, requester=MCP_AGENT)
        assert (again.status, again.admitted, again.created) == ("existing_approval", True, False)
        assert (again.approval_id, again.payload_hash) == (first.approval_id, first.payload_hash)
        _never_executable(again)
    assert len(_approvals_for(engine, first.intent_key)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"amount": 4_501},
        {"phone_number": "254700000099"},
        {"account_reference": "INV-OTHER"},
        {"description": "Different purpose"},
    ],
    ids=["amount", "recipient", "reference", "description"],
)
def test_same_intent_key_with_a_different_payload_fails_closed(
    service: PaymentAdmissionService, engine: Engine, change: dict[str, Any]
) -> None:
    request = _request()
    first = service.admit(request, requester=MCP_AGENT)
    conflicting = _request(idempotency_key=request.idempotency_key, **change)

    result = service.admit(conflicting, requester=MCP_AGENT)

    _refused(result, "intent_conflict")
    approvals = _approvals_for(engine, first.intent_key)
    assert [row["approval_id"] for row in approvals] == [first.approval_id]
    assert approvals[0]["payload_hash"] == first.payload_hash  # never substituted


NUL = "\x00"


def _row_counts(engine: Engine) -> dict[str, int]:
    tables = ("approval_requests", "approval_decisions", "payment_intent_admissions")
    with engine.connect() as connection:
        return {
            table: connection.execute(
                text(f"SELECT count(*) FROM {table}")  # noqa: S608 - fixed table names
            ).scalar_one()
            for table in (*tables, *EXECUTION_TABLES)
        }


@pytest.mark.parametrize(
    "overrides",
    [
        {"phone_number": f"2547{NUL}00000033"},
        {"account_reference": f"INV{NUL}E33"},
        {"description": f"Supplier{NUL}settlement"},
        {"idempotency_key": f"idem-e33{NUL}-nul"},
        {"description": NUL},
        {"account_reference": f"{NUL}"},
    ],
    ids=["recipient", "account-reference", "description", "intent-key", "only-nul", "nul-ref"],
)
def test_noncanonical_text_is_an_invalid_request_and_creates_nothing(
    service: PaymentAdmissionService, engine: Engine, overrides: dict[str, Any]
) -> None:
    request = _request(**overrides)
    before = _row_counts(engine)

    result = service.admit(request, requester=MCP_AGENT)  # must not raise

    _refused(result, "invalid_request")
    assert result.intent_key == ""
    assert NUL not in repr(result) and "NonCanonical" not in repr(result)
    # No approval, decision, admission, claim, attempt, preparation or dispatch row.
    assert _row_counts(engine) == before


_ENCODING_REFUSAL = "canonical|phone_number must be"


@pytest.mark.parametrize(
    "field", ["phone_number", "account_reference", "description", "intent_key"]
)
def test_payment_intent_rejects_text_the_canonical_encoding_cannot_store(field: str) -> None:
    values: dict[str, Any] = {
        "intent_key": "idem-e33-direct",
        "phone_number": "254700000033",
        "amount": 100,
        "account_reference": "INV",
        "description": "desc",
    }
    values[field] = f"a{NUL}b"
    # A phone number is refused earlier, by the STK Push phone contract (E2).
    with pytest.raises(ValueError, match=_ENCODING_REFUSAL):
        PaymentIntent(**values)
    with pytest.raises(NonCanonicalPayloadError):
        canonical_payload_hash({**values, field: f"a{NUL}b"})


HIGH_SURROGATE = "\ud800"
LOW_SURROGATE = "\udc00"


def _assert_refused_without_writes_or_leaks(
    service: PaymentAdmissionService,
    engine: Engine,
    request: PaymentAdmissionRequest,
    *raw_values: object,
) -> None:
    before = _row_counts(engine)

    result = service.admit(request, requester=MCP_AGENT)  # must not raise

    _refused(result, "invalid_request")
    assert result.intent_key == "" and result.policy_status in (None, "allowed")
    shown = repr(result)
    for marker in ("ValidationError", "UnicodeEncodeError", "NonCanonical", "ud800", "udc00"):
        assert marker not in shown, marker
    for value in raw_values:
        assert repr(value) not in shown and str(value) not in shown
    assert _row_counts(engine) == before


@pytest.mark.parametrize(
    ("overrides", "raw"),
    [
        ({"phone_number": f"2547{HIGH_SURROGATE}00000033"}, HIGH_SURROGATE),
        ({"account_reference": f"INV{HIGH_SURROGATE}"}, HIGH_SURROGATE),
        ({"description": f"Supplier{HIGH_SURROGATE}settlement"}, HIGH_SURROGATE),
        ({"description": f"Supplier{LOW_SURROGATE}settlement"}, LOW_SURROGATE),
        ({"idempotency_key": f"idem-e33-{HIGH_SURROGATE}"}, HIGH_SURROGATE),
        (
            {"idempotency_key": None, "description": f"derived{HIGH_SURROGATE}"},
            HIGH_SURROGATE,
        ),
    ],
    ids=[
        "recipient",
        "account-reference",
        "description-high",
        "description-low",
        "explicit-key",
        "derived-key",
    ],
)
def test_unpaired_surrogates_are_invalid_requests(
    service: PaymentAdmissionService,
    engine: Engine,
    overrides: dict[str, Any],
    raw: str,
) -> None:
    _assert_refused_without_writes_or_leaks(service, engine, _request(**overrides), raw)


@pytest.mark.parametrize(
    "field", ["phone_number", "account_reference", "description", "intent_key"]
)
@pytest.mark.parametrize("surrogate", [HIGH_SURROGATE, LOW_SURROGATE], ids=["high", "low"])
def test_payment_intent_rejects_text_that_cannot_be_hashed(field: str, surrogate: str) -> None:
    values: dict[str, Any] = {
        "intent_key": "idem-e33-direct",
        "phone_number": "254700000033",
        "amount": 100,
        "account_reference": "INV",
        "description": "desc",
    }
    values[field] = f"a{surrogate}b"
    with pytest.raises(ValueError, match=_ENCODING_REFUSAL) as raised:
        PaymentIntent(**values)
    assert surrogate not in str(raised.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount": "abc"},
        {"amount": "100"},
        {"amount": 4_500.0},
        {"amount": 1.5},
        {"amount": True},
        {"amount": False},
        {"amount": float("inf")},
        {"amount": float("-inf")},
        {"amount": float("nan")},
        {"amount": Decimal("4500")},
        {"amount": [4_500]},
        {"phone_number": 254700000033},
        {"phone_number": b"254700000033"},
        {"phone_number": ["254700000033"]},
        {"idempotency_key": 12345},
        {"idempotency_key": b"idem-bytes"},
        {"account_reference": None},
        {"account_reference": 7},
        {"description": None},
        {"description": 3.5},
        {"description": {"text": "nested"}},
    ],
    ids=[
        "amount-text",
        "amount-numeric-text",
        "amount-float-integral",
        "amount-float",
        "amount-true",
        "amount-false",
        "amount-inf",
        "amount-negative-inf",
        "amount-nan",
        "amount-decimal",
        "amount-list",
        "phone-integer",
        "phone-bytes",
        "phone-list",
        "key-integer",
        "key-bytes",
        "reference-none",
        "reference-integer",
        "description-none",
        "description-float",
        "description-object",
    ],
)
def test_malformed_field_types_are_invalid_requests(
    service: PaymentAdmissionService, engine: Engine, overrides: dict[str, Any]
) -> None:
    request = _request(**overrides)
    _assert_refused_without_writes_or_leaks(
        service, engine, request, *(v for v in overrides.values() if v not in (None, True, False))
    )


@pytest.mark.parametrize(
    ("amount", "status"),
    [
        (1, "approval_required"),
        (MAX_STK_AMOUNT, "approval_required"),
        (0, "policy_blocked"),
        (-1, "policy_blocked"),
    ],
    ids=["minimum", "at-limit", "zero", "negative"],
)
def test_amount_policy_boundaries_are_unchanged(
    service: PaymentAdmissionService, engine: Engine, amount: int, status: str
) -> None:
    before = _row_counts(engine)
    result = service.admit(_request(amount=amount), requester=MCP_AGENT)

    assert result.status == status
    if status == "policy_blocked":
        assert _row_counts(engine) == before
    else:
        expected = PaymentIntent(
            intent_key=result.intent_key,
            phone_number="254700000033",
            amount=amount,
            account_reference="INV-E33",
            description="Supplier settlement",
            account_scope=TEST_ACCOUNT_SCOPE,
        )
        assert result.payload_hash == canonical_payload_hash(expected.canonical_payload())


# Caller input is fully validated (including the canonical hash) before the admission
# transaction opens. A canonicalization failure *inside* the transaction can therefore
# only come from persisted or server-generated data, and is a storage/integrity failure.


def test_server_side_encoding_failure_inside_the_transaction_is_storage_unavailable(
    service: PaymentAdmissionService, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _request()

    def unencodable(*_args: object, **_kwargs: object) -> Any:
        return HIGH_SURROGATE.encode("utf-8")

    monkeypatch.setattr(DurableApprovalStore, "create_approval_request_within", unencodable)
    before = _row_counts(engine)
    result = service.admit(request, requester=MCP_AGENT)

    _refused(result, "storage_unavailable")
    assert "Unicode" not in repr(result) and "ud800" not in repr(result)
    assert _row_counts(engine) == before


def test_server_side_canonicalization_failure_inside_the_transaction_is_storage_unavailable(
    service: PaymentAdmissionService, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _request()

    def noncanonical(*_args: object, **_kwargs: object) -> Any:
        raise NonCanonicalPayloadError("Payment payload is not JSON-serializable.")

    monkeypatch.setattr(DurableApprovalStore, "create_approval_request_within", noncanonical)
    before = _row_counts(engine)
    result = service.admit(request, requester=MCP_AGENT)

    _refused(result, "storage_unavailable")
    assert "NonCanonical" not in repr(result) and "serializable" not in repr(result)
    assert _row_counts(engine) == before


def _tamper_stored_amount(engine: Engine, approval_id: str, amount_json: str) -> None:
    """Simulates a privileged actor who bypasses the D1 guard trigger (test-only)."""

    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET payment_payload = jsonb_set("
                    "payment_payload, '{amount}', CAST(:amount AS jsonb))"
                    " WHERE approval_id = :id"
                ),
                {"amount": amount_json, "id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )


@pytest.mark.parametrize(
    "stored_amount",
    ["4500.5", "1"],
    ids=["noncanonical-float", "hash-mismatch"],
)
def test_corrupted_stored_payload_on_replay_is_storage_unavailable(
    service: PaymentAdmissionService, engine: Engine, stored_amount: str
) -> None:
    request = _request()
    first = service.admit(request, requester=MCP_AGENT)
    assert first.approval_id is not None
    _tamper_stored_amount(engine, first.approval_id, stored_amount)
    before = _row_counts(engine)

    result = service.admit(request, requester=MCP_AGENT)  # valid caller input

    _refused(result, "storage_unavailable")
    shown = repr(result)
    assert "NonCanonical" not in shown and "4500.5" not in shown  # no stored value echoed
    # Nothing new is created, and the corrupted record is neither repaired nor replaced.
    assert _row_counts(engine) == before
    stored = _approvals_for(engine, first.intent_key)
    assert [row["approval_id"] for row in stored] == [first.approval_id]
    assert str(stored[0]["payment_payload"]["amount"]) == stored_amount

    # Unrelated valid admissions, replay and conflicts behave as before.
    other = _request()
    assert service.admit(other, requester=MCP_AGENT).status == "approval_required"
    assert service.admit(other, requester=MCP_AGENT).status == "existing_approval"
    conflict = _request(idempotency_key=other.idempotency_key, amount=4_501)
    _refused(service.admit(conflict, requester=MCP_AGENT), "intent_conflict")


@pytest.mark.parametrize(
    "stored_amount",
    ["4500.5", "1"],
    ids=["noncanonical-float", "hash-mismatch"],
)
def test_corrupted_stored_payload_during_race_resolution_is_storage_unavailable(
    service: PaymentAdmissionService, engine: Engine, stored_amount: str
) -> None:
    request = _request()
    first = service.admit(request, requester=MCP_AGENT)
    assert first.approval_id is not None
    _tamper_stored_amount(engine, first.approval_id, stored_amount)
    intent = PaymentIntent(
        intent_key=first.intent_key,
        phone_number=request.phone_number or "",
        amount=request.amount or 0,
        account_reference=request.account_reference,
        description=request.description,
        account_scope=TEST_ACCOUNT_SCOPE,
    )
    before = _row_counts(engine)

    # The path a worker takes after losing the intent-key insert race.
    result = service._resolve_after_race(intent, "allowed")  # noqa: SLF001

    _refused(result, "storage_unavailable")
    assert "NonCanonical" not in repr(result) and "4500.5" not in repr(result)
    assert _row_counts(engine) == before


def test_invalid_caller_input_is_still_invalid_request_before_any_transaction(
    service: PaymentAdmissionService, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_transaction(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("invalid caller input must be refused before any transaction")

    monkeypatch.setattr(service, "_session_factory", no_transaction)
    for request in (
        _request(description=f"bad{NUL}text"),
        _request(description=f"bad{HIGH_SURROGATE}text"),
        _request(amount="100"),
        _request(phone_number=254700000033),
    ):
        _refused(service.admit(request, requester=MCP_AGENT), "invalid_request")


def test_storage_failure_is_never_reported_as_invalid_request(
    service: PaymentAdmissionService, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(DurableApprovalStore, "create_approval_request_within", failing)
    _refused(service.admit(_request(), requester=MCP_AGENT), "storage_unavailable")


def test_valid_unicode_text_is_admitted_unchanged(
    service: PaymentAdmissionService, engine: Engine
) -> None:
    description = "Malipo ya ankara \u2014 caf\u00e9 \u2615"
    reference = "INV-\u00c5RHUS-\u65e5\u672c"
    request = _request(description=description, account_reference=reference)

    first = service.admit(request, requester=MCP_AGENT)
    again = service.admit(request, requester=MCP_AGENT)

    assert (first.status, again.status) == ("approval_required", "existing_approval")
    assert again.approval_id == first.approval_id
    payload = _approvals_for(engine, first.intent_key)[0]["payment_payload"]
    assert (payload["description"], payload["account_reference"]) == (description, reference)
    intent = service.intent_for(first.intent_key)
    assert intent is not None and intent.payload_hash() == first.payload_hash
    assert canonical_payload_hash(payload) == first.payload_hash


def test_derived_intent_key_is_the_legacy_derivation_scoped_to_the_requester(
    service: PaymentAdmissionService,
) -> None:
    request = _request(idempotency_key=None)
    legacy = hashlib.sha256(
        f"{request.phone_number}|{request.amount}|{request.account_reference}|"
        f"{request.description}".encode()
    ).hexdigest()
    expected = payment_admission.scoped_intent_key(MCP_AGENT, legacy)

    first = service.admit(request, requester=MCP_AGENT)
    again = service.admit(request, requester=MCP_AGENT)

    assert first.intent_key == expected
    assert (again.status, again.approval_id) == ("existing_approval", first.approval_id)


def _race(
    services: list[PaymentAdmissionService], requests: list[PaymentAdmissionRequest]
) -> list[AdmissionResult]:
    barrier = threading.Barrier(len(services))
    results: list[AdmissionResult | BaseException] = [RuntimeError("not run")] * len(services)

    def run(index: int) -> None:
        barrier.wait()
        try:
            results[index] = services[index].admit(requests[index], requester=MCP_AGENT)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assertion below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(services))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(isinstance(result, AdmissionResult) for result in results), results
    return [result for result in results if isinstance(result, AdmissionResult)]


def test_concurrent_identical_admissions_create_one_approval(
    make_service: Callable[..., PaymentAdmissionService], engine: Engine
) -> None:
    request = _request()
    services = [make_service() for _ in range(8)]

    results = _race(services, [request] * 8)

    assert sum(result.created for result in results) == 1
    assert {result.status for result in results} <= {"approval_required", "existing_approval"}
    assert len({result.approval_id for result in results}) == 1
    assert len(_approvals_for(engine, _key(request))) == 1


def test_concurrent_conflicting_admissions_admit_exactly_one_payload(
    make_service: Callable[..., PaymentAdmissionService], engine: Engine
) -> None:
    key = f"idem-e33-race-{uuid4()}"
    requests = [_request(idempotency_key=key, amount=4_000 + index) for index in range(6)]
    services = [make_service() for _ in range(6)]

    results = _race(services, requests)

    admitted = [result for result in results if result.admitted]
    assert len(admitted) == 1 and admitted[0].created
    for loser in (result for result in results if not result.admitted):
        _refused(loser, "intent_conflict")
    approvals = _approvals_for(engine, _key(requests[0]))
    assert [row["approval_id"] for row in approvals] == [admitted[0].approval_id]


# --- Requester identity -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("requester", "principal_type"),
    [(verified_human("requester-1"), "human"), (application_principal(), "application")],
    ids=["verified-human", "verified-application"],
)
def test_verified_operator_requesters_are_recorded_for_attribution_only(
    service: PaymentAdmissionService,
    engine: Engine,
    requester: OperatorIdentity,
    principal_type: str,
) -> None:
    result = service.admit(_request(), requester=requester)

    assert result.status == "approval_required"
    admission = _admission_row(engine, result.intent_key)
    assert admission is not None
    assert (
        admission["requester_type"],
        admission["requester_issuer"],
        admission["requester_subject"],
        admission["requester_principal_type"],
    ) == ("operator", VERIFIED_TEST_ISSUER, requester.subject, principal_type)
    # Submitting is not approving: no decision exists until a human decides.
    assert result.approval_id is not None
    assert _execution_rows(engine, result.approval_id)[-1] == 0
    assert result.approval_status == "pending"


@pytest.mark.parametrize(
    "requester",
    [
        static_token_identity(),
        development_identity(),
        verified_human("untrusted", issuer=OTHER_ISSUER),
        verified_human("no-issuer", issuer=None),
        OperatorIdentity(
            subject="unknown-principal",
            display_name="Unknown",
            roles=["viewer"],
            authentication_method="oidc_jwks",
            principal_type="unknown",
            issuer=VERIFIED_TEST_ISSUER,
        ),
        # Defence in depth: a trusted issuer never stands in for verified authentication.
        OperatorIdentity(
            subject="static-with-issuer",
            display_name="Static",
            roles=["admin"],
            authentication_method="static_token",
            principal_type="human",
            issuer=VERIFIED_TEST_ISSUER,
        ),
        OperatorIdentity(
            subject="development-with-issuer",
            display_name="Development",
            roles=["admin"],
            authentication_method="oidc_development",
            principal_type="human",
            issuer=VERIFIED_TEST_ISSUER,
        ),
        "mcp_agent",
        None,
    ],
    ids=[
        "static-token",
        "development",
        "untrusted-issuer",
        "no-issuer",
        "unknown-principal",
        "static-token-with-issuer",
        "development-with-issuer",
        "plain-string",
        "none",
    ],
)
def test_invalid_or_untrusted_requesters_are_refused(
    service: PaymentAdmissionService, engine: Engine, requester: Any
) -> None:
    request = _request()
    before = _row_counts(engine)

    _refused(service.admit(request, requester=requester), "requester_not_authorized")
    assert _row_counts(engine) == before


def test_operator_requesters_fail_closed_without_trusted_issuers(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    closed = _service(session_factory, trusted=frozenset())
    request = _request()
    before = _row_counts(engine)

    _refused(closed.admit(request, requester=verified_human("r")), "requester_not_authorized")
    assert _row_counts(engine) == before


# Requester identity attributes are persisted with the admission, so each one is
# validated as storable text before any database session opens. A malformed value is a
# requester problem (requester_not_authorized), never a storage failure.

MAX_SUBJECT = 255
MAX_ISSUER = 512
SUBJECT_MARKER = "subj-marker"
ISSUER_MARKER = "iss-marker"


def _no_session(*_args: object, **_kwargs: object) -> Any:
    raise AssertionError("a malformed requester must be refused before any session opens")


def _operator(**overrides: Any) -> OperatorIdentity:
    fields: dict[str, Any] = {
        "subject": "verified-requester",
        "display_name": "Requester",
        "roles": ["viewer"],
        "authentication_method": "oidc_jwks",
        "principal_type": "human",
        "issuer": VERIFIED_TEST_ISSUER,
    }
    fields.update(overrides)
    # model_construct mirrors an identity whose claims were never type-coerced.
    return OperatorIdentity.model_construct(**fields)


def _missing_subject() -> OperatorIdentity:
    identity = _operator()
    del identity.__dict__["subject"]
    return identity


def _assert_refused_before_storage(
    service: PaymentAdmissionService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    requester: Any,
    *,
    marker: str,
) -> None:
    request = _request()
    before = _row_counts(engine)
    with monkeypatch.context() as patched:
        patched.setattr(service, "_session_factory", _no_session)
        result = service.admit(request, requester=requester)

    _refused(result, "requester_not_authorized")
    assert not result.intent_key and result.payload_hash is None
    shown = repr(result)
    assert marker not in shown and "Unicode" not in shown and "Error" not in shown
    assert _row_counts(engine) == before


@pytest.mark.parametrize(
    "requester",
    [
        verified_human(f"{SUBJECT_MARKER}{NUL}tail"),
        verified_human(f"{SUBJECT_MARKER}{HIGH_SURROGATE}tail"),
        verified_human(f"{SUBJECT_MARKER}{LOW_SURROGATE}tail"),
        verified_human(SUBJECT_MARKER + "s" * (MAX_SUBJECT + 1 - len(SUBJECT_MARKER))),
        verified_human(""),
        verified_human("   "),
        _operator(subject=None),
        _operator(subject=12345),
        _operator(subject=b"bytes-subject"),
        _missing_subject(),
    ],
    ids=[
        "nul",
        "high-surrogate",
        "low-surrogate",
        "over-255",
        "empty",
        "whitespace",
        "none",
        "integer",
        "bytes",
        "missing",
    ],
)
def test_malformed_requester_subject_is_refused_before_storage(
    service: PaymentAdmissionService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    requester: OperatorIdentity,
) -> None:
    _assert_refused_before_storage(service, engine, monkeypatch, requester, marker=SUBJECT_MARKER)


@pytest.mark.parametrize(
    "issuer",
    [
        f"https://{ISSUER_MARKER}.example.test/{NUL}",
        f"https://{ISSUER_MARKER}.example.test/{HIGH_SURROGATE}",
        f"https://{ISSUER_MARKER}.example.test/{LOW_SURROGATE}",
        f"https://{ISSUER_MARKER}.example.test/" + "i" * MAX_ISSUER,
    ],
    ids=["nul", "high-surrogate", "low-surrogate", "over-512"],
)
def test_unstorable_trusted_issuer_is_refused_before_storage(
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    issuer: str,
) -> None:
    # Even a configured (trusted) issuer that cannot be stored is refused up front.
    trusting = _service(session_factory, trusted=frozenset({issuer}))
    requester = verified_human("verified-requester", issuer=issuer)

    _assert_refused_before_storage(trusting, engine, monkeypatch, requester, marker=ISSUER_MARKER)


@pytest.mark.parametrize(
    "requester",
    [
        _operator(principal_type=["human"]),
        _operator(principal_type=None),
        _operator(authentication_method=None),
        _operator(issuer=12345),
    ],
    ids=["list-principal", "none-principal", "none-method", "integer-issuer"],
)
def test_malformed_identity_attributes_are_refused_without_raising(
    service: PaymentAdmissionService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    requester: OperatorIdentity,
) -> None:
    _assert_refused_before_storage(service, engine, monkeypatch, requester, marker="12345")


@pytest.mark.parametrize(
    "requester",
    [
        static_token_identity(),
        development_identity(),
        verified_human("untrusted", issuer=OTHER_ISSUER),
        verified_human("no-issuer", issuer=None),
        _operator(principal_type="unknown"),
        _operator(authentication_method="static_token"),
        _operator(authentication_method="oidc_development"),
        "mcp_agent",
        None,
    ],
    ids=[
        "static-token",
        "development",
        "untrusted-issuer",
        "no-issuer",
        "unknown-principal",
        "static-token-with-issuer",
        "development-with-issuer",
        "plain-string",
        "none",
    ],
)
def test_previously_refused_requesters_never_open_storage(
    service: PaymentAdmissionService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    requester: Any,
) -> None:
    _assert_refused_before_storage(service, engine, monkeypatch, requester, marker=NUL)


@pytest.mark.parametrize(
    "subject",
    ["s" * MAX_SUBJECT, "00u1a2b3c4d5e6f7g8h9", "\u00e9t\u00e9-\u4e2d\u6587-\U0001f600"],
    ids=["exactly-255", "normal", "non-ascii-bmp-and-astral"],
)
def test_valid_requester_subjects_are_stored_exactly(
    service: PaymentAdmissionService, engine: Engine, subject: str
) -> None:
    result = service.admit(_request(), requester=verified_human(subject))

    assert result.status == "approval_required"
    admission = _admission_row(engine, result.intent_key)
    assert admission is not None
    assert admission["requester_subject"] == subject  # never truncated or normalized
    assert admission["requester_issuer"] == VERIFIED_TEST_ISSUER


def test_trusted_issuer_at_the_column_limit_is_stored_exactly(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    prefix = "https://login.example.test/"
    issuer = prefix + "i" * (MAX_ISSUER - len(prefix))
    trusting = _service(session_factory, trusted=frozenset({issuer}))

    result = trusting.admit(_request(), requester=verified_human("r", issuer=issuer))

    assert result.status == "approval_required"
    admission = _admission_row(engine, result.intent_key)
    assert admission is not None and admission["requester_issuer"] == issuer


def test_identity_length_limits_match_the_persisted_columns(engine: Engine) -> None:
    lengths = {
        column["name"]: getattr(column["type"], "length", None)
        for column in inspect(engine).get_columns("payment_intent_admissions")
        if column["name"] in {"requester_issuer", "requester_subject"}
    }
    assert lengths == {
        "requester_issuer": payment_admission.MAX_REQUESTER_ISSUER_LENGTH,
        "requester_subject": payment_admission.MAX_REQUESTER_SUBJECT_LENGTH,
    }
    assert (MAX_ISSUER, MAX_SUBJECT) == (512, 255)


def test_mcp_agent_attribution_is_unchanged(
    service: PaymentAdmissionService, engine: Engine
) -> None:
    result = service.admit(_request(), requester=MCP_AGENT)

    assert result.status == "approval_required"
    admission = _admission_row(engine, result.intent_key)
    assert admission is not None
    assert (
        admission["requester_type"],
        admission["requester_issuer"],
        admission["requester_subject"],
        admission["requester_principal_type"],
    ) == ("mcp_agent", None, None, None)
    # Attribution only: admission records no decision and nothing becomes approved.
    assert result.approval_status == "pending"
    assert result.approval_id is not None
    assert _execution_rows(engine, result.approval_id)[-1] == 0


@pytest.mark.parametrize(
    "decider",
    [application_principal(), static_token_identity(), development_identity()],
    ids=["application", "static-token", "development"],
)
def test_agents_and_applications_cannot_decide_an_admitted_approval(
    service: PaymentAdmissionService,
    session_factory: sessionmaker[Session],
    engine: Engine,
    decider: OperatorIdentity,
) -> None:
    result = service.admit(_request(), requester=MCP_AGENT)
    decisions = DurableApprovalDecisionService(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
    )
    assert result.approval_id is not None

    with pytest.raises(ReviewerNotEligibleError):
        decisions.approve(result.approval_id, reviewer=decider)
    assert _approvals_for(engine, result.intent_key)[0]["status"] == "pending"
    assert _execution_rows(engine, result.approval_id)[-1] == 0


# --- Execution eligibility --------------------------------------------------------------


def test_admitted_intent_is_not_executable_until_a_verified_human_approves(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    request = _request()
    # A verified requester: MCP admissions are never preparable (see separation tests).
    requester = application_principal()
    result = service.admit(request, requester=requester)
    assert result.approval_id is not None
    intent = service.intent_for(result.intent_key)
    assert intent is not None and intent.payload_hash() == result.payload_hash
    preparations = PaymentExecutionPreparationService(
        session_factory, worker_id="admission-worker", trusted_reviewer_issuers=TRUSTED
    )

    assert preparations.prepare(result.approval_id, intent=intent).status == "approval_pending"
    assert _execution_rows(engine, result.approval_id) == [0, 0, 0, 0, 0]

    # The admitted request is the one E3.1 prepares once a verified human approves it.
    decide_owned_or_historically(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED),
        result.approval_id,
        verified_human("approver-e33"),
    )
    assert preparations.prepare(result.approval_id, intent=intent).status == "ready"
    again = service.admit(request, requester=requester)
    assert (again.status, again.approval_status) == ("existing_approval", "approved")
    _never_executable(again)


# --- Failures and restart ---------------------------------------------------------------


def test_failure_after_creating_the_request_rolls_everything_back(
    service: PaymentAdmissionService, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _request()

    def failing(*_args: object, **_kwargs: object) -> Any:
        raise OperationalError("INSERT", {}, Exception("connection lost"))

    monkeypatch.setattr(payment_admission, "_insert_admission", failing)
    _refused(service.admit(request, requester=MCP_AGENT), "storage_unavailable")
    assert _approvals_for(engine, _key(request)) == []
    assert _admission_row(engine, _key(request)) is None

    monkeypatch.undo()
    assert service.admit(request, requester=MCP_AGENT).status == "approval_required"


def test_crash_after_creating_the_request_leaves_nothing(
    service: PaymentAdmissionService, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = _request()

    class _Crash(BaseException):
        pass

    def crash(*_args: object, **_kwargs: object) -> Any:
        raise _Crash

    monkeypatch.setattr(payment_admission, "_insert_admission", crash)
    with pytest.raises(_Crash):
        service.admit(request, requester=MCP_AGENT)
    assert _approvals_for(engine, _key(request)) == []


def test_database_failure_never_reports_admission() -> None:
    unreachable = create_engine(
        "postgresql+psycopg://ci_test:ci_test@127.0.0.1:1/mpesa_ci_test",
        connect_args={"connect_timeout": 2},
    )
    try:
        broken = _service(sessionmaker(bind=unreachable))
        _refused(broken.admit(_request(), requester=MCP_AGENT), "storage_unavailable")
        with pytest.raises(Exception, match="unavailable"):
            broken.get_admission("idem-anything")
    finally:
        unreachable.dispose()


def test_admissions_survive_a_restart(
    service: PaymentAdmissionService, make_service: Callable[..., PaymentAdmissionService]
) -> None:
    request = _request()
    requester = verified_human("requester-restart")
    first = service.admit(request, requester=requester)

    restarted = make_service()
    record = restarted.get_admission(first.intent_key)
    assert record is not None
    assert (record.approval_id, record.payload_hash, record.requester_type) == (
        first.approval_id,
        first.payload_hash,
        "operator",
    )
    assert restarted.get_admission("idem-unknown") is None
    assert restarted.admit(request, requester=requester).approval_id == first.approval_id
    # Another requester's identical request is a separate intent, never a replay.
    assert restarted.admit(request, requester=MCP_AGENT).approval_id != first.approval_id


# --- Database guards --------------------------------------------------------------------


def _expect_sqlstate(engine: Engine, sqlstate: str, statement: str, **params: Any) -> None:
    with pytest.raises(DBAPIError) as raised, engine.begin() as connection:
        connection.execute(text(statement), params)
    assert getattr(raised.value.orig, "sqlstate", None) == sqlstate, raised.value


INSERT_ADMISSION = (
    "INSERT INTO payment_intent_admissions (intent_key, approval_id, payload_hash, amount,"
    " currency, requester_type, requester_issuer, requester_subject,"
    " requester_principal_type, admitted_at)"
    " SELECT :key, approval_id, payload_hash, :amount, 'KES', :type, :issuer, :subject,"
    " :principal, clock_timestamp() FROM approval_requests WHERE approval_id = :approval"
)


def test_admissions_are_append_only_and_bound_to_a_pending_matching_request(
    service: PaymentAdmissionService,
    session_factory: sessionmaker[Session],
    engine: Engine,
) -> None:
    result = service.admit(_request(), requester=MCP_AGENT)
    key = {"key": result.intent_key}
    for statement in (
        "UPDATE payment_intent_admissions SET amount = 1 WHERE intent_key = :key",
        "DELETE FROM payment_intent_admissions WHERE intent_key = :key",
    ):
        _expect_sqlstate(engine, RESTRICT_VIOLATION, statement, **key)
    _expect_sqlstate(engine, RESTRICT_VIOLATION, "TRUNCATE payment_intent_admissions")

    # A pending request created outside admission, to attach direct-SQL rows to.
    request = _request()
    store = DurableApprovalStore.from_settings(_settings(), session_factory)
    record = store.create_approval_request(
        action="initiate_stk_push",
        payload={
            "phone_number": request.phone_number,
            "amount": request.amount,
            "account_reference": request.account_reference,
            "description": request.description,
            "idempotency_key": request.idempotency_key,
        },
        reason="direct",
        request_origin="mcp_agent",
    )
    base = {
        "key": request.idempotency_key,
        "amount": request.amount,
        "type": "mcp_agent",
        "issuer": None,
        "subject": None,
        "principal": None,
        "approval": record.approval.approval_id,
    }
    _expect_sqlstate(engine, RESTRICT_VIOLATION, INSERT_ADMISSION, **{**base, "key": "idem-other"})
    _expect_sqlstate(engine, RESTRICT_VIOLATION, INSERT_ADMISSION, **{**base, "amount": 1})
    for bad in (
        {"subject": "agent-pretending"},
        {"type": "operator"},
        {"type": "operator", "issuer": VERIFIED_TEST_ISSUER, "subject": "s"},
        {"type": "operator", "issuer": VERIFIED_TEST_ISSUER, "subject": "s", "principal": "x"},
        {"type": "service"},
    ):
        _expect_sqlstate(engine, CHECK_VIOLATION, INSERT_ADMISSION, **{**base, **bad})
    # A second link for an already-admitted intent or request is refused by its keys.
    _expect_sqlstate(
        engine,
        "23505",
        INSERT_ADMISSION,
        **{**base, "key": result.intent_key, "approval": result.approval_id},
    )

    # Once decided, a request can no longer be admitted.
    decide_owned_or_historically(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED),
        record.approval.approval_id,
        verified_human("decider"),
        "reject",
    )
    _expect_sqlstate(engine, RESTRICT_VIOLATION, INSERT_ADMISSION, **base)


# --- Boundaries -------------------------------------------------------------------------


# MVP activation E2 wires admission into the container (PostgreSQL only) and exactly one
# authenticated operator route. Nothing else (MCP, legacy, scripts) may reach it.
ADMISSION_WIRING = frozenset(
    {
        "app/payments/payment_admission.py",
        "app/bootstrap/container.py",
        "app/operator/payment_admission_routes.py",
        "app/main.py",
    }
)


def test_admission_is_wired_only_to_the_operator_route_and_the_gate_is_unchanged() -> None:
    container = AppContainer.mock()
    # Memory storage: no durable store, so no admission service (fail closed).
    assert container.payment_admission is None
    assert not any(isinstance(value, PaymentAdmissionService) for value in vars(container).values())
    assert "admit" not in " ".join(CURRENT_MCP_TOOLS)
    issues = collect_config_issues(Settings(app_env="production"))
    assert APPROVAL_PERSISTENCE_ISSUE in {issue.setting for issue in issues}
    for root in ("app", "scripts"):
        for path in (REPOSITORY_ROOT / root).rglob("*.py"):
            relative = path.relative_to(REPOSITORY_ROOT).as_posix()
            if relative in ADMISSION_WIRING:
                continue
            source = path.read_text(encoding="utf-8")
            assert "PaymentAdmissionService" not in source, relative
            assert "payment_admission" not in source, relative
    main_source = (REPOSITORY_ROOT / "app/main.py").read_text(encoding="utf-8")
    assert "PaymentAdmissionService" not in main_source
    assert main_source.count("include_router(payment_admission_router)") == 1

    source = (REPOSITORY_ROOT / "app/payments/payment_admission.py").read_text(encoding="utf-8")
    for forbidden in (
        "app.daraja",
        "app.services",
        "app.mcp",
        "payment_submission",
        "execution_claims",
        "execution_evidence",
        "PaymentExecutionPreparationService",
        "providers",
    ):
        assert forbidden not in source, forbidden


# --- Correlation ID (E3.3b) ---------------------------------------------------------------
# approval_requests.correlation_id is String(128). A caller-supplied correlation ID is
# validated as storable text before any session opens; it is never truncated or trimmed.

MAX_CORRELATION_ID = 128


@pytest.mark.parametrize(
    "correlation_id",
    [
        f"corr-marker{NUL}tail",
        f"corr-marker{HIGH_SURROGATE}tail",
        f"corr-marker{LOW_SURROGATE}tail",
        "corr-marker" + "c" * MAX_CORRELATION_ID,
        "",
        "   ",
        12345,
        b"corr-marker",
        ["corr-marker"],
    ],
    ids=[
        "nul",
        "high-surrogate",
        "low-surrogate",
        "over-128",
        "empty",
        "whitespace",
        "integer",
        "bytes",
        "list",
    ],
)
def test_malformed_correlation_id_is_refused_before_storage(
    service: PaymentAdmissionService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    correlation_id: Any,
) -> None:
    request = _request()
    before = _row_counts(engine)
    with monkeypatch.context() as patched:
        patched.setattr(service, "_session_factory", _no_session)
        result = service.admit(request, requester=MCP_AGENT, correlation_id=correlation_id)

    _refused(result, "invalid_request")
    shown = repr(result)
    assert "corr-marker" not in shown and "Error" not in shown
    assert _row_counts(engine) == before


@pytest.mark.parametrize(
    "correlation_id",
    [None, "c" * MAX_CORRELATION_ID, "3f2b7c1e-5a4d-4e8f-9b0a-1c2d3e4f5a6b", " padded "],
    ids=["absent", "exactly-128", "uuid", "untrimmed-kept-as-is"],
)
def test_valid_correlation_ids_are_stored_exactly(
    service: PaymentAdmissionService, engine: Engine, correlation_id: str | None
) -> None:
    result = service.admit(_request(), requester=MCP_AGENT, correlation_id=correlation_id)

    assert result.status == "approval_required"
    with engine.connect() as connection:
        stored = connection.execute(
            text("SELECT correlation_id FROM approval_requests WHERE approval_id = :id"),
            {"id": result.approval_id},
        ).scalar_one()
    assert stored == correlation_id


def test_correlation_id_limit_matches_the_persisted_column(engine: Engine) -> None:
    lengths = {
        column["name"]: getattr(column["type"], "length", None)
        for column in inspect(engine).get_columns("approval_requests")
    }
    assert lengths["correlation_id"] == payment_admission.MAX_CORRELATION_ID_LENGTH
    assert MAX_CORRELATION_ID == 128


# --- Requester-scoped intent keys (E3.3b) -------------------------------------------------
# A client idempotency key is scoped to the requester that supplied it: the stored intent
# key is derived from the requester scope and the client key, so the existing primary key
# keeps database-backed uniqueness per (requester, key) and unrelated requesters can never
# occupy, replay or conflict with each other's intents.


def _decisions(session_factory: sessionmaker[Session]) -> DurableApprovalDecisionService:
    return DurableApprovalDecisionService(
        PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
    )


def test_same_requester_same_key_same_payload_resolves_to_one_approval(
    service: PaymentAdmissionService, engine: Engine
) -> None:
    request = _request()

    first = service.admit(request, requester=verified_human("alice"))
    again = service.admit(request, requester=verified_human("alice"))

    assert first.status == "approval_required"
    assert (again.status, again.approval_id, again.intent_key) == (
        "existing_approval",
        first.approval_id,
        first.intent_key,
    )
    assert len(_approvals_for(engine, first.intent_key)) == 1


def test_same_requester_same_key_different_payload_conflicts(
    service: PaymentAdmissionService, engine: Engine
) -> None:
    alice = verified_human("alice")
    request = _request()
    first = service.admit(request, requester=alice)
    before = _row_counts(engine)

    conflicting = _request(idempotency_key=request.idempotency_key, amount=4_501)
    _refused(service.admit(conflicting, requester=alice), "intent_conflict")
    assert _row_counts(engine) == before
    assert len(_approvals_for(engine, first.intent_key)) == 1


def _service_trusting_other_issuer(service: PaymentAdmissionService) -> PaymentAdmissionService:
    return PaymentAdmissionService(
        service._session_factory,  # noqa: SLF001
        approval_store=service._store,  # noqa: SLF001
        policy=PaymentPolicy(max_stk_amount=MAX_STK_AMOUNT),
        trusted_requester_issuers=frozenset({VERIFIED_TEST_ISSUER, OTHER_ISSUER}),
        payment_provider=DarajaPaymentProvider(ScopedDaraja()),
    )


@pytest.mark.parametrize("same_payload", [True, False], ids=["same-payload", "other-payload"])
def test_unrelated_requesters_cannot_claim_each_others_key(
    service: PaymentAdmissionService, same_payload: bool
) -> None:
    key = f"shared-key-{uuid4()}"
    alice_request = _request(idempotency_key=key)
    bob_request = _request(idempotency_key=key, amount=4_500 if same_payload else 7_000)

    alice = service.admit(alice_request, requester=verified_human("alice"))
    bob = service.admit(bob_request, requester=verified_human("bob"))
    other_issuer_alice = _service_trusting_other_issuer(service).admit(
        alice_request, requester=verified_human("alice", issuer=OTHER_ISSUER)
    )
    app = service.admit(alice_request, requester=application_principal("svc-alice"))
    agent = service.admit(alice_request, requester=MCP_AGENT)

    results = [alice, bob, other_issuer_alice, app, agent]
    assert [result.status for result in results] == ["approval_required"] * 5
    assert len({result.approval_id for result in results}) == 5
    assert len({result.intent_key for result in results}) == 5
    assert key not in {result.intent_key for result in results}


def test_derived_keys_are_also_requester_scoped(service: PaymentAdmissionService) -> None:
    request = _request(idempotency_key=None)

    alice = service.admit(request, requester=verified_human("alice"))
    alice_again = service.admit(request, requester=verified_human("alice"))
    bob = service.admit(request, requester=verified_human("bob"))

    assert (alice.status, alice_again.status, bob.status) == (
        "approval_required",
        "existing_approval",
        "approval_required",
    )
    assert alice_again.approval_id == alice.approval_id
    assert bob.approval_id != alice.approval_id


def test_scoped_intent_key_is_deterministic_and_bounded() -> None:
    alice = verified_human("alice")
    key = payment_admission.scoped_intent_key(alice, "k-1")

    assert key == payment_admission.scoped_intent_key(verified_human("alice"), "k-1")
    assert key != payment_admission.scoped_intent_key(verified_human("bob"), "k-1")
    assert key != payment_admission.scoped_intent_key(alice, "k-2")
    assert key != payment_admission.scoped_intent_key(MCP_AGENT, "k-1")
    assert len(key) <= 128 and key == key.strip() and "k-1" not in key


@pytest.mark.parametrize(
    "client_key",
    ["", "   ", " padded", "padded ", "k" * 129, f"k{NUL}k", f"k{HIGH_SURROGATE}k"],
    ids=["empty", "whitespace", "leading-space", "trailing-space", "over-128", "nul", "surr"],
)
def test_malformed_client_keys_are_refused_before_storage(
    service: PaymentAdmissionService,
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    client_key: str,
) -> None:
    before = _row_counts(engine)
    with monkeypatch.context() as patched:
        patched.setattr(service, "_session_factory", _no_session)
        result = service.admit(_request(idempotency_key=client_key), requester=MCP_AGENT)

    _refused(result, "invalid_request")
    assert _row_counts(engine) == before


# --- Terminal approval replay (E3.3b) -----------------------------------------------------


def _force_deadline_passed(engine: Engine, approval_id: str) -> None:
    """Moves a pending approval's deadline into the past (test-only trigger bypass)."""

    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE approval_requests DISABLE TRIGGER trg_approval_requests_guard")
        )
        try:
            connection.execute(
                text(
                    "UPDATE approval_requests SET"
                    " created_at = clock_timestamp() - make_interval(hours => 2),"
                    " expires_at = clock_timestamp() - make_interval(hours => 1)"
                    " WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
        finally:
            connection.execute(
                text("ALTER TABLE approval_requests ENABLE TRIGGER trg_approval_requests_guard")
            )


def _assert_closed(result: AdmissionResult, approval_id: str, approval_status: str) -> None:
    assert result.status == "approval_closed", result
    assert result.admitted is False and result.created is False
    assert (result.approval_id, result.approval_status) == (approval_id, approval_status)
    _never_executable(result)


def test_rejected_approval_replay_is_reported_as_closed(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    request = _request()
    first = service.admit(request, requester=application_principal())
    assert first.approval_id is not None
    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        first.approval_id,
        verified_human("reviewer"),
        "reject",
    )
    before = _row_counts(engine)

    replay = service.admit(request, requester=application_principal())

    _assert_closed(replay, first.approval_id, "rejected")
    assert _row_counts(engine) == before
    assert _approvals_for(engine, first.intent_key)[0]["status"] == "rejected"


@pytest.mark.parametrize("expired_by_job", [True, False], ids=["expired", "deadline-passed"])
def test_expired_approval_replay_is_never_presented_as_pending(
    service: PaymentAdmissionService,
    session_factory: sessionmaker[Session],
    engine: Engine,
    expired_by_job: bool,
) -> None:
    request = _request()
    first = service.admit(request, requester=MCP_AGENT)
    assert first.approval_id is not None
    _force_deadline_passed(engine, first.approval_id)
    if expired_by_job:
        repository = PostgresApprovalRepository(session_factory, trusted_reviewer_issuers=TRUSTED)
        assert repository.expire_request(first.approval_id).expired is True
    before = _row_counts(engine)

    replay = service.admit(request, requester=MCP_AGENT)

    _assert_closed(replay, first.approval_id, "expired")
    assert _row_counts(engine) == before
    # Replay never reopens, replaces or mutates the closed approval.
    stored = _approvals_for(engine, first.intent_key)
    assert [row["approval_id"] for row in stored] == [first.approval_id]
    assert stored[0]["status"] == ("expired" if expired_by_job else "pending")


def test_closed_intent_with_a_different_payload_still_conflicts(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session]
) -> None:
    request = _request()
    first = service.admit(request, requester=MCP_AGENT)
    assert first.approval_id is not None
    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        first.approval_id,
        verified_human("reviewer"),
        "reject",
    )

    changed = _request(idempotency_key=request.idempotency_key, amount=4_501)
    _refused(service.admit(changed, requester=MCP_AGENT), "intent_conflict")


def test_a_new_attempt_after_a_closed_approval_needs_a_new_intent_key(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session]
) -> None:
    first = service.admit(_request(), requester=MCP_AGENT)
    assert first.approval_id is not None
    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        first.approval_id,
        verified_human("reviewer"),
        "reject",
    )

    retry = service.admit(_request(idempotency_key=f"idem-e33-{uuid4()}"), requester=MCP_AGENT)
    assert retry.status == "approval_required"
    assert retry.approval_id != first.approval_id


def test_approved_approval_replay_is_existing_and_still_not_executable(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    request = _request()
    first = service.admit(request, requester=application_principal())
    assert first.approval_id is not None
    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        first.approval_id,
        verified_human("reviewer"),
        "approve",
    )

    replay = service.admit(request, requester=application_principal())

    assert (replay.status, replay.approval_status) == ("existing_approval", "approved")
    _never_executable(replay)
    # One decision exists; no claim, attempt, preparation or dispatch row does.
    assert _execution_rows(engine, first.approval_id)[:-1] == [0] * len(EXECUTION_TABLES)


# --- Requester-approver separation (E3.3b) ------------------------------------------------
# A verified requester can never count as a human approver of their own payment: the
# durable decision path refuses the approval, and E3.1 preparation re-checks the persisted
# decisions against the persisted requester, so the rule holds across processes and
# restarts. A payment whose requester is not verified (MCP_AGENT, or an approval with no
# admission record) never becomes preparable: separation cannot be established for it.


def _preparations(session_factory: sessionmaker[Session]) -> PaymentExecutionPreparationService:
    return PaymentExecutionPreparationService(
        session_factory, worker_id="separation-worker", trusted_reviewer_issuers=TRUSTED
    )


def _status_of(engine: Engine, approval_id: str) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text("SELECT status FROM approval_requests WHERE approval_id = :id"),
                {"id": approval_id},
            ).scalar_one()
        )


@pytest.mark.parametrize(
    ("requester", "self_reviewer"),
    [
        (verified_human("alice"), verified_human("alice")),
        # Same verified (issuer, subject): the same principal, whatever its token type.
        (application_principal("svc-1"), verified_human("svc-1")),
    ],
    ids=["human-requester", "application-requester"],
)
def test_requester_cannot_approve_their_own_payment(
    service: PaymentAdmissionService,
    session_factory: sessionmaker[Session],
    engine: Engine,
    requester: OperatorIdentity,
    self_reviewer: OperatorIdentity,
) -> None:
    result = service.admit(_request(), requester=requester)
    assert result.approval_id is not None

    with pytest.raises(RequesterSelfApprovalError):
        decide_owned_or_historically(
            _decisions(session_factory)._repository, result.approval_id, self_reviewer, "approve"
        )

    assert _execution_rows(engine, result.approval_id) == [0] * (len(EXECUTION_TABLES) + 1)
    assert _status_of(engine, result.approval_id) == "pending"


def test_self_approval_is_refused_by_a_fresh_process(
    service: PaymentAdmissionService, postgres_url: str, engine: Engine
) -> None:
    result = service.admit(_request(), requester=verified_human("alice"))
    assert result.approval_id is not None

    fresh_engine = create_engine(postgres_url)
    try:
        fresh = DurableApprovalDecisionService(
            PostgresApprovalRepository(
                sessionmaker(bind=fresh_engine, expire_on_commit=False),
                trusted_reviewer_issuers=TRUSTED,
            )
        )
        with pytest.raises(RequesterSelfApprovalError):
            fresh.approve(result.approval_id, reviewer=verified_human("alice"))
    finally:
        fresh_engine.dispose()
    assert _status_of(engine, result.approval_id) == "pending"


def test_requester_may_still_withdraw_their_own_request_by_rejecting(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    # A rejection authorizes nothing, so it is not a separation-of-duties concern.
    result = service.admit(_request(), requester=verified_human("alice"))
    assert result.approval_id is not None

    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        result.approval_id,
        verified_human("alice"),
        "reject",
    )
    assert _status_of(engine, result.approval_id) == "rejected"


def test_self_approval_never_counts_towards_a_two_reviewer_quorum(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    request = _request(amount=HIGH_RISK_THRESHOLD + 1)
    result = service.admit(request, requester=verified_human("alice"))
    assert result.approval_id is not None
    decisions = _decisions(session_factory)

    decisions.approve(result.approval_id, reviewer=verified_human("bob"))
    with pytest.raises(RequesterSelfApprovalError):
        decisions.approve(result.approval_id, reviewer=verified_human("alice"))
    assert _status_of(engine, result.approval_id) == "pending"

    decisions.approve(result.approval_id, reviewer=verified_human("carol"))
    assert _status_of(engine, result.approval_id) == "approved"
    intent = service.intent_for(result.intent_key)
    assert intent is not None
    assert _preparations(session_factory).prepare(result.approval_id, intent=intent).ready


def test_independent_human_approval_of_a_verified_request_is_preparable(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], no_provider: list[str]
) -> None:
    result = service.admit(_request(), requester=application_principal())
    assert result.approval_id is not None
    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        result.approval_id,
        verified_human("bob"),
        "approve",
    )
    intent = service.intent_for(result.intent_key)
    assert intent is not None

    prepared = _preparations(session_factory).prepare(result.approval_id, intent=intent)

    assert prepared.status == "ready"
    # Preparation reserves the execution right only; nothing is submitted.
    assert no_provider == []


def test_preparation_refuses_a_self_approval_recorded_before_the_rule(
    service: PaymentAdmissionService,
    session_factory: sessionmaker[Session],
    engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = service.admit(_request(), requester=verified_human("alice"))
    assert result.approval_id is not None
    # Simulates a self-approval persisted without the decision-time check (for example
    # by an older release): preparation must still refuse it from persisted data.
    with monkeypatch.context() as patched:
        patched.setattr(postgres_repository, "_is_payment_requester", lambda *_a: False)
        decide_owned_or_historically(
            _decisions(session_factory)._repository,
            result.approval_id,
            verified_human("alice"),
            "approve",
        )
    assert _status_of(engine, result.approval_id) == "approved"
    intent = service.intent_for(result.intent_key)
    assert intent is not None

    prepared = _preparations(session_factory).prepare(result.approval_id, intent=intent)

    assert (prepared.status, prepared.ready) == ("requester_self_approval", False)
    assert _execution_rows(engine, result.approval_id)[:-1] == [0] * len(EXECUTION_TABLES)


def test_mcp_admitted_payment_is_never_preparable(
    service: PaymentAdmissionService, session_factory: sessionmaker[Session], engine: Engine
) -> None:
    result = service.admit(_request(), requester=MCP_AGENT)
    assert result.approval_id is not None
    # Issue #48: an MCP-agent request has no owner, so no reviewer may decide it today.
    with pytest.raises(ApprovalRequestNotFoundError):
        _decisions(session_factory).approve(result.approval_id, reviewer=verified_human("bob"))
    # Approved as it could have been before #48: preparation still refuses it on its own.
    decide_owned_or_historically(
        _decisions(session_factory)._repository,
        result.approval_id,
        verified_human("bob"),
        "approve",
    )
    intent = service.intent_for(result.intent_key)
    assert intent is not None

    prepared = _preparations(session_factory).prepare(result.approval_id, intent=intent)

    assert (prepared.status, prepared.ready) == ("requester_unverified", False)
    assert _execution_rows(engine, result.approval_id)[:-1] == [0] * len(EXECUTION_TABLES)


def test_approval_without_an_admission_record_is_never_preparable(
    session_factory: sessionmaker[Session], engine: Engine
) -> None:
    store = DurableApprovalStore.from_settings(_settings(), session_factory)
    intent = PaymentIntent(
        intent_key=f"direct-{uuid4()}",
        phone_number="254700000033",
        amount=4_500,
        account_reference="INV-E33",
        description="Supplier settlement",
        account_scope=TEST_ACCOUNT_SCOPE,
    )
    approval_id = store.create_approval_request(
        action="initiate_stk_push",
        payload=intent.canonical_payload(),
        reason="Direct durable approval without admission",
        request_origin="operator:human",
    ).approval.approval_id
    decide_owned_or_historically(
        _decisions(session_factory)._repository, approval_id, verified_human("bob"), "approve"
    )

    prepared = _preparations(session_factory).prepare(approval_id, intent=intent)

    assert (prepared.status, prepared.ready) == ("requester_unverified", False)
    assert _execution_rows(engine, approval_id)[:-1] == [0] * len(EXECUTION_TABLES)


def test_durable_decision_route_reports_self_approval_distinctly() -> None:
    from app.approvals.durable_routes import _rejection_code

    assert _rejection_code(RequesterSelfApprovalError("x")) == "requester_self_approval"


# --- STK Push phone number contract (MVP activation E2) ------------------------------------
# Direct callers go through the same validation as the operator route: only the canonical
# 2547XXXXXXXX / 2541XXXXXXXX form is admitted, and nothing is ever converted.

MALFORMED_PHONES = (
    "0712345678",
    "+254712345678",
    "712345678",
    "25470000003",
    "2547000000333",
    "254800000033",
    "254 700 000 033",
    "２５４７００００００３３",
)


@pytest.mark.parametrize("phone", MALFORMED_PHONES, ids=repr)
@pytest.mark.parametrize("keyed", [True, False], ids=["client-key", "derived-key"])
def test_direct_callers_cannot_admit_a_malformed_phone(
    service: PaymentAdmissionService, engine: Engine, phone: str, keyed: bool
) -> None:
    before = _row_counts(engine)
    request = _request(phone_number=phone)
    if not keyed:
        request = replace(request, idempotency_key=None)

    for requester in (MCP_AGENT, verified_human("phone-requester")):
        result = service.admit(request, requester=requester)

        _refused(result, "invalid_request")
        assert phone not in repr(result)
    assert _row_counts(engine) == before


def test_a_national_form_is_never_converted_into_an_existing_destination(
    service: PaymentAdmissionService,
) -> None:
    key = f"idem-e33-phone-{uuid4()}"
    canonical = service.admit(_request(idempotency_key=key), requester=MCP_AGENT)
    assert canonical.status == "approval_required"

    national = service.admit(
        _request(idempotency_key=key, phone_number="0700000033"), requester=MCP_AGENT
    )

    # Not a replay of the canonical admission and not a conflict: simply invalid.
    _refused(national, "invalid_request")


def test_a_different_canonical_phone_under_the_same_key_is_a_conflict(
    service: PaymentAdmissionService,
) -> None:
    key = f"idem-e33-phone-{uuid4()}"
    first = service.admit(_request(idempotency_key=key), requester=MCP_AGENT)
    replay = service.admit(_request(idempotency_key=key), requester=MCP_AGENT)
    other = service.admit(
        _request(idempotency_key=key, phone_number="254110000033"), requester=MCP_AGENT
    )

    assert first.status == "approval_required"
    assert replay.status == "existing_approval" and replay.approval_id == first.approval_id
    _refused(other, "intent_conflict")


def test_concurrent_admissions_with_malformed_phones_admit_only_the_canonical_one(
    make_service: Callable[..., PaymentAdmissionService], engine: Engine
) -> None:
    key = f"idem-e33-phone-race-{uuid4()}"
    phones = ["254700000033", "0700000033", "+254700000033", "254 700 000 033"]
    requests = [_request(idempotency_key=key, phone_number=phone) for phone in phones]
    services = [make_service() for _ in phones]

    results = _race(services, requests)

    assert results[0].status == "approval_required"
    for loser in results[1:]:
        _refused(loser, "invalid_request")
    approvals = _approvals_for(engine, _key(requests[0]))
    assert [row["approval_id"] for row in approvals] == [results[0].approval_id]
