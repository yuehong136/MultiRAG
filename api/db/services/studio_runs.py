"""Scene run reservations, checkpoints and user controls. No provider I/O in a transaction."""

from copy import deepcopy
from datetime import UTC, timedelta
from uuid import uuid4

from sqlalchemy import Text, func, literal, or_, tuple_
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from api.db.db_models import StudioAsset, StudioRevision, StudioSceneRun
from api.db.services import studio_dailies as models
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view, etag_match, replay, required
from api.media import studio_storage as storage
from api.media.model_use import hold_registration
from api.media.studio_batch import Authorize, Control, Mode, Selection, Start, tasks
from api.media.studio_protocol import Cut, StudioError

ACTIVE = ("queued", "running", "pausing", "stopping")
LEASE = timedelta(minutes=3)
MAX_STORAGE = 2 * 1024**3


def _public(step: Json) -> Json:
    return {k: v for k, v in step.items() if k not in ("file", "media_key")}


def pending(steps: list[Json]) -> int:
    return next((i for i, s in enumerate(steps) if s["state"] == "pending"), len(steps))


def state(row: StudioSceneRun, receipt: Json) -> str:
    steps = receipt["steps"]
    if row.state == "stopping":
        return "stopped"
    if pending(steps) >= len(steps):
        return "complete" if all(s["state"] == "ready" for s in steps) else "partial"
    return "paused"


def expired(row: StudioSceneRun) -> bool:
    return row.state in ACTIVE and (not row.due_at or row.due_at <= now())


def recover(row: StudioSceneRun) -> tuple[str, Json]:
    # A lost lease may have crossed the provider boundary. Only entirely local work can be replayed.
    if not expired(row):
        return row.state, row.receipt
    receipt = deepcopy(row.receipt)
    receipt["error"] = "job_interrupted"
    for step in receipt["steps"]:
        if step["state"] == "active":
            if row.model_id:
                step.update(state="uncertain", error="dispatch_unknown")
            else:
                step.update(state="pending")
    return state(row, receipt), receipt


def view(row: StudioSceneRun) -> Json:
    current, receipt = recover(row)
    return {
        "id": row.id,
        "revision_id": row.revision_id,
        "selection": row.scope["selection"],
        "proof": row.scope["proof"],
        "model": row.scope["model"],
        "state": current,
        "epoch": row.epoch,
        "error": receipt.get("error"),
        "until": receipt["until"],
        "steps": [_public(s) for s in receipt["steps"]],
        "created_at": row.created_at.astimezone(UTC),
        "updated_at": row.updated_at.astimezone(UTC),
    }


async def find(db: AsyncSession, actor: Actor, pid: str, run_id: str, *, lock: bool = False) -> StudioSceneRun:
    return await required(db, actor.rows(StudioSceneRun).where(StudioSceneRun.project_id == pid, StudioSceneRun.id == run_id), lock=lock)


async def recent(db: AsyncSession, actor: Actor, pid: str, bid: str, run_id: str | None = None) -> Json:
    models.require(actor)
    await actor.branch(db, pid, bid)
    ids = actor.rows(StudioRevision).with_only_columns(StudioRevision.id).where(StudioRevision.branch_id == bid)
    query = actor.rows(StudioSceneRun).where(StudioSceneRun.project_id == pid, StudioSceneRun.revision_id.in_(ids))
    active = StudioSceneRun.state.in_(ACTIVE) & (StudioSceneRun.due_at > now())
    if run_id:
        rows = [view(await required(db, query.where(StudioSceneRun.id == run_id)))]
    else:
        rows = [view(row) for row in await db.scalars(query.order_by(active.desc(), StudioSceneRun.updated_at.desc(), StudioSceneRun.id).limit(24))]
    voices = {step["asset_id"] for row in rows for step in row["steps"] if step.get("asset_id")}
    assets = await actor.assets(db, pid, voices)
    return {"items": rows, "assets": [asset_view(a) for a in assets.values()]}


def _summary(row: StudioSceneRun, number: int) -> Json:
    status, receipt = recover(row)
    steps = receipt["steps"]
    spec = row.scope["selection"]
    return {
        "id": row.id,
        "revision_id": row.revision_id,
        "number": number,
        "state": status,
        "mode": spec["mode"],
        "voice": spec.get("voice"),
        "model": row.scope["model"],
        "ready": sum(s["state"] == "ready" for s in steps),
        "total": len(steps),
        "uncertain": sum(s["state"] == "uncertain" for s in steps),
        "created_at": row.created_at.astimezone(UTC),
    }


async def history(
    db: AsyncSession,
    actor: Actor,
    pid: str,
    bid: str,
    before: str | None,
    mode: Mode | None,
    revision_id: str | None,
    attention: bool,
) -> Json:
    """Browse completed and suspended work without polling full transcripts or file metadata.

    Only immutable creation order is used as a cursor. A pause/resume may change
    membership of the attention filter but cannot reorder previously seen tasks.
    """
    models.require(actor)
    await actor.branch(db, pid, bid)
    run, revision = StudioSceneRun, StudioRevision
    query = (
        actor.rows(run)
        .join(revision, run.revision_id == revision.id)
        .where(run.project_id == pid, revision.tenant_id == actor.tenant_id, revision.owner_id == actor.owner_id, revision.branch_id == bid)
    )
    if revision_id:
        query = query.where(run.revision_id == revision_id)
    if mode:
        query = query.where(run.scope["selection"]["mode"].as_string() == mode)
    if before:
        anchor = await required(db, query.where(run.id == before))
        query = query.where(tuple_(run.created_at, run.id) < (anchor.created_at, anchor.id))
    if attention:
        interrupted = run.state.in_(ACTIVE) & (run.due_at.is_(None) | (run.due_at <= now()))
        query = query.where(run.state.in_(("paused", "partial")) | interrupted)
    size = 16
    page = (await db.execute(query.add_columns(revision.number).order_by(run.created_at.desc(), run.id.desc()).limit(size + 1))).all()
    entries = [_summary(row, number) for row, number in page[:size]]
    return {"items": entries, "next": entries[-1]["id"] if len(page) > size else None}


async def content(db: AsyncSession, actor: Actor, pid: str, rid: str, target: str, header: str | None, head: bool) -> Response:
    models.require(actor)
    row = await find(db, actor, pid, rid)
    meta = next((s.get("file") for s in row.receipt["steps"] if s["target_id"] == target and s["state"] == "ready"), None)
    if not meta:
        raise StudioError("delivery_missing", 404)
    await db.commit()
    return await storage.content(storage.bucket(actor.tenant_id, actor.owner_id), meta, header, head)


async def cache(db: AsyncSession, actor: Actor, pid: str) -> dict[str, Json]:
    # Owner/project-local, bounded. A miss just means a fresh local render.
    query = actor.rows(StudioSceneRun).where(StudioSceneRun.project_id == pid, StudioSceneRun.model_id.is_(None))
    pool: dict[str, Json] = {}
    for receipt in await db.scalars(query.with_only_columns(StudioSceneRun.receipt).order_by(StudioSceneRun.updated_at.desc()).limit(64)):
        for item in receipt["steps"]:
            if item["state"] == "ready" and "file" in item:
                pool.setdefault(item["media_key"], item["file"])
    return pool


async def current(db: AsyncSession, actor: Actor, pid: str, revision_id: str, match: str | None = None, *, lock: bool = False) -> Cut:
    ref = await actor.revision(db, pid, revision_id)
    branch = await actor.branch(db, pid, ref.branch_id, lock=lock)
    if ref.number != branch.head:
        raise StudioError("revision_changed", 412)
    if lock or match is not None:
        etag_match(ref, match)
    return Cut.model_validate(ref.document)


async def _prior_unknown(db: AsyncSession, actor: Actor, pid: str, spec: Selection) -> set[str]:
    """Require an explicit decision for the latest unresolved attempt on this exact target."""
    run = StudioSceneRun
    scope = run.scope["selection"]
    query = actor.rows(run).where(
        run.project_id == pid,
        run.revision_id == spec.revision_id,
        run.model_id == spec.model_id,
        scope["mode"].astext == spec.mode,
        scope["targets"].has_any(array(spec.targets, type_=Text)),
    )
    if spec.mode == "voice":
        query = query.where(scope["voice"].astext == spec.voice)
    query = query.order_by(run.updated_at.desc(), run.id.desc())
    pending_ids = set(spec.targets)
    unresolved = set()
    rows = await db.stream_scalars(query.execution_options(yield_per=8))
    try:
        async for row in rows:
            for step in recover(row)[1]["steps"]:
                target = step["target_id"]
                if target not in pending_ids or step["state"] not in ("ready", "uncertain"):
                    continue
                pending_ids.remove(target)
                if step["state"] == "uncertain":
                    unresolved.add(target)
            if not pending_ids:
                break
    finally:
        await rows.close()
    return unresolved


async def _voice_alternates(db: AsyncSession, actor: Actor, pid: str, doc: Cut, spec: Selection, registration: str) -> dict[str, Json]:
    """Suggest a take only when both the frozen line and the actual voice route match.

    The lookup reads only IDs and version numbers and never adds dialog text
    or provider configuration to the receipt. Timing is reviewed on adoption.
    """
    asset, rev, run = StudioAsset, StudioRevision, StudioSceneRun
    source = asset.origin["source_id"].astext
    requested = set(spec.targets)
    cues = [c for clip in doc.clips if clip.script for c in clip.script.lines if c.id in requested]
    if not cues:
        return {}
    current = await actor.revision(db, pid, spec.revision_id)
    match = or_(*[(source == cue.id) & rev.document.contains({"clips": [{"script": {"lines": [{"id": cue.id, "text": cue.text, "speaker": cue.speaker}]}}]}) for cue in cues])
    owned_take = func.jsonb_build_array(func.jsonb_build_object(literal("asset_id", type_=Text), asset.id))
    query = (
        actor.rows(asset)
        .join(rev, rev.id == asset.origin["revision_id"].astext)
        .join(run, run.revision_id == rev.id)
        .where(
            asset.project_id == pid,
            asset.kind == "audio",
            asset.origin["kind"].astext == "voice",
            rev.tenant_id == actor.tenant_id,
            rev.owner_id == actor.owner_id,
            rev.branch_id == current.branch_id,
            run.project_id == pid,
            run.tenant_id == actor.tenant_id,
            run.owner_id == actor.owner_id,
            run.model_id == spec.model_id,
            run.scope["registration"].astext == registration,
            run.scope["selection"]["voice"].astext == spec.voice,
            run.receipt["steps"].contains(owned_take),
            match,
        )
        .with_only_columns(asset.id, source, rev.number)
        .order_by(asset.created_at.desc(), asset.id.desc())
    )
    results: dict[str, Json] = {}
    for asset_id, cue_id, number in await db.execute(query):
        results.setdefault(cue_id, {"asset_id": asset_id, "version": number})
    return results


async def plan(db: AsyncSession, actor: Actor, pid: str, spec: Selection, key: str, match: str | None) -> Json:
    models.require(actor)
    if not match:
        raise StudioError("revision_required", 428)
    doc = await current(db, actor, pid, spec.revision_id, match)
    steps = tasks(doc, spec)
    route = await models.resolve(db, actor, spec)
    known = await cache(db, actor, pid) if not route else {}
    previous = await _prior_unknown(db, actor, pid, spec) if route else set()
    candidates = await _voice_alternates(db, actor, pid, doc, spec, route.fingerprint) if route and spec.mode == "voice" else {}
    for unit in steps:
        if unit["target_id"] in previous:
            unit["previous_unknown"] = True
        if unit["target_id"] in candidates:
            unit["alternative"] = candidates[unit["target_id"]]
        unit["estimate_micros"] = route.estimate(unit) if route else 0
        unit["cached"] = not route and unit["media_key"] in known
        unit["state"] = "pending"
    scope: Json = {
        "selection": spec.model_dump(),
        "model": route.name if route else None,
        "registration": route.fingerprint if route else None,
    }
    scope["proof"] = digest(["scene-run/1", actor.tenant_id, actor.owner_id, pid, key, scope, steps])
    return {"scope": scope, "steps": steps}


async def quote(db: AsyncSession, actor: Actor, pid: str, spec: Selection, key: str, match: str | None) -> Json:
    proposal = await plan(db, actor, pid, spec, key, match)
    scope = proposal["scope"]
    return {"proof": scope["proof"], "model": scope["model"], "steps": [_public(s) for s in proposal["steps"]], "dispatches": 0}


async def _reserve(db: AsyncSession, actor: Actor, row: StudioSceneRun, approval: Authorize, match: str | None) -> str:
    await current(db, actor, row.project_id, row.revision_id, match, lock=True)
    steps = row.receipt["steps"]
    first = pending(steps)
    if first + approval.count > len(steps) or approval.proof != row.scope["proof"] or approval.calls != (approval.count if row.model_id else 0):
        raise StudioError("plan_changed", 409)
    if row.model_id:
        spec = Selection.model_validate(row.scope["selection"])
        approved = steps[first : first + approval.count]
        if row.epoch:
            previous = await _prior_unknown(db, actor, row.project_id, spec)
            if any(s["target_id"] in previous and not s.get("previous_unknown") for s in approved):
                raise StudioError("plan_changed", 409)
        if not approval.acknowledge_previous and any(s.get("previous_unknown") for s in approved):
            raise StudioError("dispatch_unknown", 409)
        route = await models.resolve(db, actor, spec)
        if not route or route.fingerprint != row.scope["registration"] or not await hold_registration(db, row.model_id):
            raise StudioError("model_unavailable", 409)
    query = actor.rows(StudioSceneRun).where(StudioSceneRun.project_id == row.project_id, StudioSceneRun.state.in_(ACTIVE), StudioSceneRun.due_at > now())
    if await db.scalar(query):
        raise StudioError("project_busy", 409)
    row.receipt = {**row.receipt, "until": first + approval.count, "error": None}
    row.epoch += 1
    row.state = "queued"
    row.updated_at = now()
    row.due_at = now() + LEASE
    token = uuid4().hex
    row.lease = token
    return token


def _command_digest(body: Start | Control, match: str | None) -> str:
    # The absence of an acknowledgement has the same meaning for in-flight
    # requests issued before the optional field was introduced.
    data = body.model_dump()
    consent = data if isinstance(body, Start) else data.get("approval")
    if consent and not consent.get("acknowledge_previous"):
        consent.pop("acknowledge_previous", None)
    return digest([match, data])


async def start(db: AsyncSession, actor: Actor, pid: str, body: Start, key: str, match: str | None) -> tuple[Json, str | None]:
    models.require(actor)
    fp = _command_digest(body, match)
    await actor.project(db, pid, lock=True)
    prior = await db.scalar(actor.rows(StudioSceneRun).where(StudioSceneRun.project_id == pid, StudioSceneRun.request_id == key))
    if prior:
        replay(prior, fp)
        return view(prior), None
    spec = body.selection
    plan_data = await plan(db, actor, pid, spec, key, match)
    row = StudioSceneRun(
        **actor.fields(key, fp),
        project_id=pid,
        revision_id=spec.revision_id,
        model_id=spec.model_id,
        scope=plan_data["scope"],
        receipt={"steps": plan_data["steps"], "commands": {}},
        epoch=0,
        stored_bytes=0,
    )
    lease = await _reserve(db, actor, row, body, match)
    db.add(row)
    await db.commit()
    return view(row), lease


async def control(db: AsyncSession, actor: Actor, pid: str, run_id: str, body: Control, key: str, match: str | None) -> tuple[Json, str | None]:
    models.require(actor)
    await actor.project(db, pid, lock=True)
    row = await find(db, actor, pid, run_id, lock=True)
    fp = _command_digest(body, match)
    prior = row.receipt["commands"].get(key)
    if prior:
        if prior != fp:
            raise StudioError("request_conflict", 409)
        return view(row), None
    if body.epoch != row.epoch:
        raise StudioError("run_changed", 409)
    row.state, row.receipt = recover(row)
    if len(row.receipt["commands"]) >= 256 and body.action != "stop":
        raise StudioError("run_limit", 409)
    token = None
    if body.action == "resume":
        if row.state != "paused" or not body.approval:
            raise StudioError("run_changed", 409)
        token = await _reserve(db, actor, row, body.approval, match)
    else:
        if row.state not in ("queued", "running", "pausing", "paused") or (body.action == "pause" and row.state not in ("queued", "running")):
            raise StudioError("run_changed", 409)
        stop = body.action == "stop"
        if any(s["state"] == "active" for s in row.receipt["steps"]):
            row.state = "stopping" if stop else "pausing"
        else:
            row.state = "stopped" if stop else "paused"
            row.lease = row.due_at = None
        row.epoch += 1
        row.updated_at = now()
    row.receipt = {**row.receipt, "commands": {**row.receipt["commands"], key: fp}}
    await db.commit()
    return view(row), token


async def storage_used(db: AsyncSession, actor: Actor, pid: str) -> int:
    q = actor.rows(StudioSceneRun).where(StudioSceneRun.project_id == pid).with_only_columns(func.sum(StudioSceneRun.stored_bytes))
    return int(await db.scalar(q) or 0)
