"""Free proofing, atomic multi-version publication and owner-authorised PNG packs."""

import asyncio
import base64
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageArtwork, ImageArtworkCommand, ImageLayoutDraft, ImageRender, ImageVersionRef, async_db_connection
from api.db.services import layout_drafts as drafts
from api.db.services.artwork_renders import _capacity, _load
from api.db.services.artwork_store import Owner, conflict, digest, missing, touch
from api.db.services.file_service import FileService, RuntimeAttachmentError
from api.db.services.image_assets import store_runtime_image
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import MAX_BYTES, RENDERER, Load, PixelError, decode
from api.media.layout_pixels import LAYOUT_ENGINE, BoardResult, layout
from api.media.layout_protocol import SIZES, Derive, DraftState, ExportPack, Review
from api.media.template_pixels import OVERLAP
from common.asyncio_utils import finish_owned_work


@dataclass(frozen=True, slots=True)
class Source:
    content: DraftState
    base: dict[str, Any]
    candidate: str | None
    batch_id: str | None
    fingerprint: str


async def _source(db: AsyncSession, owner: Owner, row: ImageLayoutDraft, revision: int, candidate_id: str | None = None) -> Source:
    if row.revision != revision:
        raise drafts.changed()
    background = batch_id = None
    if candidate_id or row.candidate.get("accepted"):
        info = await drafts.candidate_info(db, owner, row)
        if not info or info["state"] != "succeeded" or info["stale"] or (candidate_id and candidate_id != info["id"]):
            raise ImageGenerationError("candidate_unavailable", 409)
        batch = await drafts.candidate_batch(db, owner, row)
        if not batch:
            raise missing()
        background, batch_id = batch.images[0]["id"], batch.id
    version = await owner.version(db, row.artwork_id, row.base_version_id)
    fingerprint = digest([LAYOUT_ENGINE, RENDERER, row.id, row.base_version_id, row.revision, row.content, background])
    return Source(DraftState.model_validate(row.content), version.output, background, batch_id, fingerprint)


def _reader(owner: Owner) -> Load:
    # Boards in one request share immutable bytes. Decoded canvases and
    # private sources are never retained across requests.
    cache: dict[str, tuple[bytes, str]] = {}
    remaining = MAX_BYTES

    def read(file_id: str) -> tuple[bytes, str]:
        nonlocal remaining
        if file_id not in cache:
            data, mime = _load(owner, file_id)
            remaining -= len(data)
            if remaining < 0:
                raise PixelError("over_budget")
            cache[file_id] = data, mime
        return cache[file_id]

    return read


def _review(owner: Owner, source: Source) -> list[dict[str, Any]]:
    read = _reader(owner)
    results = []
    for board in source.content.boards:
        info: dict[str, Any] = {"id": board.id, "width": SIZES[board.id][0], "height": SIZES[board.id][1], "selected": board.selected}
        try:
            proof = layout(source.content, board, source.base, source.candidate, read, preview=True)
            info.update(png=base64.b64encode(proof.result).decode("ascii"), warnings=proof.warnings, positions=proof.placements, error=OVERLAP if proof.overlap else None)
            if proof.overlap and source.content.template and any(field.layer_id == proof.overlap for field in source.content.template.fields):
                info["issue_layer_id"] = proof.overlap
        except PixelError as exc:
            info.update(png=None, warnings=[], positions=[], error=str(exc))
        except RuntimeAttachmentError:
            info.update(png=None, warnings=[], positions=[], error="source_unavailable")
        results.append(info)
    return results


def _fingerprint(work: str, draft_id: str, revision: int, plan_digest: str) -> str:
    return digest(["derive_layout", work, {"draft_id": draft_id, "revision": revision, "plan_digest": plan_digest}])


async def _publication(db: AsyncSession, owner: Owner, work: str, fingerprint: str) -> ImageArtworkCommand | None:
    return await db.scalar(
        owner.rows(ImageArtworkCommand).where(ImageArtworkCommand.artwork_id == work, ImageArtworkCommand.operation == "derive_layout", ImageArtworkCommand.fingerprint == fingerprint).limit(1)
    )


def _review_pending(row: ImageLayoutDraft) -> bool:
    return bool(row.candidate and not row.candidate.get("accepted"))


async def plan(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: Review) -> dict[str, Any]:
    row = await drafts.get(db, owner, work, draft_id)
    source = await _source(db, owner, row, command.revision, command.candidate_id)
    await db.commit()
    async with _capacity:
        results = await finish_owned_work(asyncio.to_thread(_review, owner, source))
    before = await drafts.get(db, owner, work, draft_id)
    if (await _source(db, owner, before, command.revision, command.candidate_id)).fingerprint != source.fingerprint:
        raise drafts.changed()
    selected = [i for i in results if i["selected"]]
    ready = bool(selected) and not command.candidate_id and not _review_pending(before) and all(not i["error"] for i in selected)
    previous = await _publication(db, owner, work, _fingerprint(work, draft_id, command.revision, source.fingerprint)) if ready else None
    return {
        "revision": row.revision,
        "plan_digest": source.fingerprint,
        "boards": results,
        "can_publish": ready,
        "delivery": previous.result if previous and previous.state == "ready" else None,
        "deliverables": len(selected),
        "provider_calls": 0,
        "estimated_cost_usd": 0,
    }


def _put(owner: Owner, data: bytes, purpose: str, staged: list[str]) -> str:
    result = store_runtime_image(owner.owner_id, data, "image/png", purpose, {"artwork_tenant_id": owner.tenant_id, "artwork_purpose": purpose})
    file_id = str(result["id"])
    staged.append(file_id)
    # Publication only follows positive storage readback.
    if _load(owner, file_id) != (data, "image/png"):
        raise PixelError("source_unavailable")
    return file_id


@dataclass(frozen=True, slots=True)
class Ready:
    board_id: str
    output: dict[str, Any]
    file_id: str


def stage_board(owner: Owner, source: Source, result: BoardResult, staged: list[str]) -> Ready:
    manifest = result.layers.model_dump(exclude_none=True)
    manifest["layers"][0]["source_file_id"] = _put(owner, result.background, "layout_source", staged)
    for layer in manifest["layers"]:
        if layer["layer_id"] in result.extra_sources:
            layer["source_file_id"] = _put(owner, result.extra_sources[layer["layer_id"]], "layout_source", staged)
    if source.content.output:
        by_id = {item["layer_id"]: item for item in manifest["layers"]}
        original = [by_id[item["layer_id"]] for item in source.base["layers"]]
        manifest["layers"] = original + [by_id[k] for k in result.extra_sources]
    return Ready(result.id, manifest, _put(owner, result.result, "export", staged))


async def publish_board(db: AsyncSession, owner: Owner, artwork: ImageArtwork, parent: str, item: Ready) -> str:
    child = await owner.append(db, artwork, "compose", item.output, parent=parent)
    job = owner.enqueue(db, child, "export")
    job.state, job.file_id = "ready", item.file_id
    job.width, job.height = item.output["canvas"]["width"], item.output["canvas"]["height"]
    owner.ref(db, "export", item.file_id, version=child.id)
    return child.id


def _prepare(owner: Owner, source: Source, staged: list[str]) -> list[Ready]:
    deadline = time.monotonic() + 90
    read = _reader(owner)
    prepared = []
    total = 0
    for board in source.content.boards:
        if not board.selected:
            continue
        if time.monotonic() > deadline:
            raise PixelError("render_timeout")
        result: BoardResult = layout(source.content, board, source.base, source.candidate, read)
        if result.overlap:
            raise PixelError(OVERLAP)
        total += len(result.background) + len(result.result) + sum(map(len, result.extra_sources.values()))
        if total > MAX_BYTES:
            raise PixelError("over_budget")
        prepared.append(stage_board(owner, source, result, staged))
    if not prepared:
        raise PixelError("no_boards")
    return prepared


async def _existing(db: AsyncSession, owner: Owner, work: str, command: Derive, fingerprint: str, *, lock: bool = False) -> dict[str, Any] | None:
    if request := await owner.replay(db, command.request_id, fingerprint, lock=lock):
        return request.result
    # A second tab may have used a different request id on the same revision.
    previous = await _publication(db, owner, work, fingerprint)
    if previous:
        if not lock:
            return await _existing(db, owner, work, command, fingerprint, lock=True)
        if previous.state != "ready":
            raise conflict()
        # This second request id must be as immutable as the first one.
        owner.command(db, work, command.request_id, fingerprint, "derive_layout", parent=previous.parent_version_id, result=previous.result)
        await db.commit()
        return previous.result
    return None


async def _commit(db: AsyncSession, owner: Owner, work: str, command: Derive, fingerprint: str, prepared: list[Ready], staged: list[str]) -> dict[str, Any]:
    if replay := await _existing(db, owner, work, command, fingerprint, lock=True):
        return replay
    owner.require("layouts")
    artwork = await owner.work(db, work, lock=True)
    row = await drafts.get(db, owner, work, command.draft_id, lock=True)
    if _review_pending(row):
        raise ImageGenerationError("candidate_unavailable", 409)
    source = await _source(db, owner, row, command.revision)
    if source.fingerprint != command.plan_digest:
        raise drafts.changed()
    mapping = {}
    for item in prepared:
        mapping[item.board_id] = await publish_board(db, owner, artwork, row.base_version_id, item)
    touch(artwork)
    result = {
        "artwork_id": work,
        "base_version_id": row.base_version_id,
        "draft_id": row.id,
        "revision": row.revision,
        "boards": mapping,
        "version_ids": list(mapping.values()),
        "background_batch_id": source.batch_id,
    }
    if source.content.template:
        result["template_id"] = source.content.template.id
    owner.command(db, work, command.request_id, fingerprint, "derive_layout", parent=row.base_version_id, result=result)
    await db.commit()
    staged.clear()
    return result


async def _compensate(db: AsyncSession, owner: Owner, staged: list[str]) -> None:
    # A lost commit acknowledgement must never delete files already in a version.
    await db.rollback()
    async with async_db_connection() as verification:
        attached = set(await verification.scalars(select(ImageVersionRef.file_id).where(owner.scope(ImageVersionRef), ImageVersionRef.file_id.in_(staged))))
    unused = [file_id for file_id in staged if file_id not in attached]
    if unused:
        await asyncio.to_thread(FileService.remove_runtime_uploads, owner.owner_id, unused)


async def derive(db: AsyncSession, owner: Owner, work: str, command: Derive) -> dict[str, Any]:
    owner.require("layouts")
    fingerprint = _fingerprint(work, command.draft_id, command.revision, command.plan_digest)
    if replay := await _existing(db, owner, work, command, fingerprint):
        return replay
    row = await drafts.get(db, owner, work, command.draft_id)
    if _review_pending(row):
        raise ImageGenerationError("candidate_unavailable", 409)
    source = await _source(db, owner, row, command.revision)
    if source.fingerprint != command.plan_digest:
        raise drafts.changed()
    await db.commit()
    staged: list[str] = []
    try:
        async with _capacity:
            prepared = await finish_owned_work(asyncio.to_thread(_prepare, owner, source, staged))
        return await _commit(db, owner, work, command, fingerprint, prepared, staged)
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    except RuntimeAttachmentError:
        raise missing() from None
    finally:
        if staged:
            await finish_owned_work(_compensate(db, owner, staged))


def _zip(owner: Owner, files: list[tuple[str, int, int]]) -> bytes:
    target = BytesIO()
    with ZipFile(target, "w", compression=ZIP_STORED, allowZip64=False) as pack:
        for i, (file_id, width, height) in enumerate(files, 1):
            data, mime = _load(owner, file_id)
            if mime != "image/png" or target.tell() + len(data) > MAX_BYTES:
                raise PixelError("over_budget")
            decode(data, mime, (width, height)).close()
            # Fixed member timestamps make re-downloading immutable versions reproducible.
            pack.writestr(ZipInfo(f"{i:02d}-{width}x{height}.png"), data)
    return target.getvalue()


async def pack(db: AsyncSession, owner: Owner, work: str, command: ExportPack) -> bytes:
    owner.require("render")
    await owner.work(db, work)
    files = []
    for version_id in command.version_ids:
        row = await owner.version(db, work, version_id)
        job = await db.scalar(
            owner.rows(ImageRender).where(
                ImageRender.version_id == version_id,
                ImageRender.purpose == "export",
                ImageRender.state == "ready",
                ImageRender.renderer_version == RENDERER,
                ImageRender.spec_digest == digest(row.output),
            )
        )
        if not job or not job.file_id or not job.width or not job.height:
            raise ImageGenerationError("export_required", 409)
        files.append((job.file_id, job.width, job.height))
    await db.commit()
    try:
        async with _capacity:
            return await finish_owned_work(asyncio.to_thread(_zip, owner, files))
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    except RuntimeAttachmentError:
        raise missing() from None
