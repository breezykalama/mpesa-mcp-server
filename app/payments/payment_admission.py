"""Governed, non-dispatching payment admission (Slice E3.3a).

``PaymentAdmissionService.admit`` turns a validated payment request into one canonical
payment intent and the single durable approval request a verified human must decide
before the payment can ever be prepared (E3.1) or dispatched (E3.2):

1. The requester is checked. ``MCP_AGENT`` stands for a request arriving through the MCP
   server, which has no authenticated caller: it is recorded for attribution only and
   carries no identity. Any other requester must be an OIDC JWKS-verified operator
   identity (human or application) from a trusted issuer. Static tokens, development
   identities, unknown principals and untrusted issuers are refused. The issuer and
   subject are persisted, so both must be storable text as given (non-blank, no NUL,
   valid UTF-8, within the column length); otherwise the requester is refused before
   any database session opens.
2. The existing ``PaymentPolicy`` validates the amount and recipient. **Every** payment
   then requires durable human approval: ``MAX_STK_AMOUNT`` remains an amount-policy
   limit and never bypasses approval.
3. The canonical intent is built with the E3.1 ``PaymentIntent`` (the payload and
   SHA-256 hash that preparation and submission verify). Since E3.6b.3b it is a v2
   payload: the five payment fields plus the approved ``account_scope``, taken only from
   the trusted payment adapter this service was built with (never from the request).
   Without a valid scope, or with one for a provider and rail this service cannot
   execute, nothing is admitted (``account_scope_unavailable`` /
   ``account_scope_unsupported``). The approver therefore approves the provider, rail,
   environment, collection and integration accounts and transaction type, which the
   durable approval record shows. This is account consistency, not proof that the
   merchant owns the account. The client key
   (or, without one, the legacy ``PaymentService`` derivation of the payload) is scoped
   to the requester: the stored intent key is a versioned SHA-256 over the requester
   scope and that key (``scoped_intent_key``), so unrelated requesters can never
   occupy, replay or conflict with each other's intents.
4. In one locked transaction: an existing admission for the intent is returned if its
   payload hash matches and refused (``intent_conflict``) if not. A replay whose
   approval is rejected or past its deadline is reported as ``approval_closed`` with
   that terminal status; it is never presented as pending, reopened or replaced, and a
   new payment needs a new intent key. Otherwise the durable
   approval request and the ``payment_intent_admissions`` link are created together.
   A concurrent admission of the same intent loses on the primary key, its request is
   rolled back, and it resolves to the winner's request or to a conflict.

Admission never records a decision, never marks anything approved, never reads the
in-memory approval workflow, never creates an execution claim, attempt, preparation or
dispatch operation, and never calls a provider. A storage failure is reported as
``storage_unavailable`` and never as admission.

Since MVP activation E2 the application container builds this service (PostgreSQL storage
only) and exactly one route calls it: the authenticated operator route
``POST /api/v1/operator/payments``, which admits for verified human requesters only. The
container gives it a scope-only view of the trusted payment adapter. No MCP tool, legacy
path or script reaches it, and governed execution stays unavailable
(``GOVERNED_EXECUTION_ENABLED`` is refused).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, TypeGuard

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals.durable_store import DurableApprovalStore
from app.approvals.integrity import NonCanonicalPayloadError
from app.approvals.postgres_repository import (
    STORAGE_UNAVAILABLE_MESSAGE,
    ApprovalIntegrityError,
    _begin_locked_transaction,
    _verify_payload_integrity,
)
from app.approvals.reviewer import normalize_trusted_issuers
from app.auth.oidc import OperatorIdentity
from app.infrastructure.health import InfrastructureUnavailableError
from app.payments.account_scope import IntegrationAccountScope
from app.payments.execution_preparation import (
    EXECUTABLE_ACCOUNT_PROVIDERS,
    MAX_INTENT_KEY_LENGTH,
    PaymentIntent,
    _resolve_intent,
)
from app.safety.policy import INITIATE_STK_PUSH, PaymentActionRequest, PaymentPolicy
from app.storage.database import SessionFactory
from app.storage.models import ApprovalRequestModel, PaymentIntentAdmissionModel

ADMISSION_REASON = "Durable human approval is required for every payment."
REQUESTER_AUTHENTICATION_METHOD = "oidc_jwks"
REQUESTER_PRINCIPAL_TYPES = frozenset({"human", "application"})
# Lengths of payment_intent_admissions.requester_issuer / requester_subject (0016).
MAX_REQUESTER_ISSUER_LENGTH = 512
MAX_REQUESTER_SUBJECT_LENGTH = 255
# Length of approval_requests.correlation_id.
MAX_CORRELATION_ID_LENGTH = 128
INTENT_KEY_SCOPE_VERSION = "intent-scope/v1"
SCOPED_INTENT_KEY_PREFIX = "isk1-"
CLOSED_APPROVAL_STATUSES = frozenset({"rejected", "expired"})
OPEN_APPROVAL_STATUSES = frozenset({"pending", "approved"})

AdmissionStatus = Literal[
    "approval_required",
    "existing_approval",
    "approval_closed",
    "intent_conflict",
    "policy_blocked",
    "invalid_request",
    "requester_not_authorized",
    "account_scope_unavailable",
    "account_scope_unsupported",
    "storage_unavailable",
]
RequesterType = Literal["mcp_agent", "operator"]

REASONS: dict[str, str] = {
    "approval_required": "Payment admitted; durable human approval is required.",
    "existing_approval": "Payment intent was already admitted; its approval request is returned.",
    "approval_closed": (
        "Payment intent was already admitted and its approval is closed (rejected or"
        " expired); it is never reopened. A new payment requires a new intent key."
    ),
    "intent_conflict": "Payment intent key is already admitted with a different payload.",
    "policy_blocked": "Payment request is blocked by the payment policy.",
    "invalid_request": "Payment request is not a valid canonical payment intent.",
    "requester_not_authorized": "Requester is not an authorized payment requester.",
    "account_scope_unavailable": "The payment provider reports no account to approve; "
    "nothing was admitted.",
    "account_scope_unsupported": "The configured provider account cannot be executed by "
    "this service; nothing was admitted.",
    "storage_unavailable": "Approval storage is unavailable; nothing was admitted.",
}


class AccountScopeSource(Protocol):
    """The only capability admission needs from the trusted payment adapter.

    Reading the account scope never contacts the payment provider; admission can reach
    nothing that sends a payment.
    """

    def integration_account_scope(self) -> IntegrationAccountScope | None:
        """The account every payment through this adapter is sent to, if known."""


class _McpAgentRequester:
    """Marker for a request that arrived through the MCP server (no identity)."""

    _instance: _McpAgentRequester | None = None

    def __new__(cls) -> _McpAgentRequester:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MCP_AGENT"


MCP_AGENT = _McpAgentRequester()
"""Requester for MCP-originated requests: attribution only, never approval authority."""


@dataclass(frozen=True)
class PaymentAdmissionRequest:
    """A payment request as submitted; validated by admission, never trusted as is."""

    phone_number: str | None
    amount: int | None
    account_reference: str
    description: str
    idempotency_key: str | None = None


class AdmissionRecord(BaseModel):
    """Read-only view of a persisted admission."""

    model_config = ConfigDict(frozen=True)

    intent_key: str
    approval_id: str
    payload_hash: str
    amount: int
    currency: str
    requester_type: RequesterType
    requester_issuer: str | None
    requester_subject: str | None
    requester_principal_type: str | None
    admitted_at: datetime


@dataclass(frozen=True)
class AdmissionResult:
    """Structured admission outcome. Admission never makes a payment executable."""

    status: AdmissionStatus
    reason: str
    admitted: bool
    intent_key: str = ""
    approval_id: str | None = None
    payload_hash: str | None = None
    approval_status: str | None = None
    created: bool = False
    policy_status: str | None = None
    requires_human_approval: Literal[True] = True
    execution_eligible: Literal[False] = False
    provider_called: Literal[False] = False


@dataclass(frozen=True)
class _Requester:
    type: RequesterType
    issuer: str | None = None
    subject: str | None = None
    principal_type: str | None = None


class _Conflict(Exception):  # noqa: N818 - internal control flow, never escapes
    pass


class PaymentAdmissionService:
    """Admit payment requests as canonical intents awaiting durable human approval."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        approval_store: DurableApprovalStore,
        policy: PaymentPolicy,
        trusted_requester_issuers: frozenset[str] | set[str] | None,
        payment_provider: AccountScopeSource | None = None,
    ) -> None:
        """``trusted_requester_issuers`` defaults to nothing: operator requests fail closed.

        ``payment_provider`` is the trusted adapter whose account scope every admitted
        payment approves; without one, nothing is admitted (fail closed).
        """

        self._payment_provider = payment_provider
        self._session_factory = session_factory
        self._store = approval_store
        self._policy = policy
        self._trusted_issuers = normalize_trusted_issuers(trusted_requester_issuers)

    def admit(
        self,
        request: PaymentAdmissionRequest,
        *,
        requester: OperatorIdentity | _McpAgentRequester,
        correlation_id: str | None = None,
    ) -> AdmissionResult:
        """Admit ``request`` (idempotent per intent), or refuse it. Never dispatches."""

        resolved = self._requester(requester)
        if resolved is None:
            return _refusal("requester_not_authorized")

        # A correlation ID is optional, but when given it is stored exactly as given, so
        # it must be storable text; it is never truncated, trimmed or replaced.
        if correlation_id is not None and not _storable_text(
            correlation_id, MAX_CORRELATION_ID_LENGTH
        ):
            return _refusal("invalid_request")

        # Types are checked before the policy model, which would otherwise coerce values
        # (for example "100" -> 100). Nothing is ever coerced into a new intent.
        if not _field_types_valid(request):
            return _refusal("invalid_request")
        try:
            action = PaymentActionRequest(
                action=INITIATE_STK_PUSH,
                amount=request.amount,
                phone_number=request.phone_number,
            )
        except ValidationError:
            return _refusal("invalid_request")
        decision = self._policy.evaluate(action)
        # Allowed and approval_required both proceed: approval is required either way.
        if not decision.allowed and not decision.requires_approval:
            return _refusal("policy_blocked", policy_status=decision.status)

        intent = _intent(request, resolved)
        if intent is None:
            return _refusal("invalid_request", policy_status=decision.status)
        # The account to approve comes only from the trusted adapter, never the request.
        scope = self._approved_scope()
        if scope is None:
            return _refusal("account_scope_unavailable", policy_status=decision.status)
        if (scope.provider, scope.rail) not in EXECUTABLE_ACCOUNT_PROVIDERS:
            return _refusal("account_scope_unsupported", policy_status=decision.status)
        try:
            intent = PaymentIntent(
                intent_key=intent.intent_key,
                phone_number=intent.phone_number,
                amount=intent.amount,
                account_reference=intent.account_reference,
                description=intent.description,
                account_scope=scope,
            )
        except ValueError:
            return _refusal("invalid_request", policy_status=decision.status)

        try:
            with self._session_factory() as session, session.begin():
                _begin_locked_transaction(session)
                return self._admit_locked(
                    session, intent, resolved, decision.status, correlation_id
                )
        except _Conflict:
            return _refusal("intent_conflict", intent.intent_key, decision.status)
        except (NonCanonicalPayloadError, UnicodeEncodeError):
            # Caller input was fully validated, canonical hash included, before this
            # transaction. A canonicalization failure here therefore comes from
            # persisted or server-generated data (for example a corrupted stored
            # approval payload): a storage/integrity failure, never the caller's input.
            return _refusal("storage_unavailable", intent.intent_key, decision.status)
        except IntegrityError:
            # A concurrent admission of the same intent committed first; resolve to it.
            return self._resolve_after_race(intent, decision.status)
        except (SQLAlchemyError, ApprovalIntegrityError):
            return _refusal("storage_unavailable", intent.intent_key, decision.status)

    def _approved_scope(self) -> IntegrationAccountScope | None:
        """The trusted adapter's account scope if it is a genuine scope; else ``None``."""

        try:
            report = getattr(self._payment_provider, "integration_account_scope", None)
            scope = report() if callable(report) else None
        except Exception:  # noqa: BLE001 - an adapter that cannot say has no scope
            return None
        return scope if isinstance(scope, IntegrationAccountScope) else None

    def get_admission(self, intent_key: str) -> AdmissionRecord | None:
        """Return the persisted admission for ``intent_key``, or ``None``."""

        try:
            with self._session_factory() as session:
                model = session.get(PaymentIntentAdmissionModel, intent_key)
                return None if model is None else _to_record(model)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    def intent_for(self, intent_key: str) -> PaymentIntent | None:
        """Return the canonical intent of an admitted request, from its stored payload."""

        try:
            with self._session_factory() as session:
                admission = session.get(PaymentIntentAdmissionModel, intent_key)
                if admission is None:
                    return None
                approval = session.get(ApprovalRequestModel, admission.approval_id)
                if approval is None or approval.payload_hash != admission.payload_hash:
                    return None
                _verify_payload_integrity(approval)
                return _resolve_intent(approval.payment_payload)
        except SQLAlchemyError as exc:
            raise InfrastructureUnavailableError(STORAGE_UNAVAILABLE_MESSAGE) from exc

    # --- Internals ----------------------------------------------------------------------

    def _requester(self, requester: object) -> _Requester | None:
        if requester is MCP_AGENT:
            return _Requester(type="mcp_agent")
        if not isinstance(requester, OperatorIdentity):
            return None
        # Attributes are read defensively: an identity may have been built without
        # validation (model_construct), and nothing here may raise on a bad claim.
        method = getattr(requester, "authentication_method", None)
        principal_type = getattr(requester, "principal_type", None)
        issuer = getattr(requester, "issuer", None)
        subject = getattr(requester, "subject", None)
        # The issuer and subject are persisted with the admission, so both must be
        # storable exactly as given; they are never truncated, normalized or replaced.
        if (
            method != REQUESTER_AUTHENTICATION_METHOD
            or not isinstance(principal_type, str)
            or principal_type not in REQUESTER_PRINCIPAL_TYPES
            or not _storable_text(issuer, MAX_REQUESTER_ISSUER_LENGTH)
            or issuer not in self._trusted_issuers
            or not _storable_text(subject, MAX_REQUESTER_SUBJECT_LENGTH)
        ):
            return None
        return _Requester(
            type="operator",
            issuer=issuer,
            subject=subject,
            principal_type=principal_type,
        )

    def _admit_locked(
        self,
        session: Session,
        intent: PaymentIntent,
        requester: _Requester,
        policy_status: str,
        correlation_id: str | None,
    ) -> AdmissionResult:
        existing = session.scalars(
            select(PaymentIntentAdmissionModel)
            .where(PaymentIntentAdmissionModel.intent_key == intent.intent_key)
            .with_for_update()
        ).one_or_none()
        if existing is not None:
            return _existing(session, existing, intent, policy_status)

        approval_id = self._store.create_approval_request_within(
            session,
            action=INITIATE_STK_PUSH,
            payload=intent.canonical_payload(),
            reason=ADMISSION_REASON,
            request_origin=_request_origin(requester),
            correlation_id=correlation_id,
        )
        approval = session.get(ApprovalRequestModel, approval_id)
        if approval is None or approval.payload_hash != intent.payload_hash():
            raise ApprovalIntegrityError("Created approval is not bound to the intent.")
        _insert_admission(session, intent=intent, approval=approval, requester=requester)
        return AdmissionResult(
            status="approval_required",
            reason=REASONS["approval_required"],
            admitted=True,
            intent_key=intent.intent_key,
            approval_id=approval_id,
            payload_hash=approval.payload_hash,
            approval_status=approval.status,
            created=True,
            policy_status=policy_status,
        )

    def _resolve_after_race(self, intent: PaymentIntent, policy_status: str) -> AdmissionResult:
        try:
            with self._session_factory() as session:
                existing = session.get(PaymentIntentAdmissionModel, intent.intent_key)
                if existing is None:
                    return _refusal("storage_unavailable", intent.intent_key, policy_status)
                return _existing(session, existing, intent, policy_status)
        except _Conflict:
            return _refusal("intent_conflict", intent.intent_key, policy_status)
        except (NonCanonicalPayloadError, UnicodeEncodeError):
            # Stored data failed canonicalization: an integrity failure, as above.
            return _refusal("storage_unavailable", intent.intent_key, policy_status)
        except (SQLAlchemyError, ApprovalIntegrityError):
            return _refusal("storage_unavailable", intent.intent_key, policy_status)


def _existing(
    session: Session,
    admission: PaymentIntentAdmissionModel,
    intent: PaymentIntent,
    policy_status: str,
) -> AdmissionResult:
    if admission.payload_hash != intent.payload_hash():
        raise _Conflict
    approval = session.get(ApprovalRequestModel, admission.approval_id)
    if approval is None or approval.payload_hash != admission.payload_hash:
        raise ApprovalIntegrityError("Admission is not bound to its approval request.")
    _verify_payload_integrity(approval)
    approval_status = approval.status
    if approval_status == "pending":
        # A pending approval past its database-clock deadline is expired, whether or not
        # the expiry job has marked it yet. It is reported, never mutated, here.
        database_now = session.execute(select(func.clock_timestamp())).scalar_one()
        if database_now >= approval.expires_at:
            approval_status = "expired"
    if approval_status in CLOSED_APPROVAL_STATUSES:
        return AdmissionResult(
            status="approval_closed",
            reason=REASONS["approval_closed"],
            admitted=False,
            intent_key=admission.intent_key,
            approval_id=admission.approval_id,
            payload_hash=admission.payload_hash,
            approval_status=approval_status,
            created=False,
            policy_status=policy_status,
        )
    if approval_status not in OPEN_APPROVAL_STATUSES:
        raise ApprovalIntegrityError("Admitted approval has an unknown status.")
    return AdmissionResult(
        status="existing_approval",
        reason=REASONS["existing_approval"],
        admitted=True,
        intent_key=admission.intent_key,
        approval_id=admission.approval_id,
        payload_hash=admission.payload_hash,
        approval_status=approval_status,
        created=False,
        policy_status=policy_status,
    )


def _insert_admission(
    session: Session,
    *,
    intent: PaymentIntent,
    approval: ApprovalRequestModel,
    requester: _Requester,
) -> None:
    session.add(
        PaymentIntentAdmissionModel(
            intent_key=intent.intent_key,
            approval_id=approval.approval_id,
            payload_hash=approval.payload_hash,
            amount=intent.amount,
            currency=intent.currency,
            requester_type=requester.type,
            requester_issuer=requester.issuer,
            requester_subject=requester.subject,
            requester_principal_type=requester.principal_type,
            admitted_at=func.clock_timestamp(),
        )
    )
    session.flush()


def _field_types_valid(request: PaymentAdmissionRequest) -> bool:
    """Whether every field has its contract type (amount: int, never bool or float).

    ``None`` amount and phone are left to the payment policy, which blocks them.
    """

    amount = request.amount
    return (
        (amount is None or (type(amount) is int))
        and (request.phone_number is None or isinstance(request.phone_number, str))
        and isinstance(request.account_reference, str)
        and isinstance(request.description, str)
        and (request.idempotency_key is None or isinstance(request.idempotency_key, str))
    )


def _intent(request: PaymentAdmissionRequest, requester: _Requester) -> PaymentIntent | None:
    """Build the canonical, requester-scoped intent, or ``None`` if the request cannot."""

    try:
        client_key = request.idempotency_key
        if client_key is None:
            client_key = derive_intent_key(
                phone_number=request.phone_number,
                amount=request.amount,
                account_reference=request.account_reference,
                description=request.description,
            )
        elif not _client_key_valid(client_key):
            return None
        return PaymentIntent(
            intent_key=_scoped_key(_scope(requester), client_key),
            phone_number=request.phone_number,  # type: ignore[arg-type]
            amount=request.amount,  # type: ignore[arg-type]
            account_reference=request.account_reference,
            description=request.description,
        )
    except (TypeError, ValueError):
        return None


def _client_key_valid(key: str) -> bool:
    """A client key must be storable text, already trimmed, within the key length."""

    return _storable_text(key, MAX_INTENT_KEY_LENGTH) and key == key.strip()


def scoped_intent_key(requester: OperatorIdentity | _McpAgentRequester, client_key: str) -> str:
    """Return the stored intent key for ``client_key`` within ``requester``'s scope.

    Client idempotency keys are not global: the stored key is a versioned SHA-256 over
    the requester scope and the client key, so the same client key from two different
    requesters names two different intents and neither can occupy, replay or conflict
    with the other. An operator's scope is its verified ``(issuer, subject)``; every
    ``MCP_AGENT`` request shares one unauthenticated scope (which is why no MCP tool
    is connected to admission). This function does not validate the requester.
    """

    if requester is MCP_AGENT:
        return _scoped_key(("mcp_agent",), client_key)
    if isinstance(requester, OperatorIdentity):
        return _scoped_key(("operator", requester.issuer, requester.subject), client_key)
    raise TypeError("requester must be MCP_AGENT or an OperatorIdentity")


def _scope(requester: _Requester) -> tuple[str | None, ...]:
    if requester.type == "mcp_agent":
        return ("mcp_agent",)
    return ("operator", requester.issuer, requester.subject)


def _scoped_key(scope: tuple[str | None, ...], client_key: str) -> str:
    # JSON with ASCII escapes is an unambiguous, injective encoding of the parts.
    material = json.dumps(
        [INTENT_KEY_SCOPE_VERSION, *scope, client_key],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return SCOPED_INTENT_KEY_PREFIX + hashlib.sha256(material.encode("ascii")).hexdigest()


def derive_intent_key(
    *, phone_number: object, amount: object, account_reference: object, description: object
) -> str:
    """The legacy ``PaymentService`` idempotency-key derivation, reproduced exactly."""

    raw_key = f"{phone_number}|{amount}|{account_reference}|{description}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _request_origin(requester: _Requester) -> str:
    if requester.type == "mcp_agent":
        return "mcp_agent"
    return f"operator:{requester.principal_type}"


def _storable_text(value: object, max_length: int) -> TypeGuard[str]:
    """Whether a caller-influenced text value can be persisted exactly as given.

    It must be a non-blank ``str`` of at most ``max_length`` characters (the column
    length), without NUL, and encodable as UTF-8 (no unpaired surrogates).
    """

    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        return False
    if "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _refusal(
    status: AdmissionStatus, intent_key: str = "", policy_status: str | None = None
) -> AdmissionResult:
    return AdmissionResult(
        status=status,
        reason=REASONS[status],
        admitted=False,
        intent_key=intent_key,
        policy_status=policy_status,
    )


def _to_record(model: PaymentIntentAdmissionModel) -> AdmissionRecord:
    values: dict[str, Any] = {
        "intent_key": model.intent_key,
        "approval_id": model.approval_id,
        "payload_hash": model.payload_hash,
        "amount": model.amount,
        "currency": model.currency,
        "requester_type": model.requester_type,
        "requester_issuer": model.requester_issuer,
        "requester_subject": model.requester_subject,
        "requester_principal_type": model.requester_principal_type,
        "admitted_at": model.admitted_at.astimezone(UTC),
    }
    return AdmissionRecord(**values)


__all__ = [
    "MCP_AGENT",
    "AdmissionRecord",
    "AdmissionResult",
    "AdmissionStatus",
    "PaymentAdmissionRequest",
    "PaymentAdmissionService",
    "derive_intent_key",
]
