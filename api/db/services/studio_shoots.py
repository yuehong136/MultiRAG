"""Once-only approval, placement scope and public receipts for Studio trials."""

from datetime import UTC, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset, StudioRevision, StudioShoot
from api.db.services import studio_inputs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view, replay, required
from api.media.studio_direction import Approval, Direction
from api.media.studio_protocol import StudioError

APPROVAL_WINDOW = timedelta(minutes=15)
QUEUE_WINDOW = timedelta(minutes=3)
LEASE = timedelta(minutes=2)
ACTIVE = ("queued", "running")
_PUBLISHED = ("state", "asset_id", "raw_id", "error", "ideas", "move", "currency", "cost_micros", "source", "tokens", "submitted", "progress", "inspection")


def recoverable(item: Json) -> bool:
    return item["state"] not in ("complete", "failed", "stopped") and bool(item.get("operation") or item.get("raw_id") or item.get("staged"))


def _terminal(item: Json) -> str:
    # A process may die after metering but before the first durable copy.
    # Only a saved provider operation or local source is safe to collect.
    state = str(item["state"])
    if state in ("complete", "failed", "stopped"):
        return state
    if recoverable(item):
        return "recoverable"
    if item.get("submitted") or state in ("sending", "submitted", "uncertain"):
        return "uncertain"
    return "stopped"


def closed(items: list[Json]) -> str:
    states = {_terminal(item) for item in items}
    if "recoverable" in states:
        return "recoverable"
    if "uncertain" in states:
        return "uncertain"
    if "complete" in states:
        return "complete" if len(states) == 1 else "partial"
    return "failed" if "failed" in states else "stopped"


def status(job: StudioShoot) -> str:
    if job.state == "quoted" and job.expires_at <= now():
        return "expired"
    if job.state in ACTIVE and job.due_at and job.due_at <= now():
        return closed(job.receipt["items"])
    return job.state


def view(job: StudioShoot) -> Json:
    state = status(job)
    items = []
    for item in job.receipt["items"]:
        entry = {k: item[k] for k in _PUBLISHED if k in item}
        if state not in (*ACTIVE, "quoted", "expired"):
            entry["state"] = _terminal(item)
        items.append(entry)
    return {
        "id": job.id,
        "state": state,
        "created_at": job.created_at.astimezone(UTC),
        "expires_at": job.expires_at.astimezone(UTC),
        "scope": {k: v for k, v in job.scope.items() if k not in ("registration", "materials", "rates", "plan_digest", "repeat_key")},
        "proof": digest([job.id, job.fingerprint, job.scope]),
        "stopping": job.receipt.get("stop", False),
        "items": items,
    }


async def find(db: AsyncSession, actor: Actor, pid: str, sid: str, *, lock: bool = False) -> StudioShoot:
    return await required(db, actor.rows(StudioShoot).where(StudioShoot.project_id == pid, StudioShoot.id == sid), lock=lock)


async def recent(db: AsyncSession, actor: Actor, pid: str, bid: str) -> Json:
    await actor.branch(db, pid, bid)
    revisions = actor.rows(StudioRevision).with_only_columns(StudioRevision.id).where(StudioRevision.branch_id == bid)
    query = actor.rows(StudioShoot).where(StudioShoot.project_id == pid, StudioShoot.approval_id.is_not(None), StudioShoot.revision_id.in_(revisions))
    # A long-running collection of an older take must remain visible to polling.
    live = StudioShoot.state.in_(ACTIVE) & (StudioShoot.due_at > now())
    rows = list(await db.scalars(query.order_by(live.desc().nulls_last(), StudioShoot.created_at.desc(), StudioShoot.id.desc()).limit(32)))
    ids = {i[k] for r in rows for i in r.receipt["items"] for k in ("asset_id", "raw_id") if i.get(k)}
    return {"items": [view(j) for j in rows], "assets": [asset_view(a) for a in (await actor.assets(db, pid, ids)).values()]}


def fingerprint(spec: Direction, match: str) -> str:
    return digest([match, spec.model_dump()])


def repeat_key(spec: Direction, match: str, plan: Json) -> str:
    # Binding the approval to the exact invocation and detecting an uncertain
    # repeat are different concerns. A fork or manual retry can send precisely
    # the same work. Choreography has its own model instructions and schema.
    inputs = spec.model_dump(exclude={"skill"})
    if plan.get("skill", {}).get("tool") == "choreo/1":
        return digest([match, inputs, "choreo/1"])
    return digest([match, inputs])


async def unresolved(db: AsyncSession, actor: Actor, pid: str, fp: str) -> bool:
    # Two tabs can accept quotes in the opposite order from their creation.
    approved = StudioShoot.receipt["approved_at"].astext
    query = actor.rows(StudioShoot).where(StudioShoot.project_id == pid, or_(StudioShoot.fingerprint == fp, StudioShoot.scope["repeat_key"].astext == fp), StudioShoot.approval_id.is_not(None))
    query = query.order_by(approved.desc().nulls_last(), StudioShoot.created_at.desc(), StudioShoot.id.desc())
    last = await db.scalar(query.limit(1))
    return bool(last and status(last) in ("uncertain", "recoverable"))


async def quote(db: AsyncSession, actor: Actor, pid: str, match: str, key: str, spec: Direction, *, review: str | None = None) -> Json:
    fp = fingerprint(spec, match)
    query = actor.rows(StudioShoot).where(StudioShoot.project_id == pid, StudioShoot.request_id == key)
    if previous := await db.scalar(query):
        replay(previous, fp)
        if previous.receipt.get("review") != review:
            raise StudioError("request_conflict", 409)
        return view(previous)
    scene = await studio_inputs.scene(db, actor, pid, spec, match)
    await db.commit()
    selected = await studio_inputs.precheck(scene, spec)
    await actor.project(db, pid, lock=True)
    if previous := await db.scalar(query):
        replay(previous, fp)
        if previous.receipt.get("review") != review:
            raise StudioError("request_conflict", 409)
        return view(previous)
    active = actor.rows(StudioShoot).where(StudioShoot.project_id == pid, StudioShoot.state == "quoted", StudioShoot.expires_at > now()).with_only_columns(func.count())
    if (await db.scalar(active) or 0) >= 64:
        raise StudioError("too_many_quotes", 429)
    if spec.action != "ideas":
        count = await db.scalar(actor.rows(StudioAsset).where(StudioAsset.project_id == pid).with_only_columns(func.count()))
        multiple = spec.action == "motion" or (spec.action == "edit" and spec.mode == "mask" and scene.target.track == "v1" and scene.assets[scene.target.source or ""].kind == "video")
        if (count or 0) + len(spec.variants) * (2 if multiple else 1) > 512:
            raise StudioError("asset_limit", 409)
    equivalent = repeat_key(spec, match, scene.plan) if spec.skill and spec.calls else fp
    scope = {**scene.plan, "plan_digest": digest(scene.plan), "selected_pixels": selected, "previous_unknown": bool(spec.calls and await unresolved(db, actor, pid, equivalent))}
    if equivalent != fp:
        scope["repeat_key"] = equivalent
    row = StudioShoot(
        **actor.fields(key, fp),
        project_id=pid,
        revision_id=spec.revision_id,
        model_id=spec.model_id,
        state="quoted",
        expires_at=now() + APPROVAL_WINDOW,
        scope=scope,
        receipt={"items": [{"state": "waiting"} for _ in spec.variants], **({"review": review} if review else {})},
    )
    db.add(row)
    await db.commit()
    return view(row)


def budget(offer: Json, body: Approval) -> None:
    if offer["calls"] != body.max_calls or body.currency != offer["currency"]:
        raise StudioError("budget_changed", 409)
    due = offer["amount_micros"]
    if (due is not None and (body.budget_micros is None or due > body.budget_micros)) or (due is None and body.budget_micros is not None):
        raise StudioError("budget_changed", 409)
    if (offer["basis"] in ("estimate", "metered") and not body.accept_metered) or (offer["basis"] == "unknown" and not body.accept_unknown):
        raise StudioError("approval_required", 409)


async def capacity(db: AsyncSession, actor: Actor, pid: str) -> None:
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("studio-shoot:" + actor.tenant_id, 0))))
    live = select(StudioShoot.project_id).where(StudioShoot.tenant_id == actor.tenant_id, StudioShoot.state.in_(ACTIVE), StudioShoot.due_at > now()).limit(4)
    busy = list(await db.scalars(live))
    if pid in busy or len(busy) >= 4:
        raise StudioError("job_busy", 409)


async def approve(db: AsyncSession, actor: Actor, pid: str, sid: str, match: str, key: str, body: Approval, *, reservation: str | None = None) -> tuple[Json, bool]:
    await actor.project(db, pid, lock=True)
    job = await find(db, actor, pid, sid, lock=True)
    if job.receipt.get("reservation") != reservation or (job.receipt.get("review") and not reservation):
        raise StudioError("already_approved", 409)
    replay(job, fingerprint(body.direction, match))
    if body.proof != view(job)["proof"]:
        raise StudioError("plan_changed", 409)
    request = digest(body.model_dump())
    if job.approval_id:
        if job.approval_id != key or job.receipt.get("approval") != request:
            raise StudioError("already_approved", 409)
        return view(job), False
    if status(job) != "quoted":
        raise StudioError("plan_expired", 409)
    if await db.scalar(actor.rows(StudioShoot).where(StudioShoot.project_id == pid, StudioShoot.approval_id == key)):
        raise StudioError("request_conflict", 409)
    budget(job.scope["cost"], body)
    if body.max_calls and not body.acknowledge_previous and (job.scope["previous_unknown"] or await unresolved(db, actor, pid, job.scope.get("repeat_key", job.fingerprint))):
        raise StudioError("check_previous", 409)
    await capacity(db, actor, pid)
    current = await studio_inputs.scene(db, actor, pid, body.direction, match)
    if job.scope["plan_digest"] != digest(current.plan):
        raise StudioError("plan_changed", 409)
    job.state = "queued"
    job.approval_id = key
    job.due_at = now() + QUEUE_WINDOW
    job.receipt = {**job.receipt, "approval": request, "approved_at": now().isoformat(), "limits": body.model_dump(exclude={"proof", "direction"})}
    await db.commit()
    return view(job), True


async def stop(db: AsyncSession, actor: Actor, pid: str, sid: str) -> Json:
    row = await find(db, actor, pid, sid, lock=True)
    if status(row) in (*ACTIVE, "quoted"):
        row.receipt = {**row.receipt, "stop": True}
        if row.state != "running":
            row.state = closed(row.receipt["items"])
            row.due_at = None
        await db.commit()
    return view(row)


async def collect(db: AsyncSession, actor: Actor, pid: str, sid: str) -> tuple[Json, bool]:
    """Only resume a provider read or an internal copy. This route cannot submit."""
    await actor.project(db, pid, lock=True)
    row = await find(db, actor, pid, sid, lock=True)
    if status(row) != "recoverable":
        raise StudioError("paid_retry_forbidden", 409)
    await capacity(db, actor, pid)
    row.state = "queued"
    row.due_at = now() + QUEUE_WINDOW
    row.lease = None
    row.receipt = {**row.receipt, "read_only": True}
    await db.commit()
    return view(row), True
