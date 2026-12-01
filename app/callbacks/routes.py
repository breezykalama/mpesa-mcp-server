"""Callback routes."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from secrets import compare_digest
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from app.bootstrap.container import AppContainer, create_app_container
from app.callbacks.governed import GovernedCallbackIntake
from app.callbacks.handlers import CallbackProcessingResult, StkCallbackHandler
from app.callbacks.intake import IntakeReason, IntakeResult
from app.callbacks.mpesa_adapter import MpesaStkCallbackAdapter
from app.callbacks.replay import build_callback_replay_key
from app.config_validation import StartupConfigValidationError
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.provider_evidence import CallbackEvidenceResult, CallbackStatus

router = APIRouter()
logger = logging.getLogger(__name__)

_container: AppContainer | None = None
_container_rejection: StartupConfigValidationError | None = None
_container_lock = threading.Lock()


def initialized_app_container() -> AppContainer | None:
    """Return the container if it has already been built, without building it.

    ``_container`` is assigned exactly once, only after validation succeeded, so a
    non-``None`` value is proof of a validated container. Reading the reference is
    atomic; callers needing construction must use ``get_app_container``.
    """

    return _container


def get_app_container() -> AppContainer:
    """Return the application container, building it once through the safety gate.

    The container is never built at import time. ``create_app_container`` validates the
    configuration before constructing anything, so this accessor fails closed whether
    or not the ASGI lifespan ran (for example ``uvicorn --lifespan off``). A container
    only exists if validation succeeded; there is no separate "validated" flag.

    A rejection is remembered so later requests fail closed without re-validating or
    re-logging. Settings are cached for the process lifetime, so the outcome cannot
    change without a restart.
    """

    global _container, _container_rejection
    if _container is not None:
        return _container
    with _container_lock:
        if _container is None:
            if _container_rejection is not None:
                raise _container_rejection.with_traceback(None)
            try:
                _container = create_app_container()
            except StartupConfigValidationError as exc:
                _container_rejection = exc
                raise
    return _container


def get_stk_callback_handler(
    container: Annotated[AppContainer, Depends(get_app_container)],
) -> StkCallbackHandler:
    """Return the STK callback handler dependency."""

    return StkCallbackHandler(
        transaction_repository=container.transaction_repository,
        audit_logger=container.audit_logger,
        metrics_recorder=container.metrics_recorder,
    )


def validate_callback_secret(
    container: Annotated[AppContainer, Depends(get_app_container)],
    callback_secret: Annotated[str | None, Header(alias="X-Callback-Secret")] = None,
) -> None:
    """Validate an optional shared secret for callback requests."""

    expected_secret = container.settings.callback_shared_secret
    if expected_secret is None or expected_secret == "":
        logger.info(
            "Callback accepted without shared secret.",
            extra={"event_type": "callback_accepted"},
        )
        return

    if callback_secret is not None and compare_digest(callback_secret, expected_secret):
        logger.info(
            "Callback shared secret validated.",
            extra={"event_type": "callback_accepted"},
        )
        return

    reason = (
        "Missing callback shared secret."
        if callback_secret is None
        else "Invalid callback shared secret."
    )
    container.audit_logger.log_event(
        "stk_callback_rejected",
        {"reason": reason},
        actor="mpesa_callback",
    )
    logger.warning(
        "Callback rejected.",
        extra={"event_type": "callback_rejected", "status": "unauthorized"},
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid callback credentials.",
    )


@router.post("/callbacks/mpesa/stk", response_model=None)
def handle_stk_callback(
    request: Request,
    payload: dict[str, Any],
    _validated: Annotated[None, Depends(validate_callback_secret)],
    container: Annotated[AppContainer, Depends(get_app_container)],
    handler: Annotated[StkCallbackHandler, Depends(get_stk_callback_handler)],
) -> CallbackProcessingResult | JSONResponse:
    """Handle an M-Pesa STK callback."""

    source_response = reject_untrusted_callback_source_if_needed(
        payload,
        container,
        dict(request.headers),
    )
    if source_response is not None:
        return source_response

    # Ownership is decided before route replay protection so a governed redelivery or
    # contradiction reaches durable evidence instead of being discarded as a duplicate.
    routing = route_governed_callback_if_needed(payload, container)
    if routing.response is not None:
        return routing.response

    replay_response = reject_duplicate_callback_if_needed(payload, container)
    if replay_response is not None:
        return replay_response

    try:
        result = handler.process(payload)
    except InfrastructureUnavailableError as exc:
        container.audit_logger.log_event(
            "stk_callback_infrastructure_unavailable",
            {"reason": str(exc)},
            actor="mpesa_callback",
        )
        logger.exception(
            "Callback processing dependency unavailable.",
            extra={
                "event_type": "callback_infrastructure_unavailable",
                "status": "unavailable",
            },
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "infrastructure_unavailable",
                "success": False,
                "reason": str(exc),
            },
        )
    if routing.retained is not None and result.status == "unknown_transaction":
        # Unchanged legacy result; the observation is also durably retained (E3.5c).
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={**jsonable_encoder(result), **_intake_fields(routing.retained)},
        )
    return result


@dataclass(frozen=True)
class GovernedRouting:
    """``response`` ends the request; otherwise the legacy path continues.

    ``retained`` is set when the callback was durably retained before the legacy path.
    """

    response: JSONResponse | None
    retained: IntakeResult | None = None


_INTAKE_UNAVAILABLE = "unavailable"


_GOVERNED_OUTCOMES: dict[CallbackStatus, tuple[int, str, str, bool]] = {
    "recorded": (
        status.HTTP_200_OK,
        "governed_evidence_recorded",
        "Callback recorded as unverified provider evidence.",
        True,
    ),
    "recorded_conflicting": (
        status.HTTP_200_OK,
        "governed_evidence_recorded_conflicting",
        "Callback recorded as unverified, conflicting provider evidence.",
        True,
    ),
    "duplicate": (
        status.HTTP_200_OK,
        "governed_evidence_duplicate",
        "Callback was already recorded.",
        True,
    ),
    "conflicting_duplicate": (
        status.HTTP_200_OK,
        "governed_evidence_conflict_recorded",
        "Callback contradicts an earlier one; the contradiction was recorded.",
        True,
    ),
    "invalid_payload": (
        status.HTTP_400_BAD_REQUEST,
        "invalid_callback",
        "Malformed callback payload.",
        False,
    ),
    "unmatched": (
        status.HTTP_409_CONFLICT,
        "unmatched_governed_callback",
        "Callback no longer matches a governed dispatch.",
        False,
    ),
    "ambiguous": (
        status.HTTP_409_CONFLICT,
        "ambiguous_callback_owner",
        "Callback ownership is inconsistent; nothing was recorded.",
        False,
    ),
    "storage_unavailable": (
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "governed_evidence_unavailable",
        "Callback evidence could not be recorded.",
        False,
    ),
}
"""HTTP outcome per governed status: 200 only once the observation is durably held,
4xx for permanent refusals (retrying cannot help), 503 when a retry may succeed."""


def route_governed_callback_if_needed(
    payload: dict[str, Any],
    container: AppContainer,
) -> GovernedRouting:
    """Record a governed callback as evidence; ``None`` sends it down the legacy path.

    Only a callback whose exact ``CheckoutRequestID`` is registered to a governed dispatch
    in ``payment_checkout_ownership`` is recorded; the database guarantees one immutable
    owner per identifier across legacy and governed records, and the recorder re-checks
    it in the transaction that writes the evidence. Governed evidence is always
    ``unverified``: the response never reports a payment as successful, completed or
    settled.
    """

    intake: GovernedCallbackIntake | None = container.governed_callbacks
    if intake is None:
        return GovernedRouting(None)
    try:
        ownership = intake.resolve(payload)
    except InfrastructureUnavailableError:
        retained = _retain(payload, container, "ownership_unavailable")
        if isinstance(retained, IntakeResult):
            return GovernedRouting(
                _retained_response(retained, "callback_retained_unresolved", None, container)
            )
        container.audit_logger.log_event(
            "stk_callback_ownership_unavailable",
            {"reason": "Callback ownership could not be determined."},
            actor="mpesa_callback",
        )
        logger.warning(
            "Callback ownership unavailable; callback refused for retry.",
            extra={"event_type": "callback_ownership_unavailable", "status": "unavailable"},
        )
        return GovernedRouting(
            JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "status": "callback_ownership_unavailable",
                    "success": False,
                    "reason": "Callback ownership could not be determined.",
                },
            )
        )
    checkout_request_id = ownership.checkout_request_id
    if ownership.owner == "legacy":
        if ownership.reason != "unregistered":
            return GovernedRouting(None)
        # Nothing owns the identifier yet (an early or unknown callback): retain it before
        # the legacy path, whose replay protection would refuse a redelivery.
        retained = _retain(payload, container, "unregistered_identifier")
        if retained == _INTAKE_UNAVAILABLE:
            return GovernedRouting(_intake_unavailable_response(checkout_request_id))
        return GovernedRouting(None, retained if isinstance(retained, IntakeResult) else None)

    result = intake.record(payload)
    if result.status in ("unmatched", "ambiguous", "storage_unavailable"):
        reason: IntakeReason = (
            "evidence_unavailable"
            if result.status == "storage_unavailable"
            else "ownership_inconsistent"
        )
        retained = _retain(payload, container, reason)
        if isinstance(retained, IntakeResult):
            outcome = (
                "callback_retained_pending_evidence"
                if result.status == "storage_unavailable"
                else "callback_retained_unresolved"
            )
            return GovernedRouting(
                _retained_response(retained, outcome, checkout_request_id, container)
            )
        if retained == _INTAKE_UNAVAILABLE and result.status != "storage_unavailable":
            return GovernedRouting(_intake_unavailable_response(checkout_request_id))
    return GovernedRouting(_governed_response(result, checkout_request_id, container))


def _source_verification(container: AppContainer) -> str:
    """The transport checks this delivery passed (never provider authenticity)."""

    mode = container.settings.callback_source_verification_mode
    return f"{mode}+shared_secret" if container.settings.callback_shared_secret else mode


def _retain(
    payload: dict[str, Any], container: AppContainer, reason: IntakeReason
) -> IntakeResult | str | None:
    """Retain a structurally valid callback; ``None`` if there is no intake or it is
    malformed (never retained), ``"unavailable"`` if storage failed."""

    repository = container.callback_intake
    if repository is None:
        return None
    event = MpesaStkCallbackAdapter().parse(payload)
    if event is None:
        return None
    try:
        retained = repository.retain(
            event, reason=reason, source_verification=_source_verification(container)
        )
    except InfrastructureUnavailableError:
        container.audit_logger.log_event(
            "stk_callback_intake_unavailable",
            {"reason": reason, "checkout_request_id": event.correlation_reference},
            actor="mpesa_callback",
        )
        logger.warning(
            "Callback intake unavailable; callback refused for retry.",
            extra={"event_type": "callback_intake_unavailable", "status": "unavailable"},
        )
        return _INTAKE_UNAVAILABLE
    container.audit_logger.log_event(
        "stk_callback_retained",
        {
            "status": retained.status,
            "intake_id": retained.intake_id,
            "reason": reason,
            "provider": event.provider,
            "checkout_request_id": event.correlation_reference,
        },
        actor="mpesa_callback",
    )
    return retained


def _intake_fields(retained: IntakeResult) -> dict[str, Any]:
    return {"intake_recorded": True, "intake_duplicate": retained.status == "duplicate"}


def _retained_response(
    retained: IntakeResult,
    outcome: str,
    checkout_request_id: str | None,
    container: AppContainer,
) -> JSONResponse:
    """200 only because the observation is durably retained; it is not evidence yet."""

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "status": outcome,
            "success": False,
            "reason": "Callback retained for correlation; it is not yet payment evidence.",
            "checkout_request_id": checkout_request_id,
            "evidence_recorded": False,
            **_intake_fields(retained),
            "verified": False,
            "completion_established": False,
            "settlement_established": False,
        },
    )


def _intake_unavailable_response(checkout_request_id: str | None) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "callback_intake_unavailable",
            "success": False,
            "reason": "Callback could not be retained.",
            "checkout_request_id": checkout_request_id,
            "evidence_recorded": False,
            "intake_recorded": False,
        },
    )


def _governed_response(
    result: CallbackEvidenceResult,
    checkout_request_id: str | None,
    container: AppContainer,
) -> JSONResponse:
    http_status, outcome, reason, recorded = _GOVERNED_OUTCOMES[result.status]
    container.audit_logger.log_event(
        "stk_callback_governed_evidence",
        {
            "status": result.status,
            "approval_id": result.approval_id,
            "evidence_id": result.evidence_id,
            "checkout_request_id": checkout_request_id,
        },
        actor="mpesa_callback",
    )
    return JSONResponse(
        status_code=http_status,
        content={
            "status": outcome,
            "success": False,
            "reason": reason,
            "checkout_request_id": checkout_request_id,
            "evidence_recorded": recorded,
            "verified": False,
            "completion_established": False,
            "settlement_established": False,
        },
    )


def reject_untrusted_callback_source_if_needed(
    payload: dict[str, Any],
    container: AppContainer,
    headers: dict[str, str],
) -> JSONResponse | None:
    """Reject callbacks that fail the configured source verification strategy."""

    decision = container.callback_source_verifier.verify(payload, headers)
    if decision.allowed:
        return None

    container.audit_logger.log_event(
        "stk_callback_source_rejected",
        {"reason": decision.reason},
        actor="mpesa_callback",
    )
    logger.warning(
        "Callback source verification rejected request.",
        extra={"event_type": "callback_source_rejected", "status": "forbidden"},
    )
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "status": "callback_source_rejected",
            "success": False,
            "reason": decision.reason,
        },
    )


def reject_duplicate_callback_if_needed(
    payload: dict[str, Any],
    container: AppContainer,
) -> JSONResponse | None:
    """Reject duplicate callbacks before mutating local transaction state."""

    if not container.settings.callback_replay_protection_enabled:
        return None

    replay_key = build_callback_replay_key(payload)
    try:
        decision = container.replay_protection.check_and_store(
            key=replay_key,
            window_seconds=container.settings.callback_replay_window_seconds,
        )
    except InfrastructureUnavailableError as exc:
        container.audit_logger.log_event(
            "stk_callback_replay_unavailable",
            {"reason": str(exc)},
            actor="mpesa_callback",
        )
        logger.exception(
            "Callback replay protection unavailable; callback rejected.",
            extra={
                "event_type": "callback_replay_unavailable",
                "status": "unavailable",
            },
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "replay_protection_unavailable",
                "success": False,
                "reason": "Callback replay protection unavailable.",
            },
        )

    if decision.allowed:
        return None

    container.audit_logger.log_event(
        "stk_callback_duplicate",
        {
            "reason": decision.reason,
            "replay_key": decision.key,
        },
        actor="mpesa_callback",
    )
    logger.warning(
        "Duplicate callback rejected.",
        extra={"event_type": "callback_replay_rejected", "status": "duplicate"},
    )
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={
            "status": "duplicate_callback",
            "success": False,
            "reason": decision.reason,
        },
    )
