"""Ingestion, authorised copies and identity-preserving relinks. No provider calls."""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO, Protocol, runtime_checkable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from api.db.db_models import ImageBatch, StudioAsset, VideoJob
from api.db.services import studio_team as team
from api.db.services.artwork_renders import _load
from api.db.services.artwork_store import Owner, digest, now
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.image_request import ImageGenerationError
from api.db.services.studio_store import Actor, Json, asset_view, replay, required
from api.media import studio_board_files as layers
from api.media import studio_character as character
from api.media import studio_storage as storage
from api.media.artwork_pixels import PixelError, render
from api.media.studio_board import paint, poster
from api.media.studio_codec import MAX_UPLOAD, Prepared, prepare, sha
from api.media.studio_frame_layers import KIT as FRAME_KIT
from api.media.studio_frame_layers import FrameLayers
from api.media.studio_protocol import Cut, Freeze, ImportSource, StudioError, Windward
from api.media.video_jobs import video_content
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work
from common.video_protocol import VideoError

_capacity = LoopLocalSemaphore(2)
_preview_capacity = LoopLocalSemaphore(2)
_STILLS = tuple(Path(__file__).resolve().parents[2] / "media" / "windward" / f"windward-{i}.jpg" for i in (1, 2, 3))


def windward_available() -> bool:
    return all(path.is_file() for path in _STILLS)


async def practice(db: AsyncSession, actor: Actor, pid: str, key: str, body: Windward) -> Json:
    """A project owns its own copy. No client paths or download/upload round trip."""
    await actor.project(db, pid)
    fp = digest(["windward-v1", body.index, body.name])
    if prev := await _prior(db, actor, pid, key, fp):
        return asset_view(prev)
    await db.commit()
    async with _capacity:
        with TemporaryDirectory(prefix="studio-demo-") as directory:
            dest = Path(directory) / "original"
            try:
                await finish_owned_work(asyncio.to_thread(shutil.copyfile, _STILLS[body.index], dest))
            except OSError:
                raise StudioError("source_missing", 404) from None
            return await _publish(db, actor, pid, key, fp, dest, body.name, {"kind": "sample", "index": body.index})


def _space(actor: Actor) -> str:
    return storage.bucket(actor.tenant_id, actor.owner_id)


def _files(space: str, media: Prepared, pending: list[Json]) -> Json:
    return {key: storage.put(space, path, mime, pending) for key, (path, mime) in media.files.items()}


async def _prior(db: AsyncSession, actor: Actor, pid: str, key: str, fp: str) -> StudioAsset | None:
    asset = await db.scalar(actor.rows(StudioAsset).where(StudioAsset.project_id == pid, StudioAsset.request_id == key))
    if asset:
        replay(asset, fp)
    return asset


async def _quota(db: AsyncSession, pid: str, extra: int, size: int) -> None:
    count, total = (await db.execute(select(func.count(), func.sum(StudioAsset.size)).where(StudioAsset.project_id == pid))).one()
    if count + extra > 512 or (total or 0) + size > 8 * 1024**3:
        raise StudioError("asset_limit", 409)


async def _kit_replay(db: AsyncSession, actor: Actor, pid: str, keys: dict[str, str], fp: str) -> Json | None:
    rows = await db.scalars(actor.rows(StudioAsset).where(StudioAsset.project_id == pid, StudioAsset.request_id.in_(keys.values())))
    prior = {row.request_id: row for row in rows}
    if not prior:
        return None
    if len(prior) != len(keys):
        raise StudioError("request_conflict", 409)
    for piece, stamp in keys.items():
        replay(prior[stamp], digest([fp, piece]))
    return {"items": [asset_view(prior[k]) for k in keys.values()]}


KitSources = Callable[[Path], Iterator[tuple[str, str, Path, Json]]]


def _stage_kit(sources: KitSources, space: str, pending: list[Json]) -> list[Json]:
    items = []
    with TemporaryDirectory(prefix="studio-puppet-") as directory:
        for _, title, path, origin in sources(Path(directory)):
            media = prepare(path)
            try:
                files = _files(space, media, pending)
            except Exception:
                raise StudioError("storage_failed", 503) from None
            original = files["original"]
            items.append({"name": title, "kind": media.kind, "size": original["bytes"], "digest": original["sha256"], "properties": media.properties, "files": files, "origin": origin})
    return items


async def practice_character(db: AsyncSession, actor: Actor, pid: str, key: str, body: character.Character) -> Json:
    """One receipt for all parts and poses. Never attach half a puppet to the project."""
    await actor.project(db, pid)
    fp = digest([character.KIT, body.model_dump()])
    return await _publish_kit(db, actor, pid, key, character.KIT, list(character.NAMES), fp, partial(character.sources, body=body))


async def frame_layers(db: AsyncSession, actor: Actor, pid: str, key: str, frame: FrameLayers) -> Json:
    await actor.project(db, pid)
    await db.commit()
    fp = digest(await finish_owned_work(asyncio.to_thread(frame.identity)))
    return await _publish_kit(db, actor, pid, key, FRAME_KIT, list(frame.planes), fp, frame.sources)


async def _publish_kit(db: AsyncSession, actor: Actor, pid: str, key: str, kit: str, parts: list[str], fp: str, sources: KitSources) -> Json:
    keys = {piece: digest([kit, key, piece]) if i else key for i, piece in enumerate(parts)}
    if prior := await _kit_replay(db, actor, pid, keys, fp):
        return prior
    await _quota(db, pid, len(keys), 0)
    await db.commit()
    async with _capacity:
        pending: list[Json] = []
        space = _space(actor)
        try:
            staged = await finish_owned_work(asyncio.to_thread(_stage_kit, sources, space, pending))
            actor.require()
            project = await actor.project(db, pid, lock=True)
            if prior := await _kit_replay(db, actor, pid, keys, fp):
                return prior
            await _quota(db, pid, len(staged), sum(s["size"] for s in staged))
            records = []
            for s in staged:
                piece = s["origin"]["piece"]
                records.append(StudioAsset(**actor.fields(keys[piece], digest([fp, piece])), project_id=pid, **s))
            db.add_all(records)
            project.updated_at = now()
            await db.flush()
            pending.clear()
            await db.commit()
            return {"items": [asset_view(r) for r in records]}
        finally:
            if pending:
                await finish_owned_work(storage.discard(space, pending))


@runtime_checkable
class PublicationGuard(Protocol):
    async def validate(self, db: AsyncSession, owner: Actor, pid: str) -> None: ...


async def _publish(
    db: AsyncSession, actor: Actor, pid: str, key: str, fp: str, source: Path, title: str, origin: Json, *, replace: str | None = None, contribution: PublicationGuard | None = None
) -> Json:
    media = await finish_owned_work(asyncio.to_thread(prepare, source))
    pending: list[Json] = []
    old: list[Json] = []
    space = _space(actor)
    try:
        try:
            files = await finish_owned_work(asyncio.to_thread(_files, space, media, pending))
        except Exception:
            raise StudioError("storage_failed", 503) from None
        actor.require()
        project = await actor.project(db, pid, lock=True)
        if contribution:
            await contribution.validate(db, actor, pid)
        if replace:
            item = await required(db, actor.rows(StudioAsset).where(StudioAsset.id == replace, StudioAsset.project_id == pid), lock=True)
            # Only rebuild missing variants from exactly the same original. Changing content requires a new asset.
            if files["original"]["sha256"] != item.digest or media.kind != item.kind or media.properties["frames"] != item.properties["frames"]:
                raise StudioError("relink_mismatch", 409)
            old = list(item.files.values())
            item.files = files
        else:
            prior = await _prior(db, actor, pid, key, fp)
            if prior:
                return asset_view(prior)
            original = files["original"]
            await _quota(db, pid, 1, original["bytes"])
            item = StudioAsset(
                **actor.fields(key, fp), project_id=pid, name=title, kind=media.kind, size=original["bytes"], digest=original["sha256"], properties=media.properties, files=files, origin=origin
            )
            db.add(item)
        project.updated_at = now()
        await db.flush()
        # An unknown commit result must not orphan a published reference.
        pending.clear()
        await db.commit()
        if old:
            await finish_owned_work(storage.discard(space, old))
        return asset_view(item)
    finally:
        if pending:
            await finish_owned_work(storage.discard(space, pending))


async def keep_render(db: AsyncSession, actor: Actor, pid: str, key: str, title: str, origin: Json, content: bytes, guard: PublicationGuard) -> Json:
    """A user-approved, verified render is one new immutable asset. No edit of the cut."""
    fp = digest(["render", pid, origin, title])
    await db.commit()
    async with _capacity:
        with TemporaryDirectory(prefix="studio-checked-") as directory:
            path = Path(directory) / "original"
            await finish_owned_work(asyncio.to_thread(path.write_bytes, content))
            return await _publish(db, actor, pid, key, fp, path, title, origin, contribution=guard)


def _copy(upload: UploadFile, dest: Path) -> str:
    size = 0
    with dest.open("wb") as file:
        while block := upload.file.read(1024 * 1024):
            size += len(block)
            if size > MAX_UPLOAD:
                raise StudioError("media_too_large", 413)
            file.write(block)
    return sha(dest)


@dataclass(frozen=True, slots=True)
class Contribution:
    user: Actor
    branch: str
    grant: str
    proof: str

    async def validate(self, db: AsyncSession, owner: Actor, pid: str) -> None:
        scope = await team.access(db, self.user, pid, self.branch, write=True)
        scope.require("editor")
        if scope.grant_id != self.grant or owner != scope.owner:
            raise StudioError("grant_revoked", 403)
        await team.enforce(db, owner, self.branch, self.user.owner_id, self.proof)


async def upload(db: AsyncSession, actor: Actor, pid: str, key: str, file: UploadFile, replace: str | None, *, contribution: Contribution | None = None) -> Json:
    await actor.project(db, pid)
    if not file.size or file.size > MAX_UPLOAD:
        raise StudioError("media_too_large", 413)
    name = re.sub(r"[\x00-\x1f/\\]", " ", file.filename or "").strip()[:160] or "Untitled"
    current = (await actor.assets(db, pid, {replace}))[replace] if replace else None
    await db.commit()
    async with _capacity:
        with TemporaryDirectory(prefix="studio-in-") as directory:
            dest = Path(directory) / "original"
            checksum = await finish_owned_work(asyncio.to_thread(_copy, file, dest))
            if current and current.digest != checksum:
                raise StudioError("relink_mismatch", 409)
            origin = {"kind": "upload"}
            fp = digest(["upload", checksum, name, replace])
            if contribution:
                origin.update(branch=contribution.branch, contributor=contribution.user.owner_id)
                fp = digest([fp, origin, contribution.grant])
            if not replace and (prev := await _prior(db, actor, pid, key, fp)):
                return asset_view(prev)
            await db.commit()
            return await _publish(db, actor, pid, key, fp, dest, name, origin, replace=replace, contribution=contribution)


async def read(db: AsyncSession, actor: Actor, pid: str, asset_id: str, variant: str, header: str | None, head: bool) -> Response:
    item = (await actor.assets(db, pid, {asset_id}))[asset_id]
    if variant not in item.files:
        raise StudioError("source_missing", 404)
    desc = item.files[variant]
    await db.commit()
    return await storage.content(_space(actor), desc, header, head, "source.png" if variant == "original" and item.origin["kind"] == "board" else "source" if variant == "original" else None)


def _preview(space: str, doc: Cut, posters: dict[str, Json]) -> bytes:
    with TemporaryDirectory(prefix="studio-cover-") as folder:
        files = {key: Path(folder) / key for key in posters}
        for key, meta in posters.items():
            storage.restore(space, meta, files[key])
        return poster(doc.board, files)


async def board_poster(db: AsyncSession, actor: Actor, pid: str, rid: str) -> Response:
    """Private, revision-specific thumbnail. No source files, saved assets or model calls."""
    revision = await actor.revision(db, pid, rid)
    doc = Cut.model_validate(revision.document)
    if not doc.board.layers:
        raise StudioError("studio_not_found", 404)
    visible = {layer.asset_id for layer in doc.board.layers if layer.visible and layer.opacity and layer.asset_id}
    sources = await actor.assets(db, pid, visible)
    posters = {k: a.files["poster"] for k, a in sources.items() if a.kind == "image" and "poster" in a.files}
    if posters.keys() != visible or any(p["mime"] != "image/webp" or not 0 < p["bytes"] <= 1024**2 for p in posters.values()):
        raise StudioError("media_offline", 409)
    await db.commit()
    async with _preview_capacity:
        data = await finish_owned_work(asyncio.to_thread(_preview, _space(actor), doc, posters))
    return Response(data, media_type="image/webp", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


def _originals(space: str, work: Path, sources: dict[str, StudioAsset]) -> dict[str, Path]:
    files = {}
    for k, item in sources.items():
        files[k] = work / k
        storage.restore(space, item.files["original"], files[k])
    return files


class _LayerFile(StreamingResponse):
    """Complete the archive before sending headers. Close even on disconnect."""

    def __init__(self, stream: BinaryIO, kind: layers.Kind) -> None:
        self.stream = stream
        size = stream.tell()
        stream.seek(0)
        headers = {
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="Cairvo.{kind}"',
            "Content-Length": str(size),
            "X-Content-Type-Options": "nosniff",
        }
        super().__init__(iter(partial(stream.read, 256 * 1024), b""), media_type=layers.MIME[kind], headers=headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


def _write_layers(space: str, stream: BinaryIO, doc: Cut, sources: dict[str, StudioAsset], hidden: bool, kind: layers.Kind) -> None:
    with TemporaryDirectory(prefix="studio-plates-") as folder:
        files = _originals(space, Path(folder), sources)
        layers.write(stream, doc.board, files, {k: item.name for k, item in sources.items()}, kind=kind, hidden=hidden)


async def layered_board(db: AsyncSession, actor: Actor, pid: str, rid: str, *, kind: layers.Kind, hidden: bool) -> Response:
    revision = await actor.revision(db, pid, rid)
    doc = Cut.model_validate(revision.document)
    parts = layers.selected(doc.board, hidden)
    if not parts:
        raise StudioError("invalid_document")
    sources = await actor.assets(db, pid, {layer.asset_id for layer in parts if layer.asset_id})
    if any(item.kind != "image" for item in sources.values()):
        raise StudioError("invalid_media")
    if sum(item.size for item in sources.values()) > 384 * 1024**2:
        raise StudioError("media_too_large", 413)
    await db.commit()
    async with _capacity:
        stream = TemporaryFile("w+b")
        try:
            await finish_owned_work(asyncio.to_thread(_write_layers, _space(actor), stream, doc, sources, hidden, kind))
            actor.require()
            return _LayerFile(stream, kind)
        except BaseException:
            stream.close()
            raise


def _paint(space: str, work: Path, doc: Cut, sources: dict[str, StudioAsset], dest: Path) -> None:
    paint(doc.board, _originals(space, work, sources), dest)


async def freeze(db: AsyncSession, actor: Actor, pid: str, key: str, body: Freeze) -> Json:
    fp = digest(["board", body.model_dump()])
    if prev := await _prior(db, actor, pid, key, fp):
        return asset_view(prev)
    revision = await actor.revision(db, pid, body.revision_id)
    doc = Cut.model_validate(revision.document)
    sources = await actor.assets(db, pid, {l.asset_id for l in doc.board.layers if l.asset_id and l.visible})
    if sum(a.size for a in sources.values()) > 384 * 1024**2:
        raise StudioError("media_too_large", 413)
    await db.commit()
    async with _capacity:
        with TemporaryDirectory(prefix="studio-art-") as folder:
            dest = Path(folder) / "original"
            await finish_owned_work(asyncio.to_thread(_paint, _space(actor), Path(folder), doc, sources, dest))
            return await _publish(db, actor, pid, key, fp, dest, body.name, {"kind": "board", "revision_id": revision.id})


async def _copy_legacy(db: AsyncSession, actor: Actor, body: ImportSource, dest: Path) -> None:
    owner = Owner(actor.tenant_id, actor.owner_id)
    try:
        if body.kind == "video":
            item = await required(db, select(VideoJob).where(VideoJob.tenant_id == actor.tenant_id, VideoJob.owner_id == actor.owner_id, VideoJob.scope == "platform", VideoJob.id == body.source_id))
            if body.source_id != body.file_id:
                raise StudioError("source_missing", 404)
            video = video_content(item)
            await db.commit()
            with dest.open("wb") as fp:
                async for block in video.read(0, video.size - 1):
                    await finish_owned_work(asyncio.to_thread(fp.write, block))
            return
        if body.kind == "gallery":
            batch = await required(
                db, select(ImageBatch).where(ImageBatch.id == body.source_id, ImageBatch.tenant_id == actor.tenant_id, ImageBatch.owner_id == actor.owner_id, ImageBatch.state == "succeeded")
            )
            if not any(o.get("id") == body.file_id for o in batch.images):
                raise StudioError("source_missing", 404)
            await db.commit()
            buf, _ = await asyncio.to_thread(_load, owner, body.file_id)
        else:
            owner.require("render")
            await owner.work(db, body.source_id)
            version = await owner.version(db, body.source_id, body.file_id)
            await db.commit()
            buf, _, _ = await asyncio.to_thread(render, version.output, partial(_load, owner), "export")
        await finish_owned_work(asyncio.to_thread(dest.write_bytes, buf))
    except (PixelError, RuntimeAttachmentError, ImageGenerationError, VideoError):
        raise StudioError("source_missing", 404) from None


async def attach(db: AsyncSession, actor: Actor, pid: str, key: str, body: ImportSource) -> Json:
    fp = digest(["attach", body.model_dump()])
    await actor.project(db, pid)
    if prev := await _prior(db, actor, pid, key, fp):
        return asset_view(prev)
    await db.commit()
    async with _capacity:
        with TemporaryDirectory(prefix="studio-copy-") as folder:
            dest = Path(folder) / "original"
            await _copy_legacy(db, actor, body, dest)
            return await _publish(db, actor, pid, key, fp, dest, body.name, body.model_dump(exclude={"name"}))
