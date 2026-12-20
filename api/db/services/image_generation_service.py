"""Private image history. Claim work once and never replay ambiguous paid operations."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
from openai import APIConnectionError, APIStatusError
from sqlalchemy import Select, case, func, literal, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Conversation, Dialog, ImageArtworkCommand, ImageBatch, ImageEditItem, ImageLayoutDraft, ImageLayoutTemplate, PlatformImageUsage, async_db_connection
from api.db.services.artwork_links import attach_links, lock_link, publish_link, repair_link, reserve_link
from api.db.services.artwork_renders import thumbnails
from api.db.services.artwork_store import Owner, conflict, digest, enabled
from api.db.services.artwork_suggestions import collect as collect_text_suggestions
from api.db.services.file_service import FileService, RuntimeAttachmentError
from api.db.services.image_assets import input_images, selection, store_runtime_image
from api.db.services.image_capabilities import image_capabilities
from api.db.services.image_output import output_hints
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from api.db.services.image_usage_service import ImageUsageContext, record_image_usage
from api.db.services.llm_service import LLMBundle, llm_bundle_scope
from api.db.services.model_provider_service import resolve_config
from api.db.services.runtime_attachment_service import GENERATED_FILES, RuntimeAttachmentService
from api.db.services.tenant_llm_service import PreparedTenantLLM
from api.media import edit_pixels
from api.media.artwork_pixels import PixelError
from api.media.model_use import ACTIVE_IMAGE_STATES, IMAGE_WINDOW, active_image_batch, hold_registration
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work
from common.constants import StatusEnum
from common.image_providers import MODELS, ImageJobFailed, ImageProviderError, ImageQuotaError, fetch_flux, flux_operation_id, flux_polling_url, submit_flux
from core.llm import ImageGenerationModel
from core.llm.image_generation import ImageRefusedError, ImageRequestError, ImageResult

_FLUX_LEASE = timedelta(minutes=3)
_CAPACITY = LoopLocalSemaphore(4)
_log = logging.getLogger(__name__)


class Gallery(Owner):
    async def detail(self, db: AsyncSession, batch: ImageBatch) -> dict[str, Any]:
        item = view(batch)
        await attach_links(db, self, [item])
        return item

    def query(self) -> Select[tuple[ImageBatch]]:
        return select(ImageBatch).where(ImageBatch.tenant_id == self.tenant_id, ImageBatch.owner_id == self.owner_id)

    async def get(self, db: AsyncSession, batch_id: str, *, lock: bool = False) -> ImageBatch:
        stmt = self.query().where(ImageBatch.id == batch_id, ImageBatch.state != "removed")
        batch = await db.scalar(stmt.with_for_update() if lock else stmt)
        if batch is None:
            raise ImageGenerationError("image_not_found", 404)
        return batch

    async def history(self, db: AsyncSession, limit: int, cursor: str | None) -> dict[str, Any]:
        stmt = self.query().where(ImageBatch.state != "removed")
        if cursor:
            # Keep pagination stable even if the caller removed the cursor row.
            pivot = await db.scalar(self.query().where(ImageBatch.id == cursor))
            if pivot is None:
                raise ImageGenerationError("invalid_cursor")
            stmt = stmt.where(tuple_(ImageBatch.created_at, ImageBatch.id) < tuple_(literal(pivot.created_at), literal(pivot.id)))
        rows = list(await db.scalars(stmt.order_by(ImageBatch.created_at.desc(), ImageBatch.id.desc()).limit(limit + 1)))
        items = [view(row) for row in rows[:limit]]
        await attach_links(db, self, items)
        return {"items": items, "next_cursor": rows[limit - 1].id if len(rows) > limit else None}

    async def save(self, db: AsyncSession, batch_id: str) -> ImageBatch:
        """Give the gallery its own reference, independent of chat deletion."""
        await RuntimeAttachmentService.lock_owner(db, self.owner_id)
        batch = await self.get(db, batch_id, lock=True)
        if batch.state != "succeeded":
            raise ImageGenerationError("image_not_ready", 409)
        batch.saved = True
        await db.commit()
        return batch

    async def remove(self, db: AsyncSession, batch_id: str) -> None:
        await RuntimeAttachmentService.lock_owner(db, self.owner_id)
        batch = await self.get(db, batch_id, lock=True)
        if _state(batch) in ACTIVE_IMAGE_STATES:
            raise ImageGenerationError("generation_in_progress", 409)
        if batch.state == "succeeded":
            bound = select(ImageLayoutTemplate.id).where(self.scope(ImageLayoutTemplate), ImageLayoutTemplate.background_batch_id == batch_id)
            applied = select(ImageLayoutDraft.id).where(
                self.scope(ImageLayoutDraft),
                ImageLayoutDraft.content["template"].astext.is_not(None),
                ImageLayoutDraft.candidate["batch_id"].astext == batch_id,
                ImageLayoutDraft.candidate["accepted"].as_boolean().is_(True),
            )
            if await db.scalar(select(bound.exists() | applied.exists())):
                raise ImageGenerationError("template_in_use", 409)
            commands = await db.scalars(self.rows(ImageArtworkCommand).where(ImageArtworkCommand.batch_id == batch_id).with_for_update())
            for command in commands:
                if command.state == "pending":
                    raise ImageGenerationError("artwork_busy", 409)
                if "suggestions" in command.result:
                    command.result = {k: v for k, v in command.result.items() if k != "suggestions"}
        item = await db.scalar(self.rows(ImageEditItem).where(ImageEditItem.batch_id == batch.id).with_for_update())
        if item and item.state in {"waiting", "running"}:
            raise ImageGenerationError("generation_in_progress", 409)
        if item and item.state == "ready":
            item.state = "removed"
            item.updated_at = datetime.now(UTC)
        ids = RuntimeAttachmentService.retire_batch(batch)
        await db.flush()
        await RuntimeAttachmentService.remove_unreferenced(db, self.owner_id, ids)
        await db.commit()

    async def reserve(self, db: AsyncSession, request: GenerationRequest, *, commit: bool = True) -> tuple[ImageBatch, bool]:
        """Serialize only reservation and deletion in one upload namespace, never generation."""
        await RuntimeAttachmentService.lock_owner(db, self.owner_id)
        existing = await db.scalar(self.query().where(ImageBatch.request_id == request.request_id))
        if existing:
            if existing.state == "removed" or existing.fingerprint != request.fingerprint:
                raise ImageGenerationError("request_id_conflict", 409)
            if request.artwork_context and await db.scalar(select(ImageArtworkCommand.state).where(self.scope(ImageArtworkCommand), ImageArtworkCommand.request_id == request.request_id)) == "removed":
                raise conflict()
            if commit:
                await db.commit()
            return existing, False
        if await db.scalar(select(ImageArtworkCommand.id).where(self.scope(ImageArtworkCommand), ImageArtworkCommand.request_id == request.request_id)):
            raise conflict()
        if request.artwork_context:
            self.require("write")
        now = datetime.now(UTC)
        active = self.query().where(active_image_batch(now))
        if (await db.execute(select(func.count()).select_from(active.subquery()))).scalar_one() >= 3:
            raise ImageGenerationError("image_queue_full", 429)
        if request.chat_id:
            session = await _conversation(db, self.owner_id, request.chat_id, request.session_id)
            if session is None:
                raise ImageGenerationError("session_not_found", 404)
            if _has_turn(session, request.request_id):
                raise ImageGenerationError("request_id_conflict", 409)
        if not await hold_registration(db, request.model_id):
            raise ImageGenerationError("model_unavailable", 404)
        config = await _model(db, self.tenant_id, request.model_id)
        driver = ImageGenerationModel[config["llm_factory"]]
        request.check_model(driver, config["llm_name"])
        # Confirm ownership before registering references. Deletion takes the same
        # lock. Image bodies are read outside this short transaction by the worker.
        refs = [*request.image_ids, *([request.mask_file_id] if request.mask_file_id else [])]
        if refs:
            try:
                descriptors = await FileService.resolve_runtime_uploads(self.owner_id, refs)
                for file in descriptors:
                    origin = file.get("origin") or {}
                    if origin.get("artwork_tenant_id", self.tenant_id) != self.tenant_id or origin.get("artwork_purpose") in {"thumbnail", "video_frame", "layout_source"}:
                        raise ImageGenerationError("invalid_reference")
                    if "artwork_tenant_id" in origin and not await RuntimeAttachmentService.can_read_render(db, self.tenant_id, self.owner_id, file["id"], origin.get("artwork_purpose", "")):
                        raise ImageGenerationError("invalid_reference")
            except RuntimeAttachmentError:
                raise ImageGenerationError("invalid_reference") from None
        batch = ImageBatch(
            id=uuid4().hex,
            tenant_id=self.tenant_id,
            owner_id=self.owner_id,
            request_id=request.request_id,
            fingerprint=request.fingerprint,
            created_at=now,
            state="queued",
            next_poll_at=now + timedelta(seconds=5) if config["llm_factory"] == "BFL" else None,
            saved=request.session_id is None,
            source=request.source,
            chat_id=request.chat_id,
            session_id=request.session_id,
            model_id=request.model_id,
            model_name=config["llm_name"],
            provider=config["llm_factory"],
            prompt=request.prompt,
            params=request.params,
            input_ids=request.image_ids,
            mask_file_id=request.mask_file_id,
            images=[],
        )
        await reserve_link(db, self, request, batch)
        db.add(batch)
        if commit:
            await db.commit()
        else:
            await db.flush()
        return batch, True


def _state(row: ImageBatch) -> str:
    if row.state in ACTIVE_IMAGE_STATES and row.created_at < datetime.now(UTC) - IMAGE_WINDOW:
        return "unknown"
    return row.state


def view(row: ImageBatch) -> dict[str, Any]:
    state = _state(row)
    return {
        "id": row.id,
        "request_id": row.request_id,
        "state": state,
        "saved": row.saved,
        "source": row.source,
        "error_code": "outcome_unknown" if state == "unknown" else row.error_code,
        "created_at": row.created_at.isoformat(),
        "prompt": row.prompt,
        "params": row.params,
        "model_id": row.model_id,
        "model_name": row.model_name,
        "provider": row.provider,
        "chat_id": row.chat_id,
        "session_id": row.session_id,
        "image_ids": row.input_ids,
        "mask_file_id": row.mask_file_id,
        "images": row.images,
    }


async def _model(db: AsyncSession, tenant_id: str, model_id: str) -> dict[str, Any]:
    try:
        config = await resolve_config(db, tenant_id, model_id, "image_generation")
    except (LookupError, ValueError):
        raise ImageGenerationError("model_unavailable", 404) from None
    if config["llm_factory"] not in ImageGenerationModel:
        raise ImageGenerationError("model_unavailable", 404)
    config["api_key"] = config.get("api_key_payload", config["api_key"])
    return config


async def _conversation(db: AsyncSession, owner_id: str, chat_id: str, session_id: str | None) -> Conversation | None:
    return await db.scalar(
        select(Conversation)
        .join(Dialog, Dialog.id == Conversation.dialog_id)
        .where(
            Dialog.tenant_id == owner_id,
            Dialog.status == StatusEnum.VALID.value,
            Conversation.dialog_id == chat_id,
            Conversation.id == session_id,
            Conversation.user_id == owner_id,
        )
        .with_for_update(of=Conversation)
    )


def _has_turn(session: Conversation, turn_id: str) -> bool:
    if session.message is not None and not isinstance(session.message, list):
        raise ImageGenerationError("session_unavailable", 409)
    return any(isinstance(message, dict) and message.get("id") == turn_id for message in session.message or [])


async def _claim(batch_id: str) -> tuple[ImageBatch, PreparedTenantLLM] | None:
    async with async_db_connection() as db:
        batch = await db.scalar(
            update(ImageBatch)
            .where(ImageBatch.id == batch_id, ImageBatch.state == "queued", ImageBatch.created_at >= datetime.now(UTC) - IMAGE_WINDOW)
            .values(state="running", next_poll_at=case((ImageBatch.provider == "BFL", func.now() + _FLUX_LEASE)))
            .returning(ImageBatch)
        )
        if batch is None:
            return None
        config = await _model(db, batch.tenant_id, batch.model_id)
        if (config["llm_name"], config["llm_factory"]) != (batch.model_name, batch.provider):
            raise ImageGenerationError("model_unavailable")
        await db.commit()
        return batch, PreparedTenantLLM(batch.tenant_id, config, None)


async def _generate(batch: ImageBatch, model: PreparedTenantLLM, edit: edit_pixels.EditInput | None = None) -> ImageResult | None:
    params = dict(batch.params)
    inputs = await input_images(batch.owner_id, batch.input_ids)
    if inputs:
        caps = image_capabilities(ImageGenerationModel[batch.provider], batch.model_name)
        if caps.reference_limits and not await asyncio.to_thread(caps.accepts_inputs, params, inputs):
            raise ImageGenerationError("invalid_reference")
    parts = None
    if edit:
        config = model.model_config
        if len(inputs) != 1 or batch.mask_file_id or not enabled(batch.tenant_id, "edits") or digest(config.get("api_base") or config.get("base_url")) != edit.endpoint_digest:
            raise ImageGenerationError("plan_changed")
        parts = await finish_owned_work(asyncio.to_thread(edit_pixels.prepare, edit.task, batch.provider, inputs[0]))
        if (parts.source_digest, parts.target) != (edit.source_digest, edit.target):
            raise ImageGenerationError("plan_changed")
        inputs = [parts.base]
        params.update(parts.params())
    if batch.mask_file_id:
        try:
            params["mask"] = await selection(batch.owner_id, inputs, batch.mask_file_id, ImageGenerationModel[batch.provider].MASK_ENCODING)
        except RuntimeAttachmentError:
            raise ImageGenerationError("invalid_mask") from None
    if batch.provider == "BFL":
        if batch.model_name != MODELS["BFL"]:
            raise ImageGenerationError("model_unavailable")
        config = model.model_config
        async with asyncio.timeout(90), _flux_client() as client:
            poll = await submit_flux(client, config["api_key"], config.get("api_base"), batch.prompt, inputs, **params)
            await finish_owned_work(_schedule_flux(batch, flux_operation_id(poll), 0))
        return None
    context = _usage_context(batch)
    async with llm_bundle_scope():
        bundle = await finish_owned_work(asyncio.to_thread(LLMBundle.from_prepared, model, max_retries=0))
        result = await bundle.async_generate_image(batch.prompt, inputs, usage_context=context, **params)
        return await finish_owned_work(asyncio.to_thread(edit_pixels.finish, parts, result)) if parts else result


async def _failed(batch_id: str, error_code: str, lease: datetime | None = None, *, queued: bool = False) -> None:
    async with async_db_connection() as db:
        # If acknowledging the submission failed, an accepted operation may still
        # have committed. The submission path must never erase its recovery data.
        guard = ImageBatch.state == "queued" if queued else (ImageBatch.state == "running") & (ImageBatch.next_poll_at == lease)
        batch = await db.scalar(
            update(ImageBatch)
            .where(ImageBatch.id == batch_id, guard)
            .values(state="unknown" if error_code == "outcome_unknown" else "failed", error_code=error_code, upstream_id=None, next_poll_at=None)
            .returning(ImageBatch)
        )
        await db.commit()
    if batch is not None:
        await repair_link(batch.tenant_id, batch.owner_id, batch.id)
    if not queued and batch is not None and batch.provider == "BFL" and error_code not in ("invalid_mask", "invalid_reference", "model_unavailable", "delivery_failed"):
        await _record_flux(batch, {"refused": "refused", "outcome_unknown": "unknown"}.get(error_code, "failed"))


def _append_turn(session: Conversation, batch: ImageBatch, images: list[dict[str, Any]]) -> None:
    turn = batch.request_id
    content = "\n\n".join(f"![{item['name']}]({item['url']})" for item in images)
    # Keep private gallery layout metadata outside the chat file contract.
    generated = [{**{key: item[key] for key in ("id", "name", "url", "mime_type", "size")}, "created_by": batch.owner_id} for item in images]
    session.message = [
        *(session.message or []),
        {"role": "user", "id": turn, "content": batch.prompt},
        {"role": "assistant", "id": turn, "content": content, GENERATED_FILES: generated},
    ]
    session.reference = [*(session.reference or []), {"chunks": [], "doc_aggs": []}]


async def _publish(batch: ImageBatch, images: list[dict[str, Any]], suggestions: dict[str, str] | None = None) -> bool:
    async with async_db_connection() as db:
        await RuntimeAttachmentService.lock_owner(db, batch.owner_id)
        owner = Owner(batch.tenant_id, batch.owner_id)
        locked = await lock_link(db, owner, batch.id)
        current = await db.scalar(select(ImageBatch).where(ImageBatch.id == batch.id, ImageBatch.state == "running").with_for_update())
        if current is None or current.next_poll_at != batch.next_poll_at:
            return False
        current.next_poll_at = current.upstream_id = None
        if current.chat_id:
            session = await _conversation(db, current.owner_id, current.chat_id, current.session_id)
            if session is None or _has_turn(session, current.request_id):
                current.state, current.error_code = "failed", "session_unavailable"
                await db.commit()
                return False
            _append_turn(session, current, images)
        current.state, current.images = "succeeded", images
        if suggestions and locked and locked[0].operation == "split":
            locked[0].result = {"suggestions": suggestions}
        await publish_link(db, owner, current, locked)
        await db.commit()
        if locked:
            await db.refresh(locked[0], ["result"])
            ids = locked[0].result.get("version_ids", [])
        else:
            ids = []
    if ids:
        try:
            await thumbnails(owner, ids)
        except Exception as exc:
            _log.warning("Deferred artwork thumbnails error=%s", type(exc).__name__)
    return True


async def _save(batch: ImageBatch, result: ImageResult, *, edit_candidate: bool = False) -> None:
    if not result.images:
        raise ImageGenerationError("empty_result")
    images: list[dict[str, Any]] = []
    keep = False
    try:
        hints = await asyncio.to_thread(output_hints, result.images, ark_layers=batch.provider == "VolcEngine" and batch.params.get("layer_decomposition") is True)
        origin = {"artwork_tenant_id": batch.tenant_id, "artwork_purpose": "edit_candidate", "artwork_batch_id": batch.id} if edit_candidate else None
        for index, item in enumerate(result.images, 1):
            images.append(await asyncio.to_thread(store_runtime_image, batch.owner_id, item.data, item.mime_type, f"image-{index}", origin))
            images[-1].update(hints[index - 1])
        try:
            suggestions = collect_text_suggestions(batch, images, result.images)
            keep = await _publish(batch, images, suggestions) if suggestions else await _publish(batch, images)
        except Exception:
            # A lost commit acknowledgement cannot justify deleting referenced images.
            keep = True
            async with async_db_connection() as db:
                keep = (await db.scalar(select(ImageBatch.images).where(ImageBatch.id == batch.id, ImageBatch.state == "succeeded"))) == images
            raise
    finally:
        if not keep and images:
            await asyncio.to_thread(FileService.remove_runtime_uploads, batch.owner_id, [item["id"] for item in images])


async def run_reserved(batch_id: str, *, edit: edit_pixels.EditInput | None = None) -> None:
    """An in-process worker with its own short transactions and a durable, single-use claim."""
    batch = None
    try:
        async with _CAPACITY:
            claimed = await _claim(batch_id)
            if claimed is None:
                return
            batch, model = claimed
            result = await _generate(batch, model, edit) if edit else await _generate(batch, model)
            if result is not None:
                await finish_owned_work(_save(batch, result, edit_candidate=True) if edit else _save(batch, result))
            return
    except asyncio.CancelledError:
        if batch is not None:
            await finish_owned_work(_failed(batch_id, "outcome_unknown", batch.next_poll_at))
        raise
    except ImageGenerationError as exc:
        code = exc.code
    except PixelError as exc:
        code = str(exc)
    except RuntimeAttachmentError:
        code = "invalid_reference"
    except ImageRefusedError:
        code = "refused"
    except ImageRequestError:
        code = "invalid_parameters"
    except ImageQuotaError:
        code = "provider_quota"
    except ImageProviderError as exc:
        code = "provider_error" if 400 <= exc.status_code < 500 and exc.status_code != 408 else "outcome_unknown"
    except APIStatusError as exc:
        code = "invalid_parameters" if exc.status_code in (400, 422) else "provider_error" if 400 <= exc.status_code < 500 and exc.status_code != 408 else "outcome_unknown"
    except (TimeoutError, APIConnectionError):
        code = "outcome_unknown"
    except Exception as exc:
        _log.error("Image job failed batch=%s error=%s", batch_id, type(exc).__name__)
        code = "outcome_unknown"
    await _failed(batch_id, code, batch.next_poll_at if batch is not None else None, queued=batch is None)


def _usage_context(batch: ImageBatch) -> ImageUsageContext:
    return ImageUsageContext(actor_id=batch.owner_id, source="chat" if batch.source == "chat" else "studio", run_id=batch.id)


def _flux_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=60, follow_redirects=False)


async def _schedule_flux(batch: ImageBatch, operation_id: str, delay: int) -> None:
    """Fence updates with the lease returned by the claim, including the first submission."""
    async with async_db_connection() as db:
        await db.execute(
            update(ImageBatch)
            .where(ImageBatch.id == batch.id, ImageBatch.state == "running", ImageBatch.next_poll_at == batch.next_poll_at)
            .values(upstream_id=operation_id, next_poll_at=func.now() + timedelta(seconds=delay))
        )
        await db.commit()


async def _record_flux(batch: ImageBatch, outcome: str, settled_usage: dict[str, Any] | None = None) -> None:
    # The billing attempt is the original POST. Repeated downloads and lease handoffs
    # all insert the same primary key with ON CONFLICT DO NOTHING.
    await record_image_usage(
        attempt_id=batch.id,
        tenant_id=batch.tenant_id,
        model_id=batch.model_id,
        model_name=batch.model_name,
        provider=batch.provider,
        context=_usage_context(batch),
        started_at=batch.created_at,
        duration_ms=max(0, int((datetime.now(UTC) - batch.created_at).total_seconds() * 1000)),
        operation="mask" if batch.mask_file_id else "edit" if batch.input_ids else "generate",
        input_images=len(batch.input_ids),
        outcome=outcome,
        result=None,
        settled_usage=settled_usage,
    )


async def _lease_flux(batch_id: str) -> ImageBatch | None:
    # A due timestamp advances strictly on every claim. A late worker cannot
    # publish or schedule into a newer worker's lease, even across processes.
    async with async_db_connection() as db:
        batch = await db.scalar(
            update(ImageBatch)
            .where(ImageBatch.id == batch_id, ImageBatch.provider == "BFL", ImageBatch.state == "running", ImageBatch.next_poll_at <= func.now())
            .values(next_poll_at=func.now() + _FLUX_LEASE)
            .returning(ImageBatch)
        )
        await db.commit()
        return batch


async def _poll_flux(batch_id: str) -> None:
    async with _CAPACITY:
        batch = await _lease_flux(batch_id)
        if batch is None:
            return
        if not batch.upstream_id or _state(batch) == "unknown":
            # An interrupted POST may already have been accepted. Never resubmit it.
            # A known settlement with no local file is a delivery failure instead.
            async with async_db_connection() as db:
                outcome = await db.scalar(
                    select(PlatformImageUsage.outcome).where(PlatformImageUsage.id == batch.id, PlatformImageUsage.tenant_id == batch.tenant_id, PlatformImageUsage.provider == "BFL")
                )
            await _failed(batch.id, "delivery_failed" if outcome == "success" else "outcome_unknown", batch.next_poll_at)
            return
        try:
            async with async_db_connection() as db:
                config = await _model(db, batch.tenant_id, batch.model_id)
                if (config["llm_factory"], config["llm_name"]) != ("BFL", batch.model_name):
                    raise ImageGenerationError("model_unavailable")

            async def settle(usage: dict[str, Any]) -> None:
                await finish_owned_work(_record_flux(batch, "success", usage))

            async with asyncio.timeout(90), _flux_client() as client:
                result = await fetch_flux(client, config["api_key"], flux_polling_url(batch.upstream_id), on_flux_settled=settle)
            if result is None:
                await _schedule_flux(batch, batch.upstream_id, 2)
                return
            await finish_owned_work(_save(batch, result))
        except ImageJobFailed:
            await _failed(batch.id, "provider_error", batch.next_poll_at)
        except ImageRefusedError:
            await _failed(batch.id, "refused", batch.next_poll_at)
        except ImageGenerationError as exc:
            await _failed(batch.id, exc.code, batch.next_poll_at)
        except Exception as exc:
            # Fetching again obtains a fresh delivery URL. Never retry the paid POST.
            _log.warning("Image operation pending batch=%s error=%s", batch.id, type(exc).__name__)
            await _schedule_flux(batch, batch.upstream_id, 10)


async def poll_due_flux() -> None:
    """Recover unsent reservations and accepted operations. Claims arbitrate between API processes."""
    async with async_db_connection() as db:
        rows = (
            await db.execute(
                select(ImageBatch.id, ImageBatch.state, ImageBatch.created_at)
                .where(ImageBatch.provider == "BFL", ImageBatch.state.in_(ACTIVE_IMAGE_STATES), ImageBatch.next_poll_at <= func.now())
                .order_by(ImageBatch.next_poll_at, ImageBatch.id)
                .limit(4)
            )
        ).all()
    async with asyncio.TaskGroup() as group:
        for batch_id, state, created_at in rows:
            if state == "queued" and created_at < datetime.now(UTC) - IMAGE_WINDOW:
                group.create_task(_failed(batch_id, "outcome_unknown", queued=True))
            else:
                group.create_task(run_reserved(batch_id) if state == "queued" else _poll_flux(batch_id))


async def recover_flux() -> None:
    """Start in the API lifespan. Cancellation leaves leases recoverable on another instance."""
    while True:
        try:
            await poll_due_flux()
        except Exception as exc:
            _log.error("Image recovery unavailable error=%s", type(exc).__name__)
        await asyncio.sleep(1)
