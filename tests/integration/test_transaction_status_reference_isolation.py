"""Issue #45 on PostgreSQL: governed references never reach Daraja Transaction Status.

A governed dispatch's ``CheckoutRequestID`` is registered in ``payment_checkout_ownership``
but has no legacy ``transactions`` row, and its callback receipt is stored only as
unverified evidence. Neither is an eligible Transaction Status reference, and the status
tools reveal nothing about a governed payment owned by another issuer: its refusal is
indistinguishable from the refusal of a value nobody owns. Governed dispatches come from
the inactive E3.4b.2 handoff with a fake Daraja client; nothing reaches a network.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
from app.audit.logger import InMemoryAuditLogger
from app.callbacks.governed import GovernedCallbackIntake
from app.mcp.tools import check_payment_status_tool, check_transaction_status_tool
from app.observability.metrics import InMemoryMetricsRecorder
from app.payments.providers import DarajaPaymentProvider
from app.reconciliation.service import ReconciliationService
from app.safety.policy import PaymentPolicy
from app.services.transaction_service import TransactionService
from app.storage.repositories import PostgresTransactionRepository
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker
from tests.integration.test_execution_handoff import FakeDaraja
from tests.integration.test_provider_evidence import RECEIPT, _callback, _dispatched
from tests.unit.test_transaction_status_reference_containment import _client, _Recorder

UNVERIFIED = "unverified_reference"
UNSUPPORTED = "unsupported_reference"
FINANCIAL_TABLES = (
    "transactions",
    "payment_checkout_ownership",
    "payment_execution_claims",
    "payment_execution_attempts",
    "payment_execution_preparations",
    "payment_dispatch_operations",
    "payment_execution_evidence",
    "payment_intent_admissions",
    "approval_requests",
    "approval_decisions",
    "payment_recovery_cases",
    "provider_callback_intake",
    "provider_callback_correlations",
)


@pytest.fixture
def daraja() -> FakeDaraja:
    return FakeDaraja()


def _snapshot(engine: Engine) -> dict[str, list[tuple[Any, ...]]]:
    with engine.connect() as connection:
        return {
            table: sorted(
                (tuple(row) for row in connection.execute(text(f"SELECT * FROM {table}"))),  # noqa: S608
                key=repr,
            )
            for table in FINANCIAL_TABLES
        }


def _service(
    session_factory: sessionmaker[Session],
) -> tuple[TransactionService, _Recorder, InMemoryAuditLogger]:
    client, recorder = _client()
    audit_logger = InMemoryAuditLogger()
    service = TransactionService(
        policy=PaymentPolicy(max_stk_amount=10_000),
        payment_provider=DarajaPaymentProvider(client),
        transaction_repository=PostgresTransactionRepository(session_factory),
        audit_logger=audit_logger,
        metrics_recorder=InMemoryMetricsRecorder(),
    )
    return service, recorder, audit_logger


def _governed(session_factory: sessionmaker[Session], daraja: FakeDaraja) -> tuple[str, str]:
    checkout = f"ws_CO_e45_{uuid4().hex}"
    approval_id = _dispatched(session_factory, daraja, checkout=checkout)
    owner = GovernedCallbackIntake(session_factory=session_factory).registered_owner(checkout)
    assert owner is not None and owner[0] == "governed_dispatch"
    assert (
        PostgresTransactionRepository(session_factory).find_by_checkout_request_id(checkout) is None
    )
    return checkout, approval_id


def _without_value(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if key != "checkout_request_id"}


def test_governed_checkout_request_id_is_refused_without_any_request(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout, _ = _governed(session_factory, daraja)
    before = _snapshot(engine)
    service, recorder, _ = _service(session_factory)

    payment = check_payment_status_tool({"provider_transaction_id": checkout}, service)
    declared = check_transaction_status_tool({"checkout_request_id": checkout}, service)

    assert recorder.paths == []  # no OAuth, no Transaction Status, no STK Push or Query
    assert payment.status == UNVERIFIED
    assert declared.status == UNSUPPORTED
    for response in (payment, declared):
        assert response.status not in {"completed", "failed", "query_accepted"}
        assert "provider_transaction_id" not in response.data
        assert "provider_reference" not in response.data
    assert _snapshot(engine) == before


def test_governed_callback_receipt_is_refused(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout, approval_id = _governed(session_factory, daraja)
    result = GovernedCallbackIntake(session_factory=session_factory).record(
        _callback(checkout=checkout)
    )
    assert (result.status, result.approval_id) == ("recorded", approval_id)
    before = _snapshot(engine)
    service, recorder, _ = _service(session_factory)

    response = check_payment_status_tool({"provider_transaction_id": RECEIPT}, service)

    assert recorder.paths == []
    assert response.status == UNVERIFIED
    assert _snapshot(engine) == before


def test_another_issuers_governed_reference_is_indistinguishable_from_an_unknown_one(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    checkout, approval_id = _governed(session_factory, daraja)
    with engine.connect() as connection:
        dispatch = dict(
            connection.execute(
                text(
                    "SELECT operation_id, requested_by_issuer FROM payment_dispatch_operations"
                    " WHERE approval_id = :id"
                ),
                {"id": approval_id},
            )
            .mappings()
            .one()
        )
    service, recorder, audit_logger = _service(session_factory)

    owned = check_payment_status_tool({"provider_transaction_id": checkout}, service)
    unowned = check_payment_status_tool(
        {"provider_transaction_id": f"ws_CO_e45_{uuid4().hex}"}, service
    )

    assert recorder.paths == []
    assert owned.status == unowned.status == UNVERIFIED
    assert owned.reason == unowned.reason
    assert _without_value(owned.data) == _without_value(unowned.data)
    exposed = str(owned.model_dump()) + str([event.payload for event in audit_logger.events])
    for secret in (approval_id, dispatch["operation_id"], dispatch["requested_by_issuer"]):
        assert str(secret) not in exposed
    assert "local_transaction" not in owned.data


def test_reconciliation_never_queries_and_writes_nothing(
    session_factory: sessionmaker[Session], engine: Engine, daraja: FakeDaraja
) -> None:
    _governed(session_factory, daraja)
    repository = PostgresTransactionRepository(session_factory)
    repository.save_pending_transaction(
        phone_number="254700000045",
        amount=45,
        account_reference="INV-E45",
        description="Legacy",
        checkout_request_id=f"ws_CO_e45_legacy_{uuid4().hex}",
        merchant_request_id="mr-e45",
    )
    before = _snapshot(engine)
    client, recorder = _client()
    service = ReconciliationService(
        transaction_repository=repository,
        payment_provider=DarajaPaymentProvider(client),
        stale_pending_minutes=10_000,
    )

    summary = service.run_reconciliation()

    assert recorder.paths == []
    assert summary.findings
    assert {finding.provider_evidence for finding in summary.findings} == {"not_queried"}
    assert summary.pending_local_but_provider_failed == 0
    assert summary.pending_local_but_provider_completed == 0
    assert _snapshot(engine) == before
