"""Compare an explicit incoming tip against a fixed base. This service never moves a branch."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioBranch, StudioRevision
from api.db.services.studio_store import Json, etag_match, revision_view, sources
from api.db.services.studio_team import Access
from api.media.studio_compare import Merge, difference, join_cuts
from api.media.studio_protocol import Cut, StudioError, validate_sources


async def compare(db: AsyncSession, a: Access, body: Merge, match: str | None) -> Json:
    a.require()
    head = await a.head(db)
    etag_match(head, match)
    incoming = await a.owner.revision(db, a.pid, body.source_id)
    branch = await a.owner.branch(db, a.pid, incoming.branch_id)
    if incoming.branch_id == a.bid or incoming.number != branch.head:
        raise StudioError("merge_changed", 409)
    # Keep ancestry queries off the large cut JSON column.
    branches = a.owner.rows(StudioBranch).where(StudioBranch.project_id == a.pid).with_only_columns(StudioBranch.id)
    ancestry = a.owner.rows(StudioRevision).where(StudioRevision.branch_id.in_(branches)).with_only_columns(StudioRevision.id, StudioRevision.parent_id)
    parents = dict((await db.execute(ancestry)).tuples().all())
    seen = set()
    current: str | None = head.id
    while current and current not in seen:
        seen.add(current)
        current = parents.get(current)
    current = incoming.id
    visited = set()
    while current and current not in seen and current not in visited:
        visited.add(current)
        current = parents.get(current)
    if current is None or current not in seen:
        raise StudioError("merge_incompatible", 409)
    base = await a.owner.revision(db, a.pid, current)
    old, ours, theirs = [Cut.model_validate(r.document) for r in (base, head, incoming)]
    doc, conflicts = join_cuts(old, ours, theirs, body.choices)
    if doc:
        validate_sources(doc, sources(await a.owner.assets(db, a.pid, doc.media())))
    return {
        "base": revision_view(base, detail=False),
        "current": revision_view(head, detail=False),
        "incoming": revision_view(incoming, detail=False),
        "conflicts": conflicts,
        "document": doc.model_dump() if doc else None,
        "delta": difference(ours, doc or theirs, "review"),
        "board": difference(ours, doc or theirs, "board"),
    }
