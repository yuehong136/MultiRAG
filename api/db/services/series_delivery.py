"""Bounded row rendering and verified delivery. Never dispatch a model or follow external URLs."""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Any
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageRender, ImageSeriesRun, ImageVersion
from api.db.services import layout_delivery as delivery
from api.db.services import series_plans, series_runs
from api.db.services.artwork_renders import _capacity, _load
from api.db.services.artwork_store import Owner, digest
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import MAX_BYTES, RENDERER, PixelError, decode
from api.media.layout_pixels import layout
from api.media.layout_protocol import SIZES
from api.media.series_binding import bind
from api.media.series_protocol import SeriesPack
from api.media.template_pixels import OVERLAP
from common.asyncio_utils import finish_owned_work


@dataclass(frozen=True, slots=True)
class Staged:
    board: delivery.Ready | None
    output: dict[str, Any]


async def _live(db: AsyncSession, owner: Owner, work: str, outputs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if not outputs:
        return {}
    query = (
        select(ImageVersion.id, ImageRender.file_id, ImageRender.spec_digest, ImageVersion.output)
        .join_from(ImageVersion, ImageRender, ImageRender.version_id == ImageVersion.id)
        .where(
            owner.scope(ImageVersion),
            owner.scope(ImageRender),
            ImageVersion.artwork_id == work,
            ImageVersion.state == "active",
            ImageVersion.id.in_([i["version_id"] for i in outputs]),
            ImageRender.state == "ready",
            ImageRender.purpose == "export",
            ImageRender.renderer_version == RENDERER,
        )
    )
    records = {version: (file_id, spec) for version, file_id, spec, manifest in await db.execute(query) if spec == digest(manifest)}
    return {o["version_id"]: o for o in outputs if records.get(o["version_id"]) == (o["file_id"], o["spec"])}


async def reusable(db: AsyncSession, owner: Owner, work: str, run: ImageSeriesRun, item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # Only reuse this series' own, still-live outputs after rechecking their bytes.
    query = select(ImageSeriesRun.items).where(owner.scope(ImageSeriesRun), ImageSeriesRun.series_id == run.series_id, ImageSeriesRun.id != run.id).order_by(ImageSeriesRun.created_at.desc()).limit(50)
    candidates: dict[str, dict[str, Any]] = {}
    for previous in await db.scalars(query):
        for row in previous:
            if row["id"] == item["id"]:
                for out in row["outputs"]:
                    if item["cells"].get(out["id"]) == out["input"]:
                        candidates.setdefault(out["id"], out)
        if len(candidates) == len(item["cells"]):
            break
    live = await _live(db, owner, work, list(candidates.values()))
    return {o["id"]: o for o in live.values()}


def _read_png(owner: Owner, item: dict[str, Any]) -> bytes:
    data, mime = _load(owner, item["file_id"])
    if mime != "image/png" or hashlib.sha256(data).hexdigest() != item["sha256"]:
        raise PixelError("export_changed")
    decode(data, mime, (item["width"], item["height"])).close()
    return data


def prepare(owner: Owner, view: series_plans.Snapshot, item: dict[str, Any], prior: dict[str, dict[str, Any]], files: list[str]) -> list[Staged]:
    originals = series_plans.load_originals(owner, view)
    if originals.signature != item["signature"]:
        raise PixelError("asset_changed")
    prepared = []
    total = 0
    deadline = time.monotonic() + 100
    for slot, (width, height) in SIZES.items():
        if slot not in item["cells"]:
            continue
        if time.monotonic() > deadline:
            raise PixelError("render_timeout")
        if view.cell(slot, originals.signature) != item["cells"][slot]:
            raise PixelError("asset_changed")
        if slot in prior:
            _read_png(owner, prior[slot])
            prepared.append(Staged(None, dict(prior[slot], reused=True)))
            continue
        state, board = bind(view.template, view.row, slot, originals.products)
        result = layout(state, board, view.base, view.background, originals.read)
        if result.overlap:
            raise PixelError(OVERLAP)
        total += len(result.background) + len(result.result) + sum(map(len, result.extra_sources.values()))
        if total > MAX_BYTES:
            raise PixelError("over_budget")
        source = delivery.Source(state, view.base, view.background, view.batch_id, view.identity())
        ready = delivery.stage_board(owner, source, result, files)
        output = {
            "id": slot,
            "width": width,
            "height": height,
            "file_id": ready.file_id,
            "spec": digest(ready.output),
            "sha256": hashlib.sha256(result.result).hexdigest(),
            "input": item["cells"][slot],
            "warnings": result.warnings,
            "reused": False,
        }
        prepared.append(Staged(ready, output))
    if not prepared:
        raise PixelError("no_boards")
    return prepared


async def ensure_live(db: AsyncSession, owner: Owner, work: str, outputs: list[dict[str, Any]]) -> None:
    if len(await _live(db, owner, work, outputs)) != len(outputs):
        raise ImageGenerationError("export_changed", 409)


def _pack(owner: Owner, items: list[dict[str, Any]], single: bool) -> bytes:
    if single:
        return _read_png(owner, items[0])
    target = BytesIO()
    summary = []
    with ZipFile(target, "w", compression=ZIP_STORED, allowZip64=False) as archive:
        for n, item in enumerate(items, 1):
            data = _read_png(owner, item)
            if target.tell() + len(data) > MAX_BYTES:
                raise PixelError("over_budget")
            # Never use user-supplied labels for paths. Do not export IDs, source text or prompts.
            name = f"{n:02d}-{item['id']}-V{item['number']}.png"
            archive.writestr(ZipInfo(name), data)
            summary.append(
                {
                    "alias": item["alias"],
                    "format": item["id"],
                    "width": item["width"],
                    "height": item["height"],
                    "version": item["number"],
                    "sha256": item["sha256"],
                    "status": "warning" if item["warnings"] else "passed",
                }
            )
        archive.writestr(ZipInfo("manifest.json"), json.dumps(summary, ensure_ascii=False, indent=2).encode())
    return target.getvalue()


async def pack(db: AsyncSession, owner: Owner, work: str, key: str, run_id: str, command: SeriesPack) -> bytes:
    status = await series_runs.status(db, owner, work, key, run_id)
    if status["manifest_digest"] != command.manifest_digest:
        raise ImageGenerationError("export_changed", 409)
    run = await series_runs.get(db, owner, key, run_id)
    selected = set(command.version_ids)
    items = [dict(out, alias=row["alias"]) for row in run.items for out in row["outputs"] if out["version_id"] in selected]
    if len(items) != len(selected):
        raise ImageGenerationError("export_changed", 409)
    await ensure_live(db, owner, work, items)
    await db.commit()
    try:
        async with _capacity:
            data = await finish_owned_work(asyncio.to_thread(_pack, owner, items, command.format == "png"))
    except (PixelError, RuntimeAttachmentError) as exc:
        raise ImageGenerationError("over_budget" if str(exc) == "over_budget" else "export_changed", 409) from None
    current = await series_runs.status(db, owner, work, key, run_id)
    if current["manifest_digest"] != command.manifest_digest:
        raise ImageGenerationError("export_changed", 409)
    await ensure_live(db, owner, work, items)
    return data
