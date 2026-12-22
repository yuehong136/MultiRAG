"""Read-only domain adapters. One pin identifies one provider. No fallback to another provider or version."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.db.db_models import Skill, SkillSpace, SkillVersion
from api.db.services import studio_skills
from api.db.services.studio_store import Actor
from api.media.studio_protocol import StudioError
from api.media.studio_recipe import Camera, Titles
from api.skills import knowledge_methods
from api.skills.core_service import SkillCoreService
from api.skills.schemas import SkillError
from api.skills.service import BACKEND, SkillService
from api.skills.space_access import visible_root
from api.skills.storage import SkillStorage
from api.skills.usage import MAX_GUIDES, Address, Host, Inspect, Json, Pin, Use, checked_context, checksum, missing, permits_implicit, readable, reference, require, stale
from common import resources


@dataclass(frozen=True, slots=True)
class Method:
    pin: Pin
    name: str
    description: str
    automatic: bool
    resources: list[Json]
    context: Json
    revision: int | None = None
    compiled_node: str | None = None

    def preview(self, host: Host) -> Json:
        return {
            **({"compiled_node": self.compiled_node} if self.compiled_node else {}),
            "pin": self.pin.model_dump(),
            "name": self.name,
            "description": self.description,
            "automatic": self.automatic,
            "resources": self.resources,
            "context": self.context,
            "host": host,
            "can_render": self.pin.provider == "studio",
        }


def _document(pin: Pin, name: str, description: str, files: dict[str, bytes], manifest: list[Json], selection: Inspect, revision: int | None = None) -> Method:
    if not all(path in files for path in ["SKILL.md", *selection.files]):
        raise missing()
    entry = readable(files["SKILL.md"])
    automatic = permits_implicit(entry, files.get("agents/openai.yaml"))
    references = [{"path": path, "text": readable(files[path])} for path in selection.files]
    visible = [{"path": f["path"], "size": f["size"], "readable": reference(f["path"])} for f in manifest]
    context = {"name": name, "version": pin.version, "instructions": entry, "references": references}
    return Method(pin, name, description, automatic, visible, context, revision)


async def active(db: AsyncSession, actor: Actor, address: Address, *, lock: bool = False) -> tuple[Pin, str, str]:
    tenant = actor.tenant_id
    stmt = (
        select(Skill.active_version_id, Skill.name, Skill.description, SkillVersion.version, SkillVersion.content_digest)
        .join(SkillSpace, SkillSpace.id == Skill.space_id)
        .join(SkillVersion, Skill.active_version_id == SkillVersion.id)
        .where(
            SkillSpace.tenant_id == tenant,
            Skill.tenant_id == tenant,
            SkillVersion.tenant_id == tenant,
            SkillSpace.backend_owner == BACKEND,
            visible_root(actor.owner_id),
            SkillSpace.id == address.space_id,
            Skill.id == address.skill_id,
            SkillVersion.skill_id == Skill.id,
            SkillSpace.state == "active",
            Skill.state == "active",
            SkillVersion.state == "installed",
        )
    )
    if lock:
        stmt = stmt.with_for_update(read=True)
    row = (await db.execute(stmt)).one_or_none()
    if not row:
        raise missing()
    return Pin(**address.model_dump(), version_id=row[0], version=row[3], digest=row[4]), row[1], row[2]


async def _assets(db: AsyncSession, actor: Actor, storage: SkillStorage, s: Inspect) -> Method:
    t = actor.tenant_id
    pin, name, desc = await active(db, actor, s.address)
    if s.expected and s.expected != pin:
        raise stale()
    svc = SkillService(db, storage, None, session_owner=actor.owner_id)
    manifest = await svc.files(t, pin.space_id, pin.version_id)
    names = {row["path"] for row in manifest}
    files = {}
    for path in ["SKILL.md", *s.files, "agents/openai.yaml"]:
        if path in names:
            files[path] = (await svc.content(t, pin.space_id, pin.version_id, path))[0]
    if (await active(db, actor, s.address))[0] != pin:
        raise stale()
    return _document(pin, name, desc, files, manifest, s)


async def _core(db: AsyncSession, t: str, storage: SkillStorage, s: Inspect) -> Method:
    svc = SkillCoreService(db, storage, None)
    await svc.ensure_isolated()
    space = await svc.space(t, s.address.space_id)
    revision = space.revision
    files: dict[str, bytes] = {}
    row = await svc.read_skill(t, s.address.space_id, s.address.skill_id, files=files)
    pin = Pin(**s.address.model_dump(), version_id=row["version_id"], version=row["version"], digest=row["content_digest"])
    if (await svc.space(t, pin.space_id)).revision != revision:
        raise stale()
    manifest = [{"path": name, "size": len(data)} for name, data in files.items()]
    return _document(pin, row["name"], row["description"], files, manifest, s, revision)


async def native(db: AsyncSession, actor: Actor, address: Address, *, lock: bool = False) -> Method:
    try:
        actor.require()
        recipe, card = await studio_skills.resolve(db, actor, address.skill_id, None, pin=lock)
    except StudioError as e:
        raise missing() from e
    if address.space_id != (card["series_id"] or "builtin") or not isinstance(recipe, (Camera, Titles)):
        raise missing()
    name = card["title"] or card["id"]
    package = {"schema_version": "cairvo-skill/1", "title": name, "recipe": recipe.model_dump()}
    pin = Pin(**address.model_dump(), version_id=card["id"], version=str(card["number"]), digest=checksum(package))
    return Method(pin, name, recipe.tool, True, [], {"name": name, "version": pin.version, "operation": package["recipe"]})


async def inspect(db: AsyncSession, actor: Actor, s: Inspect, storage: Any = None) -> Method:
    require(actor.tenant_id, implicit=s.implicit)
    # The domain readers end their own snapshots before slow object IO. Never roll back project locks.
    if s.address.provider == "knowledge":
        if s.files or s.implicit:
            raise missing()
        authority, plan, node = await knowledge_methods.current(db, actor, s.address.space_id, s.address.skill_id)
        pin = Pin.model_validate(authority)
        listing = [{"path": "SKILL.md", "size": len(plan.instructions().encode()), "readable": False}]
        method = Method(pin, plan.title, plan.trigger, False, listing, plan.context(pin.version), compiled_node=node)
    elif s.address.provider == "studio":
        if s.files:
            raise missing()
        method = await native(db, actor, s.address)
    else:
        objects = SkillStorage(storage if storage is not None else resources.storage())
        async with async_sessionmaker(db.bind, expire_on_commit=False)() as reader:
            method = await _core(reader, actor.tenant_id, objects, s) if s.address.provider == "core" else await _assets(reader, actor, objects, s)
    if s.expected and s.expected != method.pin:
        raise stale()
    if s.implicit and not method.automatic:
        raise SkillError(403, "SKILL_EXPLICIT_ONLY", "Select this skill explicitly")
    checked_context([method.context])
    return method


async def activate(db: AsyncSession, actor: Actor, host: Host, uses: list[Use], *, lock: bool = False, storage: Any = None) -> list[Method]:
    if not uses:
        return []
    if len(uses) > MAX_GUIDES or len({(u.pin.provider, u.pin.space_id, u.pin.skill_id) for u in uses}) != len(uses):
        raise SkillError(422, "INVALID_SELECTION", "Choose up to four distinct methods")
    result = []
    for use in uses:
        require(actor.tenant_id, activate=True, implicit=use.implicit)
        address = Address(provider=use.pin.provider, space_id=use.pin.space_id, skill_id=use.pin.skill_id)
        item = await inspect(db, actor, Inspect(address=address, expected=use.pin, host=host, files=use.files, implicit=use.implicit), storage)
        result.append(item)
    checked_context([x.context for x in result])
    # Recheck all providers after the last IO. A revoked or superseded method invalidates the whole set.
    for item in sorted(result, key=lambda item: (item.pin.provider, item.pin.space_id, item.pin.skill_id)):
        pin = item.pin
        addr = Address(provider=pin.provider, space_id=pin.space_id, skill_id=pin.skill_id)
        if pin.provider == "knowledge":
            authority, _, _ = await knowledge_methods.current(db, actor, pin.space_id, pin.skill_id, lock=lock)
            same = authority == pin.model_dump()
        elif pin.provider == "assets":
            same = (await active(db, actor, addr, lock=lock))[0] == pin
        elif pin.provider == "core":
            svc = SkillCoreService(db, SkillStorage(storage), None)
            same = (await svc.space(actor.tenant_id, pin.space_id, lock=lock)).revision == item.revision
        else:
            same = (await native(db, actor, addr, lock=lock)).pin == pin
        if not same:
            raise stale()
    return result
