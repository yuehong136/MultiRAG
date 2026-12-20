"""Owner-private, immutable templates. Filling one always creates a separate editable draft."""

import asyncio
from datetime import UTC
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageLayoutDraft, ImageLayoutTemplate, ImageSeries
from api.db.services import layout_drafts as drafts
from api.db.services.artwork_store import Owner, digest, missing, now, touch
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import PixelError
from api.media.layout_protocol import DraftState, NewDraft
from api.media.template_binding import check_size, freeze
from api.media.template_protocol import ApplyTemplate, NewTemplate


def _summary(row: ImageLayoutTemplate) -> dict[str, Any]:
    binding = row.content["template"]
    return {
        "id": row.id,
        "name": row.name,
        "base_version_id": row.base_version_id,
        "source_revision": row.source_revision,
        "created_at": row.created_at.astimezone(UTC).isoformat(),
        "fields": [field["role"] for field in binding["fields"]],
        "protected_count": len(binding["protected_ids"]),
        "has_background": bool(row.background_batch_id),
    }


async def list_templates(db: AsyncSession, owner: Owner, work: str) -> dict[str, Any]:
    owner.require("templates")
    await owner.work(db, work)
    stmt = owner.rows(ImageLayoutTemplate).where(ImageLayoutTemplate.artwork_id == work).order_by(ImageLayoutTemplate.created_at.desc(), ImageLayoutTemplate.id.desc())
    return {"items": [_summary(row) for row in await db.scalars(stmt.limit(50))]}


def _snapshot(row_content: dict[str, Any], key: str, command: NewTemplate) -> dict[str, Any]:
    try:
        state = freeze(DraftState.model_validate(row_content), key, command)
        content = state.model_dump()
        # Preserve physical source order. Fields are bound separately, not
        # injected into the editable parent manifest or its wire format.
        content["output"] = row_content["output"]
        check_size(content)
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    except ValidationError:
        raise ImageGenerationError("invalid_geometry") from None
    return content


async def create(db: AsyncSession, owner: Owner, work: str, command: NewTemplate) -> dict[str, Any]:
    owner.require("templates")
    fingerprint = digest(["new_template", work, command.model_dump()])
    if previous := await owner.replay(db, command.request_id, fingerprint):
        return _summary(await drafts.template_row(db, owner, work, previous.result["template_id"]))
    row = await drafts.get(db, owner, work, command.draft_id, lock=True)
    if row.revision != command.revision:
        raise drafts.changed()
    candidate = await drafts.candidate_info(db, owner, row)
    if candidate and (not candidate["accepted"] or candidate["state"] != "succeeded"):
        raise ImageGenerationError("candidate_unavailable", 409)
    total = await db.scalar(select(func.count()).select_from(ImageLayoutTemplate).where(owner.scope(ImageLayoutTemplate), ImageLayoutTemplate.artwork_id == work))
    if total and total >= 50:
        raise ImageGenerationError("template_limit", 409)
    key = uuid4().hex
    content = await asyncio.to_thread(_snapshot, row.content, key, command)
    template = ImageLayoutTemplate(
        **owner.keys(),
        id=key,
        artwork_id=work,
        base_version_id=row.base_version_id,
        source_draft_id=row.id,
        source_revision=row.revision,
        name=command.name,
        created_at=now(),
        content=content,
        background_batch_id=candidate["batch_id"] if candidate else None,
    )
    db.add(template)
    touch(await owner.work(db, work, lock=True))
    owner.command(db, work, command.request_id, fingerprint, "new_template", parent=row.base_version_id, result={"template_id": key})
    await db.commit()
    return _summary(template)


async def apply(db: AsyncSession, owner: Owner, work: str, key: str, command: ApplyTemplate) -> ImageLayoutDraft:
    row = await drafts.template_row(db, owner, work, key)
    if row.base_version_id != command.base_version_id:
        raise missing()
    new = NewDraft(request_id=command.request_id, base_version_id=row.base_version_id, state=DraftState.model_validate(row.content), fork=True)
    return await drafts.create(db, owner, work, new, apply=True)


async def remove(db: AsyncSession, owner: Owner, work: str, key: str, request_id: str) -> None:
    owner.require("templates")
    fingerprint = digest(["remove_template", work, key])
    if await owner.replay(db, request_id, fingerprint):
        return
    artwork = await owner.work(db, work, lock=True)
    row = await drafts.template_row(db, owner, work, key)
    if await db.scalar(select(ImageSeries.id).where(owner.scope(ImageSeries), ImageSeries.template_id == key).limit(1)):
        raise ImageGenerationError("series_in_use", 409)
    # Filled drafts own their frozen rules and do not require the template to remain listed.
    await db.delete(row)
    touch(artwork)
    owner.command(db, work, request_id, fingerprint, "remove_template", parent=row.base_version_id)
    await db.commit()
