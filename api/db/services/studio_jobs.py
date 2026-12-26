"""Durable project receipts and lease-checked publication. No paid retry after process loss."""

import asyncio
import logging
import shutil
import threading
from contextlib import suppress
from datetime import UTC, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.db.db_models import StudioJob, StudioRevision, async_db_connection
from api.db.services import studio_bakes as bakes
from api.db.services import studio_locomotion as gait
from api.db.services import studio_performance as performance
from api.db.services import studio_planner as planner
from api.db.services import studio_scene_packages as scenes
from api.db.services import studio_surfaces
from api.db.services import studio_team as team
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view, replay, required
from api.media import studio_blocking as blocking
from api.media import studio_storage as storage
from api.media.model_use import hold_registration
from api.media.studio_brief import Dispatch
from api.media.studio_codec import movie_poster, sha
from api.media.studio_exchange import check_map
from api.media.studio_handoff import Media, budget, deliver, selected
from api.media.studio_protocol import Bake, Cut, Exchange, Export, Plan, StudioError
from api.media.studio_takes import Ask
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_log = logging.getLogger(__name__)
QUEUE_WINDOW = timedelta(minutes=5)
_lease = timedelta(minutes=3)
_renders = LoopLocalSemaphore(2)
_plans = LoopLocalSemaphore(5)
_ACTIVE = ("queued", "running")


def state(job: StudioJob) -> str:
    return "interrupted" if job.state in _ACTIVE and job.due_at and job.due_at <= now() else job.state


def group_view(job: StudioJob) -> Json:
    """The first take of a pair holds the choice. The footsteps themselves are in the editable patch. A brief already keeps a digest under `group`.
    Until a take has its answer, the name and the footsteps only hold a place."""
    group = job.payload["pair"]
    return {
        **{k: group[k] for k in ("id", "key", "label")},
        "feet": {k: group["feet"][k] for k in ("origin", "digest")},
        **({"answered": False} if unanswered(job) else {}),
        **({"choice": job.payload["choice"]} if "choice" in job.payload else {}),
    }


def unanswered(job: StudioJob) -> bool:
    """Until the one paid answer is stored, both takes are a single piece of work."""
    return "pair" in job.payload and "acting" not in job.payload["pair"]


def view(job: StudioJob, *, detail: bool = False) -> Json:
    meta = job.result.get("file", {})
    return {
        "id": job.id,
        **({"attempt": digest(["studio-attempt/1", job.request_id])} if "motion" in job.payload or "production" in job.payload or "scenes" in job.payload else {}),
        "revision_id": job.revision_id,
        "kind": job.kind,
        **({"motion_phase": job.result.get("phase", "waiting")} if gait.numeric(job) and job.payload["motion"]["intent"] == "locomotion" and state(job) in (*_ACTIVE, "interrupted") else {}),
        **({"group": group_view(job)} if "pair" in job.payload else {}),
        "exchange": "exchange" in job.payload,
        "state": state(job),
        "created_at": job.created_at.astimezone(UTC),
        "model": job.payload.get("model"),
        "clip_id": job.payload.get("clip_id"),
        "items": job.result.get("items", []),
        **({"motion": {**job.payload["motion"], "patch": job.result.get("patch")}} if "motion" in job.payload else {}),
        **({"directive": job.result["directive"]} if "directive" in job.result else {}),
        **({"bake": job.result.get("bake") or bakes.progress(job, state(job), 0, {})} if "production" in job.payload else {}),
        **({"source": job.payload["production"]["source"]} if detail and "production" in job.payload else {}),
        **({"scene_checks": job.result["scene_checks"]} if detail and "scene_checks" in job.result else {}),
        **({"scene_title": job.payload["scenes"]["title"]} if detail and "scenes" in job.payload else {}),
        **({"scenes": job.result.get("scenes") or scenes.progress(job, state(job), 0)} if "scenes" in job.payload else {}),
        "error": job.result.get("error"),
        "bytes": meta.get("bytes"),
        "sha256": meta.get("sha256"),
        "tokens": job.result.get("tokens"),
        "cost_usd": job.result.get("cost_usd"),
        "price_source": job.result.get("price_source"),
    }


async def recent(db: AsyncSession, owner: Actor, pid: str, bid: str | None) -> Json:
    await owner.project(db, pid)
    query = owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.payload["review_id"].as_string().is_(None))
    if bid:
        await owner.branch(db, pid, bid)
        revisions = owner.rows(StudioRevision).with_only_columns(StudioRevision.id).where(StudioRevision.branch_id == bid)
        query = query.where(StudioJob.revision_id.in_(revisions))
    return {"items": [view(j) for j in await db.scalars(query.order_by(StudioJob.created_at.desc()).limit(50))]}


async def find(db: AsyncSession, owner: Actor, pid: str, jid: str, *, lock: bool = False) -> StudioJob:
    return await required(db, owner.rows(StudioJob).where(StudioJob.id == jid, StudioJob.project_id == pid), lock=lock)


async def together(db: AsyncSession, owner: Actor, job: StudioJob) -> list[StudioJob]:
    """Both takes, locked in one order whoever asks."""
    letter = StudioJob.payload["pair"]["key"].as_string()
    query = owner.rows(StudioJob).where(StudioJob.project_id == job.project_id, StudioJob.payload["pair"]["id"].as_string() == job.payload["pair"]["id"])
    return list(await db.scalars(query.order_by(letter).with_for_update().execution_options(populate_existing=True)))


async def ensure_available(db: AsyncSession, owner: Actor, pid: str, kind: str, group: str | None = None) -> None:
    query = owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.state.in_(_ACTIVE), StudioJob.due_at > now())
    if group:
        # The other take of the same pair is expected company.
        query = query.where(StudioJob.payload["pair"]["id"].as_string().is_distinct_from(group))
    if await db.scalar(query.where(StudioJob.kind == kind)):
        raise StudioError("job_busy", 409)


async def _current(db: AsyncSession, owner: Actor, pid: str, rev: StudioRevision) -> None:
    if (await owner.branch(db, pid, rev.branch_id)).head != rev.number:
        raise StudioError("revision_changed", 412)


async def _inputs(db: AsyncSession, owner: Actor, pid: str, kind: str, doc: Cut) -> dict[str, Media]:
    items = await owner.assets(db, pid, doc.media() if kind == "package" else selected(doc))
    inputs = {k: Media(asset_view(v), v.files) for k, v in items.items()}
    budget(doc, kind, inputs)
    return inputs


async def reserve(db: AsyncSession, owner: Actor, pid: str, key: str, body: Plan | Export | Bake) -> tuple[Json, bool]:
    kind = "plan" if isinstance(body, Plan) else "package" if isinstance(body, Bake) else body.kind
    owner.require(kind == "plan")
    await owner.project(db, pid, lock=True)
    is_kit = isinstance(body, Export) and body.exchange is not None
    if is_kit or (isinstance(body, Export) and body.scenes is not None):
        await team.check_owner(db, owner)
    fp = digest(["performance" if isinstance(body, Bake) else kind, body.model_dump()])
    existing = await db.scalar(owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.request_id == key))
    if existing:
        replay(existing, fp)
        return view(existing), False
    await ensure_available(db, owner, pid, kind)
    revision = await owner.revision(db, pid, body.revision_id)
    doc = Cut.model_validate(revision.document)
    payload: Json = {}
    if isinstance(body, Plan):
        await _current(db, owner, pid, revision)
        planner.context(body, doc, await owner.assets(db, pid, set(body.assets)))
        if not await hold_registration(db, body.model_id):
            raise StudioError("model_unavailable", 404)
        config, _ = await planner.configure(db, owner.tenant_id, body.model_id)
        # The brief stays in memory only, including while waiting for a slot.
        payload = {"model": config["llm_name"], "registration": planner.registration(config), "clip_id": body.clip_id}
        if body.motion:
            payload["motion"] = {**body.motion.model_dump(exclude={"source", "dolly"}), "base": digest(body.motion.source.model_dump())}
            if body.blender:
                payload["blender"] = await performance.approve(db, owner, pid, body.motion.source, body.asset, [body.blender, *body.alternatives])
    else:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise StudioError("media_unavailable", 503)
        if isinstance(body, Bake):
            await _current(db, owner, pid, revision)
            identity = await performance.approve(db, owner, pid, body.source, body.asset, [body.pin])
            await performance.verify_take(db, owner, pid, body, doc, identity)
            pictures = await studio_surfaces.freeze(db, owner, pid, performance.root(), body.asset, body.source)
            payload = {"blender": identity, "clip_id": body.clip_id, "production": body.model_dump(), **pictures}
        elif body.scenes is not None:
            await _current(db, owner, pid, revision)
            payload = await scenes.reserve(db, owner, pid, doc, body.scenes)
        else:
            if body.exchange is not None:
                check_map(doc, body.exchange)
                payload = {"exchange": body.exchange.model_dump()}
            await _inputs(db, owner, pid, "review" if is_kit else kind, doc)
        # Also bound retained derivatives, separately from the original media quota.
        delivered = owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.kind != "plan", StudioJob.state == "complete")
        size = StudioJob.result["file"]["bytes"].as_integer() + func.coalesce(StudioJob.result["poster"]["bytes"].as_integer(), 0)
        size += func.coalesce(StudioJob.result["movie"]["bytes"].as_integer(), 0)
        used = await db.scalar(delivered.with_only_columns(func.sum(size)))
        if (used or 0) >= 8 * 1024**3:
            raise StudioError("delivery_limit", 413)
    row = StudioJob(**owner.fields(key, fp), project_id=pid, revision_id=revision.id, kind=kind, state="queued", due_at=now() + QUEUE_WINDOW, payload=payload, result={})
    db.add(row)
    await db.commit()
    return view(row), True


async def cancel(db: AsyncSession, owner: Actor, pid: str, jid: str) -> Json:
    job = await find(db, owner, pid, jid)
    rows = await together(db, owner, job) if unanswered(job) else []
    if rows and unanswered(job):
        if any(state(row) == "running" for row in rows):
            raise StudioError("already_dispatched", 409)
        for row in rows:
            if state(row) in _ACTIVE:
                row.state, row.lease, row.due_at = "cancelled", None, None
        await db.commit()
        return view(job)
    job = await find(db, owner, pid, jid, lock=True)
    expired = ("production" in job.payload or gait.numeric(job)) and state(job) == "interrupted"
    if state(job) in _ACTIVE or expired:
        if job.kind == "plan" and job.state == "running" and not gait.numeric(job):
            raise StudioError("already_dispatched", 409)
        if gait.numeric(job):
            job.result = job.payload["gait"]["usage"]
            job.payload = {k: v for k, v in job.payload.items() if k != "gait"}
        job.state = "cancelled"
        job.lease = job.due_at = None
        await db.commit()
        if expired:
            await bakes.cleanup(jid)
    return view(job)


async def resume(db: AsyncSession, owner: Actor, pid: str, jid: str) -> tuple[Json, bool]:
    await owner.project(db, pid, lock=True)
    job = await find(db, owner, pid, jid, lock=True)
    if job.kind == "plan" and not gait.numeric(job):
        raise StudioError("paid_retry_forbidden", 409)
    if "exchange" in job.payload or "scenes" in job.payload:
        await team.check_owner(db, owner)
    if state(job) != "interrupted":
        return view(job), False
    if gait.numeric(job):
        await gait.eligible(db, owner, job)
    if "production" in job.payload:
        await bakes.eligible(db, owner, job)
    if "scenes" in job.payload:
        await scenes.recheck(db, owner, job)
    await ensure_available(db, owner, pid, job.kind, job.payload.get("pair", {}).get("id"))
    job.state = "queued"
    job.lease = None
    job.due_at = now() + QUEUE_WINDOW
    job.result = {**job.payload["gait"]["usage"], "phase": "waiting"} if gait.numeric(job) else {}
    await db.commit()
    return view(job), True


async def content(db: AsyncSession, owner: Actor, pid: str, jid: str, header: str | None, head: bool) -> Response:
    job = await find(db, owner, pid, jid)
    if "exchange" in job.payload or "scenes" in job.payload:
        await team.check_owner(db, owner)
    if "production" in job.payload:
        await team.check_owner(db, owner)
    if job.state != "complete" or "file" not in job.result:
        raise StudioError("delivery_missing", 404)
    await db.commit()
    return await storage.content(
        storage.bucket(owner.tenant_id, owner.owner_id),
        job.result["file"],
        header,
        head,
        "Studio.zip"
        if "scenes" in job.payload
        else "Scene.zip"
        if "production" in job.payload
        else "edit.zip"
        if "exchange" in job.payload
        else "handoff.zip"
        if job.kind == "package"
        else "review.mp4",
    )


async def _claim(owner: Actor, pid: str, jid: str, lease: str, asking: bool) -> StudioJob | None:
    async with async_db_connection() as db:
        job = await find(db, owner, pid, jid, lock=True)
        if state(job) != "queued" or (unanswered(job) and not asking):
            return None
        job.lease = lease
        job.due_at = now() + _lease
        job.state = "running"
        await db.commit()
        return job


async def _heartbeat(owner: Actor, pid: str, jid: str, lease: str, stop: threading.Event) -> None:
    try:
        while not stop.is_set():
            await asyncio.sleep(10)
            async with async_db_connection() as db:
                job = await find(db, owner, pid, jid, lock=True)
                if state(job) != "running" or job.lease != lease or not owner.allowed():
                    return
                job.due_at = now() + _lease
                await db.commit()
    finally:
        stop.set()


async def _plan(owner: Actor, job: StudioJob, body: Plan) -> Json:
    async with async_db_connection() as db:
        revision = await owner.revision(db, job.project_id, job.revision_id)
        await _current(db, owner, job.project_id, revision)
        doc = Cut.model_validate(revision.document)
        assets = await owner.assets(db, job.project_id, set(body.assets))
        content = planner.context(body, doc, assets)
        config, price = await planner.configure(db, owner.tenant_id, body.model_id)
        if planner.registration(config) != job.payload["registration"] or job.fingerprint != digest(["plan", body.model_dump()]):
            raise StudioError("model_unavailable", 409)
        await db.commit()
    owner.require(True)
    if body.blender:
        return await performance.direct(owner, job, body, doc, config, price, content)
    if body.motion:
        raw, meter = await planner.structured(config, content, blocking.INSTRUCTIONS, blocking.Direction, "studio_motion", planner.MAX_OUTPUT)
    else:
        raw, meter = await planner.invoke(config, content)
    result = await planner.bill(body.model_id, meter, price)
    try:
        if body.motion:
            result["patch"] = blocking.candidate(raw, body.motion)
        else:
            result["items"] = planner.proposal(raw, body, doc, assets)
    except StudioError as exc:
        result["error"] = exc.code
    return result


async def _export(owner: Actor, job: StudioJob, space: str, pending: list[Json], stop: threading.Event) -> Json:
    async with async_db_connection() as db:
        revision = await owner.revision(db, job.project_id, job.revision_id)
        doc = Cut.model_validate(revision.document)
        exchange = None
        if "exchange" in job.payload:
            await team.check_owner(db, owner)
            exchange = (job.id, Exchange.model_validate(job.payload["exchange"]))
        inputs = await _inputs(db, owner, job.project_id, "review" if exchange else job.kind, doc)
        await db.commit()

    def check() -> None:
        if stop.is_set():
            raise StudioError("job_interrupted", 409)

    preview: list[Json] = []

    def work() -> Json:
        with TemporaryDirectory(prefix="studio-cut-") as folder:
            file = deliver(Path(folder), space, job.kind, revision.id, revision.label, doc, inputs, check, exchange=exchange)
            check()
            result: Json = {"file": storage.put(space, file, "application/zip" if job.kind == "package" else "video/mp4", pending)}
            if exchange:
                result["exchange_sha256"] = sha(Path(folder) / "exchange.json")
            elif job.kind == "review" and team.enabled(owner):
                try:
                    result["poster"] = storage.put(space, movie_poster(file), "image/webp", preview)
                except Exception as exc:
                    _log.warning("Review thumbnail unavailable type=%s", type(exc).__name__)
                else:
                    pending.extend(preview)
                    preview.clear()
            return result

    try:
        return await finish_owned_work(asyncio.to_thread(work))
    finally:
        if preview:
            await finish_owned_work(storage.discard(space, preview))


async def _publish(owner: Actor, pid: str, jid: str, lease: str, result: Json, pending: list[Json]) -> bool:
    async with async_db_connection() as db:
        job = await find(db, owner, pid, jid, lock=True)
        if job.lease != lease or state(job) != "running":
            # Cancelled, taken over, or an answered pair that already went back to the queue.
            return job.state == "cancelled"
        if "blender" in job.payload and not result.get("error"):
            try:
                await performance.recheck(db, owner, job)
            except StudioError as exc:
                result = {k: v for k, v in result.items() if k in {"tokens", "cost_usd", "price_source"}}
                result["error"] = exc.code
        if "scenes" in job.payload and not result.get("error"):
            try:
                await scenes.recheck(db, owner, job, lock=True)
            except StudioError as exc:
                result = {"error": exc.code}
        if not owner.allowed(job.kind == "plan") or ("exchange" in job.payload and not team.enabled(owner)):
            result = {"error": "studio_disabled"}
        error = result.get("error")
        recoverable = error in ("dispatch_unknown", "job_interrupted", "locomotion_interrupted") or (("production" in job.payload or "scenes" in job.payload) and error == "performance_skill_busy")
        job.state = "interrupted" if recoverable else "failed" if error else "complete"
        job.lease = job.due_at = None
        if "production" in job.payload and error and "bake" in job.result:
            result["bake"] = job.result["bake"]
        if "scenes" in job.payload and error and "scenes" in job.result:
            result["scenes"] = job.result["scenes"]
        if gait.numeric(job):
            result = {**job.payload["gait"]["usage"], **result}
            if recoverable:
                result["phase"] = job.result.get("phase", "waiting")
            else:
                job.payload = {k: v for k, v in job.payload.items() if k != "gait"}
        job.result = result
        await db.flush()
        if unanswered(job):
            # Without an answer there is no second take either. The one call is counted once.
            for row in (await together(db, owner, job))[1:]:
                if row.state in _ACTIVE:
                    row.state, row.lease, row.due_at, row.result = job.state, None, None, {"error": error}
        if "file" in result:
            pending.clear()
        await db.commit()
        return job.state != "interrupted"


async def run(owner: Actor, pid: str, jid: str, plan: Plan | Dispatch | Ask | None = None) -> None:
    """Run only the reservation this process won. A killed planner is never automatically redispatched."""
    lease = uuid4().hex
    pending: list[Json] = []
    space = storage.bucket(owner.tenant_id, owner.owner_id)
    stop = threading.Event()
    try:
        async with _plans if plan else _renders:
            job = await _claim(owner, pid, jid, lease, isinstance(plan, Ask))
            if not job:
                return
            worker = asyncio.create_task(_heartbeat(owner, pid, jid, lease, stop))
            try:
                owner.require(job.kind == "plan")
                if (job.kind == "plan") != (plan is not None or gait.numeric(job)):
                    raise StudioError("invalid_plan")
                if gait.numeric(job):
                    result = await gait.resume(owner, job)
                elif "production" in job.payload:
                    result = await bakes.render(owner, job, space, pending, stop)
                elif "scenes" in job.payload:
                    result = await scenes.deliver(owner, job, space, pending, stop)
                elif isinstance(plan, Dispatch):
                    from api.db.services.studio_briefs import execute

                    result = await execute(owner, job, plan)
                elif isinstance(plan, Ask):
                    from api.db.services.studio_takes import ask

                    result = await ask(owner, job, plan)
                else:
                    result = await _plan(owner, job, plan) if plan else await _export(owner, job, space, pending, stop)
            except StudioError as exc:
                result = {"error": exc.code}
            except Exception as exc:
                _log.warning("Studio execution unavailable type=%s", type(exc).__name__)
                result = {"error": "dispatch_unknown" if plan else "delivery_failed"}
            finally:
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await worker
            terminal = await _publish(owner, pid, jid, lease, result, pending)
            if terminal and "production" in job.payload:
                await bakes.cleanup(jid)
    except Exception as exc:
        _log.warning("Studio receipt interrupted type=%s", type(exc).__name__)
    finally:
        if pending:
            await finish_owned_work(storage.discard(space, pending))
