"""Owner-scoped project graph. Only an explicit, preflighted commit can move a cut head."""

from dataclasses import dataclass
from datetime import UTC
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import Select, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset, StudioBranch, StudioProject, StudioRevision, _StudioRecord
from api.db.services.artwork_store import digest, now
from api.db.services.runtime_attachment_service import RuntimeAttachmentService
from api.media.studio_protocol import Board, Commit, Create, Cut, Edit, Fork, Source, StudioError, impact, uses, validate_sources
from api.media.studio_sequence import references
from common.app_config import get_app_config

T = TypeVar("T", bound=_StudioRecord)
Row = TypeVar("Row")
Json = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Actor:
    tenant_id: str
    owner_id: str

    def allowed(self, planner: bool = False) -> bool:
        config = get_app_config().creative_studio
        groups = [config.enabled, config.planner] if planner else [config.enabled]
        return all("*" in g or self.tenant_id in g for g in groups)

    def production(self) -> bool:
        allow = get_app_config().creative_studio.production
        return self.allowed() and (self.tenant_id in allow or "*" in allow)

    def require(self, planner: bool = False) -> None:
        if not self.allowed(planner):
            raise StudioError("planner_disabled" if planner else "studio_disabled", 403)

    def rows(self, model: type[T]) -> Select[T]:
        return select(model).where(model.tenant_id == self.tenant_id, model.owner_id == self.owner_id)

    def fields(self, key: str, fingerprint: str) -> Json:
        return {"id": uuid4().hex, "tenant_id": self.tenant_id, "owner_id": self.owner_id, "request_id": key, "fingerprint": fingerprint, "created_at": now()}

    async def project(self, db: AsyncSession, pid: str, *, lock: bool = False) -> StudioProject:
        q = self.rows(StudioProject).where(StudioProject.id == pid)
        return await required(db, q, lock=lock)

    async def revision(self, db: AsyncSession, pid: str, rid: str) -> StudioRevision:
        sub = self.rows(StudioBranch).where(StudioBranch.project_id == pid).with_only_columns(StudioBranch.id)
        return await required(db, self.rows(StudioRevision).where(StudioRevision.id == rid, StudioRevision.branch_id.in_(sub)))

    async def branch(self, db: AsyncSession, pid: str, bid: str, *, lock: bool = False) -> StudioBranch:
        return await required(db, self.rows(StudioBranch).where(StudioBranch.id == bid, StudioBranch.project_id == pid), lock=lock)

    async def assets(self, db: AsyncSession, pid: str, ids: set[str] | None = None) -> dict[str, StudioAsset]:
        query = self.rows(StudioAsset).where(StudioAsset.project_id == pid)
        if ids is not None:
            if not ids:
                return {}
            query = query.where(StudioAsset.id.in_(ids))
        result = {a.id: a for a in await db.scalars(query.order_by(StudioAsset.created_at.desc(), StudioAsset.id))}
        if ids is not None and result.keys() != ids:
            raise StudioError("source_missing", 404)
        return result


async def required(db: AsyncSession, q: Select[Row], *, lock: bool = False) -> Row:
    item = await db.scalar(q.with_for_update().execution_options(populate_existing=True) if lock else q)
    if item is None:
        raise StudioError("studio_not_found", 404)
    return item


def replay(item: _StudioRecord, fingerprint: str) -> None:
    if item.fingerprint != fingerprint:
        raise StudioError("request_conflict", 409)


def etag_match(rev: StudioRevision, match: str | None) -> None:
    if not match:
        raise StudioError("revision_required", 428)
    if match != f'"{rev.id}"':
        raise StudioError("revision_changed", 412)


def project_view(item: StudioProject) -> Json:
    return {"id": item.id, "title": item.title, "updated_at": item.updated_at.astimezone(UTC)}


def branch_view(item: StudioBranch) -> Json:
    return {"id": item.id, "title": item.title, "head": item.head, "updated_at": item.updated_at.astimezone(UTC)}


def revision_view(item: StudioRevision, *, detail: bool = True) -> Json:
    result: Json = {"id": item.id, "number": item.number, "label": item.label, "parent_id": item.parent_id, "branch_id": item.branch_id, "created_at": item.created_at.astimezone(UTC)}
    if detail:
        result.update(document=item.document, impact={k: v for k, v in item.impact.items() if k != "library"})
    return result


def asset_view(item: StudioAsset) -> Json:
    return {
        "id": item.id,
        "name": item.name,
        "kind": item.kind,
        "size": item.size,
        "digest": item.digest,
        "properties": item.properties,
        "variants": sorted(item.files),
        "origin": {k: v for k, v in item.origin.items() if k not in {"board", "render_receipt"}},
        "created_at": item.created_at.astimezone(UTC),
    }


def sources(items: dict[str, StudioAsset]) -> dict[str, Source]:
    return {k: Source(a.kind, a.properties["frames"], a.properties["sound"], a.properties.get("audio_samples")) for k, a in items.items()}


def library_card(cut: Cut) -> Json:
    """Keep only the chosen visual, never a discarded take, hidden layer or uploaded file."""
    takes = cut.selected()
    cover = next((takes[c.take_id] for c in cut.clips if c.take_id), None)
    if not cover and not cut.clips:
        cover = next((layer.asset_id for layer in cut.board.layers if layer.asset_id and layer.visible and layer.opacity), None)
    return {"cover_id": cover, "frames": cut.duration(), "clips": len(cut.clips), "layers": len(cut.board.layers)}


async def list_projects(db: AsyncSession, actor: Actor) -> Json:
    """Two owner-scoped reads for the library. No per-tile queries or full history."""
    projects = await db.scalars(actor.rows(StudioProject).order_by(StudioProject.updated_at.desc(), StudioProject.id).limit(100))
    items: dict[str, Json] = {p.id: {**project_view(p), "branches": []} for p in projects}
    if not items:
        return {"items": []}
    # A single-image project should show the actual typography and framing once frozen.
    # Snapshots are private to one revision. Never use the newest snapshot of a different branch.
    source_id = StudioAsset.origin["revision_id"].as_string()
    covers = (
        actor.rows(StudioAsset)
        .where(StudioAsset.project_id.in_(items.keys()), StudioAsset.origin["kind"].as_string() == "board")
        .with_only_columns(StudioAsset.project_id, source_id.label("revision_id"), func.min(StudioAsset.id).label("cover_id"))
        .group_by(StudioAsset.project_id, source_id)
        .subquery()
    )
    card = StudioRevision.impact["library"]
    # Already-saved heads are immutable. Only these need a document to derive their missing summary.
    previous = case((card.is_(None), StudioRevision.document))
    heads = (
        actor.rows(StudioBranch)
        .where(StudioBranch.project_id.in_(items.keys()), StudioRevision.tenant_id == actor.tenant_id, StudioRevision.owner_id == actor.owner_id)
        .join(StudioRevision, (StudioRevision.branch_id == StudioBranch.id) & (StudioRevision.number == StudioBranch.head))
        .outerjoin(covers, (covers.c.revision_id == StudioRevision.id) & (covers.c.project_id == StudioBranch.project_id))
        .with_only_columns(StudioBranch, StudioRevision.id, StudioRevision.label, card, previous, covers.c.cover_id)
        .order_by(StudioBranch.updated_at.desc(), StudioBranch.id)
    )
    for head in await db.execute(heads):
        branch, rid, label, cover = head[0], head[1], head[2], head[5]
        brief: Json = head[3] or library_card(Cut.model_validate(head[4]))
        if brief["layers"]:
            brief = {**brief, "board_preview": {"revision_id": rid, "frozen_id": cover}}
        if cover and not brief["clips"] and brief["layers"]:
            brief = {**brief, "cover_id": cover}
        items[branch.project_id]["branches"].append({**branch_view(branch), **brief, "head_label": label})
    return {"items": list(items.values())}


async def create(db: AsyncSession, actor: Actor, key: str, body: Create) -> Json:
    fp = digest(body.model_dump())
    await RuntimeAttachmentService.lock_owner(db, actor.owner_id)
    existing = await db.scalar(actor.rows(StudioProject).where(StudioProject.request_id == key))
    if existing:
        replay(existing, fp)
        main = await required(db, actor.rows(StudioBranch).where(StudioBranch.project_id == existing.id, StudioBranch.request_id == "@main"))
        return {**project_view(existing), "branch_id": main.id}
    if (await db.scalar(select(func.count()).select_from(actor.rows(StudioProject).subquery())) or 0) >= 100:
        raise StudioError("project_limit", 409)
    project = StudioProject(**actor.fields(key, fp), title=body.title, updated_at=now())
    db.add(project)
    await db.flush()
    content = Cut(format=body.format, board=Board(format=body.format))
    branch = await _initial(db, actor, project, "@main", fp, "Main", content, None)
    await db.commit()
    return {**project_view(project), "branch_id": branch.id}


async def _initial(db: AsyncSession, actor: Actor, project: StudioProject, key: str, fp: str, title: str, cut: Cut, parent: str | None) -> StudioBranch:
    branch = StudioBranch(**actor.fields(key, fp), project_id=project.id, title=title, head=1, updated_at=now())
    db.add(branch)
    await db.flush()
    revision = StudioRevision(**actor.fields("@initial", fp), branch_id=branch.id, parent_id=parent, number=1, label=title, document=cut.model_dump(), impact={"library": library_card(cut)})
    db.add(revision)
    return branch


async def fork(db: AsyncSession, actor: Actor, pid: str, key: str, body: Fork) -> Json:
    project = await actor.project(db, pid, lock=True)
    fp = digest(body.model_dump())
    siblings = list(await db.scalars(actor.rows(StudioBranch).where(StudioBranch.project_id == pid)))
    for b in siblings:
        if b.request_id == key:
            replay(b, fp)
            return branch_view(b)
    title = body.title.strip()
    if not title or any(b.title == title for b in siblings) or len(siblings) >= 40:
        raise StudioError("branch_conflict", 409)
    parent = await actor.revision(db, pid, body.revision_id)
    branch = await _initial(db, actor, project, key, fp, title, Cut.model_validate(parent.document), parent.id)
    project.updated_at = now()
    await db.commit()
    return branch_view(branch)


async def snapshot(db: AsyncSession, actor: Actor, pid: str, bid: str | None) -> Json:
    project = await actor.project(db, pid)
    branches = list(await db.scalars(actor.rows(StudioBranch).where(StudioBranch.project_id == pid).order_by(StudioBranch.updated_at.desc(), StudioBranch.id)))
    selected = next((b for b in branches if bid is None or b.id == bid), None)
    if not selected:
        raise StudioError("studio_not_found", 404)
    revisions = actor.rows(StudioRevision).where(StudioRevision.branch_id == selected.id, StudioRevision.number <= selected.head)
    head = await required(db, revisions.where(StudioRevision.number == selected.head))
    # Only the current document crosses the wire. Old takes are loaded on demand.
    history = await db.scalars(revisions.options(sa_load_history()).order_by(StudioRevision.number.desc()).limit(100))
    return {
        "project": project_view(project),
        "branches": [branch_view(b) for b in branches],
        "revision": revision_view(head),
        "history": [revision_view(r, detail=False) for r in history],
        "assets": [asset_view(a) for a in (await actor.assets(db, pid)).values()],
    }


def sa_load_history() -> Any:
    from sqlalchemy.orm import load_only

    return load_only(StudioRevision.id, StudioRevision.number, StudioRevision.label, StudioRevision.parent_id, StudioRevision.branch_id, StudioRevision.created_at)


async def preview(db: AsyncSession, actor: Actor, pid: str, bid: str, match: str | None, edit: Edit, *, branch: StudioBranch | None = None) -> Json:
    branch = branch or await actor.branch(db, pid, bid)
    old = await required(db, actor.rows(StudioRevision).where(StudioRevision.branch_id == bid, StudioRevision.number == branch.head))
    etag_match(old, match)
    docs = edit.document
    if not actor.production() and (docs.book or any(c.script for c in docs.clips) or old.document.get("book") or any(c.get("script") for c in old.document.get("clips", []))):
        raise StudioError("production_disabled", 403)
    assets = await actor.assets(db, pid, docs.media())
    validate_sources(docs, sources(assets))
    before = Cut.model_validate(old.document)
    delta = impact(before, docs)
    known = {c.id: c.performance for c in before.clips}
    acted = {c.id: c.performance.model_dump() for c in docs.clips if c.performance and c.performance != known.get(c.id)}
    if acted:
        from api.db.services.studio_takes import adopted

        if takes := await adopted(db, actor, pid, old.id, acted):
            delta["takes"] = takes
    proof = digest([actor.tenant_id, actor.owner_id, pid, bid, old.id, edit.label, docs.model_dump(), delta])
    return {"base": old.id, "proof": proof, "impact": delta, "dispatches": 0}


async def commit(db: AsyncSession, actor: Actor, pid: str, bid: str, match: str | None, key: str, edit: Commit, *, checkout: str | None = None, editor: str | None = None) -> Json:
    from api.db.services.studio_team import enforce

    fp = digest([match, edit.model_dump()]) if editor is None else digest([match, editor, edit.model_dump()])
    project = await actor.project(db, pid, lock=True)
    branch = await actor.branch(db, pid, bid, lock=True)
    prev = await db.scalar(actor.rows(StudioRevision).where(StudioRevision.branch_id == bid, StudioRevision.request_id == key))
    if prev:
        replay(prev, fp)
        return revision_view(prev)
    await enforce(db, actor, bid, editor or actor.owner_id, checkout)
    plan = await preview(db, actor, pid, bid, match, edit, branch=branch)
    if plan["proof"] != edit.proof:
        raise StudioError("plan_changed", 409)
    branch.head += 1
    project.updated_at = branch.updated_at = now()
    row = StudioRevision(
        **actor.fields(key, fp),
        branch_id=bid,
        parent_id=plan["base"],
        number=branch.head,
        label=edit.label,
        document=edit.document.model_dump(),
        impact={**plan["impact"], "library": library_card(edit.document), **({"contributor": editor} if editor else {})},
    )
    db.add(row)
    await db.commit()
    return revision_view(row)


async def locate(db: AsyncSession, actor: Actor, pid: str, asset_id: str) -> Json:
    await actor.assets(db, pid, {asset_id})
    refs: list[Json] = []
    heads = (
        actor.rows(StudioBranch)
        .where(StudioBranch.project_id == pid)
        .join(StudioRevision, (StudioRevision.branch_id == StudioBranch.id) & (StudioRevision.number == StudioBranch.head))
        .add_columns(StudioRevision.document)
    )
    for head in await db.execute(heads):
        branch = head[0]
        doc = Cut.model_validate(head[1])
        refs.extend({"branch_id": branch.id, "title": branch.title, "id": cid, "track": "v1", "start": start} for cid, start in references(doc, asset_id))
        for item in uses(doc):
            if item.get("asset_id") == asset_id:
                refs.append({"branch_id": branch.id, "title": branch.title, "id": item["id"], "track": item["track"], "start": item.get("start")})
    return {"items": refs}
