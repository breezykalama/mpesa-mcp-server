"""Issue #45: the Daraja Transaction Status boundary is default-deny.

No reference this repository can hold is an eligible Transaction Status ``TransactionID``
today (see ``docs/transaction-status-contract.md``; the requirement is UNVERIFIED and no
authenticated result intake exists). So both Daraja clients refuse every reference before
any OAuth or HTTP request, whatever its kind, its marker or what a caller claims about it:

* ``unsupported_reference`` for a reference proven to be a CheckoutRequestID;
* ``unverified_reference`` for anything else (unknown kind, a receipt-shaped string, a
  receipt from an unsigned callback, a value whose type was lost).

Both mean the same thing: no provider inquiry was sent and the payment outcome is
unknown. Neither is a payment failure, a completion or a settlement, and neither
authorizes any resubmission. Every provider here is a fake transport.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import pathlib
import re
import typing

import pytest
from app.audit.logger import InMemoryAuditLogger
from app.bootstrap.container import AppContainer
from app.callbacks.handlers import StkCallbackHandler
from app.callbacks.routes import get_app_container
from app.config import Settings
from app.daraja.client import MockDarajaClient
from app.main import app
from app.mcp.tools import (
    check_payment_status_tool,
    check_transaction_status_tool,
    run_reconciliation_tool,
)
from app.observability.metrics import InMemoryMetricsRecorder
from app.operator.routes import get_reconciliation_service
from app.payments import references
from app.payments.providers import AirtelMoneyMockProvider, DarajaPaymentProvider
from app.payments.references import CheckoutRequestReference
from app.reconciliation.service import ReconciliationService
from app.safety.policy import PaymentPolicy
from app.services.transaction_service import TransactionService
from app.storage.repositories import InMemoryTransactionRepository
from fastapi.testclient import TestClient
from tests.unit.test_transaction_status_reference_containment import (
    CHECKOUT,
    STK_PUSH_PATH,
    STK_QUERY_PATH,
    _client,
    _Recorder,
    _repository,
    _settings,
)

UNSUPPORTED = "unsupported_reference"
UNVERIFIED = "unverified_reference"
REFUSED = {UNSUPPORTED, UNVERIFIED}
OUTCOMES = {"completed", "failed", "settled", "query_accepted"}
ARBITRARY_CHECKOUT = "ws_CO_02122026999999999999"
RECEIPT_SHAPED = "LKXXXX1234"
OWNERLESS = "anything-at-all"
CALLBACK_RECEIPT = "SEQ7HY61AB"
# Fields whose presence would imply the refused value is an authenticated provider identity.
PROVIDER_IDENTITY_FIELDS = ("provider_transaction_id", "provider_reference")


def _service(
    repository: InMemoryTransactionRepository | None = None,
    *,
    mock: bool = False,
) -> tuple[TransactionService, _Recorder, InMemoryAuditLogger]:
    client, recorder = _client()
    audit_logger = InMemoryAuditLogger()
    service = TransactionService(
        policy=PaymentPolicy(max_stk_amount=10_000),
        payment_provider=DarajaPaymentProvider(MockDarajaClient() if mock else client),
        transaction_repository=repository or InMemoryTransactionRepository(),
        audit_logger=audit_logger,
        metrics_recorder=InMemoryMetricsRecorder(),
    )
    return service, recorder, audit_logger


def _assert_nothing_sent(recorder: _Recorder) -> None:
    # No OAuth token, no Transaction Status request, no STK Push, no substitute query.
    assert recorder.paths == []


def _assert_unknown_outcome(response: typing.Any) -> None:
    assert response.status in REFUSED
    assert response.status not in OUTCOMES
    assert response.allowed is True  # the policy allowed the check; the adapter declined
    assert "was not sent" in response.reason
    assert "payment outcome is unknown" in response.reason
    for field in PROVIDER_IDENTITY_FIELDS:
        assert field not in response.data


# --- 1-4, 8: every reference kind reachable through check_payment_status is refused ------


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        (ARBITRARY_CHECKOUT, UNVERIFIED),  # a CheckoutRequestID with no local owner
        (RECEIPT_SHAPED, UNVERIFIED),  # receipt-shaped plain string
        (OWNERLESS, UNVERIFIED),  # unknown kind, no owner
    ],
)
def test_check_payment_status_refuses_unproven_references(reference: str, expected: str) -> None:
    service, recorder, _ = _service()

    response = check_payment_status_tool({"provider_transaction_id": reference}, service)

    _assert_nothing_sent(recorder)
    _assert_unknown_outcome(response)
    assert response.status == expected
    assert response.data["reference_kind"] == "unknown"
    assert response.data["reference_provenance"] == "caller_supplied"
    assert response.data["reference_verification"] == "unverified"
    # An unknown-kind value is not relabelled as a CheckoutRequestID either.
    assert "checkout_request_id" not in response.data


def test_check_payment_status_refuses_a_legacy_checkout_request_id() -> None:
    service, recorder, _ = _service(_repository())

    response = check_payment_status_tool({"provider_transaction_id": CHECKOUT}, service)

    _assert_nothing_sent(recorder)
    _assert_unknown_outcome(response)
    assert response.status == UNSUPPORTED
    assert response.data["checkout_request_id"] == CHECKOUT
    assert response.data["reference_kind"] == "checkout_request_id"
    assert response.data["reference_provenance"] == "legacy_transaction"
    assert response.data["reference_verification"] == "unverified"


def test_check_transaction_status_refuses_its_declared_checkout_request_id() -> None:
    service, recorder, _ = _service()

    response = check_transaction_status_tool({"checkout_request_id": ARBITRARY_CHECKOUT}, service)

    _assert_nothing_sent(recorder)
    _assert_unknown_outcome(response)
    assert response.status == UNSUPPORTED
    assert response.data["reference_provenance"] == "declared_checkout_request_id"


# --- 5: a receipt taken from an unsigned callback ----------------------------------------


def test_receipt_from_an_unauthenticated_callback_is_refused() -> None:
    repository = _repository(provider_transaction_id=None)
    handler = StkCallbackHandler(
        transaction_repository=repository,
        audit_logger=InMemoryAuditLogger(),
        metrics_recorder=InMemoryMetricsRecorder(),
    )
    handler.process(
        {
            "Body": {
                "stkCallback": {
                    "CheckoutRequestID": CHECKOUT,
                    "ResultCode": 0,
                    "ResultDesc": "The service request is processed successfully.",
                    "CallbackMetadata": {
                        "Item": [
                            {"Name": "Amount", "Value": 1_000},
                            {"Name": "MpesaReceiptNumber", "Value": CALLBACK_RECEIPT},
                            {"Name": "PhoneNumber", "Value": 254700000000},
                        ]
                    },
                }
            }
        }
    )
    stored = repository.find_by_checkout_request_id(CHECKOUT)
    assert stored is not None and stored.mpesa_receipt_number == CALLBACK_RECEIPT
    before = repository.list_transactions()
    service, recorder, _ = _service(repository)

    response = check_payment_status_tool({"provider_transaction_id": CALLBACK_RECEIPT}, service)

    _assert_nothing_sent(recorder)
    _assert_unknown_outcome(response)
    assert response.status == UNVERIFIED
    assert repository.list_transactions() == before


# --- 6: a reference whose type is lost ---------------------------------------------------


@pytest.mark.parametrize(
    "lose_type",
    [
        str,
        lambda value: json.loads(json.dumps(value)),
        lambda value: f"{value}",
        lambda value: "".join(value),
    ],
    ids=["str", "json", "format", "join"],
)
@pytest.mark.parametrize("client_kind", ["real", "mock"])
def test_a_checkout_reference_whose_type_is_lost_is_still_refused(
    lose_type: typing.Callable[[str], str], client_kind: str
) -> None:
    plain = lose_type(CheckoutRequestReference(CHECKOUT))
    assert type(plain) is str
    client, recorder = _client()
    selected = client if client_kind == "real" else MockDarajaClient()

    response = selected.check_transaction_status(plain)

    _assert_nothing_sent(recorder)
    assert response.status == UNVERIFIED
    assert response.status not in OUTCOMES


# --- 7: a caller cannot manufacture an accepted reference ---------------------------------


class _ClaimsVerification(str):
    """A hostile reference claiming every property an eligible one might have."""

    kind = "mpesa_transaction_id"
    verification = "verified"
    provenance = "provider_authenticated"
    verified = True
    eligible = True


@pytest.mark.parametrize("client_kind", ["real", "mock"])
def test_a_reference_claiming_verification_is_refused(client_kind: str) -> None:
    client, recorder = _client()
    selected = client if client_kind == "real" else MockDarajaClient()

    response = selected.check_transaction_status(_ClaimsVerification(RECEIPT_SHAPED))

    _assert_nothing_sent(recorder)
    assert response.status == UNVERIFIED


def test_classification_cannot_be_constructed_or_altered_as_verified() -> None:
    assert typing.get_args(references.ReferenceVerification) == ("unverified",)
    with pytest.raises(TypeError):
        references.ReferenceClassification(  # type: ignore[call-arg]
            provider=None,
            kind="checkout_request_id",
            value=CHECKOUT,
            provenance="legacy_transaction",
            verification="verified",
        )
    classification = references.classify_status_reference(
        CHECKOUT, declared_checkout=False, legacy_provider="daraja"
    )
    with pytest.raises(ValueError):
        dataclasses.replace(classification, verification="verified")  # type: ignore[arg-type]
    with pytest.raises(dataclasses.FrozenInstanceError):
        classification.verification = "verified"  # type: ignore[misc, assignment]
    assert classification.verification == "unverified"


def test_a_classification_never_reaches_the_provider_as_a_permission() -> None:
    """Even a classification forced to 'verified' is not consulted by the clients."""

    classification = references.classify_status_reference(
        RECEIPT_SHAPED, declared_checkout=False, legacy_provider=None
    )
    object.__setattr__(classification, "verification", "verified")
    client, recorder = _client()

    response = client.check_transaction_status(classification.value)

    _assert_nothing_sent(recorder)
    assert response.status == UNVERIFIED


def test_no_public_promotion_into_a_trusted_identity_exists() -> None:
    public = {name for name in dir(references) if not name.startswith("_")}
    assert not {name for name in public if re.search(r"verif(y|ied)|trust|promot", name, re.I)} - {
        "ReferenceVerification"
    }


def test_production_code_never_reaches_the_transaction_status_transport() -> None:
    """Only the client's own definition names the private transport; no caller exists."""

    root = pathlib.Path(__file__).resolve().parents[2] / "app"
    hits = [
        (path.relative_to(root).as_posix(), line.strip())
        for path in root.rglob("*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
        if "_submit_transaction_status_request" in line
    ]
    assert hits == [
        (
            "daraja/client.py",
            "def _submit_transaction_status_request(self, transaction_id: str) -> "
            "TransactionStatusResponse:",
        )
    ]


# --- 10: mock and real clients agree -------------------------------------------------------


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        (CheckoutRequestReference(CHECKOUT), UNSUPPORTED),
        (CHECKOUT, UNVERIFIED),
        (RECEIPT_SHAPED, UNVERIFIED),
        (OWNERLESS, UNVERIFIED),
    ],
)
def test_mock_and_real_clients_refuse_identically(reference: str, expected: str) -> None:
    client, recorder = _client()

    real = client.check_transaction_status(reference)
    mock = MockDarajaClient().check_transaction_status(reference)

    _assert_nothing_sent(recorder)
    assert real.model_dump() == mock.model_dump()
    assert real.status == expected
    assert real.result_code == ""
    assert real.error_category == "validation_error"
    assert real.provider_transaction_id is None
    assert real.provider_reference is None
    assert real.raw_response is None


def test_adapter_does_not_echo_a_refused_reference_as_a_provider_identity() -> None:
    client, recorder = _client()
    provider = DarajaPaymentProvider(client)

    unverified = provider.check_transaction_status(RECEIPT_SHAPED)
    unsupported = provider.check_transaction_status(CheckoutRequestReference(CHECKOUT))

    _assert_nothing_sent(recorder)
    assert unverified.status == UNVERIFIED
    assert unverified.checkout_request_id is None
    assert unsupported.status == UNSUPPORTED
    assert unsupported.checkout_request_id == CHECKOUT
    for response in (unverified, unsupported):
        assert response.provider_transaction_id is None
        assert response.provider_reference is None


def test_mock_mode_container_refuses_check_payment_status() -> None:
    container = AppContainer.mock(settings=_settings())

    response = check_payment_status_tool(
        {"provider_transaction_id": RECEIPT_SHAPED}, container.transaction_service
    )

    _assert_unknown_outcome(response)
    assert response.status == UNVERIFIED


def test_airtel_mock_is_unchanged() -> None:
    response = AirtelMoneyMockProvider().check_transaction_status("airtel_txn_45")

    assert response.status == "query_accepted"
    assert response.provider_transaction_id == "airtel_txn_45"


# --- 11: legacy reconciliation, MCP and operator --------------------------------------------


def _reconciliation(
    repository: InMemoryTransactionRepository,
) -> tuple[ReconciliationService, _Recorder]:
    client, recorder = _client()
    return (
        ReconciliationService(
            transaction_repository=repository,
            payment_provider=DarajaPaymentProvider(client),
            stale_pending_minutes=10_000,
        ),
        recorder,
    )


def test_reconciliation_refuses_a_stored_reference_of_unknown_kind() -> None:
    repository = _repository(provider_transaction_id=RECEIPT_SHAPED)
    before = repository.list_transactions()
    service, recorder = _reconciliation(repository)

    summary = service.run_reconciliation()

    _assert_nothing_sent(recorder)
    (finding,) = summary.findings
    assert finding.finding_type == "provider_status_unknown"
    assert finding.provider_status == UNVERIFIED
    assert finding.provider_evidence == "not_queried"
    assert "payment outcome is unknown" in finding.reason
    assert finding.error_category == "validation_error"
    assert summary.provider_status_unknown == 1
    assert summary.pending_local_but_provider_failed == 0
    assert summary.pending_local_but_provider_completed == 0
    assert repository.list_transactions() == before


def test_operator_route_refuses_without_token_and_reports_not_queried_with_one() -> None:
    service, recorder = _reconciliation(_repository(provider_transaction_id=RECEIPT_SHAPED))
    database_url = "postgresql+asyncpg://mpesa:mpesa@localhost:5432/mpesa_mcp"

    secured = AppContainer.mock(
        settings=Settings(database_url=database_url, operator_auth_enabled=True)
    )
    app.dependency_overrides[get_app_container] = lambda: secured
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    try:
        refused = TestClient(app).post("/operator/reconciliation/run")
    finally:
        app.dependency_overrides.clear()
    assert refused.status_code in {401, 403}
    _assert_nothing_sent(recorder)

    open_container = AppContainer.mock(
        settings=Settings(database_url=database_url, operator_auth_enabled=False)
    )
    app.dependency_overrides[get_app_container] = lambda: open_container
    app.dependency_overrides[get_reconciliation_service] = lambda: service
    try:
        response = TestClient(app).post("/operator/reconciliation/run")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    (finding,) = response.json()["summary"]["findings"]
    assert (finding["provider_status"], finding["provider_evidence"]) == (UNVERIFIED, "not_queried")
    _assert_nothing_sent(recorder)


def test_mcp_reconciliation_reports_not_queried_for_unknown_kind() -> None:
    service, recorder = _reconciliation(_repository(provider_transaction_id=RECEIPT_SHAPED))

    response = run_reconciliation_tool({}, service)

    _assert_nothing_sent(recorder)
    summary = response.data["summary"]
    assert summary["findings"][0]["provider_evidence"] == "not_queried"
    assert summary["pending_local_but_provider_failed"] == 0


# --- 12: audit and logs ------------------------------------------------------------------


def test_audit_records_the_refusal_and_the_reference_classification(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _, audit_logger = _service(_repository())

    with caplog.at_level(logging.DEBUG):
        check_payment_status_tool({"provider_transaction_id": RECEIPT_SHAPED}, service)
        check_payment_status_tool({"provider_transaction_id": CHECKOUT}, service)

    unknown, legacy = audit_logger.events
    assert unknown.event_type == legacy.event_type == "transaction_status_checked"
    assert unknown.payload == {
        "checkout_request_id": RECEIPT_SHAPED,
        "status": UNVERIFIED,
        "local_transaction_id": None,
        "reference_kind": "unknown",
        "reference_provenance": "caller_supplied",
        "reference_verification": "unverified",
    }
    assert legacy.payload["status"] == UNSUPPORTED
    assert legacy.payload["reference_kind"] == "checkout_request_id"
    assert legacy.payload["reference_provenance"] == "legacy_transaction"
    assert legacy.payload["local_transaction_id"] is not None
    refusals = [
        record
        for record in caplog.records
        if getattr(record, "event_type", None) == "daraja_transaction_status_refused"
    ]
    assert [getattr(record, "status", None) for record in refusals] == [UNVERIFIED, UNSUPPORTED]
    assert all(RECEIPT_SHAPED not in record.getMessage() for record in refusals)


# --- 13-15: nothing is sent, and STK Push Query is neither replaced nor triggered ----------


def test_stk_push_query_is_unchanged_and_not_triggered_by_a_refusal() -> None:
    service, recorder, _ = _service(_repository())

    check_payment_status_tool({"provider_transaction_id": CHECKOUT}, service)
    check_payment_status_tool({"provider_transaction_id": RECEIPT_SHAPED}, service)
    _assert_nothing_sent(recorder)

    client, query_recorder = _client()
    client.query_stk_push_status(CHECKOUT)
    assert query_recorder.paths.count(STK_QUERY_PATH) == 1
    assert STK_PUSH_PATH not in query_recorder.paths
