"""A pair of takes is two ordinary plan receipts. Only the one the director chose can reach the cut."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from agent.sandbox.production import broker, phrases
from agent.sandbox.production.locomotion import direct, install
from api.db.db_models import StudioJob, async_db_connection
from api.db.services import studio_choreography as choreography
from api.db.services import studio_jobs as jobs
from api.db.services import studio_locomotion as gait
from api.db.services import studio_performance as performance
from api.db.services import studio_planner as planner
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, replay
from api.media.model_use import hold_registration
from api.media.studio_protocol import Cut, StudioError
from api.media.studio_stops import stops
from api.media.studio_takes import KEYS, Acting, Ask, Choice, Order, Takes, arrivals, divide, eligible, rehearse, settle


def _acted(payload: Json, run: str, body: Order, skill: str, floor: Json | None, acting: Acting, score: phrases.Score) -> Json:
    """Everything one take needs to be computed here, as often as it takes."""
    # A sampled take repeats its own seed when it continues, whatever happened to the other one.
    request = {"request": direct.request(run, body.source.frames, score)} if body.intent == "locomotion" else {}
    pair = {**payload["pair"], "label": acting.label.strip(), "feet": {"origin": body.feet, "digest": digest(floor), "floor": floor}, "acting": [a.model_dump() for a in acting.accents]}
    saved = {"score": score.model_dump(), "skill": skill, "note": acting.note.strip(), "source": body.source.model_dump(), "usage": {}, **request}
    return {**payload, "pair": pair, "gait": saved}


async def reserve(db: AsyncSession, owner: Actor, pid: str, key: str, body: Takes | Ask) -> tuple[list[Json], bool]:
    """Write both takes in one transaction. Each keeps its own score, lease, approval and retry.
    Asked for in one sentence, they wait together for the one answer, and only then become two."""
    owner.require(True)
    await owner.project(db, pid, lock=True)
    fp = digest(["takes", body.model_dump()])
    names = (key, digest(["studio-take/1", key]))
    existing = {r.request_id: r for r in await db.scalars(owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.request_id.in_(names)))}
    if existing:
        for row in existing.values():
            replay(row, fp)
        return [jobs.view(existing[name]) for name in names], False
    await jobs.ensure_available(db, owner, pid, "plan")
    revision = await owner.revision(db, pid, body.revision_id)
    if (await owner.branch(db, pid, revision.branch_id)).head != revision.number:
        raise StudioError("revision_changed", 412)
    target = next((c for c in Cut.model_validate(revision.document).clips if c.id == body.clip_id), None)
    if not target or target.frames != body.source.frames:
        raise StudioError("invalid_plan")
    if target.locked:
        raise StudioError("placement_locked", 409)
    shared: Json = {}
    if isinstance(body, Ask):
        motion = rehearse(body, body.cue)
        motion.context(body.goal, body.language, target.frames)
        # Whatever the answer may say has to fit the footsteps, so this is settled before it is paid for.
        eligible(motion, body.feet)
        if not await hold_registration(db, body.model_id):
            raise StudioError("model_unavailable", 404)
        config, _ = await planner.configure(db, owner.tenant_id, body.model_id)
        # The direction stays in memory only, as for one take.
        shared = {"model": config["llm_name"], "registration": planner.registration(config)}
    else:
        motion, floor, scores = settle(body)
    if body.intent == "locomotion" and not await asyncio.to_thread(install.runtime, performance.root()):
        raise StudioError("locomotion_unavailable", 503)
    identity = await performance.approve(db, owner, pid, body.source, body.asset, body.skills() if isinstance(body, Ask) else [body.pin])
    rows: list[StudioJob] = []
    for i, (name, letter) in enumerate(zip(names, KEYS, strict=True)):
        fields = owner.fields(name, fp)
        payload = {
            **shared,
            "clip_id": body.clip_id,
            # The stop stays with the score. Pages read this part, and an older one refuses a field it does not know.
            "motion": {**motion.model_dump(exclude={"source": True, "dolly": True, "cue": {"arrive"}}), "base": digest(body.source.model_dump())},
            "blender": identity,
            # A pair that is never answered stays in the list, so its name and footsteps are always filled in for older readers.
            "pair": {"id": rows[0].id if rows else fields["id"], "key": letter, "label": letter, "feet": {"origin": body.feet, "digest": digest(None), "floor": None}},
        }
        if isinstance(body, Takes):
            payload = _acted(payload, fields["id"], body, identity["methods"][0]["name"], floor, body.versions[i], scores[i])
        rows.append(StudioJob(**fields, project_id=pid, revision_id=revision.id, kind="plan", state="queued", due_at=now() + jobs.QUEUE_WINDOW, payload=payload, result={}))
    db.add_all(rows)
    await db.commit()
    return [jobs.view(row) for row in rows], True


async def ask(owner: Actor, job: StudioJob, body: Ask) -> Json:
    """The only paid step. Its answer is stored in both takes at once and hands them back to the queue as two ordinary takes.
    Returning a result therefore always means that neither take exists."""
    if job.fingerprint != digest(["takes", body.model_dump()]):
        raise StudioError("invalid_plan")
    async with async_db_connection() as db:
        config, price = await planner.configure(db, owner.tenant_id, body.model_id)
        if planner.registration(config) != job.payload["registration"]:
            raise StudioError("model_unavailable", 409)
        layout = Cut.model_validate((await owner.revision(db, job.project_id, job.revision_id)).document).format
        await db.commit()
    motion = rehearse(body, body.cue)
    actions = eligible(motion, body.feet)
    kept = body.feet == "source"
    moments = {"arrival_frames": arrivals(motion, actions)} if kept else {"stop_frames": stops(motion, actions)}
    content = {**motion.context(body.goal, body.language, body.source.frames), "available_actions": actions, **moments}
    rules = choreography.PAIR + (choreography.KEPT if kept else choreography.STOP) + (choreography.GAIT if body.intent == "locomotion" else "")
    usage: Json = {}
    try:
        async with performance.consult(owner, job, motion, layout) as stage:
            tool, raw, meter = await planner.choose(config, {**content, **performance.scenery(stage)}, rules, choreography.pair(stage, motion, body.feet))
            usage = await planner.bill(body.model_id, meter, price)
        skill, floor, parts = divide(raw if tool == choreography.TWO else "", motion, body.feet, stage.instructions)
        async with async_db_connection() as db:
            rows = await jobs.together(db, owner, job)
            if rows[0].lease != job.lease or jobs.state(rows[0]) != "running":
                raise StudioError("job_interrupted", 409)
            await gait.eligible(db, owner, job)
            for row, part in zip(rows, parts, strict=True):
                spent = usage if row.id == job.id else {}
                row.lease = None
                if isinstance(part, str):
                    row.state, row.due_at, row.result = "failed", None, {**spent, "error": part}
                    continue
                payload = _acted(row.payload, row.id, body, skill, floor, *part)
                row.payload = {**payload, "gait": {**payload["gait"], "usage": spent}}
                row.state, row.due_at, row.result = "queued", now() + jobs.QUEUE_WINDOW, {}
            await db.commit()
        return {}
    except StudioError as err:
        return {**usage, "error": err.code}
    except broker.Unavailable:
        return {**usage, "error": "engine_unavailable"}


async def choose(db: AsyncSession, owner: Actor, pid: str, group: str, body: Choice) -> list[Json]:
    """Keep one finished take. A second page that still shows an older choice is told so instead of overwriting it."""
    owner.require(True)
    await owner.project(db, pid, lock=True)
    lead = await jobs.find(db, owner, pid, group, lock=True)
    pair = list(await db.scalars(owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.payload["pair"]["id"].as_string() == group).order_by(StudioJob.payload["pair"]["key"].as_string())))
    job = next((row for row in pair if row.id == body.job_id), None)
    if job is None:
        raise StudioError("studio_not_found", 404)
    current = lead.payload.get("choice")
    if not current or current["job_id"] != job.id:
        if jobs.state(job) != "complete" or job.result.get("directive", {}).get("approval") != body.approval:
            raise StudioError("performance_changed", 409)
        revision = await owner.revision(db, pid, job.revision_id)
        if (await owner.branch(db, pid, revision.branch_id)).head != revision.number:
            raise StudioError("revision_changed", 412)
        await performance.authority(db, owner, job)
        if (current or {}).get("job_id") != body.previous:
            raise StudioError("choice_changed", 409)
        lead.payload = {**lead.payload, "choice": {"job_id": job.id, "approval": body.approval}}
    await db.commit()
    return [jobs.view(row) for row in pair]


async def adopted(db: AsyncSession, owner: Actor, pid: str, revision_id: str, acted: dict[str, Json]) -> list[Json]:
    """Name the takes these performances came from. A take that was not chosen stops here, whichever page sent it."""
    query = owner.rows(StudioJob).where(StudioJob.project_id == pid, StudioJob.revision_id == revision_id, StudioJob.kind == "plan", StudioJob.payload["pair"]["id"].as_string().is_not(None))
    rows = list(await db.scalars(query.order_by(StudioJob.created_at.desc(), StudioJob.id)))
    chosen = {row.payload["choice"]["job_id"] for row in rows if "choice" in row.payload}
    found: list[Json] = []
    for clip, take in acted.items() if rows else ():
        approval = digest(take)
        same = [r for r in rows if r.state == "complete" and r.payload["clip_id"] == clip and r.result["directive"]["approval"] == approval]
        if not same:
            continue
        row = next((r for r in same if r.id in chosen), None)
        if row is None:
            raise StudioError("take_not_chosen", 409)
        found.append({"clip_id": clip, "job_id": row.id, "group": row.payload["pair"]["id"], "key": row.payload["pair"]["key"], "label": row.payload["pair"]["label"]})
    return found
