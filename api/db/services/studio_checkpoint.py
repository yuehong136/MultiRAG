"""A crashed local render may finish under its original reservation. Provider dispatch is never replayed."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission, StudioShoot
from api.db.services import studio_inputs, studio_shoots
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json
from api.media.studio_direction import Approval, Direction
from api.media.studio_protocol import StudioError


def interrupted(batch: StudioMission, step: Json, child: StudioShoot) -> bool:
    """Only an expired, uncollected local operation with no effects at the provider boundary."""
    r = child.receipt
    scope = child.scope
    if batch.kind != "batch" or batch.scope["budget"]["calls"] or step.get("reused") or step["cost"]["calls"] or step["previous"]:
        return False
    if child.state not in studio_shoots.ACTIVE or child.due_at is None or child.due_at > now():
        return False
    if child.tenant_id != batch.tenant_id or child.owner_id != batch.owner_id or child.expires_at <= now() or batch.scope["expires"] <= now().timestamp():
        return False
    if r.get("stop") or r.get("read_only") or child.model_id or child.revision_id != batch.revision_id or child.project_id != batch.project_id:
        return False
    if r.get("reservation") != batch.id or child.id != step["shoot_id"] or child.approval_id != digest(["mission", batch.id, child.id]):
        return False
    if scope["direction"]["action"] not in ("camera", "layout") or scope["direction"]["target_id"] != step["target_id"] or scope["cost"] != step["cost"]:
        return False
    if r.get("limits", {}).get("max_calls") != 0 or not r.get("approval") or r.get("restart_count", 0) >= 3:
        return False
    # Fail closed on any new receipt shape. An uploaded output, staging key, remote
    # operation, billed request or intentional stop has its own reconciliation path.
    return r.get("items") in ([{"state": "waiting"}], [{"state": "running", "submitted": False}])


def projected(batch: StudioMission, step: Json, child: StudioShoot, *, recover: bool) -> Json:
    if recover and step["state"] == "active" and interrupted(batch, step, child):
        return {**step, "state": "pending", "restart_local": True}
    return {**step, "state": studio_shoots.status(child)}


async def verify(db: AsyncSession, actor: Actor, batch: StudioMission, step: Json, spec: Direction, child: StudioShoot, match: str) -> None:
    if child.expires_at <= now() or batch.scope["expires"] <= now().timestamp():
        raise StudioError("plan_expired", 409)
    if not interrupted(batch, step, child) or spec.model_id or spec.calls or spec.action not in ("camera", "layout"):
        raise StudioError("mission_replan", 409)
    if child.fingerprint != studio_shoots.fingerprint(spec, match) or not spec.skill or spec.skill.source != step["source"]:
        raise StudioError("plan_changed", 409)
    original = Approval(direction=spec, proof=studio_shoots.view(child)["proof"], **child.receipt["limits"])
    if digest(original.model_dump()) != child.receipt["approval"]:
        raise StudioError("plan_changed", 409)
    scene = await studio_inputs.scene(db, actor, batch.project_id, spec, match)
    if child.scope["plan_digest"] != digest(scene.plan):
        raise StudioError("plan_changed", 409)


async def resume_local(db: AsyncSession, actor: Actor, batch: StudioMission, step: Json, spec: Direction, child: StudioShoot, match: str) -> None:
    await verify(db, actor, batch, step, spec, child, match)
    await studio_shoots.capacity(db, actor, batch.project_id)
    # Never erase the first approval or mint a new request. A delayed copy of the
    # original queue message must not be able to claim this attempt.
    child.state = "queued"
    child.lease = None
    child.due_at = now() + studio_shoots.QUEUE_WINDOW
    child.receipt = {**child.receipt, "items": [{"state": "waiting"}], "restart_epoch": batch.epoch, "restart_count": child.receipt.get("restart_count", 0) + 1}
