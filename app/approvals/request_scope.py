"""Owner issuer of a durable approval request: who may read or decide it (issue #48).

A durable approval request is owned by the issuer of the verified operator who requested
it. That requester is recorded, immutably, in ``payment_intent_admissions`` when the
request is admitted: the same record preparation already requires before a payment can
ever be executed (``requester_unverified`` otherwise). Only a verified human approver
authenticated by that issuer may read the request or record a decision on it.

Requests with no proven owner are inaccessible:

* ``mcp_agent`` admissions carry no identity, so they establish no issuer;
* requests created without any admission have no recorded requester at all.

A configured trusted issuer is never used to establish ownership retroactively: being
trusted grants nothing by itself, and the request's history does not say which issuer it
belongs to. Such requests could never be prepared anyway, so refusing them withdraws no
executable payment.

This is issuer scoping, not a tenant or reviewer-assignment model.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, exists, select
from sqlalchemy.orm import Session

from app.storage.models import PaymentIntentAdmissionModel

OPERATOR_REQUESTER = "operator"


def owner_issuer(session: Session, approval_id: str) -> str | None:
    """The issuer that owns ``approval_id``, or ``None`` when no owner is proven."""

    row = session.execute(
        select(
            PaymentIntentAdmissionModel.requester_type,
            PaymentIntentAdmissionModel.requester_issuer,
        ).where(PaymentIntentAdmissionModel.approval_id == approval_id)
    ).one_or_none()
    if row is None or row.requester_type != OPERATOR_REQUESTER:
        return None
    issuer = row.requester_issuer
    return issuer if isinstance(issuer, str) and issuer.strip() else None


def owned_by_issuer(approval_id: Any, issuer: str) -> ColumnElement[bool]:
    """``EXISTS`` an operator admission of ``approval_id`` requested via ``issuer``."""

    return exists().where(
        PaymentIntentAdmissionModel.approval_id == approval_id,
        PaymentIntentAdmissionModel.requester_type == OPERATOR_REQUESTER,
        PaymentIntentAdmissionModel.requester_issuer == issuer,
    )


__all__ = ["OPERATOR_REQUESTER", "owned_by_issuer", "owner_issuer"]
