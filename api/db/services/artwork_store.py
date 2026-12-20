"""Owner-scoped primitives for the image studio. Service callers own commit boundaries."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypeVar
from uuid import uuid4

from sqlalchemy import Select, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.util import AliasedClass
from sqlalchemy.sql.elements import ColumnElement

from api.db.db_models import ImageArtwork, ImageArtworkCommand, ImageBatch, ImageRender, ImageVersion, ImageVersionRef, _ArtworkRecord
from api.db.services.image_request import ImageGenerationError
from api.db.services.runtime_attachment_service import RuntimeAttachmentService
from api.media.artwork_pixels import RENDERER
from common.app_config import get_app_config

Record = TypeVar("Record", bound=_ArtworkRecord)


def now() -> datetime:
    return datetime.now(UTC)


def digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def enabled_tenants(feature: str) -> frozenset[str] | None:
    """None means all tenants, an empty set means disabled."""
    scope = get_app_config().image_artwork
    result: frozenset[str] | None = None
    # Independent paid features share the write/render boundary.
    branch: tuple[tuple[str, frozenset[str]], ...]
    if feature == "edits":
        branch = (("edits", scope.edits),)
    elif feature in ("templates", "series", "project_assets"):
        branch = (("layouts", scope.layouts), ("templates", scope.templates), ("series", scope.series), ("project_assets", scope.project_assets))
    else:
        branch = (("layouts", scope.layouts), ("background", scope.background))
    for name, allowed in (("read", scope.read), ("write", scope.write), ("render", scope.render), *branch):
        if "*" not in allowed:
            result = allowed if result is None else result & allowed
        if name == feature:
            return result
    return frozenset()


def enabled(tenant_id: str, feature: str = "read") -> bool:
    allowed = enabled_tenants(feature)
    return allowed is None or tenant_id in allowed


def conflict() -> ImageGenerationError:
    return ImageGenerationError("request_id_conflict", 409)


def missing() -> ImageGenerationError:
    return ImageGenerationError("artwork_not_found", 404)


def check_revision(work: ImageArtwork, etag: str | None) -> None:
    if not etag:
        raise ImageGenerationError("artwork_revision_required", 428)
    if etag != f'"artwork-{work.revision}"':
        raise ImageGenerationError("artwork_changed", 412)


def touch(work: ImageArtwork) -> None:
    if work.state == "pending":
        work.state = "active"
    else:
        work.revision += 1
    work.updated_at = now()


@dataclass(frozen=True, slots=True)
class Owner:
    tenant_id: str
    owner_id: str

    def keys(self) -> dict[str, str]:
        return {"tenant_id": self.tenant_id, "owner_id": self.owner_id}

    def scope(self, model: type[_ArtworkRecord] | type[ImageBatch] | AliasedClass[Any]) -> ColumnElement[bool]:
        return and_(model.tenant_id == self.tenant_id, model.owner_id == self.owner_id)

    def rows(self, model: type[Record]) -> Select[tuple[Record]]:
        return select(model).where(self.scope(model))

    def require(self, feature: str = "read") -> None:
        if not enabled(self.tenant_id, feature):
            raise ImageGenerationError("artwork_disabled", 404 if feature == "read" else 403)

    async def lock(self, db: AsyncSession) -> None:
        await RuntimeAttachmentService.lock_owner(db, self.owner_id)

    async def work(self, db: AsyncSession, artwork_id: str, *, lock: bool | Literal["share"] = False, pending: bool = False) -> ImageArtwork:
        query = self.rows(ImageArtwork).where(ImageArtwork.id == artwork_id, ImageArtwork.state != "removed" if pending else ImageArtwork.state == "active")
        work = await db.scalar(query.with_for_update(read=lock == "share").execution_options(populate_existing=True) if lock else query)
        if work is None:
            raise missing()
        return work

    async def version(self, db: AsyncSession, artwork_id: str, version_id: str, *, lock: bool = False) -> ImageVersion:
        query = self.rows(ImageVersion).where(ImageVersion.id == version_id, ImageVersion.artwork_id == artwork_id, ImageVersion.state == "active")
        version = await db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
        if version is None:
            raise missing()
        return version

    async def create_work(self, db: AsyncSession) -> ImageArtwork:
        work = ImageArtwork(**self.keys(), id=uuid4().hex, updated_at=now(), state="pending")
        db.add(work)
        await db.flush()
        return work

    async def replay(self, db: AsyncSession, request_id: str, fingerprint: str, *, lock: bool = True) -> ImageArtworkCommand | None:
        if lock:
            await self.lock(db)
        row = await db.scalar(self.rows(ImageArtworkCommand).where(ImageArtworkCommand.request_id == request_id).execution_options(populate_existing=True))
        if row:
            if row.fingerprint != fingerprint or row.state == "removed":
                raise conflict()
        elif await db.scalar(select(ImageBatch.id).where(self.scope(ImageBatch), ImageBatch.request_id == request_id)):
            raise conflict()
        return row

    def command(
        self,
        db: AsyncSession,
        artwork_id: str,
        request_id: str,
        fingerprint: str,
        operation: str,
        *,
        batch_id: str | None = None,
        parent: str | None = None,
        state: str = "ready",
        result: dict[str, Any] | None = None,
    ) -> ImageArtworkCommand:
        row = ImageArtworkCommand(
            **self.keys(),
            id=uuid4().hex,
            artwork_id=artwork_id,
            request_id=request_id,
            fingerprint=fingerprint,
            operation=operation,
            state=state,
            updated_at=now(),
            parent_version_id=parent,
            batch_id=batch_id,
            result=result or {},
        )
        db.add(row)
        return row

    def ref(self, db: AsyncSession, role: str, file_id: str, ordinal: int = 0, *, version: str | None = None, command: str | None = None, source: str | None = None) -> None:
        db.add(ImageVersionRef(**self.keys(), version_id=version, command_id=command, role=role, ordinal=ordinal, file_id=file_id, source_version_id=source))

    async def append(
        self,
        db: AsyncSession,
        work: ImageArtwork,
        operation: str,
        output: dict[str, Any],
        *,
        parent: str | None = None,
        batch_id: str | None = None,
        index: int | None = None,
        inputs: list[ImageVersionRef] | None = None,
    ) -> ImageVersion:
        row = ImageVersion(**self.keys(), id=uuid4().hex, artwork_id=work.id, parent_version_id=parent, operation=operation, batch_id=batch_id, output_index=index, created_at=now(), output=output)
        db.add(row)
        await db.flush()
        for item in inputs or []:
            self.ref(db, item.role, item.file_id, item.ordinal, version=row.id, source=item.source_version_id)
        if output["kind"] == "flat":
            self.ref(db, "flat", output["file_id"], version=row.id)
        else:
            files = output["file_ids"] if output["kind"] == "files" else [layer["source_file_id"] for layer in output["layers"]]
            for ordinal, file_id in enumerate(files):
                self.ref(db, "source", file_id, ordinal, version=row.id)
        if output["kind"] != "files" and enabled(self.tenant_id, "render"):
            self.enqueue(db, row, "thumbnail")
        return row

    def enqueue(self, db: AsyncSession, row: ImageVersion, purpose: str) -> ImageRender:
        job = ImageRender(**self.keys(), id=uuid4().hex, version_id=row.id, purpose=purpose, renderer_version=RENDERER, spec_digest=digest(row.output), state="queued", updated_at=now())
        db.add(job)
        return job


async def version_body(db: AsyncSession, owner: Owner, row: ImageVersion) -> dict[str, Any]:
    refs = await db.scalars(owner.rows(ImageVersionRef).where(ImageVersionRef.version_id == row.id, ImageVersionRef.role.in_(["reference", "base", "mask"])).order_by(ImageVersionRef.ordinal))
    inputs, mask = [], None
    for ref in refs:
        if ref.role == "mask":
            mask = ref.file_id
        else:
            inputs.append({"role": ref.role, "file_id": ref.file_id, "version_id": ref.source_version_id})
    return {
        "schema_version": 1,
        "artwork_id": row.artwork_id,
        "version_id": row.id,
        "parent_version_id": row.parent_version_id,
        "operation": row.operation,
        "batch_id": row.batch_id,
        "output_index": row.output_index,
        "created_at": row.created_at.astimezone(UTC).isoformat(),
        "output": row.output,
        "inputs": inputs,
        "mask_file_id": mask,
    }


def full_file(version: ImageVersion, export_id: str | None) -> str | None:
    if version.output["kind"] == "flat":
        return str(version.output["file_id"])
    return export_id if version.output["kind"] == "layers" else None


async def published_file(db: AsyncSession, owner: Owner, version: ImageVersion) -> str | None:
    export = await db.scalar(
        select(ImageVersionRef.file_id)
        .where(owner.scope(ImageVersionRef), ImageVersionRef.version_id == version.id, ImageVersionRef.role == "export")
        .order_by(ImageVersionRef.ordinal.desc())
        .limit(1)
    )
    return full_file(version, export)
