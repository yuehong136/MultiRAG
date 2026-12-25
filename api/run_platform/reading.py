"""What people may see of Runs. Nothing here writes or decides."""

from __future__ import annotations

from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import Run, RunCommand


@dataclass(frozen=True, slots=True)
class Holding:
    """Why an Agent has to stay for now. Without it nobody could read these Runs any more."""

    running: int
    unsettled: int

    def __bool__(self) -> bool:
        return bool(self.running or self.unsettled)


async def holding(db: AsyncSession, tenant_id: str, agent_id: str) -> Holding:
    """Runs of anybody that have not ended, and actions with an unknown outcome.

    It is only certain while the caller holds the row of the Agent exclusively,
    because whoever starts a Run shares it.
    """
    ours = (Run.target["id"].astext == agent_id, Run.tenant_id == tenant_id)
    running = await db.scalar(sa.select(sa.func.count()).select_from(Run).where(*ours, Run.terminal_at.is_(None)))
    unsettled = await db.scalar(sa.select(sa.func.count()).select_from(RunCommand).join(Run, Run.id == RunCommand.run_id).where(*ours, RunCommand.state.in_(("unknown", "conflict"))))
    return Holding(running or 0, unsettled or 0)
