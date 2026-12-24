"""The confirmation records of EIM, kept the way its contract describes them, for tests only."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.run_platform import approvals
from api.run_platform.tools import Confirmation, Proposal

_TIME = sa.DateTime(timezone=True)
RECORDS = sa.Table(
    "t_test_confirmations",
    sa.MetaData(),
    sa.Column("confirmation_id", sa.String(32), primary_key=True),
    sa.Column("run_id", sa.String(32), nullable=False),
    sa.Column("tenant_id", sa.String(32), nullable=False),
    sa.Column("platform_user_id", sa.String(32), nullable=False),
    sa.Column("tool_name", sa.Text, nullable=False),
    sa.Column("action_digest", sa.String(64), nullable=False),
    sa.Column("summary", sa.Text, nullable=False),
    sa.Column("state", sa.String(16), nullable=False),
    sa.Column("expires_at", _TIME, nullable=False),
    sa.Column("confirmed_at", _TIME),
    sa.Column("consumed_at", _TIME),
    schema="usr_ai",
)
_NOW = sa.func.clock_timestamp(type_=_TIME)


@dataclass(frozen=True)
class Desk:
    """An approval service. Everything it knows is in its table, so every process has the same one."""

    lifetime: timedelta = timedelta(minutes=10)

    async def propose(self, db: AsyncSession, proposal: Proposal) -> str:
        ref = uuid4().hex
        row = {
            "confirmation_id": ref,
            "run_id": proposal.run_id,
            "tenant_id": proposal.tenant_id,
            "platform_user_id": proposal.principal["user_id"],
            "tool_name": f"{proposal.server_id}/{proposal.tool}",
            "action_digest": proposal.digest,
            "summary": json.dumps(dict(proposal.arguments)),
            "state": "pending",
        }
        await db.execute(sa.insert(RECORDS).values(**row, expires_at=_NOW + self.lifetime))
        return ref

    async def read(self, db: AsyncSession, refs: Collection[str]) -> Mapping[str, Confirmation]:
        found = await db.execute(sa.select(RECORDS.c.confirmation_id, RECORDS.c.state, RECORDS.c.expires_at).where(RECORDS.c.confirmation_id.in_(refs)))
        return {ref: Confirmation(state, expires_at) for ref, state, expires_at in found}

    async def _move(self, db: AsyncSession, ref: str, start: str, end: str, *where: sa.ColumnElement[bool], **values: Any) -> bool:
        change = sa.update(RECORDS).where(RECORDS.c.confirmation_id == ref, RECORDS.c.state == start, RECORDS.c.expires_at > _NOW, *where)
        return (await db.execute(change.values(state=end, **values).returning(RECORDS.c.confirmation_id))).first() is not None

    async def consume(self, db: AsyncSession, ref: str, digest: str) -> bool:
        return await self._move(db, ref, "confirmed", "consumed", RECORDS.c.action_digest == digest, consumed_at=_NOW)

    async def decide(self, db: AsyncSession, generation: str, ref: str, person: str, state: Literal["confirmed", "cancelled"] = "confirmed") -> bool:
        """What the callback of a card does. It finds out itself which Run is meant, and who has clicked."""
        run_id = await db.scalar(sa.select(RECORDS.c.run_id).where(RECORDS.c.confirmation_id == ref))
        if run_id is None:
            return False

        async def change(session: AsyncSession) -> bool:
            when = {"confirmed_at": _NOW} if state == "confirmed" else {}
            return await self._move(session, ref, "pending", state, RECORDS.c.platform_user_id == person, **when)

        return await approvals.decide(db, self, generation, run_id, ref, change)
