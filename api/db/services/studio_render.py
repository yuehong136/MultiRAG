"""Studio is a consumer of reviewed Skill Asset versions. The render provider owns all Run state."""

import re
import time
from dataclasses import dataclass

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.sandbox.studio.journal import Receipt
from agent.sandbox.studio.protocol import (
    ENTRY,
    MEDIA,
    PREVIEW_SECONDS,
    RETENTION,
    TIME_LIMIT,
    Approval,
    Case,
    Launch,
    Palette,
    Profile,
    Provider,
    ProviderError,
    Spec,
    Tile,
    package_digest,
)
from api.db.db_models import Skill, SkillSpace, SkillVersion, StudioAsset, StudioRevision
from api.db.services import studio_assets, studio_skills, studio_store
from api.db.services.studio_store import Actor
from api.media.studio_protocol import Cut, Id, Name, Pivot, Strict, StudioError
from api.skills import resolve, usage
from api.skills.render_client import Client
from api.skills.schemas import SkillError
from api.skills.service import BACKEND, SkillService
from api.skills.space_access import visible_root
from api.skills.storage import SkillStorage
from api.skills.usage import Address, Hash, Json, Pin, checksum
from common import resources
from common.app_config import get_app_config


class Choice(Strict):
    pin: Pin
    layer_id: Id
    palette: Palette


class Start(Choice):
    approve: bool
    proof: Hash
    expires: int = Field(gt=0)


class Keep(Strict):
    title: Name
    sha256: Hash


def enabled(actor: Actor) -> bool:
    tenant = actor.tenant_id
    flags = get_app_config().skill_use
    return bool(
        studio_skills.enabled(actor)
        and actor.production()
        and usage.enabled(tenant, "imports")
        and usage.enabled(tenant, "activation")
        and usage.enabled(tenant, "render")
        and flags.render_socket.startswith("/")
        and re.fullmatch("sha256:[a-f0-9]{64}", flags.render_image)
    )


def connection(actor: Actor) -> Client:
    if not enabled(actor):
        raise StudioError("skill_render_disabled", 403)
    flags = get_app_config().skill_use
    return Client(flags.render_socket, flags.render_image)


def geometry(cut: Cut, layer_id: str, profile: Profile, palette: Palette) -> Spec:
    visible = [layer for layer in cut.board.layers if layer.kind == "image" and layer.visible and layer.opacity > 0]
    selected = [layer for layer in visible if layer.id == layer_id]
    if len(selected) != 1:
        raise StudioError("render_layer_missing", 409)
    layers = selected if profile == "remotion" else visible
    return Spec(
        format=cut.board.format,
        palette=palette,
        focus=layers.index(selected[0]),
        layers=[Tile(x=layer.x, y=layer.y, width=layer.width, height=layer.height, pivot=layer.pivot or Pivot(x=500, y=500, angle=0)) for layer in layers],
    )


def output(profile: Profile) -> Json:
    if profile == "python":
        return {"mime": MEDIA[profile], "width": 1280, "height": 720, "frames": 1, "fps": 0}
    return {"mime": MEDIA[profile], "width": 960, "height": 540, "frames": 72, "fps": 24}


async def _catalog(db: AsyncSession, actor: Actor, info: Provider) -> list[Json]:
    stmt = (
        select(Skill.space_id, Skill.id, Skill.name, SkillVersion.id, SkillVersion.version, SkillVersion.content_digest, SkillSpace.name)
        .join(SkillSpace, Skill.space_id == SkillSpace.id)
        .join(SkillVersion, Skill.active_version_id == SkillVersion.id)
        .where(
            Skill.tenant_id == actor.tenant_id,
            SkillSpace.tenant_id == actor.tenant_id,
            SkillVersion.tenant_id == actor.tenant_id,
            SkillSpace.backend_owner == BACKEND,
            visible_root(actor.owner_id),
            SkillSpace.state == "active",
            Skill.state == "active",
            SkillVersion.skill_id == Skill.id,
            SkillVersion.state == "installed",
            SkillVersion.file_count == 2,
            SkillVersion.manifest["inspection"]["decision"].astext == "review",
            SkillVersion.content_digest.in_([p.digest for p in info.allowed]),
        )
        .order_by(Skill.name, SkillSpace.id, Skill.id)
        .limit(64)
    )
    choices = []
    for space, sid, name, vid, version, digest, space_name in (await db.execute(stmt)).all():
        if profile := info.profile(digest):
            pin = Pin(provider="assets", space_id=space, skill_id=sid, version_id=vid, version=version, digest=digest)
            choices.append({"pin": pin.model_dump(), "profile": profile, "name": name, "space": space_name, "output": output(profile)})
    return choices


async def _pin(db: AsyncSession, actor: Actor, pin: Pin, *, lock: bool = False) -> None:
    if pin.provider != "assets":
        raise StudioError("render_skill_changed", 409)
    ref = Address(provider="assets", space_id=pin.space_id, skill_id=pin.skill_id)
    active, _, _ = await resolve.active(db, actor, ref, lock=lock)
    if active != pin:
        raise StudioError("render_skill_changed", 409)
    installed = await db.scalar(
        select(SkillVersion.id).where(
            SkillVersion.tenant_id == actor.tenant_id,
            SkillVersion.skill_id == pin.skill_id,
            SkillVersion.id == pin.version_id,
            SkillVersion.state == "installed",
            SkillVersion.file_count == 2,
            SkillVersion.content_digest == pin.digest,
            SkillVersion.manifest["inspection"]["decision"].astext == "review",
        )
    )
    if not installed:
        raise StudioError("render_skill_changed", 409)


async def availability(db: AsyncSession, actor: Actor, pin: Pin) -> Json:
    """Inspect a single installed version without reading files, listing projects or starting a run."""
    if not actor.allowed() or not enabled(actor):
        return {"state": "off"}
    try:
        await _pin(db, actor, pin)
    except (SkillError, StudioError):
        return {"state": "unavailable"}
    await db.commit()
    try:
        info = await connection(actor).profile()
    except ProviderError:
        return {"state": "offline"}
    for item in await _catalog(db, actor, info):
        if item["pin"] == pin.model_dump():
            return {"state": "available", "tool": item}
    return {"state": "unavailable"}


async def _files(db: AsyncSession, actor: Actor, pin: Pin, profile: Profile) -> dict[str, str]:
    # Storage reads end their own transaction. Keep these reads away from branch and version locks.
    tenant = actor.tenant_id
    async with async_sessionmaker(db.bind, expire_on_commit=False)() as reader:
        service = SkillService(reader, SkillStorage(resources.storage()), None, session_owner=actor.owner_id)
        manifest = await service.files(tenant, pin.space_id, pin.version_id)
        if {row["path"] for row in manifest} != {"SKILL.md", ENTRY[profile]} or any(not 0 < row["size"] <= 65536 for row in manifest):
            raise StudioError("render_skill_changed", 409)
        try:
            files = {row["path"]: (await service.content(tenant, pin.space_id, pin.version_id, row["path"]))[0].decode() for row in manifest}
            if package_digest(profile, files) != pin.digest:
                raise StudioError("render_skill_changed", 409)
        except ValueError:
            raise StudioError("render_skill_changed", 409) from None
        return files


def card(job: Receipt, kept_id: str | None = None) -> Json:
    case = job.approval.case
    return {
        "id": job.approval.run_id,
        "case": case.model_dump(),
        "status": job.projection().lifecycle.status.value,
        "failure": job.failure,
        "expires": job.expires,
        "artifact": job.artifact.model_dump() if job.artifact else None,
        "output": output(case.profile),
        "asset_id": kept_id,
        "events": [{"type": event.type, "seq": event.seq, "at": event.created_at.isoformat()} for event in job.events],
    }


@dataclass(frozen=True, slots=True)
class Target:
    actor: Actor
    project: str
    branch: str

    @property
    def scope(self) -> str:
        return checksum({"application": "studio", "tenant": self.actor.tenant_id, "owner": self.actor.owner_id, "project": self.project, "branch": self.branch})

    async def current(self, db: AsyncSession, match: str | None, *, lock: bool = False) -> tuple[str, Cut]:
        connection(self.actor)
        branch = await self.actor.branch(db, self.project, self.branch, lock=lock)
        rev = await studio_store.required(db, self.actor.rows(StudioRevision).where(StudioRevision.branch_id == branch.id, StudioRevision.number == branch.head))
        studio_store.etag_match(rev, match)
        return rev.id, Cut.model_validate(rev.document)

    async def access(self, db: AsyncSession) -> Client:
        client = connection(self.actor)
        await self.actor.project(db, self.project)
        await self.actor.branch(db, self.project, self.branch)
        await db.commit()
        return client

    async def kept(self, db: AsyncSession, jobs: list[Receipt]) -> dict[str, str]:
        if not jobs:
            return {}
        ids = {"render_" + j.approval.run_id for j in jobs}
        items = await db.scalars(self.actor.rows(StudioAsset).where(StudioAsset.project_id == self.project, StudioAsset.request_id.in_(ids)))
        return {a.request_id[7:]: a.id for a in items if a.origin.get("kind") == "render" and a.origin.get("source_id") == a.request_id[7:]}

    async def catalog(self, db: AsyncSession) -> Json:
        client = await self.access(db)
        try:
            info = await client.profile()
            jobs = await client.recent(self.scope)
        except ProviderError:
            return {"online": False, "choices": [], "jobs": []}
        choices = await _catalog(db, self.actor, info)
        available = {item["pin"]["version_id"]: item["pin"] for item in choices}
        jobs = [j for j in jobs if available.get(j.approval.case.pin.version_id) == j.approval.case.pin.model_dump() and j.environment == info.environment]
        kept = await self.kept(db, jobs)
        return {"online": True, "choices": choices, "jobs": [card(job, kept.get(job.approval.run_id)) for job in jobs], "environment": info.environment.model_dump(exclude={"registry"})}

    async def prepare(self, db: AsyncSession, body: Choice, key: str, match: str | None) -> Json:
        if not match:
            raise StudioError("revision_required", 428)
        client = await self.access(db)
        info = await client.profile()
        profile = info.profile(body.pin.digest)
        if profile is None:
            raise StudioError("render_skill_changed", 409)
        await _pin(db, self.actor, body.pin)
        await db.commit()
        files = await _files(db, self.actor, body.pin, profile)
        dispatch = isinstance(body, Start)
        revision_id, cut = await self.current(db, match, lock=dispatch)
        await _pin(db, self.actor, body.pin, lock=dispatch)
        spec = geometry(cut, body.layer_id, profile, body.palette)
        case = Case(
            pin=body.pin, profile=profile, revision_id=revision_id, layer_id=body.layer_id, palette=body.palette, environment=info.environment.fingerprint(), input_digest=checksum(spec.model_dump())
        )
        auth = Approval(scope=self.scope, run_id=checksum({"scope": self.scope, "key": key})[:32], case=case, expires=body.expires if isinstance(body, Start) else int(time.time()) + PREVIEW_SECONDS)
        if not isinstance(body, Start):
            return {
                "dispatches": 0,
                "id": auth.run_id,
                "case": case.model_dump(),
                "input": spec.model_dump(),
                "output": output(profile),
                "environment": info.environment.model_dump(exclude={"registry"}),
                "expires": auth.expires,
                "proof": auth.proof(),
                "seconds": TIME_LIMIT,
                "retention": RETENTION,
            }
        if not body.approve or auth.proof() != body.proof:
            raise StudioError("render_approval_changed", 409)
        job = await client.start(Launch(approval=auth, confirmation=body.proof, spec=spec, files=files))
        await db.commit()
        return card(job, (await self.kept(db, [job])).get(auth.run_id))

    async def read(self, db: AsyncSession, rid: str, *, cancel: bool = False) -> Json:
        client = await self.access(db)
        item = await client.read(self.scope, rid, cancel=cancel)
        await _pin(db, self.actor, item.approval.case.pin)
        return card(item, (await self.kept(db, [item])).get(rid))

    async def media(self, db: AsyncSession, rid: str) -> tuple[Receipt, bytes]:
        client = await self.access(db)
        item = await client.read(self.scope, rid)
        await _pin(db, self.actor, item.approval.case.pin)
        await db.commit()
        data = await client.content(item)
        await self.access(db)
        await _pin(db, self.actor, item.approval.case.pin, lock=True)
        return item, data

    async def keep(self, db: AsyncSession, rid: str, body: Keep, match: str | None) -> Json:
        if not match:
            raise StudioError("revision_required", 428)
        job, data = await self.media(db, rid)
        auth = job.approval
        if not job.artifact or body.sha256 != job.artifact.sha256 or match != f'"{auth.case.revision_id}"':
            raise StudioError("render_approval_changed", 409)
        await db.commit()
        await self.current(db, match)
        origin = {
            "kind": "render",
            "revision_id": auth.case.revision_id,
            "source_id": rid,
            "render_receipt": {"job": card(job), "environment": job.environment.model_dump(exclude={"registry"}), "proof": auth.proof()},
        }
        return await studio_assets.keep_render(db, self.actor, self.project, "render_" + rid, body.title, origin, data, Guard(self, job))


@dataclass(frozen=True, slots=True)
class Guard:
    target: Target
    job: Receipt

    async def validate(self, db: AsyncSession, owner: Actor, pid: str) -> None:
        case = self.job.approval.case
        if owner != self.target.actor or pid != self.target.project or self.job.expires <= int(time.time()):
            raise StudioError("render_expired", 410)
        info = await connection(owner).profile()
        if info.environment != self.job.environment or info.profile(case.pin.digest) != case.profile:
            raise StudioError("render_skill_changed", 409)
        await self.target.current(db, f'"{case.revision_id}"', lock=True)
        await _pin(db, owner, case.pin, lock=True)
