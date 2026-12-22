"""Read-only project context, followed by a separately authorised single planning call."""

import asyncio
import hashlib
import json
from base64 import b64encode
from dataclasses import dataclass
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission, async_db_connection
from api.db.services import studio_adapters, studio_autotrial, studio_evidence, studio_inputs, studio_lease, studio_planner, studio_reframe, studio_runs
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json
from api.media import studio_arc, studio_critic
from api.media import studio_treatment as artist
from api.media.model_use import hold_registration
from api.media.studio_mission import MAX_OUTPUT, Brief, PlanRequest, Scope, Treatment
from api.media.studio_protocol import StudioError
from api.model_gateway.pricing import ModelPrice
from api.skills.usage import guidance_rules
from common.app_config import get_app_config

TTL = 15 * 60
_decode = asyncio.Semaphore(2)
_planners = asyncio.Semaphore(4)


def vision(model_id: str) -> bool:
    return "director_vision" in get_app_config().creative_studio.trial_models.get(model_id, ())


def can_review(model_id: str) -> bool:
    return vision(model_id) and "director_review" in get_app_config().creative_studio.trial_models.get(model_id, ())


async def models(db: AsyncSession, actor: Actor) -> list[Json]:
    jobs.require(actor)
    return [
        {
            **model,
            "vision": "ideas" in model["routes"] and vision(model["id"]),
            "review": jobs.sequence_enabled(actor) and "ideas" in model["routes"] and can_review(model["id"]),
            "repair": studio_reframe.available(actor) and "ideas" in model["routes"] and can_review(model["id"]),
        }
        for model in await studio_adapters.catalog(db, actor)
    ]


async def samples(db: AsyncSession, actor: Actor, pid: str, brief: Brief, match: str) -> tuple[bytes, ...]:
    if "frames" not in brief.scope.fields:
        return ()
    jobs.require(actor)
    actor.require(True)
    if not brief.model_id or not vision(brief.model_id):
        raise StudioError("mission_vision", 403)
    doc = await studio_runs.current(db, actor, pid, brief.scope.revision_id, match)
    rows = artist.placements(doc, brief.scope, await jobs.catalog(db, actor, brief.scope))
    if brief.scope.inspect_id:
        if not can_review(brief.model_id):
            raise StudioError("mission_vision", 403)
        clips = await studio_evidence.reviewed(db, actor, pid, doc, brief.scope.inspect_id, brief.scope.revision_id, [r["id"] for r in rows])
        return await studio_evidence.samples(db, actor, pid, doc, clips)
    keys = artist.stills(rows, brief.scope)
    await db.commit()
    result: list[bytes] = []
    async with _decode:
        for key, index in keys:
            frame = await studio_inputs.extract(db, actor, pid, brief.scope.revision_id, key, index)
            result.append(await asyncio.to_thread(studio_evidence.thumbnail, frame))
    return tuple(result)


async def _previous(db: AsyncSession, actor: Actor, pid: str, brief: Brief) -> Json | None:
    scope = brief.scope
    if not scope.previous_id:
        return None
    prior = await jobs.find(db, actor, pid, scope.previous_id)
    if prior.kind != "plan" or prior.state != "ready" or prior.revision_id != scope.revision_id or prior.model_id != brief.model_id:
        raise StudioError("mission_previous", 409)
    # A prior rationale could mention any previously disclosed shot. Narrowing the read set starts a new turn.
    old = Scope.model_validate(prior.scope["selection"])
    if old.inspect_id or bool(old.arc) != bool(scope.arc) or old.methods != scope.methods:
        raise StudioError("mission_previous", 409)
    if old.arc and scope.arc and not set(old.arc.samples) <= set(scope.arc.samples):
        raise StudioError("mission_previous", 409)
    if not set(old.targets + old.references) <= set(scope.targets + scope.references) or not set(old.fields) <= set(scope.fields) or not set(old.skills) <= set(scope.skills):
        raise StudioError("mission_previous", 409)
    return dict(prior.receipt["proposal"])


@dataclass(frozen=True, slots=True)
class Guide:
    rules: str
    schema: type[BaseModel]
    name: str
    limit: int


def guide(scope: Scope, content: Json) -> Guide:
    if scope.inspect_id:
        return Guide(studio_critic.RULES, studio_critic.schema(content), "studio_critique", MAX_OUTPUT)
    if scope.arc:
        limit = 1800 + 160 * len(scope.targets) + 185 * len(content["sequence"]["groups"])
        return Guide(studio_arc.RULES, studio_arc.Sequence, "studio_sequence", max(MAX_OUTPUT, limit))
    return Guide(artist.RULES, Treatment, "studio_treatment", MAX_OUTPUT)


@dataclass(slots=True, repr=False)
class Preview:
    rows: list[Json]
    catalog: artist.Tools
    content: Json
    config: Json
    price: ModelPrice | None
    snapshot: Json
    guide: Guide

    def public(self, images: tuple[bytes, ...]) -> Json:
        # Only the owner sees these samples during explicit preflight. Neither images nor the brief enter receipts.
        return {
            **{k: self.snapshot[k] for k in ("proof", "model", "cost", "budget", "expires")},
            "context": {k: v for k, v in self.content.items() if k != "goal"},
            **({"repair_rule": self.snapshot["repair_rule"], "reframe": self.snapshot["selection"]["reframe"]} if "repair_rule" in self.snapshot else {}),
            "stills": [b64encode(p).decode("ascii") for p in images],
        }


def _cost(price: ModelPrice | None, payload: Json, image_count: int, enabled: bool, spec: Guide) -> Json:
    cost: Json = {"calls": int(enabled), "basis": "local", "amount_micros": None, "currency": None, "source": None}
    if not enabled:
        return cost
    cost.update(basis="unknown")
    if not price or price.images:
        return cost
    # A labelled planning estimate, not a token guarantee. Count the schema, instructions and sample allowance.
    size = len(json.dumps([payload, spec.rules, spec.schema.model_json_schema()], ensure_ascii=False).encode()) + 1024 + 1024 * image_count
    amount = price.cost(size, spec.limit)
    cost.update(basis="metered", currency="USD", source=price.source)
    if amount is not None:
        cost.update(basis="estimate", amount_micros=studio_adapters.micros(amount))
    return cost


async def preview(db: AsyncSession, actor: Actor, pid: str, brief: Brief, match: str, images: tuple[bytes, ...], expires: int, *, lock: bool = False, exclude: str | None = None) -> Preview:
    jobs.require(actor)
    scope = brief.scope
    doc = await studio_runs.current(db, actor, pid, scope.revision_id, match, lock=lock)
    disclosed: list[Json] = []
    catalog = await jobs.catalog(db, actor, scope, lock=lock, disclosed=disclosed)
    rows = artist.placements(doc, scope, catalog)
    if not scope.inspect_id and len(artist.stills(rows, scope)) != len(images):
        raise StudioError("mission_frames")
    payload = artist.context(brief, doc, rows, catalog, await _previous(db, actor, pid, brief))
    studio_arc.organize(doc, scope, rows, payload)
    evidence = []
    if scope.inspect_id:
        if not brief.model_id or not can_review(brief.model_id):
            raise StudioError("mission_vision", 403)
        clips = await studio_evidence.reviewed(db, actor, pid, doc, scope.inspect_id, scope.revision_id, [r["id"] for r in rows])
        evidence = studio_critic.bind(payload, [{**clip.stamp(), "positions": clip.sample()} for clip in clips], images)
    spec = guide(scope, payload)
    if disclosed:
        payload["methods"] = disclosed
        if len(json.dumps(payload, ensure_ascii=False).encode()) > (2 if scope.arc else 1) * artist.MAX_CONTEXT_BYTES:
            raise StudioError("method_limit", 413)
        spec = Guide(spec.rules + "\n" + guidance_rules(disclosed), spec.schema, spec.name, spec.limit)
    config: Json = {}
    price = None
    model = None
    registration = None
    previous = False
    last: StudioMission | None = None
    # Origin and suggestion status affect admission but they do not change what would be bought.
    # Keep both in selection/proof. Two independently previewed surfaces must share one prior attempt.
    purchase = brief.model_dump()
    purchase["scope"].pop("reframe", None)
    if scope.methods:
        pins = purchase["scope"]["methods"]
        pins.pop("host")
        for entry in pins["uses"]:
            entry.pop("implicit")
    identity = jobs.identity(actor, pid, "intent", purchase)
    if brief.model_id:
        actor.require(True)
        if images and not vision(brief.model_id):
            raise StudioError("mission_vision", 403)
        available = {m["id"]: m for m in await models(db, actor)}
        for mid, route in ((brief.model_id, "ideas"), (scope.image_id, "whole"), (scope.video_id, "first")):
            if mid and route not in available.get(mid, {}).get("routes", []):
                raise StudioError("route_unavailable", 409)
        if not await hold_registration(db, brief.model_id):
            raise StudioError("model_unavailable", 404)
        config, price = await studio_planner.configure(db, actor.tenant_id, brief.model_id)
        registration = digest([studio_planner.registration(config), repr(price), available[brief.model_id]])
        model = {k: available[brief.model_id][k] for k in ("id", "name", "provider", "instance")}
        last = await db.scalar(
            actor.rows(StudioMission)
            .where(StudioMission.project_id == pid, StudioMission.kind == "plan", StudioMission.id != (exclude or ""), StudioMission.scope["intent"].astext == identity)
            .order_by(StudioMission.created_at.desc(), StudioMission.id.desc())
            .limit(1)
        )
        previous = bool(last and jobs.state(last) == "uncertain")
    cost = _cost(price, payload, len(images), bool(brief.model_id), spec)
    snap = {
        "selection": scope.model_dump(),
        "model": model,
        "registration": registration,
        "intent": identity,
        # Bind approval to the last attempt. A second tab cannot replay one paid preview with a fresh request key.
        # The same request key still returns its original receipt before any frame is decoded.
        "prior_attempt": last.id if last else None,
        "cost": cost,
        "budget": jobs.budget([cost], previous),
        "expires": expires,
        "options": [
            {**card, "targets": [r["id"] for r in rows if k in r["options"]], "recipe": recipe.model_dump() if recipe.tool in ("camera/1", "title/1") else None}
            for k, (recipe, card) in catalog.items()
        ],
        "context_hash": digest([payload, [hashlib.sha256(frame).hexdigest() for frame in images], spec.rules, spec.schema.model_json_schema(), spec.limit]),
    }
    if evidence:
        snap["evidence"] = evidence
        if scope.reframe:
            await studio_reframe.permit(db, actor, pid, doc, scope.reframe, evidence)
            snap["repair_rule"] = studio_reframe.RULE
    snap["proof"] = jobs.identity(actor, pid, "plan", snap)
    return Preview(rows, catalog, payload, config, price, snap, spec)


async def quote(db: AsyncSession, actor: Actor, pid: str, brief: Brief, match: str) -> Json:
    images = await samples(db, actor, pid, brief, match)
    offer = await preview(db, actor, pid, brief, match, images, int(now().timestamp()) + TTL)
    return offer.public(images)


def _fresh(expires: int) -> None:
    if not 0 < expires - int(now().timestamp()) <= TTL:
        raise StudioError("plan_expired", 409)


async def start(db: AsyncSession, actor: Actor, pid: str, match: str, key: str, body: PlanRequest) -> tuple[Json, tuple[bytes, ...] | None]:
    jobs.require(actor)
    fp = digest(["plan", match, body.model_dump()])
    if old := await jobs.prior(db, actor, pid, key, fp):
        return jobs.view(old), None
    _fresh(body.expires)
    brief = body.brief
    images = await samples(db, actor, pid, brief, match)
    await actor.project(db, pid, lock=True)
    if old := await jobs.prior(db, actor, pid, key, fp):
        return jobs.view(old), None
    await jobs.capacity(db, actor, pid)
    offer = await preview(db, actor, pid, brief, match, images, body.expires, lock=True)
    jobs.authorize(body.consent, offer.snapshot["proof"], offer.snapshot["budget"])
    row = StudioMission(
        **actor.fields(key, fp),
        project_id=pid,
        revision_id=brief.scope.revision_id,
        parent_id=brief.scope.previous_id or brief.scope.inspect_id,
        model_id=brief.model_id,
        kind="plan",
        epoch=0,
        scope=offer.snapshot,
        receipt={},
    )
    launch = False
    if brief.model_id:
        jobs.write(row, "queued")
    else:
        arc = brief.scope.arc
        local = studio_arc.local(arc, offer.rows, offer.catalog, offer.content) if arc else artist.local(offer.rows, offer.catalog)
        launch = bool(studio_autotrial.prepare(row, local))
    db.add(row)
    await db.commit()
    return jobs.view(row), images if brief.model_id or launch else None


async def _dispatch(actor: Actor, pid: str, mid: str, token: str, body: PlanRequest, images: tuple[bytes, ...]) -> Preview | None:
    async with async_db_connection() as db:
        await actor.project(db, pid, lock=True)
        row = await jobs.find(db, actor, pid, mid, lock=True)
        if row.kind != "plan" or jobs.state(row) != "queued":
            return None
        await studio_lease.authorized(db, actor)
        _fresh(body.expires)
        offer = await preview(db, actor, pid, body.brief, f'"{row.revision_id}"', images, body.expires, lock=True, exclude=mid)
        jobs.authorize(body.consent, offer.snapshot["proof"], offer.snapshot["budget"])
        if offer.snapshot != row.scope:
            raise StudioError("plan_changed", 409)
        row.lease = token
        # Fence before the network call. Lost contact after this commit must never lead to automatic resubmission.
        jobs.write(row, "sending", sent=True)
        await db.commit()
        return offer


async def run(actor: Actor, pid: str, mid: str, body: PlanRequest, images: tuple[bytes, ...]) -> None:
    model_id = body.brief.model_id
    if not model_id:
        async with async_db_connection() as db:
            current = await jobs.find(db, actor, pid, mid)
            lease = current.lease
        if lease:
            await studio_autotrial.launch(actor, pid, mid, lease)
        return
    token = uuid4().hex
    sent = False
    usage: Json | None = None
    proposal: Json | None = None
    error = None
    async with _planners:
        try:
            offer = await _dispatch(actor, pid, mid, token, body, images)
            if not offer:
                return
            sent = True
            spec = offer.guide
            raw, meter = await studio_planner.structured(offer.config, offer.content, spec.rules, spec.schema, spec.name, spec.limit, stills=images)
            usage = await studio_planner.bill(model_id, meter, offer.price)
            if body.brief.scope.inspect_id:
                proposal = studio_critic.proposal(raw, offer.rows, offer.catalog, offer.snapshot["evidence"], spec.schema)
            elif body.brief.scope.arc:
                proposal = studio_arc.proposal(raw, offer.rows, offer.catalog, offer.content)
            else:
                proposal = artist.treatment(raw, offer.rows, offer.catalog)
        except StudioError as exc:
            error = exc.code
        except Exception:
            error = "dispatch_unknown" if sent else "job_interrupted"
    async with async_db_connection() as db:
        row = await jobs.find(db, actor, pid, mid, lock=True)
        if row.kind != "plan" or (row.lease != token if sent else row.state != "queued"):
            return
        late = jobs.waiting(row)
        if row.state == "stopping":
            proposal = None
        status = "uncertain" if error == "dispatch_unknown" else "stopped" if row.state == "stopping" else "ready" if proposal else "failed"
        lease = None
        if not late and proposal and status == "ready" and (body.brief.scope.arc or body.brief.scope.reframe):
            row.receipt = {**row.receipt, "usage": usage, "error": error}
            lease = studio_autotrial.prepare(row, proposal)
        else:
            jobs.write(row, status, proposal=proposal, usage=usage, error=error)
        await db.commit()
    if lease:
        await studio_autotrial.launch(actor, pid, mid, lease)
