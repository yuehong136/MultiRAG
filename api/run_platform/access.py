"""Run-facing authority port. Only the host may bind a verified caller."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.run_platform.commands import hidden

Action = Literal["message", "interaction", "cancel", "retry", "read"]


@dataclass(frozen=True, slots=True)
class Resource:
    tenant_id: str
    agent_id: str
    mode: str
    owner_ref: str
    run_id: str | None
    origin_user: str | None = None


@dataclass(frozen=True, slots=True)
class Access:
    """actor_ref binds tenant, credential source, stable principal and delegation.

    The supplied policy must reread grants on each authorization. A write
    decision must hold the data backing that decision through commit.
    """

    actor_ref: str
    authorize: Callable[[AsyncSession, Resource, Action, bool], Awaitable[bool]] = field(repr=False)
    # What a background host needs to ask the same question again, never a credential.
    principal: dict[str, str] | None = field(default=None, repr=False)

    async def require(self, db: AsyncSession, resource: Resource, action: Action, *, lock: bool) -> None:
        if not self.actor_ref or not await self.authorize(db, resource, action, lock):
            hidden()
        if action != "cancel" and self.actor_ref != resource.owner_ref:
            hidden()


# A process without a caller rebuilds the access of the person who started a Run.
Background = Callable[[dict[str, str]], Access]
