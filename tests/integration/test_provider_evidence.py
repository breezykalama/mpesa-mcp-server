"""PostgreSQL tests for governed callback correlation and verification assessment (E3.5a).

Real dispatches are produced by the inactive E3.4b.2 handoff with a fake Daraja client.
Callbacks are controlled fixtures; STK Push Query results are recorded through the
existing E2.3a evidence API. Nothing reaches a network, and nothing is ever resent.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest
from app.daraja.client import DarajaProviderError, StkPushResponse
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments import provider_evidence
from app.payments.execution_evidence import PostgresExecutionEvidenceRepository, StkQueryEvidence
from app.payments.provider_evidence import (
    DispatchVerification,
    GovernedCallbackEvidence,
    assess_dispatch_verification,
    parse_stk_callback,
)
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.test_execution_handoff import (
    CHECKOUT_ID,
    MERCHANT_ID,
    FakeDaraja,
    _accepted,
    _approved,
    _executor,
    _handoff,
    _key,
)

RECEIPT = "SEQ7HY61AB"
CURRENT: dict[str, str] = {"checkout": CHECKOUT_ID}
"""CheckoutRequestID of the most recent test dispatch (each test gets a unique one)."""
SUCCESS_DESC = "The service request is processed successfully."


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


@pytest.fixture
def recorder(session_factory: sessionmaker[Session]) -> GovernedCallbackEvidence:
    return GovernedCallbackEvidence(session_factory)


def _dispatched(
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    *,
    behavior: Callable[[], StkPushResponse] | None = None,
    checkout: str | None = None,
) -> str:
    approval_id = _approved(session_factory)
    CURRENT["checkout"] = checkout or f"ws_CO_{uuid4().hex}"
    daraja.behavior = behavior or (lambda: _accepted(CURRENT["checkout"]))
    _handoff(session_factory, daraja).execute(
        approval_id, executor=_executor(), submission_key=_key()
    )
    daraja.behavior = _accepted
    return approval_id


def _callback(
    *,
    checkout: object = "current",
    merchant: object = MERCHANT_ID,
    code: object = 0,
    description: object = SUCCESS_DESC,
    receipt: str | None = RECEIPT,
) -> dict[str, Any]:
    if checkout == "current":
        checkout = CURRENT["checkout"]
    callback: dict[str, Any] = {"ResultCode": code, "ResultDesc": description}
    if checkout is not None:
        callback["CheckoutRequestID"] = checkout
    if merchant is not None:
        callback["MerchantRequestID"] = merchant
    if code == 0:
        items: list[dict[str, Any]] = [{"Name": "Amount", "Value": 4500}]
        if receipt is not None:
            items.append({"Name": "MpesaReceiptNumber", "Value": receipt})
        items.append({"Name": "PhoneNumber", "Value": 254700000036})
        callback["CallbackMetadata"] = {"Item": items}
    return {"Body": {"stkCallback": callback}}


def _failure(code: int = 1032) -> dict[str, Any]:
    return _callback(code=code, description="Request cancelled by user", receipt=None)


def _evidence(engine: Engine, approval_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT evidence_id, sequence, evidence_type, evidence_source,"
                    " verification_level, result_code, checkout_request_id,"
                    " merchant_request_id, provider_transaction_id, evidence_hash"
                    " FROM payment_execution_evidence WHERE approval_id = :id ORDER BY sequence"
                ),
                {"id": approval_id},
            ).mappings()
        ]


def _dispatch_state(engine: Engine, approval_id: str) -> tuple[Any, ...]:
    with engine.connect() as connection:
        return tuple(
            connection.execute(
                text(
                    "SELECT status, checkout_request_id, finished_at"
                    " FROM payment_dispatch_operations WHERE approval_id = :id"
                ),
                {"id": approval_id},
            ).one()
        )


def _query(session_factory: sessionmaker[Session], approval_id: str, code: str) -> None:
    repository = PostgresExecutionEvidenceRepository(session_factory)
    with session_factory() as session:
        attempt_id = session.execute(
            text("SELECT attempt_id FROM payment_dispatch_operations WHERE approval_id = :id"),
            {"id": approval_id},
        ).scalar_one()
    repository.record_stk_query_evidence(
        attempt_id,
        query_key=f"query-{code}",
        requested_checkout_request_id=CURRENT["checkout"],
        evidence=StkQueryEvidence(
            evidence_type="provider_response_observed",
            diagnostics={"source": "test"},
            result_code=code,
            result_description="query result",
            checkout_request_id=CURRENT["checkout"],
            merchant_request_id=MERCHANT_ID,
        ),
    )


def _never_settled(assessment: DispatchVerification) -> None:
    assert assessment.completion_established is False
    assert assessment.settlement_established is False
    assert assessment.verified is False
    assert assessment.resubmission_safe is False


# --- Parsing ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"Body": {}},
        {"Body": {"stkCallback": "x"}},
        _callback(checkout=None),
        _callback(checkout=""),
        _callback(checkout="has spaces"),
        _callback(checkout="x" * 129),
        _callback(checkout=12345),
        _callback(merchant="bad id!"),
        _callback(code="0"),
        _callback(code=None),
        _callback(code=True),
        _callback(description=None),
        _callback(description="d" * 256),
        _callback(receipt=None),  # success without a receipt
    ],
    ids=[
        "empty",
        "no-callback",
        "callback-not-object",
        "missing-checkout",
        "empty-checkout",
        "malformed-checkout",
        "oversized-checkout",
        "numeric-checkout",
        "malformed-merchant",
        "string-result-code",
        "missing-result-code",
        "boolean-result-code",
        "missing-description",
        "oversized-description",
        "success-without-receipt",
    ],
)
def test_malformed_callbacks_are_never_recorded(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    payload: dict[str, Any],
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    before = _evidence(engine, approval_id)

    assert parse_stk_callback(payload) is None
    assert recorder.record(payload).status == "invalid_payload"
    assert _evidence(engine, approval_id) == before


# --- Correlation and recording ------------------------------------------------------------------


def test_matching_callback_is_recorded_as_unverified_evidence_on_its_dispatch(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    before = assess_dispatch_verification(session_factory, approval_id)
    assert (before.category, before.reported_outcome) == ("awaiting_customer_outcome", None)

    result = recorder.record(_callback())

    assert (result.status, result.approval_id, result.created) == ("recorded", approval_id, True)
    rows = _evidence(engine, approval_id)
    callback = rows[-1]
    assert (callback["evidence_source"], callback["verification_level"]) == (
        "provider_callback",
        "unverified",
    )
    assert (callback["result_code"], callback["checkout_request_id"]) == ("0", CURRENT["checkout"])
    assert callback["provider_transaction_id"] == RECEIPT
    after = assess_dispatch_verification(session_factory, approval_id)
    assert (after.category, after.reported_outcome) == ("callback_observed_unverified", "success")
    assert after.reporting_sources == ("provider_callback",)
    _never_settled(after)


def test_unknown_checkout_is_unmatched_and_attached_to_nothing(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    before = _evidence(engine, approval_id)

    result = recorder.record(_callback(checkout="ws_CO_not_ours"))

    assert (result.status, result.approval_id, result.evidence_id) == ("unmatched", None, None)
    assert _evidence(engine, approval_id) == before


def test_identifier_repeated_for_a_second_dispatch_stays_with_its_first_owner(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    shared = f"ws_CO_{uuid4().hex}"
    first = _dispatched(session_factory, daraja, checkout=shared)
    second = _dispatched(session_factory, daraja, checkout=shared)  # provider repeats it

    # The second dispatch never takes the identifier: it is uncertain, for investigation,
    # with the provider's response kept but without the colliding identifier.
    assert _dispatch_state(engine, first)[:2] == ("acknowledged", shared)
    assert _dispatch_state(engine, second)[:2] == ("uncertain", None)
    second_evidence = _evidence(engine, second)
    assert [row["checkout_request_id"] for row in second_evidence] == [None, None]
    assert second_evidence[-1]["result_code"] == "0"

    result = recorder.record(_callback(checkout=shared))

    assert (result.status, result.approval_id) == ("recorded", first)
    assert _evidence(engine, second) == second_evidence
    assessment = assess_dispatch_verification(session_factory, second)
    assert assessment.category == "delivery_uncertain"
    assert assessment.investigation_required is True
    _never_settled(assessment)


def test_conflicting_merchant_request_id_is_recorded_and_assessed_as_conflict(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)

    result = recorder.record(_callback(merchant="other-merchant-request"))

    assert result.status == "recorded_conflicting"
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "conflicting_evidence"
    assert assessment.investigation_required is True
    _never_settled(assessment)


def test_duplicate_callback_is_idempotent(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    rows = _evidence(engine, approval_id)

    again = recorder.record(_callback())

    assert (again.status, again.created) == ("duplicate", False)
    assert again.evidence_id == rows[-1]["evidence_id"]
    assert _evidence(engine, approval_id) == rows


def test_same_callback_key_with_different_content_never_rewrites_evidence(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    rows = _evidence(engine, approval_id)

    altered = recorder.record(_callback(description="A different description"))

    assert altered.status == "conflicting_duplicate"
    after = _evidence(engine, approval_id)
    assert after[: len(rows)] == rows  # the earlier rows are unchanged
    assert [row["evidence_id"] for row in after[len(rows) :]] == [altered.evidence_id]


def test_success_and_failure_callbacks_both_stay_visible_as_a_conflict(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    assert recorder.record(_failure()).status == "recorded"

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert assessment.category == "conflicting_evidence"
    assert assessment.reported_outcome is None
    assert assessment.investigation_required is True
    assert [row["result_code"] for row in _evidence(engine, approval_id)][-2:] == ["0", "1032"]
    _never_settled(assessment)


def test_failure_callback_is_a_reported_failure_never_a_rejection_of_settlement(
    recorder: GovernedCallbackEvidence, session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_failure()).status == "recorded"

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert (assessment.category, assessment.reported_outcome) == (
        "callback_observed_unverified",
        "failure",
    )
    _never_settled(assessment)


def test_callback_after_uncertain_dispatch_without_identifier_stays_unmatched(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    def timeout() -> StkPushResponse:
        raise DarajaProviderError("timed out", error_category="timeout")

    approval_id = _dispatched(session_factory, daraja, behavior=timeout)
    before = _evidence(engine, approval_id)

    # The dispatch never learned a CheckoutRequestID, so nothing can be attached to it.
    result = recorder.record(_callback())

    assert result.status == "unmatched"
    assert _evidence(engine, approval_id) == before
    assessment = assess_dispatch_verification(session_factory, approval_id)
    assert assessment.category == "delivery_uncertain"
    assert assessment.investigation_required is True
    _never_settled(assessment)


# --- Provider query corroboration -----------------------------------------------------------


def test_query_alone_is_observed_but_not_corroborated(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    _query(session_factory, approval_id, "0")

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert (assessment.category, assessment.reported_outcome) == (
        "provider_query_observed",
        "success",
    )
    _never_settled(assessment)


def test_callback_confirmed_by_an_independent_query_is_corroborated_not_settled(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert (assessment.category, assessment.reported_outcome) == (
        "provider_outcome_corroborated",
        "success",
    )
    assert set(assessment.reporting_sources) == {"provider_callback", "provider_stk_push_query"}
    assert assessment.investigation_required is False
    _never_settled(assessment)


def test_query_contradicting_a_callback_is_a_conflict(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "1032")

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert assessment.category == "conflicting_evidence"
    assert assessment.investigation_required is True
    _never_settled(assessment)


# --- Other dispatch states ------------------------------------------------------------------------


def test_payment_without_dispatch_has_no_provider_evidence(
    session_factory: sessionmaker[Session],
) -> None:
    approval_id = _approved(session_factory)

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert (assessment.category, assessment.dispatch_status) == ("no_dispatch", None)
    _never_settled(assessment)


def test_provider_rejected_request_is_reported_as_such(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    def rejected() -> StkPushResponse:
        return StkPushResponse(
            checkout_request_id="",
            merchant_request_id=MERCHANT_ID,
            response_code="1",
            response_description="Rejected",
            raw_response={"ResponseCode": "1", "MerchantRequestID": MERCHANT_ID},
        )

    approval_id = _dispatched(session_factory, daraja, behavior=rejected)

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert (assessment.category, assessment.dispatch_status) == (
        "provider_rejected_request",
        "provider_rejected",
    )
    _never_settled(assessment)


# --- Concurrency, outages, restart and safety -----------------------------------------------------


def test_concurrent_duplicate_callbacks_record_one_observation(
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    engines = [create_engine(postgres_url, pool_size=2) for _ in range(6)]
    recorders = [
        GovernedCallbackEvidence(sessionmaker(bind=e, expire_on_commit=False)) for e in engines
    ]
    barrier = threading.Barrier(len(recorders))
    results: list[Any] = [None] * len(recorders)

    def run(index: int) -> None:
        barrier.wait()
        results[index] = recorders[index].record(_callback())

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(recorders))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for database_engine in engines:
        database_engine.dispose()

    assert sorted(result.status for result in results) == ["duplicate"] * 5 + ["recorded"]
    assert (
        sum(row["evidence_source"] == "provider_callback" for row in _evidence(engine, approval_id))
        == 1
    )


def test_storage_outage_fails_closed(daraja: FakeDaraja) -> None:
    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise OperationalError("SELECT 1", {}, Exception("database is down"))

    assert GovernedCallbackEvidence(unavailable).record(_callback()).status == (
        "storage_unavailable"
    )
    assessment = assess_dispatch_verification(unavailable, "any-approval")
    assert assessment.category == "assessment_unavailable"
    _never_settled(assessment)


def test_assessment_survives_a_restart(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    before = assess_dispatch_verification(session_factory, approval_id)

    fresh = create_engine(postgres_url)
    try:
        after = assess_dispatch_verification(
            sessionmaker(bind=fresh, expire_on_commit=False), approval_id
        )
    finally:
        fresh.dispose()

    assert after == before


def test_evidence_handling_never_resends_or_changes_the_dispatch(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    dispatch_before = _dispatch_state(engine, approval_id)
    hashes_before = [
        (row["evidence_id"], row["evidence_hash"]) for row in _evidence(engine, approval_id)
    ]

    for payload in (_callback(), _failure(), _callback(), _callback(merchant="x-other")):
        recorder.record(payload)
    _query(session_factory, approval_id, "0")
    assess_dispatch_verification(session_factory, approval_id)

    assert len(daraja.calls) == 1
    assert _dispatch_state(engine, approval_id) == dispatch_before
    hashes_after = [
        (row["evidence_id"], row["evidence_hash"]) for row in _evidence(engine, approval_id)
    ]
    assert hashes_after[: len(hashes_before)] == hashes_before  # prior evidence untouched


def test_module_is_inactive_and_imports_no_dispatch_path() -> None:
    import ast
    from pathlib import Path

    source = Path(provider_evidence.__file__ or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not any(
        name.startswith(
            (
                "app.payments.payment_submission",
                "app.payments.execution_handoff",
                "app.payments.providers",
                "app.daraja",
                "app.services",
            )
        )
        for name in imported
    ), imported
    assert called.isdisjoint({"submit", "initiate_payment", "initiate_stk_push", "query_stk_push"})


# --- PR #26 review: rejected dispatches never hide a customer outcome ----------------------------


def _rejected_with_checkout() -> StkPushResponse:
    """A request-level rejection that still carries a well-formed CheckoutRequestID."""

    return StkPushResponse(
        checkout_request_id=CURRENT["checkout"],
        merchant_request_id=MERCHANT_ID,
        response_code="1",
        response_description="Rejected",
        raw_response={
            "ResponseCode": "1",
            "CheckoutRequestID": CURRENT["checkout"],
            "MerchantRequestID": MERCHANT_ID,
        },
    )


def _rejected_dispatch(session_factory: sessionmaker[Session], daraja: FakeDaraja) -> str:
    approval_id = _dispatched(session_factory, daraja, behavior=_rejected_with_checkout)
    assert _dispatch_state_status(session_factory, approval_id) == (
        "provider_rejected",
        CURRENT["checkout"],
    )
    return approval_id


def _dispatch_state_status(
    session_factory: sessionmaker[Session], approval_id: str
) -> tuple[Any, ...]:
    with session_factory() as session:
        return tuple(
            session.execute(
                text(
                    "SELECT status, checkout_request_id FROM payment_dispatch_operations"
                    " WHERE approval_id = :id"
                ),
                {"id": approval_id},
            ).one()
        )


def _assert_conflicting(assessment: DispatchVerification) -> None:
    assert assessment.category == "conflicting_evidence"
    assert assessment.investigation_required is True
    assert assessment.conflict_reasons
    assert assessment.reported_outcome is None
    _never_settled(assessment)


def test_rejected_dispatch_without_customer_outcome_stays_rejected(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _rejected_dispatch(session_factory, daraja)

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert (assessment.category, assessment.dispatch_status) == (
        "provider_rejected_request",
        "provider_rejected",
    )
    assert assessment.reported_outcome is None
    _never_settled(assessment)


def test_rejected_dispatch_followed_by_success_callback_is_conflicting(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _rejected_dispatch(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"

    assessment = assess_dispatch_verification(session_factory, approval_id)

    _assert_conflicting(assessment)
    assert assessment.dispatch_status == "provider_rejected"
    assert "customer_outcome_contradicts_dispatch_status" in assessment.conflict_reasons


def test_rejected_dispatch_followed_by_failure_callback_is_conflicting(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _rejected_dispatch(session_factory, daraja)
    assert recorder.record(_failure()).status == "recorded"

    assessment = assess_dispatch_verification(session_factory, approval_id)

    # A rejected request has no customer prompt; any customer outcome is inconsistent.
    _assert_conflicting(assessment)
    assert "customer_outcome_contradicts_dispatch_status" in assessment.conflict_reasons


def test_rejected_dispatch_with_query_success_requires_investigation(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _rejected_dispatch(session_factory, daraja)
    _query(session_factory, approval_id, "0")

    assessment = assess_dispatch_verification(session_factory, approval_id)

    _assert_conflicting(assessment)
    assert "customer_outcome_contradicts_dispatch_status" in assessment.conflict_reasons


def test_rejected_dispatch_with_contradictory_callback_and_query_is_conflicting(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _rejected_dispatch(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "1032")

    assessment = assess_dispatch_verification(session_factory, approval_id)

    _assert_conflicting(assessment)
    assert len(assessment.conflict_reasons) >= 2


# --- PR #26 review: a conflicting replay is preserved, append-only --------------------------------


def _rows(engine: Engine, approval_id: str) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                text(
                    "SELECT evidence_id, sequence, evidence_source, observation_key,"
                    " result_code, result_description, merchant_request_id,"
                    " provider_transaction_id, evidence_hash, recorded_at"
                    " FROM payment_execution_evidence"
                    " WHERE approval_id = :id AND evidence_source = 'provider_callback'"
                    " ORDER BY sequence"
                ),
                {"id": approval_id},
            ).mappings()
        ]


def _conflict_rows(engine: Engine, approval_id: str) -> list[dict[str, Any]]:
    return [
        row
        for row in _rows(engine, approval_id)
        if row["observation_key"].startswith("provider_callback:callback_conflict:")
    ]


def test_conflicting_replay_is_persisted_without_touching_the_original(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    first = recorder.record(_callback())
    assert first.status == "recorded"
    original = _rows(engine, approval_id)
    assert len(original) == 1

    result = recorder.record(_callback(merchant="other-merchant-request"))

    assert (result.status, result.approval_id, result.created) == (
        "conflicting_duplicate",
        approval_id,
        True,
    )
    rows = _rows(engine, approval_id)
    assert rows[0] == original[0]  # the original observation is unchanged
    conflicts = _conflict_rows(engine, approval_id)
    assert len(conflicts) == 1
    assert conflicts[0]["evidence_id"] == result.evidence_id
    assert conflicts[0]["merchant_request_id"] == "other-merchant-request"
    assert conflicts[0]["sequence"] > original[0]["sequence"]
    assert conflicts[0]["observation_key"] != original[0]["observation_key"]

    assessment = assess_dispatch_verification(session_factory, approval_id)
    _assert_conflicting(assessment)
    assert "callback_replay_conflict" in assessment.conflict_reasons


def test_replay_conflict_survives_restart_and_an_agreeing_query(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")
    assert assess_dispatch_verification(session_factory, approval_id).category == (
        "provider_outcome_corroborated"
    )
    assert recorder.record(_callback(merchant="other-merchant-request")).status == (
        "conflicting_duplicate"
    )

    fresh = create_engine(postgres_url)
    try:
        after = assess_dispatch_verification(
            sessionmaker(bind=fresh, expire_on_commit=False), approval_id
        )
    finally:
        fresh.dispose()

    _assert_conflicting(after)
    assert "callback_replay_conflict" in after.conflict_reasons


def test_description_only_replay_conflict_is_still_conflicting(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")

    result = recorder.record(_callback(description="A different description."))

    assert result.status == "conflicting_duplicate"
    assert len(_conflict_rows(engine, approval_id)) == 1
    assessment = assess_dispatch_verification(session_factory, approval_id)
    _assert_conflicting(assessment)
    assert "callback_replay_conflict" in assessment.conflict_reasons


def test_identical_repeated_conflict_is_idempotent(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    first = recorder.record(_callback(merchant="other-merchant-request"))
    rows = _rows(engine, approval_id)

    again = recorder.record(_callback(merchant="other-merchant-request"))

    assert (again.status, again.created, again.evidence_id) == (
        "conflicting_duplicate",
        False,
        first.evidence_id,
    )
    assert _rows(engine, approval_id) == rows


def test_materially_different_conflicts_remain_distinguishable(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"

    one = recorder.record(_callback(merchant="other-merchant-one"))
    two = recorder.record(_callback(merchant="other-merchant-two"))
    three = recorder.record(_callback(description="Changed description."))

    assert {one.status, two.status, three.status} == {"conflicting_duplicate"}
    conflicts = _conflict_rows(engine, approval_id)
    assert len(conflicts) == 3
    assert len({row["observation_key"] for row in conflicts}) == 3
    assert {row["merchant_request_id"] for row in conflicts} == {
        "other-merchant-one",
        "other-merchant-two",
        MERCHANT_ID,
    }


def test_concurrent_identical_conflicts_record_one_conflict(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    postgres_url: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    engines = [create_engine(postgres_url, pool_size=2) for _ in range(6)]
    recorders = [
        GovernedCallbackEvidence(sessionmaker(bind=e, expire_on_commit=False)) for e in engines
    ]
    barrier = threading.Barrier(len(recorders))
    results: list[Any] = [None] * len(recorders)
    conflicting = _callback(merchant="other-merchant-request")

    def run(index: int) -> None:
        barrier.wait()
        results[index] = recorders[index].record(conflicting)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(recorders))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    for database_engine in engines:
        database_engine.dispose()

    assert {result.status for result in results} == {"conflicting_duplicate"}
    assert sorted(result.created for result in results) == [False] * 5 + [True]
    assert len({result.evidence_id for result in results}) == 1
    assert len(_conflict_rows(engine, approval_id)) == 1


def test_conflict_is_bound_only_to_its_own_attempt(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
) -> None:
    other = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    other_rows = _rows(engine, other)
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"

    result = recorder.record(_callback(merchant="other-merchant-request"))

    assert result.approval_id == approval_id
    assert len(_conflict_rows(engine, approval_id)) == 1
    assert _rows(engine, other) == other_rows
    assert assess_dispatch_verification(session_factory, other).category == (
        "callback_observed_unverified"
    )


def test_storage_failure_while_recording_a_conflict_is_refused(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    engine: Engine,
    daraja: FakeDaraja,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    real = recorder._evidence.record_provider_observation_within
    calls: list[str] = []

    def failing_conflict_write(session: Session, attempt_id: str, **kwargs: Any) -> Any:
        calls.append(kwargs["observation_key"])
        if kwargs["observation_key"].startswith("callback_conflict:"):
            raise InfrastructureUnavailableError("database is down")
        return real(session, attempt_id, **kwargs)

    monkeypatch.setattr(
        recorder._evidence, "record_provider_observation_within", failing_conflict_write
    )

    result = recorder.record(_callback(merchant="other-merchant-request"))

    assert (result.status, result.evidence_id, result.created) == (
        "storage_unavailable",
        None,
        False,
    )
    assert len(calls) == 2  # the original key conflicted, then the conflict write failed
    assert _conflict_rows(engine, approval_id) == []


def test_merchant_mismatch_cannot_be_corroborated_by_an_agreeing_query(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback(merchant="other-merchant-request")).status == (
        "recorded_conflicting"
    )
    _query(session_factory, approval_id, "0")

    assessment = assess_dispatch_verification(session_factory, approval_id)

    _assert_conflicting(assessment)
    assert assessment.category != "provider_outcome_corroborated"


# --- Issue #30: unresolved query evidence is never erased by agreeing reports -----------------


def _query_unresolved(session_factory: sessionmaker[Session], approval_id: str) -> None:
    """An inconclusive STK Push Query (timeout, still processing, unusable response)."""

    repository = PostgresExecutionEvidenceRepository(session_factory)
    with session_factory() as session:
        attempt_id = session.execute(
            text("SELECT attempt_id FROM payment_dispatch_operations WHERE approval_id = :id"),
            {"id": approval_id},
        ).scalar_one()
    repository.record_stk_query_evidence(
        attempt_id,
        query_key=f"query-unresolved-{uuid4().hex}",
        requested_checkout_request_id=CURRENT["checkout"],
        evidence=StkQueryEvidence(
            evidence_type="provider_query_unresolved", diagnostics={"transport": "timeout"}
        ),
    )


def _uncertain_report(assessment: DispatchVerification, outcome: str) -> None:
    assert assessment.category == "verification_required"
    assert assessment.reported_outcome == outcome
    assert assessment.investigation_required is True
    assert "provider_query_unresolved" in assessment.uncertainty_reasons
    assert assessment.conflict_reasons == ()
    _never_settled(assessment)


@pytest.mark.parametrize("unresolved_first", [False, True], ids=["late-unresolved", "early"])
def test_agreeing_reports_with_an_unresolved_query_are_not_corroborated(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    unresolved_first: bool,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    if unresolved_first:
        _query_unresolved(session_factory, approval_id)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")
    if not unresolved_first:
        _query_unresolved(session_factory, approval_id)

    _uncertain_report(assess_dispatch_verification(session_factory, approval_id), "success")


@pytest.mark.parametrize("report", ["callback", "query"])
def test_single_report_with_an_unresolved_query_requires_investigation(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
    report: str,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    if report == "callback":
        assert recorder.record(_failure()).status == "recorded"
        _query_unresolved(session_factory, approval_id)
        _uncertain_report(assess_dispatch_verification(session_factory, approval_id), "failure")
    else:
        _query(session_factory, approval_id, "0")
        _query_unresolved(session_factory, approval_id)
        _uncertain_report(assess_dispatch_verification(session_factory, approval_id), "success")


def test_unresolved_query_alone_requires_investigation_without_an_outcome(
    session_factory: sessionmaker[Session], daraja: FakeDaraja
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    _query_unresolved(session_factory, approval_id)

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert assessment.category == "verification_required"
    assert assessment.reported_outcome is None
    assert assessment.investigation_required is True
    assert "provider_query_unresolved" in assessment.uncertainty_reasons
    _never_settled(assessment)


def test_conflict_still_takes_precedence_over_an_unresolved_query(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "1032")
    _query_unresolved(session_factory, approval_id)

    assessment = assess_dispatch_verification(session_factory, approval_id)

    assert assessment.category == "conflicting_evidence"
    assert assessment.reported_outcome is None
    assert assessment.investigation_required is True
    _never_settled(assessment)


def test_rejected_dispatch_with_success_and_unresolved_query_stays_conflicting(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _rejected_dispatch(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query_unresolved(session_factory, approval_id)

    _assert_conflicting(assess_dispatch_verification(session_factory, approval_id))


def test_duplicate_reports_never_dilute_an_unresolved_query(
    recorder: GovernedCallbackEvidence,
    session_factory: sessionmaker[Session],
    daraja: FakeDaraja,
) -> None:
    approval_id = _dispatched(session_factory, daraja)
    assert recorder.record(_callback()).status == "recorded"
    _query(session_factory, approval_id, "0")
    _query_unresolved(session_factory, approval_id)
    first = assess_dispatch_verification(session_factory, approval_id)

    assert recorder.record(_callback()).status == "duplicate"
    _query(session_factory, approval_id, "0")  # same query key: idempotent

    assert assess_dispatch_verification(session_factory, approval_id) == first
    _uncertain_report(first, "success")
