"""One explicitly approved, text-only background. Never auto-publish or retry a paid request."""

import asyncio
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageBatch, ImageLayoutDraft
from api.db.services import layout_delivery, seedream
from api.db.services import layout_drafts as drafts
from api.db.services.artwork_store import Owner, conflict, digest, now
from api.db.services.image_capabilities import image_capabilities
from api.db.services.image_generation_service import Gallery, _model
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from api.db.services.image_usage_service import _price
from api.media.layout_protocol import Approve, Background, Review
from api.media.model_use import hold_registration
from api.model_gateway import pricing
from core.llm import ImageGenerationModel


async def _quote(db: AsyncSession, owner: Owner, row: ImageLayoutDraft, body: Background) -> dict[str, Any]:
    if row.revision != body.revision:
        raise drafts.changed()
    if not row.content["output"] or row.candidate:
        raise ImageGenerationError("background_unavailable", 409)
    selected = [item["id"] for item in row.content["boards"] if item["selected"]]
    if not selected:
        raise ImageGenerationError("no_boards")
    config = await _model(db, owner.tenant_id, body.model_id)
    provider, model = config["llm_factory"], config["llm_name"]
    params: dict[str, Any] = {"size": "1024x1024", "output_format": "png"}
    if not image_capabilities(ImageGenerationModel.get(provider), model).layout_background:
        raise ImageGenerationError("background_unsupported")
    if provider == "OpenAI":
        params.update(quality="low", n=1)
    # Ark defaults to one image with group generation disabled. Never forward
    # arbitrary parameters, references, masks, decomposition or a caller's n.
    request = GenerationRequest(request_id="preflight", prompt=body.prompt, model_id=body.model_id, params=params)
    request.check_model(ImageGenerationModel[provider], model)
    price = await _price(db, owner.tenant_id, body.model_id, provider, model)
    usd = price.images.cost(0, 1, [1024 * 1024]) if price and price.images else None
    cny = None
    if provider == "VolcEngine":
        table = await asyncio.to_thread(pricing.default_table)
        estimate = seedream.quote(table, model=model, operation="generate", inputs=0, outputs=1, billed=1, sizes=["1024x1024"])
        if estimate:
            cny = estimate.output_fen / 100
    summary = {
        "model_id": body.model_id,
        "model_name": model,
        "provider": provider,
        "params": params,
        "revision": row.revision,
        "board_ids": selected,
        "provider_calls": 1,
        "sent_images": 0,
        "billable_image_limit": 1,
        "estimated_cost_usd": float(usd) if usd is not None else None,
        "estimated_cost_cny": cny,
        "quote_kind": "per_image" if usd is not None or cny is not None else "metered" if price else "unknown",
    }
    identity = digest([owner.keys(), row.id, row.content, request.fingerprint, summary, repr(price), config.get("api_base") or config.get("base_url")])
    return {**summary, "plan_digest": identity}


async def plan(db: AsyncSession, owner: Owner, work: str, draft_id: str, body: Background) -> dict[str, Any]:
    owner.require("background")
    # A browser can skip the preview. Verify every selected board before
    # issuing a ticket, without holding a write lock during pixel work.
    draft = await drafts.get(db, owner, work, draft_id)
    if draft.revision != body.revision:
        raise drafts.changed()
    if not draft.content["output"] or draft.candidate:
        raise ImageGenerationError("background_unavailable", 409)
    if not any(board["selected"] for board in draft.content["boards"]):
        raise ImageGenerationError("no_boards")
    proof = await layout_delivery.plan(db, owner, work, draft_id, Review(revision=body.revision))
    if not proof["can_publish"]:
        raise ImageGenerationError("invalid_geometry")
    await db.commit()
    # Warm any local price data outside the owner lock.
    await asyncio.to_thread(pricing.default_table)
    row = await drafts.get(db, owner, work, draft_id, lock=True)
    quote = await _quote(db, owner, row, body)
    row.offer = {"plan_id": uuid4().hex, "plan_digest": quote["plan_digest"], "expires_at": (now() + timedelta(minutes=5)).isoformat()}
    await db.commit()
    return {**quote, **row.offer}


async def approve(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: Approve) -> tuple[ImageBatch, bool]:
    owner.require("background")
    gallery = Gallery(owner.tenant_id, owner.owner_id)
    fingerprint = digest(["background", work, draft_id, command.model_dump()])
    if replay := await owner.replay(db, command.request_id, fingerprint):
        return await gallery.get(db, replay.result["batch_id"]), False
    row = await drafts.get(db, owner, work, draft_id, lock=True)
    if command.revision != row.revision:
        raise drafts.changed()
    if row.offer.get("plan_id") != command.plan_id or datetime.fromisoformat(row.offer["expires_at"]) <= now():
        raise ImageGenerationError("plan_expired", 409)
    if not await hold_registration(db, command.model_id):
        raise ImageGenerationError("model_unavailable", 404)
    current = await _quote(db, owner, row, command)
    if current["plan_digest"] != command.plan_digest or command.plan_digest != row.offer["plan_digest"]:
        raise ImageGenerationError("plan_changed", 409)
    if current["quote_kind"] != "per_image" and not command.confirm_unpriced:
        raise ImageGenerationError("unpriced_confirmation", 409)
    request = GenerationRequest(request_id=command.request_id, model_id=command.model_id, prompt=command.prompt, params=current["params"])
    batch, created = await gallery.reserve(db, request, commit=False)
    if not created or (batch.model_name, batch.provider) != (current["model_name"], current["provider"]):
        raise conflict()
    row.offer = {}
    row.candidate = {"id": uuid4().hex, "batch_id": batch.id, "revision": row.revision, "accepted": False}
    row.updated_at = now()
    owner.command(db, work, command.request_id, fingerprint, "background", batch_id=batch.id, parent=row.base_version_id, result={"batch_id": batch.id, "draft_id": row.id, "revision": row.revision})
    await db.commit()
    return batch, True
