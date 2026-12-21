"""A project decision is separate from its paid planner call and from its candidate shoots."""

from datetime import UTC, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission, StudioRevision, StudioShoot
from api.db.services import studio_shoots, studio_skills
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view, replay, required
from api.media.studio_mission import Consent, Scope
from api.media.studio_protocol import StudioError
from api.media.studio_treatment import Tools, tools
from common.app_config import get_app_config

LIVE = ("queued", "running", "sending", "pausing", "stopping")
WINDOW = timedelta(minutes=4)


def enabled(actor: Actor) -> bool:
    flags = get_app_config().creative_studio.director
    return studio_skills.enabled(actor) and (actor.tenant_id in flags or "*" in flags)


def require(actor: Actor) -> None:
    if not enabled(actor):
        raise StudioError("mission_disabled", 403)


async def catalog(db: AsyncSession, actor: Actor, scope: Scope) -> Tools:
    require(actor)
    custom = {k: await studio_skills.resolve(db, actor, k, None) for k in scope.skills}
    return tools(scope, custom)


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
        if cost.get("basis") == "unknown" or (amount is None and cost["basis"] != "metered"):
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


async def capacity(db: AsyncSession, actor: Actor, pid: str) -> None:
    rows = actor.rows(StudioMission).where(StudioMission.project_id == pid, StudioMission.state.in_(LIVE), StudioMission.due_at > now())
    if await db.scalar(rows.with_only_columns(func.count())):
        raise StudioError("job_busy", 409)


def waiting(row: StudioMission) -> bool:
    return row.state in LIVE and (not row.due_at or row.due_at <= now())


def state(row: StudioMission) -> str:
    if not waiting(row):
        return row.state
    if row.kind == "plan":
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


def remainder(row: StudioMission) -> Json | None:
    pending = [s for s in row.receipt.get("steps", []) if s["state"] == "pending"]
    if not pending:
        return None
    amount = budget([s["cost"] for s in pending], any(s["previous"] for s in pending))
    proof = digest([row.scope["proof"], row.epoch, [s["shoot_id"] for s in pending], amount])
    return {"budget": amount, "proof": proof, "expires": row.scope["expires"]}


def view(row: StudioMission) -> Json:
    receipt = row.receipt
    return {
        "id": row.id,
        "revision_id": row.revision_id,
        "parent_id": row.parent_id,
        "kind": row.kind,
        "state": state(row),
        "epoch": row.epoch,
        "scope": row.scope["selection"],
        "options": row.scope.get("options", []),
        "model": row.scope.get("model"),
        "budget": row.scope["budget"],
        "error": "job_interrupted" if waiting(row) else receipt.get("error"),
        "sent": receipt.get("sent", False),
        "draft": row.scope.get("draft"),
        "title": row.scope.get("title", ""),
        "remaining": remainder(row) if state(row) == "paused" else None,
        "usage": receipt.get("usage"),
        "proposal": receipt.get("proposal"),
        "steps": receipt.get("steps", []),
        "created_at": row.created_at.astimezone(UTC),
        "updated_at": row.updated_at.astimezone(UTC),
    }


async def history(db: AsyncSession, actor: Actor, pid: str, bid: str, before: str | None) -> Json:
    await actor.branch(db, pid, bid)
    r, m = StudioRevision, StudioMission
    query = actor.rows(m).join(r, r.id == m.revision_id).where(m.project_id == pid, r.branch_id == bid, r.tenant_id == actor.tenant_id, r.owner_id == actor.owner_id)
    if before:
        cursor = await required(db, query.where(m.id == before))
        query = query.where((m.created_at < cursor.created_at) | ((m.created_at == cursor.created_at) & (m.id < before)))
    records = (await db.execute(query.add_columns(r.number).order_by(m.created_at.desc(), m.id.desc()).limit(25))).all()
    items = []
    for row, number in records[:24]:
        proposed = row.receipt.get("proposal") or {}
        steps = row.receipt.get("steps", [])
        items.append(
            {
                "id": row.id,
                "parent_id": row.parent_id,
                "revision_id": row.revision_id,
                "number": number,
                "kind": row.kind,
                "state": state(row),
                "title": proposed.get("title") or row.scope.get("title", ""),
                "model": row.scope.get("model"),
                "created_at": row.created_at.astimezone(UTC),
                "count": len(steps) if row.kind == "batch" else len(row.scope["selection"]["targets"]),
                "completed": sum(s["state"] == "complete" for s in steps),
                "usage": row.receipt.get("usage"),
                "error": row.receipt.get("error"),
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


async def detail(db: AsyncSession, actor: Actor, pid: str, mid: str) -> Json:
    row = await find(db, actor, pid, mid)
    data = view(row)
    # Quoted (unapproved) shoots are private to the batch. Read recovery through their actual receipts.
    take_ids = [s["shoot_id"] for s in data["steps"] if s["state"] not in ("pending", "skipped")]
    results = [studio_shoots.view(s) for s in await shoots(db, actor, pid, take_ids) if s.approval_id]
    actual = {item["id"]: item["state"] for item in results}
    data["steps"] = [{**step, "state": actual.get(step["shoot_id"], step["state"])} for step in data["steps"]]
    ids = {i["asset_id"] for result in results for i in result["items"] if i.get("asset_id")}
    assets = await actor.assets(db, pid, ids)
    return {"mission": data, "shoots": results, "assets": [asset_view(a) for a in assets.values()]}


def identity(actor: Actor, pid: str, role: str, body: Json) -> str:
    return digest(["studio-mission/1", role, actor.tenant_id, actor.owner_id, pid, body])
