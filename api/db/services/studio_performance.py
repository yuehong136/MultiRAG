"""P9 takes use one verified Skill Asset and one StudioJob authority, including after a restart."""

import asyncio
import shutil
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.sandbox.production import broker, policy
from api.db.db_models import Skill, SkillSpace, SkillVersion, StudioJob, async_db_connection
from api.db.services import studio_planner, studio_skills, studio_team
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, required
from api.media import studio_blocking as blocking
from api.media.studio_protocol import Bake, Cut, Plan, StudioError
from api.model_gateway.pricing import ModelPrice
from api.skills import resolve, usage
from api.skills.schemas import SkillError
from api.skills.service import BACKEND
from api.skills.space_access import visible_root
from api.skills.usage import Address, Pin, Use
from common.app_config import get_app_config
from common.asyncio_utils import finish_owned_work


def enabled(actor: Actor) -> bool:
    conf = get_app_config().creative_studio
    return bool(
        actor.production()
        and studio_skills.enabled(actor)
        and studio_team.enabled(actor)
        and usage.enabled(actor.tenant_id, "activation")
        and conf.blender_root
        and (actor.tenant_id in conf.blender or "*" in conf.blender)
    )


def root() -> Path:
    return Path(get_app_config().creative_studio.blender_root)


def ready() -> bool:
    try:
        return bool(policy.compatible(root()) and shutil.which("ffmpeg") and shutil.which("ffprobe"))
    except OSError:
        return False


async def options(db: AsyncSession, actor: Actor, pid: str) -> Json:
    await actor.project(db, pid)
    if not enabled(actor):
        return {"available": False}
    await studio_team.check_owner(db, actor)
    if not await asyncio.to_thread(ready):
        return {"available": False, "reason": "engine_unavailable"}
    stmt = (
        select(SkillSpace.id, Skill.id, SkillVersion.id)
        .join_from(Skill, SkillSpace, Skill.space_id == SkillSpace.id)
        .join(SkillVersion, Skill.active_version_id == SkillVersion.id)
        .where(
            SkillSpace.tenant_id == actor.tenant_id,
            Skill.tenant_id == actor.tenant_id,
            SkillVersion.tenant_id == actor.tenant_id,
            SkillSpace.backend_owner == BACKEND,
            visible_root(actor.owner_id),
            SkillSpace.state == "active",
            Skill.state == "active",
            SkillVersion.state == "installed",
            SkillVersion.skill_id == Skill.id,
            Skill.name == policy.SKILL,
            SkillVersion.version == policy.VERSION,
            SkillVersion.content_digest == policy.skill_digest(),
            SkillVersion.file_count == 1,
        )
        .order_by(SkillSpace.id, Skill.id)
        .limit(1)
    )
    row = (await db.execute(stmt)).one_or_none()
    if not row:
        return {"available": False, "reason": "performance_skill_missing"}
    pin = Pin(provider="assets", space_id=row[0], skill_id=row[1], version_id=row[2], version=policy.VERSION, digest=policy.skill_digest())
    return {
        "available": True,
        "pin": pin.model_dump(),
        "skill": policy.SKILL,
        "engine": policy.ENGINE,
        "max_frames": policy.MAX_FRAMES,
        "guide": policy.SCRIPT.read_text(encoding="utf8"),
        "build": policy.build(),
        "asset": policy.FIGURE,
    }


async def authority(db: AsyncSession, actor: Actor, pin: Pin, *, check_bytes: bool = False, lock: bool = False) -> None:
    if not enabled(actor):
        raise StudioError("performance_disabled", 403)
    await studio_team.check_owner(db, actor)
    if pin.provider != "assets" or pin.digest != policy.skill_digest() or pin.version != policy.VERSION:
        raise StudioError("performance_skill_changed", 409)
    try:
        if check_bytes:
            choices = await resolve.activate(db, actor, "studio", [Use(pin=pin)], lock=lock)
            if len(choices) != 1 or choices[0].name != policy.SKILL or choices[0].context["instructions"].encode() != policy.SCRIPT.read_bytes():
                raise StudioError("performance_skill_changed", 409)
        else:
            active, name, _ = await resolve.active(db, actor, Address(provider="assets", space_id=pin.space_id, skill_id=pin.skill_id), lock=lock)
            if pin != active or name != policy.SKILL:
                raise StudioError("performance_skill_changed", 409)
    except SkillError:
        raise StudioError("performance_skill_changed", 409) from None


async def approve(db: AsyncSession, actor: Actor, source: blocking.Performance, pin: Pin) -> Json:
    if source.frames > policy.MAX_FRAMES:
        raise StudioError("performance_too_long", 413)
    await authority(db, actor, pin, check_bytes=True, lock=True)
    if not await asyncio.to_thread(ready):
        raise StudioError("engine_unavailable", 503)
    return {"pin": pin.model_dump(), "build": policy.build(), "skill": pin.digest, "asset": policy.FIGURE, "engine": policy.ENGINE}


def spec(job: StudioJob, source: blocking.Performance, layout: str, quality: str, request: blocking.Rehearsal | None = None) -> Json:
    identity = job.payload["blender"]
    if not policy.valid_identity(identity):
        raise StudioError("performance_skill_changed", 409)
    return {
        "run": job.id,
        "purpose": "plan" if request else "production",
        **{k: identity[k] for k in ("skill", "build", "asset", "engine")},
        "source": source.model_dump(),
        "format": layout,
        "quality": quality,
        "rest": {k: v[2] for k, v in blocking.CONTROLS.items()},
        "limits": {k: list(blocking.CONTROLS[k][:2]) for k in request.writable()} if request else {},
        "binding": digest([job.tenant_id, job.owner_id, job.project_id, job.revision_id, job.payload["clip_id"], job.fingerprint]),
    }


def functions(session: broker.Session) -> list[Json]:
    return [{"name": name, "description": session.tools[name].description, "parameters": session.tools[name].input_schema} for name in broker.PROPOSALS]


async def direct(actor: Actor, job: StudioJob, plan: Plan, doc: Cut, config: Json, price: ModelPrice | None, content: Json) -> Json:
    motion, pin = plan.motion, plan.blender
    if not pin or not motion:
        raise StudioError("invalid_plan")
    request = spec(job, motion.source, doc.format, "review", motion)
    home = root()
    result: Json = {}
    try:
        async with broker.connect(home, request) as stage:
            async with async_db_connection() as db:
                await authority(db, actor, pin, check_bytes=True)
                revision = await actor.revision(db, job.project_id, job.revision_id)
                if (await actor.branch(db, job.project_id, revision.branch_id)).head != revision.number:
                    raise StudioError("revision_changed", 412)
                await db.commit()
            actor.require(True)
            context = {**content, "scene": {k: stage.scene[k] for k in ("rig", "format", "armor", "ribbon", "pinned")}}
            rules = blocking.INSTRUCTIONS + "\n\n" + stage.instructions + "\nUse one discovered tool. Prefer stage_performance unless the director requests a sketch only."
            tool, raw, meter = await studio_planner.choose(config, context, rules, functions(stage))
            result = await studio_planner.bill(plan.model_id, meter, price)
            if tool not in broker.PROPOSALS:
                raise StudioError("invalid_proposal")
            patch = blocking.candidate(raw, motion)
            response = await stage.call(tool, blocking.Direction.model_validate_json(raw).model_dump())
            proposed = motion.source.model_dump()
            proposed["tracks"].update(patch["tracks"])
            if response["tracks"] != patch["tracks"] or response["approval"] != digest(proposed) or response["steps"] != (list(policy.STEPS) if tool == "stage_performance" else []):
                raise StudioError("invalid_proposal")
            result.update(patch=patch, directive={**stage.trace(), "tool": tool, "approval": response["approval"], "steps": response["steps"]})
    except StudioError as err:
        return {**result, "error": err.code}
    except broker.Unavailable:
        return {**result, "error": "engine_unavailable"}
    finally:
        await finish_owned_work(asyncio.to_thread(broker.discard, home, job.id))
    return result


async def verify_take(db: AsyncSession, actor: Actor, pid: str, body: Bake, doc: Cut, identity: Json) -> None:
    target = next((c for c in doc.clips if c.id == body.clip_id), None)
    if not target or target.frames != body.source.frames:
        raise StudioError("invalid_plan")
    if target.locked:
        raise StudioError("placement_locked", 409)
    if body.plan_id:
        plan = await required(db, actor.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.id == body.plan_id, StudioJob.kind == "plan", StudioJob.state == "complete"))
        directive = plan.result.get("directive", {})
        if (
            plan.revision_id != body.revision_id
            or plan.payload.get("blender") != identity
            or plan.payload.get("clip_id") != target.id
            or directive.get("tool") != "stage_performance"
            or directive.get("approval") != digest(body.source.model_dump())
        ):
            raise StudioError("performance_changed", 409)


async def recheck(db: AsyncSession, actor: Actor, job: StudioJob) -> None:
    identity = job.payload["blender"]
    if not policy.valid_identity(identity):
        raise StudioError("performance_skill_changed", 409)
    await authority(db, actor, Pin.model_validate(identity["pin"]), lock=True)
