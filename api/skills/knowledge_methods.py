"""Private review metadata next to the compilation. Only published, live guidance enters skill-use."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow
from api.db.services.studio_store import Actor
from api.skills.knowledge_rules import MethodDraft, Publish, Rehearsal, Withdraw, review_key
from api.skills.knowledge_sources import Origin, excerpts, origin, require
from api.skills.schemas import SkillError
from api.skills.usage import Json, checksum, missing, stale


def subject(actor: Actor, kb: str, node: str) -> Json:
    return {"tenant": actor.tenant_id, "owner": actor.owner_id, "dataset": kb, "node": node}


def series(actor: Actor, kb: str, node: str) -> str:
    return checksum(subject(actor, kb, node))[:32]


def initial(actor: Actor, kb: str, node: str) -> Json:
    return {"subject": subject(actor, kb, node), "edition": 0, "active": None, "draft": None, "input_document_ids": []}


async def lookup(db: AsyncSession, actor: Actor, kb: str, key: str, *, lock: bool = False) -> CompilationRow | None:
    require(actor)
    stmt = (
        select(CompilationRow)
        .where(
            CompilationRow.tenant_id == actor.tenant_id,
            CompilationRow.kb_id == kb,
            CompilationRow.domain == "method",
            CompilationRow.kind == "skill_method",
            CompilationRow.id == "method:" + key,
            CompilationRow.payload["subject"]["owner"].astext == actor.owner_id,
        )
        .execution_options(populate_existing=True)
    )
    return await db.scalar(stmt.with_for_update() if lock else stmt)


async def _write(db: AsyncSession, actor: Actor, src: Origin, head: str) -> CompilationRow:
    """First writer wins even when two tabs first see the node without a review."""
    key = series(actor, src.kb, src.node)
    await db.execute(
        insert(CompilationRow)
        .values(tenant_id=actor.tenant_id, kb_id=src.kb, id="method:" + key, doc_id=src.kb, kind="skill_method", domain="method", payload=initial(actor, src.kb, src.node))
        .on_conflict_do_nothing()
    )
    row = await lookup(db, actor, src.kb, key, lock=True)
    if not row or checksum(row.payload) != head or row.payload["subject"] != subject(actor, src.kb, src.node):
        raise stale()
    return row


def pin(actor: Actor, kb: str, node: str, item: Json) -> Json:
    return {"provider": "knowledge", "space_id": kb, "skill_id": series(actor, kb, node), "version_id": item["id"], "version": str(item["edition"]), "digest": item["proof"]}


def valid(item: Json, who: Json) -> MethodDraft:
    plan = MethodDraft.model_validate(item["plan"])
    if review_key(who, item["source"], plan) != item["proof"]:
        raise stale()
    return plan


async def current(db: AsyncSession, actor: Actor, kb: str, key: str, *, lock: bool = False) -> tuple[Json, MethodDraft, str]:
    row = await lookup(db, actor, kb, key)
    if not row or not row.payload.get("active"):
        raise missing()
    body = row.payload
    node = body["subject"]["node"]
    if key != series(actor, kb, node) or body["subject"] != subject(actor, kb, node):
        raise missing()
    item = body["active"]
    plan = valid(item, body["subject"])
    src = await origin(db, actor, kb, node, lock=lock)
    if not plan.test()["passed"] or item["source"] != src.source or not src.current:
        raise stale()
    await excerpts(actor, src, plan)
    if not lock and src.source != (await origin(db, actor, kb, node)).source:
        raise stale()
    again = await lookup(db, actor, kb, key, lock=lock)
    if not again or item != again.payload.get("active"):
        raise stale()
    return pin(actor, kb, node, item), plan, node


async def _describe(actor: Actor, src: Origin, item: Json | None, active: bool) -> Json | None:
    if not item:
        return None
    draft = valid(item, subject(actor, src.kb, src.node))
    meta = {"version": item.get("edition"), "version_id": item.get("id"), "build": item["build"], "proof": item["proof"]}
    if not src.current or sorted(src.documents) != item["documents"]:
        return {**meta, "status": "outdated"}
    try:
        citations = await excerpts(actor, src, draft, changed=True)
    except SkillError:
        return {**meta, "status": "unavailable"}
    changed = [i for i, (a, b) in enumerate(zip(draft.checks, citations, strict=True)) if a.source.digest != b["source"]["digest"]]
    outdated = bool(changed or src.source != item["source"])
    # An outdated rule can be compared only after access to every original input is verified again.
    return {
        **meta,
        "status": "outdated" if outdated else "current",
        "draft": draft.model_dump(),
        "examples": draft.test(),
        "citations": citations,
        "changed": changed,
        "instructions": draft.instructions(),
        "pin": pin(actor, src.kb, src.node, item) if active and not outdated else None,
    }


async def desk(db: AsyncSession, actor: Actor, kb: str, node: str) -> Json:
    src = await origin(db, actor, kb, node)
    entry = await lookup(db, actor, kb, series(actor, kb, node))
    body = entry.payload if entry else initial(actor, kb, node)
    if body["subject"] != subject(actor, kb, node):
        raise missing()
    active = await _describe(actor, src, body["active"], True)
    draft = await _describe(actor, src, body["draft"], False)
    if src.source != (await origin(db, actor, kb, node, lock=True)).source:
        raise stale()
    latest = await lookup(db, actor, kb, series(actor, kb, node))
    if body != (latest.payload if latest else initial(actor, kb, node)):
        raise stale()
    return {"source": src.describe(), "head": checksum(body), "edition": body["edition"], "active": active, "trial": draft}


async def rehearse(db: AsyncSession, actor: Actor, kb: str, node: str, body: Rehearsal) -> Json:
    src = await origin(db, actor, kb, node)
    if src.source != body.source:
        raise stale()
    plan = body.draft
    plan.context("1")
    await excerpts(actor, src, plan)
    if src.source != (await origin(db, actor, kb, node, lock=True)).source:
        raise stale()
    row = await _write(db, actor, src, body.head)
    prior = row.payload
    proof = review_key(prior["subject"], src.source, plan)
    trial = {"source": src.source, "build": src.build, "proof": proof, "plan": plan.model_dump(), "documents": sorted(src.documents)}
    previous = prior["active"]["documents"] if prior.get("active") else []
    row.payload = {**prior, "draft": trial, "input_document_ids": sorted(set(src.documents).union(previous))}
    await db.commit()
    return await desk(db, actor, kb, node)


async def publish(db: AsyncSession, actor: Actor, kb: str, node: str, body: Publish) -> Json:
    src = await origin(db, actor, kb, node)
    entry = await lookup(db, actor, kb, series(actor, kb, node))
    if not entry or not body.confirmed:
        raise stale()
    item = entry.payload.get("draft")
    if not item or body.head != checksum(entry.payload) or body.trial != item["proof"] or item["source"] != src.source:
        raise stale()
    plan = valid(item, subject(actor, kb, node))
    if not plan.test()["passed"]:
        raise SkillError(409, "METHOD_EXAMPLES", "Run passing examples first")
    await excerpts(actor, src, plan)
    if src.source != (await origin(db, actor, kb, node, lock=True)).source:
        raise stale()
    row = await _write(db, actor, src, body.head)
    number = row.payload["edition"] + 1
    plan.context(str(number))
    live = {**item, "edition": number, "id": uuid4().hex}
    row.payload = {**row.payload, "active": live, "draft": None, "edition": number, "input_document_ids": live["documents"]}
    await db.commit()
    return await desk(db, actor, kb, node)


async def withdraw(db: AsyncSession, actor: Actor, kb: str, node: str, body: Withdraw) -> Json:
    src = await origin(db, actor, kb, node, lock=True)
    row = await _write(db, actor, src, body.head)
    if (row.payload.get("active") or {}).get("id") != body.version_id:
        raise stale()
    trial = row.payload.get("draft") or {}
    row.payload = {**row.payload, "active": None, "input_document_ids": trial.get("documents", [])}
    await db.commit()
    return await desk(db, actor, kb, node)
