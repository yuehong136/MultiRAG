"""Stateless per-row proof receipts. Checking a sheet can only run local pixel operations."""

import asyncio
import base64
import hashlib
from dataclasses import dataclass
from typing import Any

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, ImageSeries
from api.db.services import layout_delivery, layout_drafts, project_assets, series_drafts
from api.db.services.artwork_renders import _capacity
from api.db.services.artwork_store import Owner, digest, missing
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.image_request import ImageGenerationError
from api.media.artwork_pixels import RENDERER, Load, PixelError, decode
from api.media.layout_pixels import LAYOUT_ENGINE, layout
from api.media.layout_protocol import SIZES, DraftState
from api.media.series_binding import Product, bind, resolve
from api.media.series_protocol import CheckRow, DataRow, Sheet
from api.media.template_pixels import OVERLAP
from api.media.template_protocol import Slot
from common import settings
from common.asyncio_utils import finish_owned_work

PROOF_SECONDS = 1800


@dataclass(frozen=True, slots=True)
class Snapshot:
    template: DraftState
    parent: str
    base: dict[str, Any]
    background: str | None
    batch_id: str | None
    row: DataRow
    pins: dict[str, project_assets.Pin]
    scope: str

    def cell(self, slot: Slot, sources: str) -> str:
        # No sheet revision, row order, display name or selection in a pixel key.
        return digest([self.scope, slot, SIZES[slot], sources, resolve(self.template, self.row, slot).model_dump()])

    def identity(self) -> str:
        return digest([self.scope, self.row.model_dump(exclude={"alias", "selected"})])


async def snapshot(db: AsyncSession, owner: Owner, series: ImageSeries, row: DataRow) -> Snapshot:
    saved = await layout_drafts.template_row(db, owner, series.artwork_id, series.template_id)
    parent = await owner.version(db, series.artwork_id, saved.base_version_id)
    state = DraftState.model_validate(saved.content)
    pins = await project_assets.resolve(db, owner, series.artwork_id, [row])
    background = batch_id = None
    if row.background_id:
        background = pins[row.background_id].file_id
    elif saved.background_batch_id:
        batch = await db.scalar(select(ImageBatch).where(owner.scope(ImageBatch), ImageBatch.id == saved.background_batch_id, ImageBatch.state == "succeeded"))
        if not batch or len(batch.images) != 1 or batch.input_ids or batch.mask_file_id:
            raise ImageGenerationError("candidate_unavailable", 409)
        background, batch_id = batch.images[0]["id"], batch.id
    if not state.template or state.template.id != saved.id:
        raise missing()
    provenance = {key: [p.signature, p.spec, p.file_id] for key, p in pins.items()}
    scope = digest(["series-1", LAYOUT_ENGINE, RENDERER, owner.keys(), series.id, row.id, saved.id, saved.content, parent.id, parent.output, background, batch_id, row.products, provenance])
    return Snapshot(state, parent.id, parent.output, background, batch_id, row, pins, scope)


@dataclass(frozen=True, slots=True)
class Originals:
    read: Load
    products: dict[str, Product]
    signature: str


def load_originals(owner: Owner, view: Snapshot) -> Originals:
    read = layout_delivery._reader(owner)
    products = {}
    if view.template.output:
        ids = {layer.source_file_id for layer in view.template.output.layers if layer.layer_id not in view.row.products and (layer.z_index or not view.background)}
    else:
        ids = {view.base["file_id"]}
    if view.background:
        ids.add(view.background)
    for key, pin in view.pins.items():
        data, mime = read(pin.file_id)
        pin.verify(data)
        ids.add(pin.file_id)
        if key != view.row.background_id:
            with decode(data, mime) as image:
                products[key] = Product(pin.file_id, *image.size)
    signatures = {key: hashlib.sha256(read(key)[0]).hexdigest() for key in sorted(ids)}
    return Originals(read, products, digest(signatures))


def _codec(view: Snapshot) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.SECRET_KEY, salt="series-proof-" + view.identity())


def _inspect(view: Snapshot, originals: Originals, slot: Slot) -> dict[str, Any]:
    info: dict[str, Any] = {"id": slot, "width": SIZES[slot][0], "height": SIZES[slot][1], "positions": [], "warnings": [], "error": None, "png": None}
    try:
        state, board = bind(view.template, view.row, slot, originals.products)
        proof = layout(state, board, view.base, view.background, originals.read, preview=True)
        info.update(png=base64.b64encode(proof.result).decode("ascii"), warnings=proof.warnings, positions=proof.placements)
        if proof.overlap:
            raise PixelError(OVERLAP, proof.overlap)
    except PixelError as exc:
        info["error"] = str(exc)
        if exc.layer_id:
            info["issue_layer_id"] = exc.layer_id
    except ValidationError:
        info["error"] = "invalid_geometry"
    return info


def _proof(owner: Owner, view: Snapshot) -> dict[str, Any]:
    originals = load_originals(owner, view)
    boards = [_inspect(view, originals, slot) for slot in SIZES]
    passed = [item["id"] for item in boards if not item["error"]]
    return {"boards": boards, "ticket": _codec(view).dumps([originals.signature, passed]), "valid_seconds": PROOF_SECONDS, "row_id": view.row.id, "provider_calls": 0, "estimated_cost_usd": 0}


def authorize(view: Snapshot, ticket: str) -> dict[str, Any]:
    try:
        signature, passed = _codec(view).loads(ticket, max_age=PROOF_SECONDS)
    except (BadData, ValueError, TypeError):
        raise ImageGenerationError("series_plan_expired", 409) from None
    if not view.row.selected or not set(view.row.selected) <= set(passed):
        raise ImageGenerationError("series_blocked", 409)
    return {
        "id": view.row.id,
        "alias": view.row.alias,
        "state": "queued",
        "attempts": 0,
        "error": None,
        "signature": signature,
        "identity": view.identity(),
        "batch_id": view.batch_id,
        "pins": {key: {"version_id": pin.version_id, "layer_id": pin.layer_id, "role": pin.role, "digest": pin.signature} for key, pin in view.pins.items()},
        "cells": {slot: view.cell(slot, signature) for slot in SIZES if slot in view.row.selected},
        "outputs": [],
    }


async def plan(db: AsyncSession, owner: Owner, work: str, key: str, command: CheckRow) -> dict[str, Any]:
    series = await series_drafts.get(db, owner, work, key)
    if command.revision != series.revision:
        raise layout_drafts.changed()
    row = next((r for r in Sheet.model_validate(series.content).rows if r.id == command.row_id), None)
    if not row:
        raise missing()
    view = await snapshot(db, owner, series, row)
    await db.commit()
    try:
        async with _capacity:
            result = await finish_owned_work(asyncio.to_thread(_proof, owner, view))
    except PixelError as exc:
        raise ImageGenerationError(str(exc), 409) from None
    except RuntimeAttachmentError:
        raise ImageGenerationError("source_unavailable", 409) from None
    current = await series_drafts.get(db, owner, work, key)
    if current.revision != command.revision or (await snapshot(db, owner, current, row)).identity() != view.identity():
        raise layout_drafts.changed()
    return result
