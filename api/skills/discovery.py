"""Metadata search over visible, current domain objects. No index or provider inference."""

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationRow, File, Knowledgebase, PythonSkillCoreSpace, Skill, SkillSpace, SkillVersion, StudioSkill
from api.db.services import studio_skills
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.studio_store import Actor
from api.media.studio_recipe import BUILTINS
from api.skills import knowledge_methods
from api.skills.core_service import SkillCoreService
from api.skills.resolve import inspect
from api.skills.schemas import SkillError
from api.skills.service import BACKEND
from api.skills.space_access import visible_root
from api.skills.storage import SkillStorage
from api.skills.usage import Address, Inspect, Json, Search, enabled, missing, relevance, require

PAGE = 24


async def options(db: AsyncSession, actor: Actor) -> Json:
    t = actor.tenant_id
    if not enabled(t):
        return {"enabled": False, "activation": False, "suggest": False, "studio": False, "spaces": []}
    result = []
    domains: list[tuple[type[SkillSpace] | type[PythonSkillCoreSpace], str]] = [(SkillSpace, "assets"), (PythonSkillCoreSpace, "core")]
    for model, provider in domains:
        stmt = select(model.id, model.name).where(model.tenant_id == t, model.state == "active").order_by(model.name, model.id)
        if model is SkillSpace:
            stmt = stmt.where(SkillSpace.backend_owner == BACKEND, visible_root(actor.owner_id))
        for sid, name in await db.execute(stmt):
            result.append({"id": sid, "name": name, "provider": provider})
    flags: Json = {}
    if enabled(t, "knowledge"):
        flags["knowledge"] = True
        spaces = (
            select(Knowledgebase.id, Knowledgebase.name)
            .where(Knowledgebase.tenant_id == t, KnowledgebaseService._visibility_and_status_filter(actor.owner_id), _personal(actor).where(CompilationRow.kb_id == Knowledgebase.id).exists())
            .order_by(Knowledgebase.name, Knowledgebase.id)
        )
        for sid, name in await db.execute(spaces):
            result.append({"id": sid, "name": name, "provider": "knowledge"})
    return {**flags, "enabled": True, "activation": enabled(t, "activation"), "suggest": enabled(t, "suggest"), "studio": actor.allowed() and studio_skills.enabled(actor), "spaces": result}


def card(where: Address, space: str, name: str, description: str = "", version: str | None = None, tool: str | None = None) -> Json:
    return {"address": where.model_dump(), "space": space, "name": name, "description": description[:512], "version": version, "tool": tool}


def _personal(actor: Actor) -> Select[tuple[str]]:
    return select(CompilationRow.id).where(
        CompilationRow.tenant_id == actor.tenant_id,
        CompilationRow.domain == "method",
        CompilationRow.kind == "skill_method",
        CompilationRow.payload["subject"]["owner"].astext == actor.owner_id,
        CompilationRow.payload["active"]["id"].astext.is_not(None),
    )


async def _visible(db: AsyncSession, actor: Actor, s: Search) -> AsyncIterator[Json]:
    t = actor.tenant_id
    if s.provider == "assets":
        stmt = (
            select(Skill.space_id, Skill.id, Skill.name, Skill.description, SkillSpace.name, SkillVersion.version)
            .join(SkillSpace, SkillSpace.id == Skill.space_id)
            .join(SkillVersion, SkillVersion.id == Skill.active_version_id)
            .where(
                Skill.tenant_id == t,
                Skill.state == "active",
                SkillSpace.tenant_id == t,
                SkillSpace.state == "active",
                SkillSpace.backend_owner == BACKEND,
                visible_root(actor.owner_id),
                SkillVersion.skill_id == Skill.id,
                SkillVersion.tenant_id == t,
                SkillVersion.state == "installed",
            )
        )
        if s.space_id:
            stmt = stmt.where(Skill.space_id == s.space_id)
        async for sid, uid, name, desc, space, version in await db.stream(stmt.execution_options(yield_per=100)):
            yield card(Address(provider=s.provider, space_id=sid, skill_id=uid), space, name, desc, version)
    elif s.provider == "knowledge":
        if not enabled(t, "knowledge") or not s.space_id or s.implicit:
            return
        kb = await db.scalar(select(Knowledgebase.name).where(Knowledgebase.id == s.space_id, Knowledgebase.tenant_id == t, KnowledgebaseService._visibility_and_status_filter(actor.owner_id)))
        if not kb:
            return
        for uid in await db.scalars(_personal(actor).where(CompilationRow.kb_id == s.space_id)):
            try:
                pin, plan, _ = await knowledge_methods.current(db, actor, s.space_id, uid.removeprefix("method:"))
            except SkillError:
                continue
            yield card(Address(provider=s.provider, space_id=s.space_id, skill_id=pin["skill_id"]), kb, plan.title, plan.trigger, pin["version"])
    elif s.provider == "core":
        if not s.space_id:
            raise missing()
        svc = SkillCoreService(db, SkillStorage(None), None)
        await svc.ensure_isolated()
        core = await svc.space(t, s.space_id)
        rows = await db.execute(select(File.id, File.name).where(File.tenant_id == t, File.parent_id == core.folder_id, File.type == "folder", File.id != core.folder_id))
        # Use current directory names. An old index can expose deleted instructions.
        for uid, name in rows:
            yield card(Address(provider=s.provider, space_id=s.space_id, skill_id=uid), core.name, name)
    else:
        if not actor.allowed() or not studio_skills.enabled(actor):
            raise missing()
        for key in ("push", "drift", "reveal", "cover"):
            yield card(Address(provider=s.provider, space_id="builtin", skill_id=key), "builtin", key, version="1", tool=BUILTINS[key].tool)
        stmt_custom = studio_skills.available(actor).where(StudioSkill.visibility != "retired", StudioSkill.recipe["tool"].astext.in_(["camera/1", "title/1"]))
        for row in await db.scalars(stmt_custom):
            if row.binding:
                continue
            yield card(Address(provider=s.provider, space_id=row.series_id, skill_id=row.id), row.visibility, row.title, version=str(row.number), tool=row.recipe["tool"])


async def discover(db: AsyncSession, actor: Actor, s: Search, storage: Any) -> Json:
    require(actor.tenant_id, implicit=s.implicit)
    results = []
    limit = 3 if s.implicit else PAGE
    count = 0
    async for item in _visible(db, actor, s):
        score = relevance(s.query, item["name"], item["description"])
        if score < (2 if s.implicit else 1):
            continue
        count += 1
        results.append((-score, item["name"].casefold(), item["address"]["skill_id"], item))
        if len(results) > s.offset + limit * 3:
            results.sort()
            del results[s.offset + limit * 2 :]
    results.sort()
    selected = []
    for _, _, _, item in results[s.offset : s.offset + limit * 2]:
        if s.implicit:
            try:
                await inspect(db, actor, Inspect(host=s.host, address=Address.model_validate(item["address"]), implicit=True), storage)
            except SkillError:
                continue
        selected.append(item)
        if len(selected) == limit:
            break
    return {"items": selected, "next": s.offset + limit if not s.implicit and count > s.offset + limit else None}
