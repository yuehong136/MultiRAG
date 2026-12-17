"""Private image history. Claim work once and never replay ambiguous paid operations."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from openai import APIConnectionError, APIStatusError
from sqlalchemy import Select, func, literal, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Conversation, Dialog, ImageBatch, async_db_connection
from api.db.services.file_service import FileService, RuntimeAttachmentError
from api.db.services.image_assets import input_images, selection, store_runtime_image
from api.db.services.image_request import GenerationRequest, ImageGenerationError
from api.db.services.image_usage_service import ImageUsageContext
from api.db.services.llm_service import LLMBundle, llm_bundle_scope
from api.db.services.model_provider_service import resolve_config
from api.db.services.runtime_attachment_service import GENERATED_FILES, RuntimeAttachmentService
from api.db.services.tenant_llm_service import PreparedTenantLLM
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work
from common.constants import StatusEnum
from core.llm import ImageGenerationModel
from core.llm.image_generation import ImageRefusedError, ImageRequestError, ImageResult

_ACTIVE = ("queued", "running")
# SDK timeouts and ordinary storage writes fit within this window. A server crash
# after dispatch is indistinguishable from an upstream that charged successfully.
_WINDOW = timedelta(minutes=30)
_CAPACITY = LoopLocalSemaphore(4)
_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Gallery:
    tenant_id: str
    owner_id: str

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
        return {"items": [view(row) for row in rows[:limit]], "next_cursor": rows[limit - 1].id if len(rows) > limit else None}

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
        if _state(batch) in _ACTIVE:
            raise ImageGenerationError("generation_in_progress", 409)
        ids = RuntimeAttachmentService.retire_batch(batch)
        await db.flush()
        await RuntimeAttachmentService.remove_unreferenced(db, self.owner_id, ids)
        await db.commit()

    async def reserve(self, db: AsyncSession, request: GenerationRequest) -> tuple[ImageBatch, bool]:
        """Serialize only reservation and deletion in one upload namespace, never generation."""
        await RuntimeAttachmentService.lock_owner(db, self.owner_id)
        existing = await db.scalar(self.query().where(ImageBatch.request_id == request.request_id))
        if existing:
            if existing.state == "removed" or existing.fingerprint != request.fingerprint:
                raise ImageGenerationError("request_id_conflict", 409)
            await db.commit()
            return existing, False
        now = datetime.now(UTC)
        active = self.query().where(ImageBatch.state.in_(_ACTIVE), ImageBatch.created_at >= now - _WINDOW)
        if (await db.execute(select(func.count()).select_from(active.subquery()))).scalar_one() >= 3:
            raise ImageGenerationError("image_queue_full", 429)
        if request.chat_id:
            session = await _conversation(db, self.owner_id, request.chat_id, request.session_id)
            if session is None:
                raise ImageGenerationError("session_not_found", 404)
            if _has_turn(session, request.request_id):
                raise ImageGenerationError("request_id_conflict", 409)
        config = await _model(db, self.tenant_id, request.model_id)
        driver = ImageGenerationModel[config["llm_factory"]]
        request.check_model(driver)
        # Confirm ownership before registering references. Deletion takes the same
        # lock. Image bodies are read outside this short transaction by the worker.
        refs = [*request.image_ids, *([request.mask_file_id] if request.mask_file_id else [])]
        if refs:
            try:
                await FileService.resolve_runtime_uploads(self.owner_id, refs)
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
        db.add(batch)
        await db.commit()
        return batch, True


def _state(row: ImageBatch) -> str:
    if row.state in _ACTIVE and row.created_at < datetime.now(UTC) - _WINDOW:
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
            update(ImageBatch).where(ImageBatch.id == batch_id, ImageBatch.state == "queued", ImageBatch.created_at >= datetime.now(UTC) - _WINDOW).values(state="running").returning(ImageBatch)
        )
        if batch is None:
            return None
        config = await _model(db, batch.tenant_id, batch.model_id)
        if (config["llm_name"], config["llm_factory"]) != (batch.model_name, batch.provider):
            raise ImageGenerationError("model_unavailable")
        await db.commit()
        return batch, PreparedTenantLLM(batch.tenant_id, config, None)


async def _generate(batch: ImageBatch, model: PreparedTenantLLM) -> ImageResult:
    params = dict(batch.params)
    inputs = await input_images(batch.owner_id, batch.input_ids)
    if batch.mask_file_id:
        try:
            params["mask"] = await selection(batch.owner_id, inputs, batch.mask_file_id, ImageGenerationModel[batch.provider].MASK_ENCODING)
        except RuntimeAttachmentError:
            raise ImageGenerationError("invalid_mask") from None
    context = ImageUsageContext(actor_id=batch.owner_id, source="chat" if batch.source == "chat" else "studio", run_id=batch.id)
    async with llm_bundle_scope():
        bundle = await finish_owned_work(asyncio.to_thread(LLMBundle.from_prepared, model, max_retries=0))
        return await bundle.async_generate_image(batch.prompt, inputs, usage_context=context, **params)


async def _failed(batch_id: str, error_code: str) -> None:
    async with async_db_connection() as db:
        values: dict[str, Any] = {"state": "unknown" if error_code == "outcome_unknown" else "failed", "error_code": error_code}
        await db.execute(update(ImageBatch).where(ImageBatch.id == batch_id, ImageBatch.state.in_(_ACTIVE)).values(**values))
        await db.commit()


def _append_turn(session: Conversation, batch: ImageBatch, images: list[dict[str, Any]]) -> None:
    turn = batch.request_id
    content = "\n\n".join(f"![{item['name']}]({item['url']})" for item in images)
    generated = [{**item, "created_by": batch.owner_id} for item in images]
    session.message = [
        *(session.message or []),
        {"role": "user", "id": turn, "content": batch.prompt},
        {"role": "assistant", "id": turn, "content": content, GENERATED_FILES: generated},
    ]
    session.reference = [*(session.reference or []), {"chunks": [], "doc_aggs": []}]


async def _publish(batch: ImageBatch, images: list[dict[str, Any]]) -> bool:
    async with async_db_connection() as db:
        await RuntimeAttachmentService.lock_owner(db, batch.owner_id)
        current = await db.scalar(select(ImageBatch).where(ImageBatch.id == batch.id, ImageBatch.state == "running").with_for_update())
        if current is None:
            return False
        if current.chat_id:
            session = await _conversation(db, current.owner_id, current.chat_id, current.session_id)
            if session is None or _has_turn(session, current.request_id):
                current.state, current.error_code = "failed", "session_unavailable"
                await db.commit()
                return False
            _append_turn(session, current, images)
        current.state, current.images = "succeeded", images
        await db.commit()
        return True


async def _save(batch: ImageBatch, result: ImageResult) -> None:
    if not result.images:
        raise ImageGenerationError("empty_result")
    images: list[dict[str, Any]] = []
    keep = False
    try:
        for index, item in enumerate(result.images, 1):
            images.append(await asyncio.to_thread(store_runtime_image, batch.owner_id, item.data, item.mime_type, f"image-{index}"))
        try:
            keep = await _publish(batch, images)
        except Exception:
            # A lost commit acknowledgement cannot justify deleting referenced images.
            keep = True
            async with async_db_connection() as db:
                keep = (await db.scalar(select(ImageBatch.state).where(ImageBatch.id == batch.id))) == "succeeded"
            raise
    finally:
        if not keep and images:
            await asyncio.to_thread(FileService.remove_runtime_uploads, batch.owner_id, [item["id"] for item in images])


async def run_reserved(batch_id: str) -> None:
    """An in-process worker with its own short transactions and a durable, single-use claim."""
    try:
        async with _CAPACITY:
            claimed = await _claim(batch_id)
            if claimed is None:
                return
            batch, model = claimed
            result = await _generate(batch, model)
            await finish_owned_work(_save(batch, result))
            return
    except asyncio.CancelledError:
        await finish_owned_work(_failed(batch_id, "outcome_unknown"))
        raise
    except ImageGenerationError as exc:
        code = exc.code
    except RuntimeAttachmentError:
        code = "invalid_reference"
    except ImageRefusedError:
        code = "refused"
    except ImageRequestError:
        code = "invalid_parameters"
    except APIStatusError as exc:
        code = "invalid_parameters" if exc.status_code in (400, 422) else "provider_error" if 400 <= exc.status_code < 500 else "outcome_unknown"
    except (TimeoutError, APIConnectionError):
        code = "outcome_unknown"
    except Exception as exc:
        _log.error("Image job failed batch=%s error=%s", batch_id, type(exc).__name__)
        code = "outcome_unknown"
    await _failed(batch_id, code)
