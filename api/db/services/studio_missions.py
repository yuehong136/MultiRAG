"""A project decision is separate from its paid planner call and from its candidate shoots."""

from datetime import UTC, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission, StudioRevision, StudioShoot
from api.db.services import studio_activity, studio_checkpoint, studio_shoots, studio_skills
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view, replay, required
from api.media.studio_mission import Consent, Scope
from api.media.studio_protocol import StudioError
from api.media.studio_treatment import Tools, tools
from api.skills import resolve
from api.skills.schemas import SkillError
from common.app_config import get_app_config

LIVE = ("queued", "running", "sending", "pausing", "stopping")
WINDOW = timedelta(minutes=4)


def enabled(actor: Actor) -> bool:
    flags = get_app_config().creative_studio.director
    return studio_skills.enabled(actor) and (actor.tenant_id in flags or "*" in flags)


def sequence_enabled(actor: Actor) -> bool:
    flags = get_app_config().creative_studio.sequence
    return enabled(actor) and actor.production() and (actor.tenant_id in flags or "*" in flags)


def require_sequence(actor: Actor) -> None:
    if not sequence_enabled(actor):
        raise StudioError("sequence_disabled", 403)


def require(actor: Actor) -> None:
    if not enabled(actor):
        raise StudioError("mission_disabled", 403)


async def methods(db: AsyncSession, actor: Actor, scope: Scope, *, lock: bool = False) -> list[resolve.Method]:
    if not scope.methods:
        return []
    require(actor)
    try:
        return await resolve.activate(db, actor, scope.methods.host, scope.methods.uses, lock=lock)
    except SkillError as exc:
        if exc.code == "SKILL_CONTEXT_LIMIT":
            raise StudioError("method_limit", 413) from exc
        raise StudioError("method_unavailable", 409) from exc


async def catalog(db: AsyncSession, actor: Actor, scope: Scope, *, lock: bool = False, disclosed: list[Json] | None = None) -> Tools:
    require(actor)
    if scope.arc or scope.inspect_id:
        require_sequence(actor)
    custom = {k: await studio_skills.resolve(db, actor, k, None) for k in scope.skills}
    available = tools(scope, custom)
    if not scope.methods:
        return available
    pinned = {}
    for item in await methods(db, actor, scope, lock=lock):
        if disclosed is not None:
            disclosed.append(item.context)
        if item.pin.provider == "studio":
            key = item.pin.skill_id
            pinned[key] = await studio_skills.resolve(db, actor, key, None)
    # An explicit native method replaces the alternatives of its own kind only.
    # Incompatible positions must stop instead of silently selecting an unrelated curve.
    kinds = {r.tool for r, _ in pinned.values()}
    if scope.arc and "title/1" in kinds:
        raise StudioError("mission_no_tools", 409)
    return {**pinned, **{k: v for k, v in available.items() if v[0].tool not in kinds}}


def budget(costs: list[Json], previous: bool) -> Json:
    result: Json = {"usd_micros": 0, "cny_micros": 0, "unpriced": 0, "calls": 0, "metered": False, "unknown": False, "previous": previous}
    for cost in costs:
        calls = cost["calls"]
        result["calls"] += calls
        if not calls:
            continue
        amount = cost.get("amount_micros")
        currency = cost.get("currency")
        if amount is not None and currency in ("USD", "CNY"):
            result[currency.lower() + "_micros"] += amount
        else:
            result["unpriced"] += calls
        if cost.get("basis") == "unknown" or amount is None or currency not in ("USD", "CNY"):
            result["unknown"] = True
        if cost.get("basis") in ("metered", "estimate"):
            result["metered"] = True
    return result


def authorize(consent: Consent, proof: str, offer: Json) -> None:
    if proof != consent.proof:
        raise StudioError("plan_changed", 409)
    if any(offer[field] != getattr(consent, field) for field in ("calls", "usd_micros", "cny_micros", "unpriced")):
        raise StudioError("budget_changed", 409)
    if (offer["metered"] and not consent.accept_metered) or (offer["unknown"] and not consent.accept_unknown):
        raise StudioError("approval_required", 409)
    if offer["previous"] and not consent.acknowledge_previous:
        raise StudioError("check_previous", 409)


async def find(db: AsyncSession, actor: Actor, pid: str, mid: str, *, lock: bool = False) -> StudioMission:
    return await required(db, actor.rows(StudioMission).where(StudioMission.project_id == pid, StudioMission.id == mid), lock=lock)


async def prior(db: AsyncSession, actor: Actor, pid: str, key: str, fp: str) -> StudioMission | None:
    row = await db.scalar(actor.rows(StudioMission).where(StudioMission.project_id == pid, StudioMission.request_id == key))
    if row:
        replay(row, fp)
    return row


async def capacity(db: AsyncSession, actor: Actor, pid: str, *, continuing: str | None = None) -> None:
    rows = actor.rows(StudioMission).where(StudioMission.project_id == pid, StudioMission.state.in_(LIVE), StudioMission.due_at > now())
    if continuing:
        rows = rows.where(StudioMission.id != continuing)
    if await db.scalar(rows.with_only_columns(func.count())):
        raise StudioError("job_busy", 409)


def waiting(row: StudioMission) -> bool:
    return row.state in LIVE and (not row.due_at or row.due_at <= now())


def state(row: StudioMission) -> str:
    if not waiting(row):
        return row.state
    if row.kind == "plan":
        if row.receipt.get("proposal"):
            return "ready"
        return "uncertain" if row.receipt.get("sent") else "stopped"
    return "stopped" if row.state == "stopping" else "paused"


def write(row: StudioMission, status: str, **items: Any) -> None:
    row.state = status
    row.updated_at = now()
    row.due_at = row.updated_at + WINDOW if status in LIVE else None
    if status not in LIVE:
        row.lease = None
    if items:
        row.receipt = {**row.receipt, **items}
    studio_activity.record(row, resumed="resumed" in items)


def remainder(row: StudioMission, steps: list[Json] | None = None) -> Json | None:
    steps = row.receipt.get("steps", []) if steps is None else steps
    pending = [s for s in steps if s["state"] == "pending"]
    if not pending or any(s["state"] not in ("pending", "complete") for s in steps):
        return None
    amount = budget([s["cost"] for s in pending], any(s["previous"] for s in pending))
    approval = [row.scope["proof"], row.epoch, [s["shoot_id"] for s in pending], amount]
    if restart := [s["shoot_id"] for s in pending if s.get("restart_local")]:
        approval.append({"restart_local": restart})
    proof = digest(approval)
    return {"budget": amount, "proof": proof, "expires": row.scope["expires"]}


def _progress(row: StudioMission, children: dict[str, StudioShoot]) -> tuple[str, list[Json], str | None]:
    """Resolve settled or collected children on reads without modifying the worker's durable checkpoints."""
    current = state(row)
    expired = waiting(row)
    steps = [
        studio_checkpoint.projected(row, s, child, recover=current == "paused" and expired) if (child := children.get(s["shoot_id"])) and child.approval_id else s for s in row.receipt.get("steps", [])
    ]
    error = "job_interrupted" if expired else row.receipt.get("error")
    if not steps or current in LIVE or row.state == "stopping" or current == "stopped":
        if expired and current == "stopped":
            steps = [{**s, "state": "skipped"} if s["state"] == "pending" else s for s in steps]
        return current, steps, error
    outcomes = {s["state"] for s in steps}
    if outcomes == {"complete"}:
        return "complete", steps, None
    if "uncertain" in outcomes:
        return "uncertain", steps, error
    if "complete" in outcomes and not outcomes <= {"complete", "pending", "active", *studio_shoots.ACTIVE}:
        return "partial", steps, error
    if current == "paused" and not outcomes.intersection({"pending", "active", *studio_shoots.ACTIVE}):
        return "failed", steps, error
    return current, steps, error


def view(row: StudioMission, children: dict[str, StudioShoot] | None = None) -> Json:
    receipt = row.receipt
    status, steps, error = _progress(row, children or {})
    return {
        "id": row.id,
        "revision_id": row.revision_id,
        "parent_id": row.parent_id,
        "kind": row.kind,
        "state": status,
        "epoch": row.epoch,
        **({"event_seq": receipt["events"][-1]["seq"]} if receipt.get("events") else {}),
        "scope": row.scope["selection"],
        "options": row.scope.get("options", []),
        "model": row.scope.get("model"),
        "budget": row.scope["budget"],
        "error": error,
        "sent": receipt.get("sent", False),
        "draft": row.scope.get("draft"),
        "title": row.scope.get("title", ""),
        "remaining": remainder(row, steps) if status == "paused" else None,
        "usage": receipt.get("usage"),
        "proposal": receipt.get("proposal") if status == "ready" else None,
        "trial_id": receipt.get("trial_id"),
        "steps": steps,
        "created_at": row.created_at.astimezone(UTC),
        "updated_at": row.updated_at.astimezone(UTC),
    }


async def receipt(db: AsyncSession, actor: Actor, pid: str, bid: str, key: str) -> Json:
    # Keep this read available after activation is turned off. A missing row never grants a retry.
    await actor.branch(db, pid, bid)
    m, r = StudioMission, StudioRevision
    query = actor.rows(m).join(r, r.id == m.revision_id).where(m.project_id == pid, m.request_id == key, r.branch_id == bid, r.tenant_id == actor.tenant_id, r.owner_id == actor.owner_id)
    row = await db.scalar(query)
    return {"mission_id": row.id if row else None}


async def history(db: AsyncSession, actor: Actor, pid: str, bid: str, before: str | None) -> Json:
    await actor.branch(db, pid, bid)
    r, m = StudioRevision, StudioMission
    query = actor.rows(m).join(r, r.id == m.revision_id).where(m.project_id == pid, r.branch_id == bid, r.tenant_id == actor.tenant_id, r.owner_id == actor.owner_id)
    if before:
        cursor = await required(db, query.where(m.id == before))
        query = query.where((m.created_at < cursor.created_at) | ((m.created_at == cursor.created_at) & (m.id < before)))
    records = (await db.execute(query.add_columns(r.number).order_by(m.created_at.desc(), m.id.desc()).limit(25))).all()
    # Bound this to a single project-scoped read, even when the page spans multiple interrupted batches.
    changed = [s["shoot_id"] for row, _ in records[:24] for s in row.receipt.get("steps", []) if s["state"] in ("active", "recoverable")]
    active = {s.id: s for s in await shoots(db, actor, pid, list(dict.fromkeys(changed))) if s.approval_id}
    items = []
    for row, number in records[:24]:
        proposed = row.receipt.get("proposal") or {}
        status, steps, error = _progress(row, active)
        items.append(
            {
                "id": row.id,
                "parent_id": row.parent_id,
                "revision_id": row.revision_id,
                "number": number,
                "kind": row.kind,
                "state": status,
                "title": proposed.get("title") or row.scope.get("title", ""),
                "mode": "review" if row.scope["selection"].get("inspect_id") else "sequence" if row.scope["selection"].get("arc") else "edit",
                "model": row.scope.get("model"),
                "created_at": row.created_at.astimezone(UTC),
                "count": len(steps) if row.kind == "batch" else len(row.scope["selection"]["targets"]),
                "completed": sum(s["state"] == "complete" for s in steps),
                "usage": row.receipt.get("usage"),
                "error": error,
            }
        )
    return {"items": items, "next": items[-1]["id"] if len(records) > 24 else None}


async def shoots(db: AsyncSession, actor: Actor, pid: str, keys: list[str]) -> list[StudioShoot]:
    if not keys:
        return []
    query = actor.rows(StudioShoot).where(StudioShoot.project_id == pid, StudioShoot.id.in_(keys))
    found = {r.id: r for r in await db.scalars(query)}
    if len(found) != len(keys):
        raise StudioError("studio_not_found", 404)
    return [found[key] for key in keys]


async def events(db: AsyncSession, actor: Actor, pid: str, mid: str, branch_id: str, after: int) -> Json:
    row = await find(db, actor, pid, mid)
    if (await actor.revision(db, pid, row.revision_id)).branch_id != branch_id:
        raise StudioError("mission_unavailable", 404)
    return studio_activity.read(row, branch_id, after)


async def detail(db: AsyncSession, actor: Actor, pid: str, mid: str, branch_id: str | None = None) -> Json:
    row = await find(db, actor, pid, mid)
    if branch_id and (await actor.revision(db, pid, row.revision_id)).branch_id != branch_id:
        raise StudioError("mission_unavailable", 404)
    # Return the previous decisions only when they were actually included in this turn.
    baseline = None
    if row.kind == "plan" and row.state == "ready" and row.parent_id and row.scope["selection"]["previous_id"] == row.parent_id:
        previous = await find(db, actor, pid, row.parent_id)
        if previous.revision_id == row.revision_id and previous.kind == "plan" and previous.state == "ready":
            targets = set(row.scope["selection"]["targets"])
            baseline = [b for b in previous.receipt["proposal"]["beats"] if b["target_id"] in targets]
    steps = row.receipt.get("steps", [])
    submitted = {s["shoot_id"] for s in steps if s["state"] not in ("pending", "skipped")}
    remaining = {s["shoot_id"] for s in steps if s["state"] == "pending"} if state(row) == "paused" else set()
    children = await shoots(db, actor, pid, list(submitted | remaining))
    # Unapproved reservations expose the model and charge for review, never a standalone approval proof.
    receipts = {s.id: studio_shoots.view(s) for s in children if s.id in submitted and s.approval_id}
    results = [receipts[s["shoot_id"]] for s in steps if s["shoot_id"] in receipts]
    data = view(row, {s.id: s for s in children if s.id in submitted})
    if data["remaining"]:
        data["remaining"]["routes"] = [
            {"shoot_id": child.id, "name": child.scope["model"], "provider": child.scope["provider"], "instance": child.scope["instance"], "seconds": child.scope["seconds"]}
            for child in children
            if child.id in remaining and child.model_id
        ]
    ids = {i["asset_id"] for result in results for i in result["items"] if i.get("asset_id")}
    assets = await actor.assets(db, pid, ids)
    return {"mission": data, "baseline": baseline, "shoots": results, "assets": [asset_view(a) for a in assets.values()]}


def identity(actor: Actor, pid: str, role: str, body: Json) -> str:
    return digest(["studio-mission/1", role, actor.tenant_id, actor.owner_id, pid, body])


def reservation_owner(batch: StudioMission, step: Json, child: StudioShoot) -> str:
    """Admission stored the original proof. Recheck its binding whenever this step is consumed."""
    proof = step.get("reused")
    if not proof:
        return str(batch.id)
    origin = batch.scope["draft"].get("reuse_from")
    item = child.receipt["items"][0]
    report = item.get("inspection") or {}
    if (
        not origin
        or proof["batch_id"] != origin
        or proof["shoot_id"] != child.id
        or proof["variant"] != 0
        or proof["asset_id"] != item.get("asset_id")
        or proof["target_id"] != step["target_id"]
        or report.get("status") != "checked"
        or any(report.get(k) != v for k, v in proof.items() if k != "batch_id")
    ):
        raise StudioError("evidence_changed", 409)
    return str(origin)
