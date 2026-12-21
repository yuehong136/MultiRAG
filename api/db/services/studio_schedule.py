"""Price exactly the owner's edited decisions. The model has no execution authority."""

from collections import Counter

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset, StudioMission, StudioShoot
from api.db.services import studio_inputs, studio_runs, studio_shoots
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, replay
from api.media import studio_treatment as artist
from api.media.studio_direction import Approval, Direction
from api.media.studio_mission import MAX_PAID, BatchRequest, Consent, Draft, Scope
from api.media.studio_protocol import StudioError
from api.media.studio_recipe import Invocation, Rehearse
from api.media.studio_skill_compile import compile_trial


async def compile_steps(db: AsyncSession, actor: Actor, pid: str, plan: StudioMission, match: str, draft: Draft, *, lock: bool = False) -> list[Direction]:
    jobs.require(actor)
    if plan.kind != "plan" or plan.state != "ready":
        raise StudioError("mission_not_ready", 409)
    scope = Scope.model_validate(plan.scope["selection"])
    doc = await studio_runs.current(db, actor, pid, scope.revision_id, match, lock=lock)
    catalog = await jobs.catalog(db, actor, scope)
    rows = artist.placements(doc, scope, catalog)
    chosen = {s.target_id: s for s in draft.steps}
    if not chosen.keys() <= set(scope.targets):
        raise StudioError("mission_scope", 409)
    suggested = {b["target_id"]: b for b in plan.receipt["proposal"]["beats"]}
    # Project multiple placements of the same shot together, never overwrite an old take.
    additions = Counter(c.shot_id for c in doc.clips if c.id in chosen)
    if any(len(shot.takes) + additions[shot.id] > 32 for shot in doc.shots):
        raise StudioError("take_limit", 409)
    specs = []
    for row in rows:
        tid = row["id"]
        if tid not in chosen:
            continue
        choice = chosen[tid]
        artist.check_step(row, choice, catalog)
        model = None
        recipe = catalog[choice.source][0]
        if recipe.tool in ("look/1", "animate/1"):
            proposed = suggested[tid]
            # No free-form generation prompt is written to a checkpoint. Any new paid direction needs a fresh proposal.
            if (choice.source, choice.value) != (proposed["source"], proposed["value"]):
                raise StudioError("mission_scope", 409)
            model = scope.image_id if recipe.tool == "look/1" else scope.video_id
        request = Rehearse(
            revision_id=scope.revision_id,
            target_id=tid,
            start=0,
            end=row["frames"],
            frame=0,
            language=scope.language,
            model_id=model,
            skill=Invocation(source=choice.source, controls=choice.controls, value=choice.value),
        )
        specs.append(compile_trial(recipe, request))
    if sum(d.calls for d in specs) > MAX_PAID:
        raise StudioError("mission_call_limit", 409)
    expected = sum(len(d.variants) * (2 if d.action == "motion" else 1) for d in specs)
    count = await db.scalar(actor.rows(StudioAsset).where(StudioAsset.project_id == pid).with_only_columns(func.count()))
    if (count or 0) + expected > 512:
        raise StudioError("asset_limit", 409)
    return specs


def _offer(actor: Actor, pid: str, mid: str, match: str, draft: Draft, quotes: list[Json]) -> Json:
    costs = [q["scope"]["cost"] for q in quotes]
    previous = any(q["scope"]["previous_unknown"] for q in quotes)
    budget = jobs.budget(costs, previous)
    expires = min(q["expires_at"] for q in quotes)
    proof = jobs.identity(
        actor,
        pid,
        "batch",
        {
            "plan": mid,
            "base": match,
            "draft": draft.model_dump(),
            "quotes": [q["proof"] for q in quotes],
            "budget": budget,
        },
    )
    return {"budget": budget, "proof": proof, "expires": int(expires.timestamp())}


async def preflight(db: AsyncSession, actor: Actor, pid: str, mid: str, match: str, key: str, draft: Draft) -> Json:
    plan = await jobs.find(db, actor, pid, mid)
    specs = await compile_steps(db, actor, pid, plan, match, draft)
    quotes = []
    for i, spec in enumerate(specs):
        request = digest(["mission-offer", mid, key, i])
        offer = await studio_shoots.quote(db, actor, pid, match, request, spec)
        if offer["state"] != "quoted":
            raise StudioError("plan_expired", 409)
        quotes.append(offer)
    result = _offer(actor, pid, mid, match, draft, quotes)
    result["entries"] = [{"offer": offer, "direction": d.model_dump()} for offer, d in zip(quotes, specs, strict=True)]
    return result


def approval(spec: Direction, row: StudioShoot, consent: Consent) -> Approval:
    cost = row.scope["cost"]
    return Approval(
        direction=spec,
        proof=studio_shoots.view(row)["proof"],
        max_calls=cost["calls"],
        currency=cost["currency"],
        budget_micros=cost["amount_micros"],
        accept_metered=consent.accept_metered,
        accept_unknown=consent.accept_unknown,
        acknowledge_previous=consent.acknowledge_previous and row.scope["previous_unknown"],
    )


async def check(db: AsyncSession, actor: Actor, pid: str, match: str, spec: Direction, row: StudioShoot, consent: Consent, *, reservation: str | None = None) -> None:
    if row.receipt.get("reservation") != reservation or row.approval_id:
        raise StudioError("already_approved", 409)
    if studio_shoots.status(row) != "quoted":
        raise StudioError("plan_expired", 409)
    replay(row, studio_shoots.fingerprint(spec, match))
    body = approval(spec, row, consent)
    studio_shoots.budget(row.scope["cost"], body)
    if spec.calls and not body.acknowledge_previous and (row.scope["previous_unknown"] or await studio_shoots.unresolved(db, actor, pid, row.scope.get("repeat_key", row.fingerprint))):
        raise StudioError("check_previous", 409)
    scene = await studio_inputs.scene(db, actor, pid, spec, match)
    if digest(scene.plan) != row.scope["plan_digest"]:
        raise StudioError("plan_changed", 409)


async def reserve(db: AsyncSession, actor: Actor, pid: str, mid: str, match: str, key: str, body: BatchRequest) -> tuple[Json, bool]:
    jobs.require(actor)
    fp = digest(["batch", mid, match, body.model_dump()])
    await actor.project(db, pid, lock=True)
    if old := await jobs.prior(db, actor, pid, key, fp):
        return jobs.view(old), False
    await jobs.capacity(db, actor, pid)
    plan = await jobs.find(db, actor, pid, mid)
    specs = await compile_steps(db, actor, pid, plan, match, body.draft, lock=True)
    if len(body.shoots) != len(specs) or len(set(body.shoots)) != len(specs):
        raise StudioError("plan_changed", 409)
    children = [await studio_shoots.find(db, actor, pid, sid, lock=True) for sid in body.shoots]
    summary = _offer(actor, pid, mid, match, body.draft, [studio_shoots.view(c) for c in children])
    jobs.authorize(body.consent, summary["proof"], summary["budget"])
    for spec, child in zip(specs, children, strict=True):
        await check(db, actor, pid, match, spec, child, body.consent)
    # Body has been checked against the exact proposal or editable local fields.
    scope = {**summary, "selection": plan.scope["selection"], "title": plan.receipt["proposal"]["title"], "draft": body.draft.model_dump(), "consent": body.consent.model_dump()}
    job = StudioMission(**actor.fields(key, fp), project_id=pid, revision_id=plan.revision_id, parent_id=mid, kind="batch", epoch=0, scope=scope, receipt={})
    steps = []
    for spec, child in zip(specs, children, strict=True):
        assert spec.skill
        child.receipt = {**child.receipt, "reservation": job.id}
        steps.append({"target_id": spec.target_id, "shoot_id": child.id, "state": "pending", "source": spec.skill.source, "cost": child.scope["cost"], "previous": child.scope["previous_unknown"]})
    jobs.write(job, "queued", steps=steps)
    db.add(job)
    await db.commit()
    return jobs.view(job), True
