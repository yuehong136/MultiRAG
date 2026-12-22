"""Optional continuation of an approved sequence. Only local, reversible camera trials are eligible."""

from uuid import uuid4

from api.db.db_models import StudioMission, async_db_connection
from api.db.services import studio_lease, studio_mission_worker, studio_reframe, studio_schedule
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json
from api.media.studio_mission import BatchRequest, Consent
from api.media.studio_protocol import StudioError


def prepare(row: StudioMission, proposal: Json) -> str | None:
    arc = row.scope["selection"].get("arc")
    reframe = row.scope["selection"].get("reframe")
    if (arc and arc["auto_trial"] and any(b["source"] for b in proposal["beats"])) or (reframe and studio_reframe.qualified(proposal, reframe)):
        row.lease = uuid4().hex
        jobs.write(row, "running", proposal=proposal)
        return row.lease
    jobs.write(row, "ready", proposal=proposal)
    return None


async def launch(actor: Actor, pid: str, mid: str, token: str) -> None:
    try:
        async with async_db_connection() as db:
            await studio_lease.authorized(db, actor)
            row = await jobs.find(db, actor, pid, mid)
            if row.lease != token or jobs.state(row) != "running":
                return
            draft = studio_schedule.proposed_draft(row)
            if not draft:
                raise StudioError("mission_scope", 409)
            match = f'"{row.revision_id}"'
            quote = await studio_schedule.preflight(db, actor, pid, mid, match, digest(["auto-preflight", mid]), draft, token=token)
            # The initial quote explicitly grants zero provider calls, no unpriced work, no retries.
            consent = Consent(proof=quote["proof"], calls=0, usd_micros=0, cny_micros=0, unpriced=0)
            body = BatchRequest(draft=draft, shoots=[s["offer"]["id"] for s in quote["entries"]], consent=consent)
            await studio_lease.authorized(db, actor)
            batch, fresh = await studio_schedule.reserve(db, actor, pid, mid, match, digest(["auto-reserve", mid]), body, token=token)
    except Exception as exc:
        async with async_db_connection() as db:
            row = await jobs.find(db, actor, pid, mid, lock=True)
            if row.state == "running" and row.lease == token:
                jobs.write(row, "ready", error=exc.code if isinstance(exc, StudioError) else "job_interrupted")
                await db.commit()
        return
    if fresh:
        await studio_mission_worker.run(actor, pid, batch["id"], batch["epoch"])
