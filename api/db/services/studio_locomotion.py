"""Paid direction ends at the durable numeric score. A retry may only run local work."""

import asyncio
import json
from contextlib import suppress

from sqlalchemy.ext.asyncio import AsyncSession

from agent.sandbox.production import broker, choreography, phrases
from agent.sandbox.production.locomotion import direct
from api.db.db_models import StudioJob, async_db_connection
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json
from api.media.studio_blocking import Rehearsal
from api.media.studio_protocol import Cut, StudioError
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_capacity = LoopLocalSemaphore(1)


def numeric(job: StudioJob) -> bool:
    """The score is settled. A walk stores it after the paid call, one of two takes before any work."""
    return bool(job.kind == "plan" and job.payload.get("motion", {}).get("intent") in ("locomotion", "sequence") and job.payload.get("gait"))


async def eligible(db: AsyncSession, actor: Actor, job: StudioJob) -> None:
    from api.db.services import studio_performance as stage

    actor.require(True)
    await stage.authority(db, actor, job)
    rev = await actor.revision(db, job.project_id, job.revision_id)
    if (await actor.branch(db, job.project_id, rev.branch_id)).head != rev.number:
        raise StudioError("performance_changed", 409)


async def checkpoint(job: StudioJob, phase: str, save: Json | None = None) -> None:
    from api.db.services import studio_jobs

    actor = Actor(job.tenant_id, job.owner_id)
    async with async_db_connection() as db:
        row = await studio_jobs.find(db, actor, job.project_id, job.id, lock=True)
        if row.lease != job.lease or studio_jobs.state(row) != "running":
            raise StudioError("job_interrupted", 409)
        if save is not None:
            if "gait" in row.payload:
                raise StudioError("invalid_plan")
            await eligible(db, actor, job)
            row.payload = {**row.payload, "gait": save}
        if phase != row.result.get("phase"):
            row.result = {**row.payload["gait"]["usage"], "phase": phase}
        await db.commit()


async def execute(job: StudioJob, session: broker.Session, tool: str, choice: phrases.Phrase, usage: Json) -> Json:

    request = direct.config(session.spec, choice)
    if not numeric(job):
        # Never store the prompt, credentials, Skill body or unvalidated model text.
        await checkpoint(job, "waiting", {"score": choice.score.model_dump(), "skill": choice.skill, "source": session.spec["source"], "usage": usage, "request": request})
    elif request != job.payload["gait"]["request"]:
        raise StudioError("invalid_plan")
    phase = "sampling"

    async def update(progress: float, total: float | None, message: str | None) -> None:
        nonlocal phase
        if message == "retarget":
            phase = "retarget"

    async with _capacity:
        # Check the lease again after waiting for local resources.
        await checkpoint(job, phase)
        call = asyncio.create_task(session.call(tool, choice.model_dump(), progress=update))
        try:
            while not call.done():
                await asyncio.wait({call}, timeout=1)
                if not call.done():
                    await checkpoint(job, phase)
            response = await call
            await checkpoint(job, "retarget")
            return response
        except broker.Unavailable:
            raise StudioError("locomotion_interrupted", 409) from None
        finally:
            if not call.done():
                call.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await call


async def resume(actor: Actor, job: StudioJob) -> Json:
    from api.db.services import studio_choreography
    from api.db.services import studio_performance as stage

    if not numeric(job):
        raise StudioError("paid_retry_forbidden", 409)
    saved = job.payload["gait"]
    source = saved["source"]
    params = job.payload["motion"]
    if digest(source) != params["base"]:
        raise StudioError("performance_changed", 409)
    pinned = {"cue": {**params["cue"], "arrive": saved["score"].get("arrive")}} if "cue" in params else {}
    motion = Rehearsal.model_validate({**{k: v for k, v in params.items() if k != "base"}, **pinned, "source": source})
    home = stage.root()
    try:
        async with async_db_connection() as db:
            await eligible(db, actor, job)
            guides = await stage.authority(db, actor, job, check_bytes=True)
            doc = Cut.model_validate((await actor.revision(db, job.project_id, job.revision_id)).document)
            await db.commit()
        spec = stage.spec(job, motion.source, doc.format, "review", motion)
        async with broker.connect(home, spec, guides) as session:
            raw = json.dumps({"score": saved["score"], "skill": saved["skill"], "note": saved.get("note") or "Kimodo · " + saved["score"]["action"]})
            return {**saved["usage"], **await studio_choreography.propose(session, motion, choreography.TOOLS[motion.intent or ""], raw, job, saved["usage"])}
    except broker.Unavailable:
        raise StudioError("locomotion_interrupted" if motion.intent == "locomotion" else "job_interrupted", 409) from None
    finally:
        await finish_owned_work(asyncio.to_thread(broker.discard, home, job.id))
