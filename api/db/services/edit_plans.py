"""Short-lived preflight for a bounded set of *independent* edits. No model call here."""

import asyncio
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import ImageEditDraft, ImageEditItem
from api.db.services import edit_drafts as drafts
from api.db.services import seedream
from api.db.services.artwork_renders import _load
from api.db.services.artwork_store import Owner, digest, now
from api.db.services.file_service import RuntimeAttachmentError
from api.db.services.image_capabilities import image_capabilities
from api.db.services.image_generation_service import _model
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from api.db.services.image_usage_service import _price
from api.db.services.layout_drafts import changed
from api.media.artwork_pixels import PixelError
from api.media.edit_pixels import instructions, overlap, prepare, proof
from api.media.edit_protocol import ApproveEdits, EditState, EditTask, PlanEdits
from api.media.model_use import hold_registration
from api.model_gateway import pricing
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work
from common.image_providers import InputImage
from core.llm import ImageGenerationModel

_capacity = LoopLocalSemaphore(2)


def _inspect(owner: Owner, task: EditTask, file_id: str, provider: str) -> tuple[dict[str, Any], str]:
    try:
        instructions(task)
        data, mime = _load(owner, file_id)
        parts = prepare(task, provider, InputImage(data, mime))
        return {"file_id": file_id, "size": list(parts.size), "target": list(parts.target), "selected_pixels": parts.selected_pixels, "source_digest": parts.source_digest}, proof(parts)
    except PixelError as exc:
        raise ImageGenerationError(str(exc)) from None
    except RuntimeAttachmentError:
        raise ImageGenerationError("source_unavailable", 404) from None


async def _selected(db: AsyncSession, owner: Owner, row: ImageEditDraft, command: PlanEdits) -> tuple[str, list[EditTask], dict[str, str], list[str]]:
    if row.revision != command.revision:
        raise changed()
    state = EditState.model_validate(row.content)
    if not state.model_id:
        raise ImageGenerationError("model_unavailable", 404)
    by_id = {t.id: t for t in state.tasks}
    prior = await drafts.latest(db, owner, row)
    tasks = []
    unknown = []
    for target in command.targets:
        task = by_id.get(target.task_id)
        current = prior.get(target.task_id)
        if not task or (current.id if current else None) != target.previous_id:
            raise changed()
        if current:
            if current.state in (*drafts.OPEN, "accepted"):
                raise ImageGenerationError("edit_complete", 409)
            if current.state == "unknown":
                unknown.append(task.id)
        tasks.append(task)
    return state.model_id, tasks, await drafts.files(db, owner, row.artwork_id, state), unknown


async def _model_info(db: AsyncSession, owner: Owner, model_id: str, tasks: list[EditTask]) -> dict[str, Any]:
    config = await _model(db, owner.tenant_id, model_id)
    provider, name = config["llm_factory"], config["llm_name"]
    modes = image_capabilities(ImageGenerationModel[provider], name).edit_modes
    if any(t.method() not in modes for t in tasks):
        raise ImageGenerationError("edit_unsupported")
    return config


def request(task: EditTask, model_id: str, source: dict[str, Any], provider: str, key: str) -> GenerationRequest:
    width, height = source["target"]
    params: dict[str, Any] = {"size": f"{width}x{height}", "output_format": "png"}
    if provider == "OpenAI":
        params.update(quality="low", n=1)
    return GenerationRequest(request_id=key, prompt=instructions(task), model_id=model_id, image_ids=[source["file_id"]], params=params)


async def price_for(db: AsyncSession, owner: Owner, model_id: str, config: dict[str, Any], task: EditTask, source: dict[str, Any]) -> dict[str, Any]:
    provider, name = config["llm_factory"], config["llm_name"]
    action = request(task, model_id, source, provider, "preflight")
    action.check_model(ImageGenerationModel[provider], name)
    price = await _price(db, owner.tenant_id, model_id, provider, name)
    width, height = source["target"]
    usd = price.images.cost(1, 1, [width * height]) if price and price.images else None
    cny = None
    if provider == "VolcEngine":
        table = await asyncio.to_thread(pricing.default_table)
        estimate = seedream.quote(table, model=name, operation="edit", inputs=1, outputs=1, billed=1, sizes=[action.params["size"]])
        if estimate:
            cny = (estimate.input_fen + estimate.output_fen) / 100
    return {
        "model_id": model_id,
        "model_name": name,
        "provider": provider,
        "endpoint_digest": digest(config.get("api_base") or config.get("base_url")),
        "price_digest": digest(repr(price)),
        "params": action.params,
        "estimated_cost_usd": float(usd) if usd is not None else None,
        "estimated_cost_cny": cny,
        "quote_kind": "per_image" if usd is not None or cny is not None else "metered" if price else "unknown",
    }


async def _quote(db: AsyncSession, owner: Owner, row: ImageEditDraft, command: PlanEdits, sources: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    model_id, tasks, files, unknown = await _selected(db, owner, row, command)
    if not await hold_registration(db, model_id):
        raise ImageGenerationError("model_unavailable", 404)
    config = await _model_info(db, owner, model_id, tasks)
    snapshots = []
    items = []
    for task in tasks:
        source = sources.get(task.id)
        if not source or source["file_id"] != files[task.version_id]:
            raise changed()
        price = await price_for(db, owner, model_id, config, task, source)
        snapshots.append({**price, "source": source, "task": task.model_dump()})
        items.append(
            {
                "task_id": task.id,
                "version_id": task.version_id,
                "method": task.method(),
                "mark_count": len(task.marks),
                "size": source["size"],
                "target": source["target"],
                "selected_pixels": source["selected_pixels"],
                "feather_px": task.feather_px,
                "overlap": overlap(task),
                "unknown_retry": task.id in unknown,
                **{key: price[key] for key in ("estimated_cost_usd", "estimated_cost_cny", "quote_kind", "params")},
            }
        )
    count = len(tasks)
    summary = {
        "revision": row.revision,
        "provider": config["llm_factory"],
        "model_name": config["llm_name"],
        "model_id": model_id,
        "provider_calls": count,
        "sent_images": count,
        "billable_image_limit": count,
        "items": items,
    }
    frozen = digest([owner.keys(), row.artwork_id, row.id, [v.model_dump() for v in command.targets], summary, snapshots])
    return {**summary, "plan_digest": frozen}, snapshots


async def plan(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: PlanEdits) -> dict[str, Any]:
    row = await drafts.get(db, owner, work, draft_id)
    model, tasks, files, _ = await _selected(db, owner, row, command)
    config = await _model_info(db, owner, model, tasks)
    await db.commit()
    await asyncio.to_thread(pricing.default_table)
    sources = {}
    previews = {}
    async with _capacity:
        for task in tasks:
            source, review = await finish_owned_work(asyncio.to_thread(_inspect, owner, task, files[task.version_id], config["llm_factory"]))
            sources[task.id] = source
            previews[task.id] = review
    row = await drafts.get(db, owner, work, draft_id, lock=True)
    summary, _ = await _quote(db, owner, row, command, sources)
    if summary["provider"] != config["llm_factory"]:
        raise changed()
    ticket = {"plan_id": uuid4().hex, "expires_at": (now() + timedelta(minutes=5)).isoformat()}
    row.offer = {**ticket, "plan_digest": summary["plan_digest"], "sources": sources}
    await db.commit()
    for item in summary["items"]:
        item["preview"] = previews[item["task_id"]]
    return {**summary, **ticket}


async def approve(db: AsyncSession, owner: Owner, work: str, draft_id: str, command: ApproveEdits) -> tuple[dict[str, Any], bool]:
    owner.require("edits")
    fingerprint = digest(["edit_run", work, draft_id, command.model_dump()])
    if replay := await owner.replay(db, command.request_id, fingerprint):
        await drafts.get(db, owner, work, draft_id)
        return replay.result, False
    row = await drafts.get(db, owner, work, draft_id, lock=True)
    offer = row.offer
    if offer.get("plan_id") != command.plan_id or datetime.fromisoformat(offer["expires_at"]) <= now():
        raise ImageGenerationError("plan_expired", 409)
    quote, snapshots = await _quote(db, owner, row, command, offer["sources"])
    if offer["plan_digest"] != quote["plan_digest"] or command.plan_digest != quote["plan_digest"] or command.max_calls != len(snapshots):
        raise ImageGenerationError("plan_changed", 409)
    for item in quote["items"]:
        if item["quote_kind"] != "per_image" and not command.confirm_unpriced:
            raise ImageGenerationError("unpriced_confirmation", 409)
        if item["overlap"] and not command.confirm_overlap:
            raise ImageGenerationError("overlap_confirmation", 409)
        if item["unknown_retry"] and not command.confirm_unknown:
            raise ImageGenerationError("unknown_confirmation", 409)
    if await db.scalar(select(ImageEditItem.id).where(owner.scope(ImageEditItem), ImageEditItem.state.in_(drafts.ACTIVE))):
        raise ImageGenerationError("edit_run_active", 409)
    timestamp = now()
    run = owner.command(db, work, command.request_id, fingerprint, "edit_run", parent=row.base_version_id)
    await db.flush()
    items = []
    for position, snapshot in enumerate(snapshots):
        task = snapshot["task"]
        job = ImageEditItem(
            id=uuid4().hex,
            **owner.keys(),
            draft_id=draft_id,
            run_id=run.id,
            task_id=task["id"],
            version_id=task["version_id"],
            revision=row.revision,
            position=position,
            state="waiting",
            snapshot=snapshot,
            created_at=timestamp,
            updated_at=timestamp,
        )
        db.add(job)
        items.append({"id": job.id, "task_id": job.task_id})
    run.result = {"run_id": run.id, "draft_id": row.id, "revision": row.revision, "items": items}
    row.offer = {}
    row.updated_at = timestamp
    await db.commit()
    return run.result, True
