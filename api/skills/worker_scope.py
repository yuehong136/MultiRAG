"""Resolve leased operations against the same asset scope used at registration."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Skill, SkillOperation, SkillSpace, SkillVersion
from api.skills.schemas import SkillError
from api.skills.service import BACKEND, SkillService
from api.skills.space_access import visible_root

Removal = SkillSpace | Skill | SkillVersion


async def installation(db: AsyncSession, operation: SkillOperation) -> SkillVersion | None:
    """Never treat an unbound resource id in a failed receipt as write authority."""
    data = operation.payload
    if (
        operation.kind != "install"
        or operation.backend_owner != BACKEND
        or not operation.resource_id
        or data.get("version_id") != operation.resource_id
        or not operation.space_id
        or data.get("space_id") != operation.space_id
    ):
        return None
    tenant = operation.tenant_id
    return await db.scalar(
        select(SkillVersion)
        .join(Skill, Skill.id == SkillVersion.skill_id)
        .join(SkillSpace, SkillSpace.id == Skill.space_id)
        .where(
            SkillSpace.id == operation.space_id,
            SkillSpace.tenant_id == tenant,
            SkillSpace.backend_owner == BACKEND,
            SkillSpace.state == "active",
            visible_root(tenant if data.get("session_only") else None),
            Skill.tenant_id == tenant,
            Skill.id == data.get("skill_id"),
            Skill.state == "active",
            SkillVersion.tenant_id == tenant,
            SkillVersion.id == operation.resource_id,
            SkillVersion.content_digest == data.get("content_digest"),
        )
        .with_for_update(of=SkillVersion)
    )


async def removal(service: SkillService, op: SkillOperation, kind: str, identity: str) -> tuple[SkillSpace, Removal]:
    """Recheck scope and state before cleanup *and* before marking a failure."""
    tenant, data = op.tenant_id, op.payload
    if op.kind in {"delete_spaces", "delete_skills"}:
        selected = identity in data.get("ids", []) and identity in data.get("targets", []) and op.kind == kind + "s"
    else:
        selected = identity == op.resource_id and op.kind == kind
    scope = identity if kind == "delete_space" else op.space_id
    if not selected or not scope or op.backend_owner != BACKEND or data.get("space_id") != op.space_id:
        raise SkillError(409, "INVALID_OPERATION", "Removal does not match the registered target")
    record = data.get("cleanup_records", {}).get(identity)
    space = await service.space(tenant, scope, write=True, hidden=True, resuming_cleanup=kind == "delete_space" and bool(record))
    target: Removal
    if kind == "delete_space":
        target, root = space, space.root_folder_id
    elif kind == "delete_skill":
        target = await service.skill(tenant, space.id, identity, hidden=True)
        root = target.folder_id
    elif kind == "delete_version":
        target = await service.version(tenant, space.id, identity, hidden=True)
        parent = await service.skill(tenant, space.id, target.skill_id, hidden=True)
        if parent.active_version_id == identity:
            raise SkillError(409, "ACTIVE_VERSION", "Deactivate or switch the active version first")
        root = target.folder_id
    else:
        raise SkillError(409, "INVALID_OPERATION", "Unsupported removal")
    if target.state not in {"deleting", "delete_failed", "deleted"} or (record is not None and record.get("root") != root):
        raise SkillError(409, "RESOURCE_BUSY", "Asset no longer matches the cleanup request")
    return space, target
