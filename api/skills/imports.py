"""Review receipts for immutable asset installs. A dependency is explanatory, never a grant."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Skill, SkillVersion
from api.skills.import_review import Review, inspect
from api.skills.import_sources import ImportSpec, Snapshot, snapshot
from api.skills.package import SkillPackage
from api.skills.schemas import SkillError
from api.skills.usage import Json, checksum, enabled

MAX_EDGES = 16
MAX_DEPTH = 3


def require(tenant: str) -> None:
    if not enabled(tenant, "imports"):
        raise SkillError(403, "IMPORT_DISABLED", "Reviewed imports are disabled")


def resolve(spec: ImportSpec, uploads: list[bytes]) -> tuple[Snapshot, Review | None]:
    source = snapshot(spec, uploads)
    return source, inspect(source, spec.version) if source.selected else None


def _deps(info: Json) -> set[str]:
    return {d["kind"] + ":" + d["name"] + ("@" + d["version"] if d.get("version") else "") for d in info.get("dependencies", [])}


def difference(package: SkillPackage, metadata: Json, base: SkillVersion | None) -> Json:
    current = {f.path: f.sha256 for f in package.files}
    manifest = base.manifest if base else {}
    old = {f["path"]: f["sha256"] for f in manifest.get("files", [])}
    before = manifest.get("inspection") or {}
    old_requirements = _deps(before)
    requirements = _deps(metadata)
    return {
        "previous": {"version": base.version, "id": base.id, "digest": base.content_digest, "reviewed": bool(before)} if base else None,
        "added": sorted(current.keys() - old.keys()),
        "removed": sorted(old.keys() - current.keys()),
        "changed": sorted(path for path in current.keys() & old.keys() if current[path] != old[path]),
        "new_requirements": sorted(requirements - old_requirements),
        "removed_requirements": sorted(old_requirements - requirements),
        "new_findings": sorted({i["code"] for i in metadata["findings"]} - {i["code"] for i in before.get("findings", [])}),
        "source_changed": bool(before)
        and (
            any(before.get(k) != metadata[k] for k in ("provider", "repository", "root")) or before.get("registry", {}).get("publisher_sha256") != metadata.get("registry", {}).get("publisher_sha256")
        ),
    }


async def _installed(db: AsyncSession, tenant: str, space: str, name: str, *, comparison: bool = False) -> tuple[SkillVersion | None, bool]:
    # Only a visual comparison can fall back to an inactive installation.
    eligible = Skill.active_version_id == SkillVersion.id
    if comparison:
        eligible = eligible | Skill.active_version_id.is_(None)
    row = (
        await db.execute(
            select(SkillVersion, Skill.active_version_id)
            .join(Skill, Skill.id == SkillVersion.skill_id)
            .where(
                Skill.tenant_id == tenant,
                Skill.space_id == space,
                Skill.state == "active",
                Skill.name == name,
                SkillVersion.tenant_id == tenant,
                eligible,
                SkillVersion.state == "installed",
            )
            .order_by(SkillVersion.create_time.desc().nulls_last(), SkillVersion.id)
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if not row:
        return None, False
    return row[0], row[1] == row[0].id


async def related(db: AsyncSession, tenant: str, space: str, name: str, metadata: Json) -> list[Json]:
    # Never search by name outside this selected space or auto-expand content.
    queue: deque[tuple[tuple[str, ...], Json]] = deque([((name,), metadata)])
    result: list[Json] = []
    expanded: set[tuple[str, ...]] = set()
    seen: dict[str, SkillVersion | None] = {}
    while queue:
        path, doc = queue.popleft()
        if path in expanded:
            continue
        expanded.add(path)
        for dep in doc["dependencies"]:
            if dep["kind"] != "skill":
                continue
            if len(result) >= MAX_EDGES:
                raise SkillError(413, "IMPORT_RELATION_LIMIT", "Review a smaller set of related skills")
            target, version = dep["name"], dep["version"]
            item = {"name": target, "parent": path[-1], "status": "missing", "version": version, "active": None, "digest": None}
            if target in path:
                item["status"] = "cycle"
            elif len(path) > MAX_DEPTH:
                item["status"] = "limit"
            else:
                if target not in seen:
                    seen[target], _ = await _installed(db, tenant, space, target)
                match = seen[target]
                if match:
                    item.update(active=match.version, digest=match.content_digest)
                    info = match.manifest.get("inspection")
                    if version and version != match.version:
                        item["status"] = "mismatch"
                    elif not info:
                        item["status"] = "unreviewed"
                    else:
                        item["status"] = "found"
                        queue.append(((*path, target), info))
            result.append(item)
    return result


async def plan(db: AsyncSession, tenant: str, space: str, package: SkillPackage, metadata: Json) -> Json:
    name = package.name
    current, active = await _installed(db, tenant, space, name, comparison=True)
    changes = difference(package, metadata, current)
    if current and not active:
        changes["previous"]["active"] = False
    conflict = await db.scalar(
        select(SkillVersion.id)
        .join(Skill, Skill.id == SkillVersion.skill_id)
        .where(Skill.tenant_id == tenant, Skill.space_id == space, Skill.name == name, Skill.deleted_at.is_(None), SkillVersion.tenant_id == tenant, SkillVersion.version == package.version)
    )
    return {
        "name": name,
        "version": package.version,
        "description": package.description,
        "digest": package.content_digest,
        "inspection": metadata,
        "difference": changes,
        "related": await related(db, tenant, space, name, metadata),
        "conflict": bool(conflict),
    }


def receipt(tenant: str, space: str, info: Json) -> str:
    return checksum({"tenant": tenant, "space": space, "review": info})


async def preview(db: AsyncSession, tenant: str, space: str, source: Snapshot, review: Review | None) -> Json:
    require(tenant)
    detail = None
    if review:
        info = await plan(db, tenant, space, review.package, review.metadata)
        detail = {
            **info,
            "receipt": receipt(tenant, space, info),
            "files": review.package.manifest()["files"],
            "excerpt": review.excerpt,
            "truncated": len(review.excerpt.encode()) < next(len(f.data) for f in review.package.files if f.path == "SKILL.md"),
        }
    return {
        "provider": source.provider,
        "repository": source.repository,
        "revision": source.commit,
        "choices": source.choices(),
        "selected": source.selected,
        "review": detail,
        **({"rejected": source.registry} if source.registry and source.registry["reason"] else {}),
    }


@dataclass(frozen=True)
class Approval:
    expected: str
    metadata: Json

    async def check(self, db: AsyncSession, tenant: str, space: str, package: SkillPackage) -> None:
        """Called under the existing space lock, following idempotency reconciliation."""
        require(tenant)
        info = await plan(db, tenant, space, package, self.metadata)
        if self.metadata["decision"] == "blocked":
            raise SkillError(422, "IMPORT_BLOCKED", "Address the package findings before importing")
        if self.expected != receipt(tenant, space, info):
            raise SkillError(409, "IMPORT_CHANGED", "Package, comparison version or dependencies changed. Preview again")
        if info["conflict"]:
            raise SkillError(409, "VERSION_CONFLICT", "Choose an unused local version")


async def stored(db: AsyncSession, tenant: str, space: str, version: SkillVersion) -> Json:
    require(tenant)
    report = version.manifest.get("inspection")
    if not report:
        return {"inspection": None, "related": [], "version_id": version.id, "digest": version.content_digest}
    name = await db.scalar(select(Skill.name).where(Skill.id == version.skill_id, Skill.tenant_id == tenant, Skill.space_id == space, Skill.state == "active"))
    if not name:
        raise SkillError(404, "NOT_FOUND", "Skill not found")
    return {"inspection": report, "related": await related(db, tenant, space, name, report), "version_id": version.id, "digest": version.content_digest}
