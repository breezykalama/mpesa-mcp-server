"""Issuer scope of an approved payment: the one rule for operator visibility.

An operator from issuer ``X`` may see or act on a payment's recovery records only when a
verified human authenticated via OIDC JWKS by ``X`` approved that payment. Trusted
issuers are separate organizational boundaries: being trusted grants nothing by itself.

``approved_by_issuer`` is the SQL predicate for that rule, correlated to the caller's
``approval_id`` and ``payload_hash`` columns. It is shared by recovery cases (E2.3c)
and retained provider callbacks (E3.5c) so both enforce exactly the same boundary.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, exists

from app.storage.models import ApprovalDecisionModel


def approved_by_issuer(approval_id: Any, payload_hash: Any, issuer: str) -> ColumnElement[bool]:
    """``EXISTS`` an ``approve`` decision for that payload by a verified human of ``issuer``."""

    return exists().where(
        ApprovalDecisionModel.approval_id == approval_id,
        ApprovalDecisionModel.payload_hash == payload_hash,
        ApprovalDecisionModel.decision == "approve",
        ApprovalDecisionModel.principal_type == "human",
        ApprovalDecisionModel.authentication_method == "oidc_jwks",
        ApprovalDecisionModel.reviewer_issuer == issuer,
    )
