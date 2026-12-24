"""Canvas trust adapter for opt-in Run admission. No automatic route registration."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from typing import Any

import sqlalchemy as sa
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import TenantPermission, UserTenantRole
from api.db.db_models import Tenant, User, UserCanvas, UserTenant
from api.identity.principal import AuthenticationSource, Principal
from api.run_platform.access import Access, Action, Resource
from api.run_platform.commands import Refused, canonical, hidden
from common.constants import StatusEnum

CancelGrant = Callable[[AsyncSession, Principal, Resource, bool], Awaitable[bool]]


def web_access(principal: Principal, marker: str | None, *, cancel_grant: CancelGrant | None = None) -> Access:
    """Consume an authenticated Web principal, never a user ID from a request.

    A team role alone grants no control of another person's Run. Cross-owner
    cancel additionally needs a live, resource-specific decision from the host.
    Workload authentication belongs to its own audience-bound adapter.
    """
    if principal.authentication.source != AuthenticationSource.WEB_SESSION or principal.tenant_id != principal.platform_user_id or not marker:
        hidden()

    async def grant(db: AsyncSession, resource: Resource, lock: bool) -> bool:
        return cancel_grant is not None and await cancel_grant(db, principal, resource, lock)

    return _access(principal.platform_user_id, marker, grant)


def background_access(principal: dict[str, str]) -> Access:
    """Ask again for the person who started a Run, without a session.

    Signing out does not stop an accepted Run. A disabled account, a lost
    membership or an unshared Canvas does. This never permits a cancellation.
    """
    if principal.keys() != {"source", "user_id"} or principal["source"] != AuthenticationSource.WEB_SESSION:
        hidden()
    return _access(principal["user_id"], None, None)


def _access(user_id: str, marker: str | None, grant: Callable[[AsyncSession, Resource, bool], Awaitable[bool]] | None) -> Access:
    source = AuthenticationSource.WEB_SESSION
    actor = hashlib.sha256(canonical([source, user_id, user_id, "canvas-web"])).hexdigest()

    async def authorize(db: AsyncSession, resource: Resource, action: Action, lock: bool) -> bool:
        valid = StatusEnum.VALID.value

        async def one(query: sa.Select[Any]) -> Any:
            return await db.scalar(query.with_for_update(read=True) if lock else query)

        live = await one(
            sa.select(User.id)
            .join(UserTenant, UserTenant.user_id == User.id)
            .join(Tenant, Tenant.id == UserTenant.tenant_id)
            .where(
                User.id == user_id,
                sa.true() if marker is None else User.access_token == marker,
                User.status == valid,
                User.is_active.is_(True),
                User.is_authenticated.is_(True),
                User.is_anonymous.is_(False),
                UserTenant.status == valid,
                UserTenant.role == UserTenantRole.OWNER,
                Tenant.id == user_id,
                Tenant.status == valid,
            )
        )
        if not live:
            return False
        owner = resource.tenant_id
        permission = await one(
            sa.select(UserCanvas.permission)
            .join(User, User.id == UserCanvas.user_id)
            .join(Tenant, Tenant.id == User.id)
            .where(
                UserCanvas.id == resource.agent_id,
                UserCanvas.user_id == owner,
                UserCanvas.canvas_category == "agent_canvas",
                User.status == valid,
                User.is_active.is_(True),
                Tenant.status == valid,
            )
        )
        if permission is None:
            return False
        if owner != user_id:
            if resource.mode != "published" or permission != TenantPermission.TEAM:
                return False
            role = await one(
                sa.select(UserTenant.role).where(
                    UserTenant.user_id == user_id,
                    UserTenant.tenant_id == owner,
                    UserTenant.status == valid,
                )
            )
            if role not in {UserTenantRole.ADMIN, UserTenantRole.NORMAL}:
                return False
        if actor != resource.owner_ref:
            return action == "cancel" and grant is not None and await grant(db, resource, lock)
        return resource.origin_user is None or resource.origin_user == user_id

    return Access(actor, authorize, {"source": source.value, "user_id": user_id})


async def authenticate_web(request: Request, db: AsyncSession, *, cancel_grant: CancelGrant | None = None) -> Access:
    """Verify a session JWT. Do not fall back to SDK, cookies or share tokens."""
    from api.utils.api_utils import async_authenticated_session

    if request.headers["authorization"].count(".") != 2:
        raise Refused(401, "AUTHENTICATION_REQUIRED")
    try:
        principal, marker = await async_authenticated_session(request, db)
    except HTTPException as exc:
        if exc.status_code not in {401, 403}:
            raise
        raise Refused(401, "AUTHENTICATION_REQUIRED") from None
    return web_access(principal, marker, cancel_grant=cancel_grant)
