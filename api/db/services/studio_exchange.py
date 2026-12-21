"""A returned edit is a read-only proposal. Saving still requires a normal, locked commit."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import studio_jobs as jobs
from api.db.services.studio_store import Json, etag_match, sources
from api.db.services.studio_team import Access
from api.media.studio_compare import difference
from api.media.studio_exchange import ReturnCut, conform
from api.media.studio_protocol import Cut, StudioError


async def preview(db: AsyncSession, a: Access, body: ReturnCut, match: str | None) -> Json:
    a.require()
    head = await a.head(db)
    etag_match(head, match)
    job = await jobs.find(db, a.owner, a.pid, body.package_id)
    if job.state != "complete" or job.kind != "package" or "exchange" not in job.payload or job.revision_id != body.revision_id or job.result.get("exchange_sha256") != body.exchange_sha256:
        raise StudioError("exchange_package", 409)
    if head.id != job.revision_id:
        raise StudioError("exchange_stale", 409)
    previous = Cut.model_validate(head.document)
    proposal = conform(previous, body, sources(await a.owner.assets(db, a.pid, previous.media())))
    lines = {c.id: c.script.lines for c in proposal.clips if c.script and c.script.lines}
    delta = difference(previous, proposal, "review")
    shifted = sum(len(lines.get(item["id"], [])) for item in delta["items"] if "start" in item["flags"])
    return {
        "revision_id": head.id,
        "document": proposal.model_dump(),
        "delta": delta,
        "frames": proposal.duration(),
        "previous_frames": previous.duration(),
        "fixed_audio": len(proposal.audio),
        "shifted_lines": shifted,
    }
