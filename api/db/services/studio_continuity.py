"""Read-only continuity index and reversible repairs at the current cut head."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import studio_missions, studio_runs, studio_store
from api.db.services.studio_store import Actor, Json
from api.media.studio_continuity import Correction, atlas, correct
from api.media.studio_protocol import Edit, StudioError


async def index(db: AsyncSession, actor: Actor, pid: str, rid: str, match: str) -> Json:
    studio_missions.require_sequence(actor)
    doc = await studio_runs.current(db, actor, pid, rid, match)
    return {"revision_id": rid, **atlas(doc)}


async def preview(db: AsyncSession, actor: Actor, pid: str, match: str, command: Correction) -> Json:
    studio_missions.require_sequence(actor)
    doc = await studio_runs.current(db, actor, pid, command.revision_id, match)
    candidate = correct(doc, command)
    rev = await actor.revision(db, pid, command.revision_id)
    check = await studio_store.preview(db, actor, pid, rev.branch_id, match, Edit(label="Studio", document=candidate))
    delta = check["impact"]
    if delta["duration"] != delta["previous_duration"] or not {x["id"] for x in delta["placements"]} <= set(command.targets):
        raise StudioError("mission_scope", 409)
    return {"document": candidate.model_dump(), "base": check["base"], "impact": delta, "dispatches": 0}
