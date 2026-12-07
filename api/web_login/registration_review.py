"""Administrator review of pending Feishu sign-ups (synchronous admin server).

Approval creates the user, its personal tenant and its login identity and
marks the request approved in the caller's single transaction, so a failure
leaves neither a half-built account nor a request that claims an account it
does not have. The caller commits.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.db.db_models import LoginRegistrationRequest, UserLoginIdentity
from api.web_login.flow_store import PendingAccount
from api.web_login.service import create_identity_user, registration_request_view

RequestState = Literal["pending", "approved", "rejected"]


class RegistrationReviewError(Exception):
    """A review action that does not apply; ``reason`` is stable for clients."""

    def __init__(self, reason: Literal["not_found", "already_decided", "identity_in_use"]) -> None:
        super().__init__(reason)
        self.reason = reason


def list_requests(db: Session, *, state: RequestState | None, page: int, page_size: int) -> dict[str, Any]:
    """Return one page of requests, oldest pending first."""

    stmt = select(LoginRegistrationRequest)
    count = select(func.count()).select_from(LoginRegistrationRequest)
    if state is not None:
        stmt = stmt.where(LoginRegistrationRequest.state == state)
        count = count.where(LoginRegistrationRequest.state == state)
    order = LoginRegistrationRequest.requested_at.asc() if state == "pending" else LoginRegistrationRequest.requested_at.desc()
    rows = db.scalars(stmt.order_by(order, LoginRegistrationRequest.id).offset((page - 1) * page_size).limit(page_size)).all()
    return {"total": int(db.scalar(count) or 0), "items": [dict(registration_request_view(row)) for row in rows]}


def _locked_request(db: Session, request_id: str) -> LoginRegistrationRequest:
    request = db.scalar(select(LoginRegistrationRequest).where(LoginRegistrationRequest.id == request_id).with_for_update())
    if request is None:
        raise RegistrationReviewError("not_found")
    return request


def approve_request(db: Session, request_id: str, *, decided_by: str) -> dict[str, Any]:
    """Create the account for a pending or previously rejected request."""

    request = _locked_request(db, request_id)
    if request.state == "approved":
        raise RegistrationReviewError("already_decided")
    bound = db.scalar(
        select(UserLoginIdentity.id).where(
            UserLoginIdentity.provider == request.provider,
            UserLoginIdentity.issuer == request.issuer,
            UserLoginIdentity.subject == request.subject,
        )
    )
    if bound is not None:
        raise RegistrationReviewError("identity_in_use")
    account = PendingAccount(
        provider=request.provider,
        issuer=request.issuer,
        subject=request.subject,
        union_id=request.union_id,
        tenant_key=request.tenant_key,
        display_name=request.display_name,
        avatar_url=request.avatar_url,
    )
    user = create_identity_user(db, account)
    request.state = "approved"
    request.decided_at = datetime.now(UTC)
    request.decided_by = decided_by
    request.user_id = user.id
    db.flush()
    return dict(registration_request_view(request))


def reject_request(db: Session, request_id: str, *, decided_by: str) -> dict[str, Any]:
    """Reject a pending request; the person can still link an existing account."""

    request = _locked_request(db, request_id)
    if request.state != "pending":
        raise RegistrationReviewError("already_decided")
    request.state = "rejected"
    request.decided_at = datetime.now(UTC)
    request.decided_by = decided_by
    db.flush()
    return dict(registration_request_view(request))
