"""Use the Studio job lease as the sole authority for each local Blender transition."""

import asyncio
import logging
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from agent.sandbox.production import broker, policy
from api.db.db_models import StudioJob, async_db_connection
from api.db.services import studio_assets, studio_surfaces, studio_team
from api.db.services import studio_performance as performance
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, required
from api.media import studio_bake
from api.media import studio_storage as storage
from api.media.studio_protocol import Bake, Cut, Name, Strict, StudioError
from api.skills.usage import Hash
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_capacity = LoopLocalSemaphore(1)
_log = logging.getLogger(__name__)


class Keep(Strict):
    title: Name
    sha256: Hash


def progress(job: StudioJob, step: str, done: int, steps: Json) -> Json:
    p = job.payload["production"]
    frames = p["source"]["frames"]
    # Only render_frames sends frame progress. Preserve its verified count
    # during export, including the checkpoint a client sees on reconnect.
    if steps.get("render_frames", {}).get("receipt", {}).get("completed") == frames:
        done = frames
    return {"quality": p["quality"], "source": digest(p["source"]), "plan_id": p["plan_id"], "stage": step, "done": done, "frames": frames, "steps": steps}


async def eligible(db: AsyncSession, owner: Actor, job: StudioJob, *, check_bytes: bool = False) -> tuple[Bake, str, dict[str, bytes]]:
    body = Bake.model_validate(job.payload["production"])
    if job.fingerprint != digest(["performance", body.model_dump()]) or not policy.valid_identity(job.payload["blender"]):
        raise StudioError("performance_changed", 409)
    rev = await owner.revision(db, job.project_id, job.revision_id)
    if (await owner.branch(db, job.project_id, rev.branch_id)).head != rev.number:
        raise StudioError("revision_changed", 412)
    if job.payload["blender"]["pins"] != [body.pin.model_dump()] or job.payload["blender"]["asset"] != body.asset or job.payload["blender"]["profile"]["rig"] != body.source.rig:
        raise StudioError("performance_changed", 409)
    guides = await performance.authority(db, owner, job, check_bytes=check_bytes)
    doc = Cut.model_validate(rev.document)
    await performance.verify_take(db, owner, job.project_id, body, doc, job.payload["blender"])
    return body, doc.format, guides


async def checkpoint(job: StudioJob, view: Json) -> None:
    from api.db.services import studio_jobs

    async with async_db_connection() as db:
        row = await studio_jobs.find(db, Actor(job.tenant_id, job.owner_id), job.project_id, job.id, lock=True)
        if row.lease != job.lease or studio_jobs.state(row) != "running":
            raise StudioError("job_interrupted", 409)
        row.result = {"bake": view}
        await db.commit()


async def invoke(session: broker.Session, job: StudioJob, step: str, stop: threading.Event, steps: Json) -> Json:
    last = 0
    frames = session.spec["source"]["frames"]

    async def update(progress: float, total: float | None, message: str | None) -> None:
        nonlocal last
        if step == "render_frames" and message == step and total == frames:
            last = min(frames, max(last, int(progress)))

    await checkpoint(job, progress(job, step, 0, steps))
    call = asyncio.create_task(session.call(step, progress=update))
    try:
        while not call.done():
            if stop.is_set():
                raise StudioError("job_interrupted", 409)
            finished, _ = await asyncio.wait({call}, timeout=1)
            if not finished:
                await checkpoint(job, progress(job, step, last, steps))
        return await call
    finally:
        if not call.done():
            call.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await call


def save(folder: Path, space: str, pending: list[Json], report: Json) -> Json:
    movie_frames = report["source"]["frames"]
    archive, movie = studio_bake.assemble(folder, movie_frames, report)
    return {"file": storage.put(space, archive, "application/zip", pending), "movie": storage.put(space, movie, "video/mp4", pending)}


async def render(owner: Actor, job: StudioJob, space: str, pending: list[Json], stop: threading.Event) -> Json:
    async with async_db_connection() as db:
        body, layout, guides = await eligible(db, owner, job, check_bytes=True)
        pictures = await studio_surfaces.approved(db, owner, job, body.source)
        await db.commit()
    home = performance.root()
    model = await studio_surfaces.fit(home, space, body.asset, body.source, pictures)
    spec = performance.spec(job, body.source, layout, body.quality, model=model)
    steps: Json = {}
    try:
        async with asyncio.timeout(policy.DEADLINE), _capacity, broker.connect(home, spec, guides, model) as stage:
            await stage.call("job_status")
            for step in policy.STEPS:
                async with async_db_connection() as db:
                    await performance.authority(db, owner, job)
                    await db.commit()
                steps[step] = await invoke(stage, job, step, stop, steps)
            status = await stage.call("job_status")
            if status["steps"] != list(policy.STEPS) or status["done"] != body.source.frames:
                raise StudioError("delivery_failed")
            await checkpoint(job, progress(job, "assemble", body.source.frames, steps))
            trace = stage.trace()
            report = {
                "job": job.id,
                "revision": job.revision_id,
                "clip": body.clip_id,
                "plan": body.plan_id,
                "source": spec["source"],
                "quality": body.quality,
                "format": layout,
                "mcp": trace,
                "steps": steps,
            }
            files = await finish_owned_work(asyncio.to_thread(save, stage.path, space, pending, report))
            return {**files, "bake": {**progress(job, "complete", body.source.frames, steps), "mcp": trace, "movie_sha256": files["movie"]["sha256"]}}
    except TimeoutError:
        raise StudioError("job_interrupted", 409) from None
    except broker.Unavailable:
        # Keep resumable render output. Re-authorization and digest checks still
        # run for every resume. A setup failure has no checkpoint to restore.
        if "animate_scene" in steps:
            raise StudioError("job_interrupted", 409) from None
        raise StudioError("engine_unavailable", 503) from None


async def cleanup(run: str) -> None:
    try:
        await finish_owned_work(asyncio.to_thread(broker.discard, performance.root(), run))
    except OSError as exc:
        _log.warning("Studio render cleanup incomplete type=%s", type(exc).__name__)


async def completed(db: AsyncSession, actor: Actor, pid: str, jid: str, *, allow_film: bool = False) -> StudioJob:
    job = await required(db, actor.rows(StudioJob).where(StudioJob.id == jid, StudioJob.project_id == pid))
    await studio_team.check_owner(db, actor)
    if job.state != "complete" or ("production" not in job.payload and not (allow_film and "scenes" in job.payload)) or "movie" not in job.result:
        raise StudioError("delivery_missing", 404)
    return job


async def preview(db: AsyncSession, owner: Actor, pid: str, jid: str, header: str | None, head: bool) -> Response:
    job = await completed(db, owner, pid, jid, allow_film=True)
    await db.commit()
    return await storage.content(storage.bucket(owner.tenant_id, owner.owner_id), job.result["movie"], header, head)


@dataclass(frozen=True, slots=True)
class Guard:
    jid: str
    sha256: str

    async def validate(self, db: AsyncSession, owner: Actor, pid: str) -> None:
        job = await completed(db, owner, pid, self.jid)
        if job.result["movie"]["sha256"] != self.sha256:
            raise StudioError("performance_changed", 409)


async def keep(db: AsyncSession, owner: Actor, pid: str, jid: str, body: Keep) -> Json:
    job = await completed(db, owner, pid, jid)
    if job.result["movie"]["sha256"] != body.sha256:
        raise StudioError("performance_changed", 409)
    await db.commit()
    origin = {"kind": "performance", "source_id": jid, "revision_id": job.revision_id, "clip_id": job.payload["clip_id"], "motion": job.result["bake"]["source"]}
    with TemporaryDirectory(prefix="studio-movie-") as folder:
        path = Path(folder) / "Scene.mp4"
        space = storage.bucket(owner.tenant_id, owner.owner_id)
        await finish_owned_work(asyncio.to_thread(storage.restore, space, job.result["movie"], path))
        return await studio_assets.keep_render(db, owner, pid, "performance_" + jid, body.title, origin, await asyncio.to_thread(path.read_bytes), Guard(jid, body.sha256))
