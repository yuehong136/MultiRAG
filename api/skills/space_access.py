"""Credential-specific access to immutable asset roots, independent of the active API alias."""

from typing import Any

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Exists

from api.db.db_models import File, SkillOperation, SkillSpace
from api.skills.file_guard import SESSION_SPACE
from api.skills.schemas import SkillError


def _root(source: str) -> Exists:
    return (
        select(File.id)
        .where(
            File.id == SkillSpace.root_folder_id,
            File.tenant_id == SkillSpace.tenant_id,
            File.type == "folder",
            File.source_type == source,
        )
        .correlate(SkillSpace)
        .exists()
    )


def personal_root() -> Exists:
    return _root(SESSION_SPACE)


def visible_root(owner: str | None) -> ColumnElement[bool]:
    # Never reinterpret a missing, damaged or foreign root as an API-readable space.
    regular = _root("skill_space")
    if not owner:
        return regular
    return or_(regular, (SkillSpace.created_by == owner) & (SkillSpace.tenant_id == owner) & personal_root())


async def personal_targets(db: AsyncSession, tenant: str, targets: list[str]) -> bool:
    """Seal the restriction on the receipt, which can outlive the files it deleted."""
    if not targets:
        return False
    return (
        await db.scalar(
            select(SkillSpace.id)
            .where(
                SkillSpace.tenant_id == tenant,
                SkillSpace.id.in_(targets),
                personal_root(),
            )
            .limit(1)
        )
        is not None
    )


def scoped_payload(data: dict[str, Any], private: bool) -> dict[str, Any]:
    return {**data, "session_only": True} if private else data


def check_receipt(row: SkillOperation, owner: str | None) -> None:
    if row.payload.get("session_only") and owner != row.tenant_id:
        raise SkillError(404, "NOT_FOUND", "Operation not found")
