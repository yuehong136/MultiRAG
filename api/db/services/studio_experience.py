"""Studio experience is a projection of approved shots and existing private editions, not another registry."""

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioShoot, StudioSkill
from api.db.services import studio_evidence, studio_shoots, studio_skills, studio_store
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, required
from api.media.studio_direction import Direction, bind, locate
from api.media.studio_experience import Capture, Language, Portable, portable, recorded
from api.media.studio_protocol import Cut, StudioError
from api.media.studio_recipe import Camera, Controls, Package, Rehearse, Titles
from api.media.studio_skill_compile import compile_trial
from api.skills.usage import checksum


async def _current(db: AsyncSession, actor: Actor, pid: str, rid: str, match: str | None) -> Cut:
    studio_skills.require(actor)
    current = await actor.revision(db, pid, rid)
    studio_store.etag_match(current, match)
    if (await actor.branch(db, pid, current.branch_id)).head != current.number:
        raise StudioError("revision_changed", 412)
    return Cut.model_validate(current.document)


async def _owned(db: AsyncSession, actor: Actor, edition: str, series: str | None = None) -> StudioSkill:
    # Writers lock the stable series root. An old or shared edition is never a new export grant.
    studio_skills.require(actor)
    own = actor.rows(StudioSkill).where(StudioSkill.id == edition, StudioSkill.visibility != "retired")
    if series:
        own = own.where(StudioSkill.series_id == series)
    item = await required(db, own)
    if item.binding:
        raise StudioError("skill_export_unsupported", 409)
    await required(db, actor.rows(StudioSkill).where(StudioSkill.id == item.series_id).with_for_update(read=True))
    if not await db.scalar(studio_skills.available(actor).where(StudioSkill.id == edition)):
        raise StudioError("skill_changed", 409)
    return item


async def _plate(db: AsyncSession, actor: Actor, pid: str, job: StudioShoot, spec: Direction) -> Json:
    """Preview on the pre-camera input, never by moving the already rendered video a second time."""
    before = await actor.revision(db, pid, job.revision_id)
    doc = Cut.model_validate(before.document)
    target, ids = bind(doc, spec)
    if target.track != "v1" or not target.source or ids != {target.source} or target.source != job.scope.get("source_id"):
        raise StudioError("evidence_changed", 409)
    material = (await actor.assets(db, pid, ids))[target.source]
    if digest({material.id: material.files["proxy"]["sha256"]}) != job.scope.get("materials") or material.kind not in ("image", "video"):
        raise StudioError("evidence_changed", 409)
    return {
        "asset_id": material.id,
        "digest": material.digest,
        "in_frame": target.offset + spec.start if material.kind == "video" else 0,
        "format": doc.format,
        "fit": target.fit,
        "crop": spec.crop,
    }


async def capture(db: AsyncSession, actor: Actor, pid: str, body: Capture, match: str | None) -> Json:
    doc = await _current(db, actor, pid, body.revision_id, match)
    target = locate(doc, body.target_id, read_only=True)
    if target.track != "v1" or not target.source:
        raise StudioError("skill_capture_unavailable", 409)
    asset = (await actor.assets(db, pid, {target.source}))[target.source]
    source = asset.origin
    if asset.kind != "video" or source.get("kind") != "shoot" or source.get("action") != "camera" or not source.get("source_id"):
        raise StudioError("skill_capture_unavailable", 409)
    receipt = await studio_shoots.find(db, actor, pid, source["source_id"])
    items = receipt.receipt["items"]
    if receipt.state != "complete" or receipt.model_id or len(items) != 1:
        raise StudioError("skill_capture_unavailable", 409)
    evidence = studio_evidence.candidate(receipt, 0, asset)
    spec = Direction.model_validate(receipt.scope["direction"])
    if spec.revision_id != receipt.revision_id or spec.frames != evidence.frames or spec.action != "camera":
        raise StudioError("skill_capture_unavailable", 409)
    original = None
    if spec.skill:
        if receipt.scope.get("skill", {}).get("series_id"):
            await _owned(db, actor, spec.skill.source)
        recipe, stamp = await studio_skills.resolve(db, actor, spec.skill.source, None)
        if not isinstance(recipe, Camera) or stamp != receipt.scope.get("skill"):
            raise StudioError("skill_changed", 409)
        original = recipe
    projected = recorded(spec, original)
    # A trim crops a cosine ease, which cannot generally be represented as the
    # same ease between new endpoints. Return the complete move and expose the used interval.
    return {
        **body.model_dump(),
        "asset_id": asset.id,
        "shoot_id": receipt.id,
        "asset_digest": asset.digest,
        "frames": spec.frames,
        "offset": target.offset,
        "used": target.length,
        "camera": projected.model_dump(),
        "plate": await _plate(db, actor, pid, receipt, spec),
        "controls": spec.skill.controls.model_dump() if spec.skill else None,
        "dispatches": 0,
    }


async def kit(db: AsyncSession, actor: Actor, series: str, edition: str, language: Language) -> tuple[StudioSkill, Portable]:
    item = await _owned(db, actor, edition, series)
    return item, portable(studio_skills.package(item), item.number, item.series_id, language)


async def guide(db: AsyncSession, actor: Actor, series: str, edition: str, language: Language) -> Json:
    item, bundle = await kit(db, actor, series, edition, language)
    return {**bundle.describe(), "edition_id": item.id, "number": item.number, "digest": checksum(studio_skills.package(item).model_dump())}


def _comparison(package: Package, invocation: Rehearse, doc: Cut) -> Json:
    # Only compile local recipes. No quote, render, data restoration or paid adapter.
    if not isinstance(package.recipe, (Camera, Titles)):
        raise StudioError("skill_export_unsupported", 409)
    spec = compile_trial(package.recipe, invocation)
    bind(doc, spec)
    return {"keys": [k.model_dump() for k in spec.keys], "captions": [v.caption for v in spec.variants if v.caption]}


async def _outcomes(db: AsyncSession, actor: Actor, pid: str, cut: Cut, ids: list[str], camera: bool) -> dict[str, Json]:
    # Adoption here means a returned take is actually on this saved cut.
    # A matching string in a text layer is not sufficient evidence of provenance.
    selected = cut.selected()
    active = {selected[c.take_id] for c in cut.clips if c.take_id}
    skill = StudioShoot.scope["skill"]["id"].astext
    direction = StudioShoot.scope["direction"]
    adjusted = (direction["skill"]["controls"] != Controls().model_dump()) | direction["crop"].astext.is_not(None)
    output = StudioShoot.receipt["items"][0]["asset_id"].astext
    complete = StudioShoot.state == "complete"
    stmt = (
        actor.rows(StudioShoot)
        .where(
            StudioShoot.project_id == pid,
            StudioShoot.approval_id.is_not(None),
            StudioShoot.model_id.is_(None),
            skill.in_(ids),
        )
        .with_only_columns(
            skill,
            func.count(),
            func.count().filter(complete),
            func.count().filter(adjusted),
            func.count().filter(complete, output.in_(active)),
        )
        .group_by(skill)
    )
    return {key: {"approved": total, "completed": done, "adjusted": changed, "on_cut": kept if camera else None} for key, total, done, changed, kept in (await db.execute(stmt)).all()}


async def compare(db: AsyncSession, actor: Actor, pid: str, trial: Rehearse, match: str | None) -> Json:
    doc = await _current(db, actor, pid, trial.revision_id, match)
    if trial.model_id or len(trial.skill.source) != 32:
        raise StudioError("skill_export_unsupported", 409)
    head = await _owned(db, actor, trial.skill.source)
    current = studio_skills.package(head)
    active = _comparison(current, trial, doc)
    previous = await db.scalar(
        actor.rows(StudioSkill).where(
            StudioSkill.series_id == head.series_id,
            StudioSkill.number == head.number - 1,
            StudioSkill.visibility != "retired",
        )
    )
    old: Json | None = None
    ids = [head.id]
    if previous and not previous.binding and previous.recipe["tool"] == current.recipe.tool:
        prior = studio_skills.package(previous)
        old = {"id": previous.id, "number": previous.number, "digest": checksum(prior.model_dump())}
        ids.append(previous.id)
        try:
            old.update(_comparison(prior, trial, doc))
        except StudioError as failure:
            old["problem"] = failure.code
    outcomes = await _outcomes(db, actor, pid, doc, ids, isinstance(current.recipe, Camera))
    result = {"id": head.id, "number": head.number, "digest": checksum(current.model_dump()), **active}
    return {
        "revision_id": trial.revision_id,
        "target_id": trial.target_id,
        "start": trial.start,
        "end": trial.end,
        "crop": trial.crop,
        "format": doc.format if current.recipe.tool == "camera/1" else doc.board.format,
        "dispatches": 0,
        "current": result,
        "previous": old,
        "outcomes": outcomes,
    }
