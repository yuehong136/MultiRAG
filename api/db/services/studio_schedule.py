"""Price exactly the owner's edited decisions. The model has no execution authority."""

from collections import Counter

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset, StudioMission, StudioShoot
from api.db.services import studio_evidence, studio_inputs, studio_reframe, studio_reuse, studio_runs, studio_shoots
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, replay
from api.media import studio_treatment as artist
from api.media.studio_direction import Approval, Direction
from api.media.studio_mission import MAX_PAID, BatchRequest, Consent, Draft, Scope
from api.media.studio_protocol import StudioError
from api.media.studio_recipe import Invocation, Rehearse
from api.media.studio_skill_compile import compile_trial


def _check_plan(plan: StudioMission, token: str | None) -> None:
    if plan.kind != "plan":
        raise StudioError("mission_not_ready", 409)
    if token:
        if jobs.state(plan) != "running" or plan.lease != token or not ((plan.scope["selection"].get("arc") or {}).get("auto_trial") or plan.scope["selection"].get("reframe")):
            raise StudioError("run_changed", 409)
    elif jobs.state(plan) != "ready":
        raise StudioError("mission_not_ready", 409)


async def compile_steps(
    db: AsyncSession, actor: Actor, pid: str, plan: StudioMission, match: str, draft: Draft, *, lock: bool = False, token: str | None = None, retained: dict[str, studio_reuse.Retained] | None = None
) -> list[Direction]:
    jobs.require(actor)
    _check_plan(plan, token)
    scope = Scope.model_validate(plan.scope["selection"])
    doc = await studio_runs.current(db, actor, pid, scope.revision_id, match, lock=lock)
    catalog = await jobs.catalog(db, actor, scope, lock=lock)
    rows = artist.placements(doc, scope, catalog)
    chosen = {s.target_id: s for s in draft.steps}
    if not chosen.keys() <= set(scope.targets):
        raise StudioError("mission_scope", 409)
    await studio_evidence.verify_repair(db, actor, pid, doc, plan, set(chosen))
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
        if scope.inspect_id and not suggested[tid]["source"]:
            raise StudioError("mission_scope", 409)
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
    if scope.inspect_id:
        studio_reframe.validate(actor, pid, plan, specs, automatic=bool(token))
    if token and (any(d.calls or d.model_id or d.action != "camera" for d in specs) or draft != proposed_draft(plan)):
        raise StudioError("mission_scope", 409)
    if sum(d.calls for d in specs) > MAX_PAID:
        raise StudioError("mission_call_limit", 409)
    if draft.reuse_from:
        if scope.inspect_id or token or retained is None:
            raise StudioError("mission_scope", 409)
        retained.update(await studio_reuse.matching(db, actor, pid, plan, draft.reuse_from, specs, match))
    expected = sum(len(d.variants) * (2 if d.action == "motion" else 1) for d in specs if not retained or d.target_id not in retained)
    count = await db.scalar(actor.rows(StudioAsset).where(StudioAsset.project_id == pid).with_only_columns(func.count()))
    if (count or 0) + expected > 512:
        raise StudioError("asset_limit", 409)
    return specs


def _offer(actor: Actor, pid: str, mid: str, match: str, draft: Draft, quotes: list[Json], retained: dict[str, studio_reuse.Retained], expires_at: int | None = None) -> Json:
    costs = [q["scope"]["cost"] for q in quotes]
    previous = any(q["scope"]["previous_unknown"] for q in quotes)
    budget = jobs.budget(costs, previous)
    # Old quote windows no longer matter: a retained step will never be approved a second time.
    pending = [q for q in quotes if q["state"] == "quoted"]
    limit = int((now() + studio_shoots.APPROVAL_WINDOW).timestamp())
    expires = min((int(q["expires_at"].timestamp()) for q in pending), default=expires_at or limit)
    if draft.reuse_from and (expires <= now().timestamp() or expires > limit or expires_at not in (None, expires)):
        raise StudioError("plan_expired", 409)
    proof = jobs.identity(
        actor,
        pid,
        "batch",
        {
            "plan": mid,
            "base": match,
            "draft": draft.model_dump(),
            "quotes": [q["proof"] for q in quotes],
            **({"reused": [r.stamp for r in retained.values()], "expires": expires} if draft.reuse_from else {}),
            "budget": budget,
        },
    )
    return {"budget": budget, "proof": proof, "expires": expires}


def proposed_draft(plan: StudioMission) -> Draft | None:
    items = [{k: b[k] for k in ("target_id", "source", "controls", "value")} for b in plan.receipt["proposal"]["beats"] if b["source"]]
    if selected := plan.scope["selection"].get("reframe"):
        qualified = studio_reframe.qualified(plan.receipt["proposal"], selected)
        items = [s for s in items if s["target_id"] in qualified]
    return Draft.model_validate({"steps": items}) if items else None


async def preflight(db: AsyncSession, actor: Actor, pid: str, mid: str, match: str, key: str, draft: Draft, *, token: str | None = None) -> Json:
    plan = await jobs.find(db, actor, pid, mid)
    retained: dict[str, studio_reuse.Retained] = {}
    specs = await compile_steps(db, actor, pid, plan, match, draft, token=token, retained=retained)
    review = plan.scope["selection"].get("inspect_id")
    if review:
        doc = await studio_runs.current(db, actor, pid, plan.revision_id, match)
        await studio_evidence.verify_pixels(db, actor, pid, doc, plan)
    quotes = []
    for i, spec in enumerate(specs):
        if token:
            await db.refresh(plan)
            _check_plan(plan, token)
        if old := retained.get(spec.target_id):
            quotes.append(old.receipt)
            continue
        request = digest(["mission-offer", mid, key, i])
        offer = await studio_shoots.quote(db, actor, pid, match, request, spec, review=plan.id if review else None)
        if offer["state"] != "quoted":
            raise StudioError("plan_expired", 409)
        quotes.append(offer)
    result = _offer(actor, pid, mid, match, draft, quotes, retained)
    result["entries"] = [{"offer": offer, "direction": d.model_dump(), **({"reused": retained[d.target_id].stamp} if d.target_id in retained else {})} for offer, d in zip(quotes, specs, strict=True)]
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


async def reserve(db: AsyncSession, actor: Actor, pid: str, mid: str, match: str, key: str, body: BatchRequest, *, token: str | None = None) -> tuple[Json, bool]:
    jobs.require(actor)
    fp = digest(["batch", mid, match, body.model_dump()])
    await actor.project(db, pid, lock=True)
    if old := await jobs.prior(db, actor, pid, key, fp):
        return jobs.view(old), False
    await jobs.capacity(db, actor, pid, continuing=mid if token else None)
    plan = await jobs.find(db, actor, pid, mid, lock=bool(token))
    retained: dict[str, studio_reuse.Retained] = {}
    if bool(body.draft.reuse_from) != bool(body.expires):
        raise StudioError("plan_changed", 409)
    specs = await compile_steps(db, actor, pid, plan, match, body.draft, lock=True, token=token, retained=retained)
    if len(body.shoots) != len(specs) or len(set(body.shoots)) != len(specs):
        raise StudioError("plan_changed", 409)
    children = [await studio_shoots.find(db, actor, pid, sid, lock=True) for sid in body.shoots]
    summary = _offer(actor, pid, mid, match, body.draft, [studio_shoots.view(c) for c in children], retained, body.expires)
    jobs.authorize(body.consent, summary["proof"], summary["budget"])
    for spec, child in zip(specs, children, strict=True):
        if kept := retained.get(spec.target_id):
            if child.id != kept.stamp["shoot_id"] or child.receipt.get("reservation") != kept.stamp["batch_id"]:
                raise StudioError("plan_changed", 409)
            continue
        await check(db, actor, pid, match, spec, child, body.consent)
    # Body has been checked against the exact proposal or editable local fields.
    scope = {**summary, "selection": plan.scope["selection"], "title": plan.receipt["proposal"]["title"], "draft": body.draft.model_dump(), "consent": body.consent.model_dump()}
    job = StudioMission(**actor.fields(key, fp), project_id=pid, revision_id=plan.revision_id, parent_id=mid, kind="batch", epoch=0, scope=scope, receipt={})
    if scope["selection"].get("inspect_id"):
        await studio_reframe.reserve(db, actor, plan, job, specs, children, automatic=bool(token))
    elif any(c.receipt.get("review") for c in children):
        raise StudioError("mission_scope", 409)
    steps = []
    for spec, child in zip(specs, children, strict=True):
        assert spec.skill
        if kept := retained.get(spec.target_id):
            steps.append({"target_id": spec.target_id, "shoot_id": child.id, "state": "complete", "source": spec.skill.source, "cost": child.scope["cost"], "previous": False, "reused": kept.stamp})
            continue
        child.receipt = {**child.receipt, "reservation": job.id}
        if scope["selection"].get("methods"):
            child.receipt = {**child.receipt, "methods": True}
        if scope["selection"].get("arc") or scope["selection"].get("inspect_id"):
            child.receipt = {**child.receipt, "sequence": True}
        steps.append({"target_id": spec.target_id, "shoot_id": child.id, "state": "pending", "source": spec.skill.source, "cost": child.scope["cost"], "previous": child.scope["previous_unknown"]})
    fresh = len(retained) < len(steps)
    jobs.write(job, "queued" if fresh else "complete", steps=steps)
    if token:
        _check_plan(plan, token)
        if plan.scope["selection"].get("reframe") and plan.scope["expires"] <= now().timestamp():
            raise StudioError("plan_expired", 409)
        if summary["budget"]["calls"] or summary["budget"]["previous"]:
            raise StudioError("mission_scope", 409)
        jobs.write(plan, "ready", trial_id=job.id)
    db.add(job)
    await db.commit()
    return jobs.view(job), fresh
