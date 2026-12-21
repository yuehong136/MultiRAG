"""Keep unchanged, locally rendered takes under their original approval. Never move a reservation."""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission
from api.db.services import studio_missions as jobs
from api.db.services import studio_shoots
from api.db.services.studio_evidence import candidate
from api.db.services.studio_store import Actor, Json
from api.media.studio_direction import Direction
from api.media.studio_protocol import StudioError


@dataclass(frozen=True, slots=True)
class Retained:
    receipt: Json
    stamp: Json


async def matching(db: AsyncSession, actor: Actor, pid: str, plan: StudioMission, origin: str, specs: list[Direction], match: str) -> dict[str, Retained]:
    # Only a direct, server-issued automatic trial of this plan is eligible. No user-chosen shoot ID.
    if origin != plan.receipt.get("trial_id") or any(s.calls or s.model_id or s.action != "camera" for s in specs):
        raise StudioError("mission_scope", 409)
    batch = await jobs.find(db, actor, pid, origin)
    if batch.kind != "batch" or batch.parent_id != plan.id or batch.revision_id != plan.revision_id or batch.scope["selection"] != plan.scope["selection"] or jobs.state(batch) in jobs.LIVE:
        raise StudioError("mission_not_ready", 409)
    wanted = {s.target_id: s for s in specs}
    steps = [s for s in batch.receipt["steps"] if s["state"] == "complete" and s["target_id"] in wanted]
    old = await jobs.shoots(db, actor, pid, [s["shoot_id"] for s in steps])
    ready = [(s, job) for s, job in zip(steps, old, strict=True) if job.fingerprint == studio_shoots.fingerprint(wanted[s["target_id"]], match)]
    if not ready:
        return {}
    if any(len(job.receipt.get("items", [])) != 1 or not job.receipt["items"][0].get("asset_id") for _, job in ready):
        raise StudioError("evidence_changed", 409)
    assets = await actor.assets(db, pid, {child.receipt["items"][0]["asset_id"] for _, child in ready})
    result: dict[str, Retained] = {}
    for step, child in ready:
        if child.receipt.get("reservation") != origin or child.revision_id != plan.revision_id or step.get("reused") or child.scope["cost"]["calls"]:
            raise StudioError("mission_scope", 409)
        item = child.receipt["items"][0]
        clip = candidate(child, 0, assets[item["asset_id"]])
        report = item.get("inspection") or {}
        if (
            studio_shoots.status(child) != "complete"
            or clip.target != step["target_id"]
            or clip.frames != clip.expected
            or report.get("status") != "checked"
            or report.get("frames") != clip.frames
            or any(report.get(k) != v for k, v in clip.stamp().items())
        ):
            raise StudioError("evidence_changed", 409)
        result[clip.target] = Retained(studio_shoots.view(child), {"batch_id": origin, **clip.stamp()})
    return result
