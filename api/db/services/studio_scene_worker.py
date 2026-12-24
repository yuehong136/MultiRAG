"""Advance one approved checkpoint at a time. A paid step is never reissued on lease loss."""

import asyncio
import logging
import threading
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset, StudioSceneRun, async_db_connection
from api.db.services import studio_dailies as models
from api.db.services import studio_runs as runs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view
from api.media import studio_storage as storage
from api.media.studio_batch import Selection, approved, find_cue
from api.media.studio_codec import prepare
from api.media.studio_handoff import Media, budget, deliver, selected
from api.media.studio_protocol import Cut, StudioError
from api.media.studio_sequence import isolate
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_log = logging.getLogger(__name__)
_slots = LoopLocalSemaphore(3)


@dataclass(frozen=True, slots=True)
class Worker:
    actor: Actor
    pid: str
    rid: str
    lease: str

    @property
    def space(self) -> str:
        return storage.bucket(self.actor.tenant_id, self.actor.owner_id)

    async def locked(self, db: AsyncSession) -> StudioSceneRun | None:
        row = await runs.find(db, self.actor, self.pid, self.rid, lock=True)
        if row.lease != self.lease or row.state not in runs.ACTIVE or runs.expired(row):
            return None
        return row


@dataclass(frozen=True, slots=True)
class Task:
    spec: Selection
    doc: Cut
    step: Json
    index: int
    route: models.Route | None


async def _claim(worker: Worker) -> Task | None:
    actor = worker.actor
    async with async_db_connection() as db:
        await actor.project(db, worker.pid, lock=True)
        row = await worker.locked(db)
        if not row or row.state not in ("running", "queued"):
            return None
        receipt = deepcopy(row.receipt)
        steps = receipt["steps"]
        i = runs.pending(steps)
        if any(s["state"] == "active" for s in steps) or i >= receipt["until"]:
            return None
        try:
            spec = approved(row.scope["selection"])
            doc = await runs.current(db, actor, worker.pid, row.revision_id)
            route = await models.resolve(db, actor, spec)
            if (route.fingerprint if route else None) != row.scope["registration"]:
                raise StudioError("model_unavailable", 409)
        except StudioError as exc:
            row.state = "paused"
            row.receipt = {**receipt, "error": exc.code}
            row.lease = row.due_at = None
            row.updated_at = now()
            await db.commit()
            return None
        steps[i]["state"] = "active"
        row.receipt = receipt
        row.state = "running"
        row.updated_at = now()
        row.due_at = now() + runs.LEASE
        await db.commit()
        return Task(spec, doc, steps[i], i, route)


async def _heartbeat(worker: Worker, stop: threading.Event) -> None:
    try:
        while True:
            await asyncio.sleep(25)
            async with async_db_connection() as db:
                row = await worker.locked(db)
                if not row:
                    stop.set()
                    return
                row.due_at = now() + runs.LEASE
                await db.commit()
    except Exception:
        stop.set()


async def _preview(worker: Worker, task: Task, pending: list[Json], stop: threading.Event) -> Json:
    single = isolate(task.doc, task.step["target_id"])
    async with async_db_connection() as db:
        prior = (await runs.cache(db, worker.actor, worker.pid)).get(task.step["media_key"])
        rows = await worker.actor.assets(db, worker.pid, selected(single))
        media = {k: Media(asset_view(a), a.files) for k, a in rows.items()}
        budget(single, "review", media)
        await db.commit()

    def check() -> None:
        if stop.is_set():
            raise StudioError("job_interrupted", 409)

    def produce() -> Json:
        with TemporaryDirectory(prefix="studio-scene-") as folder:
            root = Path(folder)
            check()
            if prior:
                try:
                    storage.restore(worker.space, prior, root / "cache.mp4")
                    return {"file": prior, "cached": True, "bytes": prior["bytes"]}
                except StudioError as exc:
                    if exc.code != "media_offline":
                        raise
            file = deliver(root, worker.space, "review", task.spec.revision_id, "Scene", single, media, check)
            check()
            meta = storage.put(worker.space, file, "video/mp4", pending)
            return {"file": meta, "cached": False, "bytes": meta["bytes"]}

    return await finish_owned_work(asyncio.to_thread(produce))


async def _voice(worker: Worker, task: Task, route: models.Route, pending: list[Json]) -> Json:
    voice = task.spec.voice
    assert voice
    cue = find_cue(task.doc, task.step["target_id"])
    with TemporaryDirectory(prefix="studio-voice-") as folder:
        path = Path(folder) / "voice"
        result = await models.speak(route, voice, cue.text, path)
        if "error" in result:
            return result

        def store() -> Json:
            media = prepare(path)
            if media.kind != "audio":
                raise StudioError("invalid_sound")
            files = {k: storage.put(worker.space, p, mime, pending) for k, (p, mime) in media.files.items()}
            return {"files": files, "properties": media.properties}

        # What the reading cost stays on the receipt whether or not its sound can be kept.
        try:
            result["audio"] = await finish_owned_work(asyncio.to_thread(store))
        except StudioError as exc:
            result["error"] = exc.code
        return result


async def _attach(db: AsyncSession, worker: Worker, task: Task, result: Json) -> None:
    data = result.pop("audio")
    files = data["files"]
    meta = files["original"]
    q = worker.actor.rows(StudioAsset).where(StudioAsset.project_id == worker.pid).with_only_columns(func.count(StudioAsset.id), func.sum(StudioAsset.size))
    count, total = (await db.execute(q)).one()
    if count >= 512 or (total or 0) + meta["bytes"] > 8 * 1024**3:
        result["error"] = "asset_limit"
        return
    item = StudioAsset(
        **worker.actor.fields(uuid4().hex, digest([worker.rid, task.index])),
        project_id=worker.pid,
        kind="audio",
        name=f"TTS · {task.spec.voice} · {worker.rid[:6]}-{task.index + 1}",
        digest=meta["sha256"],
        size=meta["bytes"],
        properties=data["properties"],
        files=files,
        origin={"kind": "voice", "source_id": task.step["target_id"], "revision_id": task.spec.revision_id},
    )
    db.add(item)
    result.update(asset_id=item.id, frames=data["properties"]["frames"])


async def _finish(worker: Worker, task: Task, result: Json, pending: list[Json]) -> bool:
    async with async_db_connection() as db:
        project = await worker.actor.project(db, worker.pid, lock=True)
        row = await worker.locked(db)
        if not row:
            return False
        receipt = deepcopy(row.receipt)
        step = receipt["steps"][task.index]
        if step["state"] != "active":
            return False
        if not models.enabled(worker.actor):
            result = {"error": "production_disabled"}
        if "file" in result and not result["cached"]:
            size = result["file"]["bytes"]
            if size + await runs.storage_used(db, worker.actor, worker.pid) > runs.MAX_STORAGE:
                result = {"error": "delivery_limit"}
            else:
                row.stored_bytes += size
        if "audio" in result:
            await _attach(db, worker, task, result)
            project.updated_at = now()
        error = result.get("error")
        step.update(result)
        step["state"] = "uncertain" if error == "dispatch_unknown" else "failed" if error else "ready"
        receipt["error"] = error
        row.receipt = receipt
        row.updated_at = now()
        advance = row.state == "running" and not error and task.index + 1 < receipt["until"]
        if advance:
            row.due_at = now() + runs.LEASE
        else:
            row.state = runs.state(row, receipt)
            row.lease = row.due_at = None
        await db.flush()
        if "file" in result or "asset_id" in result:
            pending.clear()
        await db.commit()
        return advance


async def _one(worker: Worker, task: Task, stop: threading.Event) -> bool:
    pending: list[Json] = []
    try:
        try:
            models.require(worker.actor)
            if task.route is None:
                result = await _preview(worker, task, pending, stop)
            elif task.spec.mode == "script":
                result = await models.review(task.route, task.doc, task.spec, task.step["target_id"])
            else:
                result = await _voice(worker, task, task.route, pending)
        except StudioError as exc:
            result = {"error": exc.code}
        except Exception as exc:
            _log.warning("Studio scene failed type=%s", type(exc).__name__)
            result = {"error": "dispatch_unknown" if task.route else "delivery_failed"}
        return await _finish(worker, task, result, pending)
    finally:
        if pending:
            await finish_owned_work(storage.discard(worker.space, pending))


async def run(actor: Actor, pid: str, rid: str, lease: str) -> None:
    worker = Worker(actor, pid, rid, lease)
    stop = threading.Event()
    try:
        async with _slots:
            beat = asyncio.create_task(_heartbeat(worker, stop))
            try:
                while not stop.is_set():
                    task = await _claim(worker)
                    if not task or not await _one(worker, task, stop):
                        return
            finally:
                beat.cancel()
                with suppress(asyncio.CancelledError):
                    await beat
    except Exception as exc:
        _log.warning("Studio scene interrupted type=%s", type(exc).__name__)
