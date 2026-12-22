"""An editorial package may use only the exact takes already adopted in the saved cut."""

import asyncio
import threading
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.ext.asyncio import AsyncSession

from agent.sandbox.interchange import runner
from agent.sandbox.production import policy
from api.db.db_models import StudioJob, async_db_connection
from api.db.services import studio_bakes, studio_performance, studio_team
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, asset_view, replay
from api.media import studio_handoff as handoff
from api.media import studio_scene_pack as pack
from api.media import studio_title
from api.media.studio_protocol import Cut, Export, ScenePack, SceneTitle, StudioError
from api.media.studio_render import MAX_RESULT
from api.skills.usage import Pin
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_capacity = LoopLocalSemaphore(1)
_previews = LoopLocalSemaphore(2)


async def title_proof(db: AsyncSession, owner: Actor, pid: str, revision: str, body: SceneTitle) -> bytes:
    snapshot = await owner.revision(db, pid, revision)
    await studio_team.check_owner(db, owner)
    if not studio_performance.enabled(owner) or not studio_performance.grants(owner, pid):
        raise StudioError("studio_disabled", 403)
    layout = Cut.model_validate(snapshot.document).format
    await db.commit()
    async with _previews:
        return await finish_owned_work(asyncio.to_thread(studio_title.lettering, layout, body))


@dataclass(frozen=True, slots=True)
class Frozen:
    takes: list[pack.Take]
    media: dict[str, handoff.Media]
    stamp: str


async def authorize(db: AsyncSession, owner: Actor, pid: str, doc: Cut, options: ScenePack, *, verify: bool = False, lock: bool = False) -> Frozen:
    await studio_team.check_owner(db, owner)
    if not studio_performance.enabled(owner) or not await asyncio.to_thread(runner.available, studio_performance.root()):
        raise StudioError("engine_unavailable", 503)
    if len(options.jobs) != len(doc.clips) or doc.duration() > 8 * policy.MAX_FRAMES:
        raise StudioError("scene_range", 409)
    current = doc.selected()
    selected = await owner.assets(db, pid, handoff.selected(doc))
    inputs = {key: handoff.Media(asset_view(item), item.files) for key, item in selected.items()}
    handoff.budget(doc, "review", inputs)
    takes = []
    checked = set()
    for clip, jid in zip(doc.clips, options.jobs, strict=True):
        if not clip.take_id or not clip.performance:
            raise StudioError("scene_outdated", 409)
        asset = selected[current[clip.take_id]]
        job = await studio_bakes.completed(db, owner, pid, jid)
        source = clip.performance.model_dump()
        bake = job.result["bake"]
        body = job.payload["production"]
        movie = job.result["movie"]["sha256"]
        prior = job.payload["blender"]
        expected = {"kind": "performance", "source_id": jid, "revision_id": job.revision_id, "clip_id": clip.id, "motion": digest(source)}
        if not (
            asset.kind == "video"
            and asset.origin == expected
            and asset.digest == movie == bake["movie_sha256"]
            and job.payload["clip_id"] == clip.id
            and job.fingerprint == digest(["performance", body])
            and body["source"] == source
            and bake["source"] == expected["motion"]
            and prior["asset"] == bake["mcp"]["asset"]
            and prior["build"] == bake["mcp"]["build"]
            and prior["pins"] == [body["pin"]]
            and int(asset.properties["frames"]) == clip.performance.frames
            and clip.in_frame + clip.frames <= clip.performance.frames
        ):
            raise StudioError("scene_outdated", 409)
        # A completed, immutable take can outlive a renderer upgrade. Never
        # replay an older engine. Re-authorize the exact character and Skill.
        approval = digest(prior)
        if approval not in checked:
            allowed, _ = await studio_performance.authorized(db, owner, pid, clip.performance.rig, prior["asset"], [Pin.model_validate(body["pin"])], check_bytes=verify, lock=lock)
            if any(allowed[k] != prior[k] for k in ("pins", "methods", "profile", "asset")):
                raise StudioError("performance_skill_changed", 409)
            checked.add(approval)
        takes.append(pack.Take(jid, clip.id, asset.id, source, movie, job.result["file"], bake["mcp"], bake["steps"], job.revision_id))
    if sum(t.archive["bytes"] for t in takes) + sum(i.files["proxy"]["bytes"] for i in inputs.values()) > MAX_RESULT:
        raise StudioError("delivery_limit", 413)
    stamp = digest([runner.fingerprint(), [t.archive["sha256"] for t in takes], digest(doc.model_dump())])
    return Frozen(takes, inputs, stamp)


async def reserve(db: AsyncSession, owner: Actor, pid: str, doc: Cut, request: ScenePack) -> Json:
    approved = await authorize(db, owner, pid, doc, request)
    return {"scenes": request.model_dump(), "approval": approved.stamp, "frames": doc.duration()}


async def recheck(db: AsyncSession, owner: Actor, job: StudioJob, *, verify: bool = False, lock: bool = False) -> tuple[Frozen, Cut, ScenePack, str]:
    options = ScenePack.model_validate(job.payload["scenes"])
    body = Export(kind="package", revision_id=job.revision_id, scenes=options)
    replay(job, digest(["package", body.model_dump()]))
    rev = await owner.revision(db, job.project_id, job.revision_id)
    doc = Cut.model_validate(rev.document)
    approved = await authorize(db, owner, job.project_id, doc, options, verify=verify, lock=lock)
    if approved.stamp != job.payload["approval"] or job.payload["frames"] != doc.duration():
        raise StudioError("scene_outdated", 409)
    return approved, doc, options, rev.label


def progress(job: StudioJob, step: str, done: int) -> Json:
    request = job.payload["scenes"]
    return {"stage": step, "done": done, "total": len(request["jobs"]), "frames": job.payload["frames"], "titled": bool(request["title"])}


async def checkpoint(job: StudioJob, step: str, done: int) -> None:
    from api.db.services import studio_jobs

    async with async_db_connection() as db:
        row = await studio_jobs.find(db, Actor(job.tenant_id, job.owner_id), job.project_id, job.id, lock=True)
        if row.lease != job.lease or studio_jobs.state(row) != "running":
            raise StudioError("job_interrupted", 409)
        row.result = {"scenes": progress(row, step, done)}
        await db.commit()


async def deliver(owner: Actor, job: StudioJob, space: str, pending: list[Json], stop: threading.Event) -> Json:
    def check() -> None:
        if stop.is_set():
            raise StudioError("job_interrupted", 409)

    async with async_db_connection() as db:
        approved, doc, options, label = await recheck(db, owner, job, verify=True)
        await db.commit()
    home = studio_performance.root()
    total = len(approved.takes)
    audits: list[Json] = []
    with TemporaryDirectory(prefix="studio-assembly-") as folder:
        root = Path(folder).resolve()
        async with _capacity:
            for i, take in enumerate(approved.takes):
                check()
                path = root / f"S{i + 1:02d}"
                await checkpoint(job, "extract", i)
                await finish_owned_work(asyncio.to_thread(pack.restore, path, space, take, doc.format))
                for step in ("extract", "compose", "restore", "verify"):
                    check()
                    if step != "extract":
                        await checkpoint(job, step, i)
                    try:
                        await runner.invoke(home, path, step)
                    except runner.InvalidSkin as exc:
                        raise StudioError("scene_binding_failed", 409) from exc
                audits.append(pack.check_binding(take, policy.receipt_file(path / "Validation.json")))
            await checkpoint(job, "assemble", total)
            files, modes = await finish_owned_work(asyncio.to_thread(pack.prepare, root, space, doc, label, job.revision_id, options, approved.takes, approved.media, check))
            for audit, mode in zip(audits, modes, strict=True):
                audit["picture"] = mode
            await runner.invoke(home, root, "assemble")
            check()
            await checkpoint(job, "reopen", total)
            await runner.invoke(home, root, "reopen")
            readback = policy.receipt_file(root / "Readback.json")
            if readback["frames"] != doc.duration() or [s["clip"] for s in readback["cuts"]] != [t.clip for t in approved.takes]:
                raise StudioError("invalid_scene_bundle", 409)
            await checkpoint(job, "publish", total)
            result = await finish_owned_work(asyncio.to_thread(pack.finalize, root, space, files, pending, check, progress(job, "complete", total)))
            return {**result, "scene_checks": audits}
