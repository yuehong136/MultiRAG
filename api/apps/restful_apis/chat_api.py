"""RESTful chat management API.

Routes are mounted under ``/api/v1`` by ``api.apps.register_page``.
The legacy ``/v1/dialog/*`` endpoints stay in ``api/apps/dialog_app.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Generator
from contextlib import aclosing, closing
from copy import deepcopy
from types import SimpleNamespace
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool
from starlette.formparsers import MultiPartException
from starlette.types import Message

from api.apps.restful_apis._generation_params import GenerationParameters, GenerationValidationRoute, merge_generation_config, pop_generation_config
from api.apps.services.app_list_scope import resolve_list_owner_ids
from api.apps.services.related_question import generate_related_questions
from api.db.db_models import Dialog, get_async_db
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name, get_tenant_default_model_by_type, resolve_model_type
from api.db.model_contract import parse_model_id
from api.db.services.chunk_feedback_service import ChunkFeedbackService
from api.db.services.conversation_service import ConversationService, structure_answer
from api.db.services.dialog_service import DialogService, _research_depth, async_chat, gen_mindmap, valid_chat_top_k
from api.db.services.file_service import FileService, RuntimeAttachmentError, RuntimeUploadCleanupError
from api.db.services.knowledgebase_service import EmbeddingModelMismatchError, KnowledgebaseService
from api.db.services.llm_service import LLMBundle
from api.db.services.runtime_attachment_service import GENERATED_FILES
from api.db.services.search_service import SearchService
from api.db.services.tenant_llm_service import TenantLLMService
from api.db.services.user_service import TenantService, UserTenantService
from api.identity.principal import Principal
from api.utils.agent_streaming import AgentStreamingResponse
from api.utils.api_utils import async_current_tenant_id, async_current_user, check_duplicate_ids, get_error_data_result, get_result
from api.utils.chat_json import sanitize_chat_json
from api.utils.dataset_search import normalize_search_mode, search_mode_response, validate_search_config
from api.utils.pagination_utils import PageQuery, PageSizeQuery, parse_pagination
from api.utils.reference_metadata import ReferenceMetadata, resolve_reference_metadata_preferences
from api.utils.search_generation import search_generation
from api.utils.tenant_utils import chat_model_type
from common.constants import LLMType, RetCode, StatusEnum
from common.misc_utils import get_uuid
from core.prompts.generator import chunks_format
from core.prompts.template import load_prompt

_AUDIO_FILE_LIMIT = 20 << 20
_AUDIO_STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class _ChatRoute(GenerationValidationRoute):
    """Bound audio bodies before FastAPI decodes JSON or spools uploads."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()
        if self.path.endswith(("/chats/{chat_id}/sessions", "/chats/{chat_id}/sessions/{session_id}")) and self.methods.intersection({"POST", "PATCH", "DELETE"}):

            async def session_body(request: Request) -> Response:
                if (await request.body()).strip() == b"null":
                    return _error("Session request must be an object", RetCode.ARGUMENT_ERROR)
                try:
                    return await handler(request)
                except RequestValidationError as exc:
                    if any(item["type"] == "json_invalid" for item in exc.errors()):
                        return _error("Malformed JSON syntax: Missing commas/brackets or invalid encoding", RetCode.ARGUMENT_ERROR)
                    raise

            return session_body

        multipart = self.path.endswith("/chat/audio/transcription")
        if not multipart and not self.path.endswith("/chat/audio/speech"):
            return handler
        limit = (64 << 20) if multipart else (1 << 20)

        async def bounded(request: Request) -> Response:
            remaining = limit
            length = request.headers.get("content-length")
            if length and (not length.isdecimal() or len(length) > 10 or int(length) > limit):
                raise HTTPException(413, "Audio request too large")

            async def receive() -> Message:
                nonlocal remaining
                message = await request.receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    if multipart:
                        # Make Starlette close any already spooled files.
                        raise MultiPartException("Audio request too large")
                    raise HTTPException(413, "Audio request too large")
                return message

            return await handler(Request(request.scope, receive))

        return bounded


router = APIRouter(route_class=_ChatRoute)
logger = logging.getLogger(__name__)


_DEFAULT_PROMPT_CONFIG = {
    "system": (
        "You are an intelligent assistant. Please summarize the content of the dataset to answer the question. "
        "Please list the data in the dataset and answer in detail. When all dataset content is irrelevant to the "
        'question, your answer must include the sentence "The answer you are looking for is not found in the dataset!" '
        "Answers need to consider chat history.\n"
        "      Here is the knowledge base:\n"
        "      {knowledge}\n"
        "      The above is the knowledge base."
    ),
    "prologue": "Hi! I'm your assistant. What can I do for you?",
    "parameters": [{"key": "knowledge", "optional": False}, {"key": "date", "optional": True}],
    "empty_response": "Sorry! No relevant content was found in the knowledge base!",
    "quote": True,
    "tts": False,
    "refine_multiturn": True,
}
_DEFAULT_DIRECT_CHAT_PROMPT_CONFIG = {
    "system": "",
    "prologue": "",
    "parameters": [],
    "empty_response": "",
    "quote": False,
    "tts": False,
    "refine_multiturn": True,
}
_READONLY_FIELDS = {"id", "tenant_id", "created_by", "create_time", "create_date", "update_time", "update_date"}
_PERSISTED_FIELDS = {column.name for column in DialogService.model.__table__.columns}
_LEGACY_PAYLOAD_FIELDS = {"avatar", "llm", "prompt", "show_quotation", "model_type"}


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")


class DeleteChatsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    ids: list[str] | None = None
    delete_all: StrictBool = False
    chat_id: str | None = None

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        selectors = self.model_fields_set & {"ids", "chat_id"}
        if len(selectors) > 1 or (self.delete_all and selectors):
            raise ValueError("Use only one of ids, chat_id or delete_all")
        return self


class CreateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = "New session"


class UpdateSessionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = None


class DeleteSessionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    ids: list[str] | None = None
    delete_all: StrictBool = False

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.delete_all and "ids" in self.model_fields_set:
            raise ValueError("Use only one of ids or delete_all")
        return self


class TTSRequest(BaseModel):
    text: str


class MindmapRequest(BaseModel):
    question: str
    kb_ids: list[str]
    search_id: str | None = ""


class SessionCompletionRequest(GenerationParameters):
    reference_metadata: ReferenceMetadata | None = None
    model_config = ConfigDict(extra="allow")

    messages: list[dict[str, Any]] | None = None
    question: str | None = None
    files: list[dict[str, Any]] | None = None
    chat_id: str | None = None
    session_id: str | None = None
    conversation_id: str | None = None
    pass_all_history_messages: StrictBool = False
    store_history_messages: StrictBool = Field(True, description="Omit to save history. Temporary comparisons require false and a complete messages array.")
    thinking: Literal["enabled", "disabled", "default"] = Field(
        "default", description="Override model thinking for this turn. Omit to inherit the chat setting. An explicit default disables thinking."
    )
    stream: StrictBool = True
    legacy: bool = Field(False, description="Stream accumulated answer snapshots with inline thinking tags.")
    internet: StrictBool | None = None
    reasoning: Annotated[int, Field(strict=True, ge=0, le=4)] | StrictBool | None = Field(
        None, description="Maximum retrieval depth for this turn (0 disables research). Booleans retain the legacy enable switch."
    )
    audio_output: Literal["configured", "none"] = Field("configured", description="`none` answers with text only, whatever the chat's text-to-speech setting says.")
    doc_ids: str | None = Field(None, description="Comma-separated document IDs. This turn searches only these documents of the chat's datasets.")

    @field_validator("doc_ids")
    @classmethod
    def normalize_doc_ids(cls, value: str | None) -> str | None:
        return None if value is None else ",".join(_completion_doc_ids(value.split(",")))

    @field_validator("legacy", mode="before")
    @classmethod
    def parse_legacy_flag(cls, value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @model_validator(mode="after")
    def validate_completion(self) -> Self:
        if "messages" in self.model_fields_set:
            if not self.messages:
                raise ValueError("`messages` must be a non-empty list.")
        if self.session_id and self.conversation_id and self.session_id != self.conversation_id:
            raise ValueError("`session_id` and `conversation_id` must identify the same session.")
        if {"enable_think", "enable_thinking"}.intersection(self.model_extra or {}):
            raise ValueError("Use thinking with enabled, disabled or default.")
        if "pass_all_history" in (self.model_extra or {}):
            raise ValueError("Use `pass_all_history_messages`.")
        if "store_history" in (self.model_extra or {}):
            raise ValueError("Use `store_history_messages`.")
        if "store_history_messages" in self.model_fields_set:
            if self.store_history_messages or "pass_all_history_messages" in self.model_fields_set or self.session_id or self.conversation_id or not self.messages:
                raise ValueError("Use store_history_messages=false with messages and no session or history override.")
        for message in self.messages or []:
            if not isinstance(message.get("role"), str) or message["role"] not in {"system", "user", "assistant"} or not isinstance(message.get("content"), str):
                raise ValueError("Every message must have a supported role and string content.")
            if "id" in message and (not isinstance(message["id"], str) or not message["id"].strip()):
                raise ValueError("Message IDs must be non-empty strings.")
            _validate_completion_files(message.get("files", []))
            if "doc_ids" in message:
                message["doc_ids"] = _completion_doc_ids(message["doc_ids"])
        if self.messages and self.messages[-1]["role"] != "user":
            raise ValueError("The last message must be from user.")
        _validate_completion_files(self.files if "files" in self.model_fields_set else [])
        if self.files is not None and self.messages and "files" in self.messages[-1] and self.files != self.messages[-1]["files"]:
            raise ValueError("Provide matching top-level and latest-message files, or only one of them.")
        latest_doc_ids = self.messages[-1].get("doc_ids") if self.messages else None
        if self.doc_ids and latest_doc_ids and self.doc_ids.split(",") != latest_doc_ids:
            raise ValueError("Provide matching top-level and latest-message doc_ids, or only one of them.")
        if (self.doc_ids or latest_doc_ids) and not self.chat_id:
            raise ValueError("`doc_ids` requires `chat_id`.")
        return self


def _completion_doc_ids(value: Any) -> list[str]:
    """One question's documents. Retrieval reads an empty list as "search nothing", so a caller without a selection must omit it."""
    if not isinstance(value, list) or not value or any(not isinstance(doc_id, str) or not doc_id.strip() for doc_id in value):
        raise ValueError("`doc_ids` must name at least one document. Omit it to search every document.")
    return list(dict.fromkeys(doc_id.strip() for doc_id in value))


def _validate_completion_files(files: Any) -> None:
    if not isinstance(files, list) or any(not isinstance(file, dict) or not isinstance(file.get("id"), str) or not re.fullmatch(r"[0-9a-f]{32}", file["id"]) for file in files):
        raise ValueError("`files` must be a list of uploaded file objects with valid IDs.")


class _CompletionSession(SimpleNamespace):
    """Request-owned history; provider failures cannot flush a partial ORM edit."""

    def to_dict(self) -> dict[str, Any]:
        return deepcopy(vars(self))


def _model_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for message in messages:
        if message["role"] == "system" or (message["role"] == "assistant" and not filtered):
            continue
        filtered.append(message)
    return filtered


class RelatedQuestionsRequest(BaseModel):
    question: str
    search_id: str | None = ""


def _error(message: str, retcode: RetCode = RetCode.DATA_ERROR):
    if retcode == RetCode.AUTHENTICATION_ERROR:
        return get_result(data=False, retcode=retcode, retmsg=message)
    return get_error_data_result(retcode=retcode, retmsg=message)


def _chat_access_denied() -> JSONResponse:
    # Chat management explicitly returns false. Session errors omit data.
    return JSONResponse(content={"code": RetCode.AUTHENTICATION_ERROR, "message": "no authorization", "data": False})


def _model_to_dict(chat: Any) -> dict[str, Any]:
    if hasattr(chat, "to_dict"):
        return chat.to_dict()
    if isinstance(chat, dict):
        return dict(chat)
    return {k: v for k, v in vars(chat).items() if not k.startswith("_")}


def _resolve_kb_names(db: Session, kb_ids: list[str] | None) -> tuple[list[str], list[str]]:
    ids: list[str] = []
    names: list[str] = []
    for kb_id in dict.fromkeys(item for item in kb_ids or [] if isinstance(item, str) and item):
        kb = KnowledgebaseService.get_by_id(db, kb_id)
        if not kb or kb.status != StatusEnum.VALID.value:
            continue
        ids.append(kb_id)
        names.append(kb.name)
    return ids, names


def build_chat_response(db: Session, chat: Any) -> dict[str, Any]:
    data = _model_to_dict(chat)
    kb_ids, kb_names = _resolve_kb_names(db, data.get("kb_ids", []))
    data["dataset_ids"] = kb_ids
    data["kb_names"] = kb_names
    data.pop("kb_ids", None)
    if data.get("meta_data_filter") is None:
        data["meta_data_filter"] = {}
    if "search_mode" in data:
        data["search_mode"] = search_mode_response(data["search_mode"])
    return data


def _stored_session_messages(raw: Any) -> list[dict[str, Any]]:
    """Read both current array rows and the original Go message wrapper."""
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = raw.get("messages")
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError("Invalid stored session messages")
    return raw


def build_session_response(session: Any) -> dict[str, Any]:
    data = _model_to_dict(session)
    data.pop("_sa_instance_state", None)
    data["chat_id"] = data.pop("dialog_id", data.get("chat_id"))
    data["messages"] = _stored_session_messages(data.pop("message", data.get("messages")))
    if data.get("reference") is None:
        data["reference"] = []
    return data


def _unique_answer(messages: list[dict[str, Any]], msg_id: str) -> bool:
    return bool(msg_id) and sum(1 for message in messages[1:] if message.get("role") == "assistant" and message.get("id") == msg_id) == 1


def _reference_slot(messages: list[dict[str, Any]], answer_index: int) -> int:
    # A leading assistant greeting has no reference. Empty answer slots still count.
    return sum(1 for item in messages[1:answer_index] if item.get("role") == "assistant")


def apply_feedback_to_session_payload(
    tenant_id: str,
    payload: dict[str, Any],
    msg_id: str,
    thumbup: bool,
    feedback: str = "",
) -> bool:
    """Update message feedback and apply chunk feedback when the state changes."""
    messages = _stored_session_messages(payload.get("message", payload.get("messages")))

    if not _unique_answer(messages, msg_id):
        return False
    for message_index, msg in enumerate(messages):
        if not message_index or msg_id != msg.get("id", "") or msg.get("role", "") != "assistant":
            continue

        prior_thumb = msg.get("thumbup")
        if thumbup is True:
            msg["thumbup"] = True
            msg.pop("feedback", None)
            apply_chunk_feedback = prior_thumb is not True
        else:
            msg["thumbup"] = False
            if feedback:
                msg["feedback"] = feedback
            apply_chunk_feedback = prior_thumb is not False

        if apply_chunk_feedback:
            references = payload.get("reference") or []
            ref_index = _reference_slot(messages, message_index)
            if isinstance(references, list) and 0 <= ref_index < len(references):
                reference = references[ref_index]
                if isinstance(reference, dict) and reference:
                    try:
                        if isinstance(prior_thumb, bool) and prior_thumb != thumbup:
                            ChunkFeedbackService.apply_feedback(
                                tenant_id=tenant_id,
                                reference=reference,
                                is_positive=not prior_thumb,
                            )
                        result = ChunkFeedbackService.apply_feedback(
                            tenant_id=tenant_id,
                            reference=reference,
                            is_positive=thumbup is True,
                        )
                        logger.debug(
                            "Chunk feedback applied: %s succeeded, %s failed",
                            result.get("success_count", 0),
                            result.get("fail_count", 0),
                        )
                    except Exception:
                        logger.warning("Failed to apply chunk feedback", exc_info=True)
        return True
    return False


def _has_knowledge_placeholder(prompt_config: dict[str, Any] | None) -> bool:
    return "{knowledge}" in (prompt_config or {}).get("system", "")


def _normalize_name(name: Any, *, required: bool) -> tuple[str | None, str | None]:
    if name is None:
        if required:
            return None, "`name` is required"
        return None, None
    if not isinstance(name, str):
        return None, "chat name must be a string"
    name = name.strip()
    if not name:
        return None, "`name` is required" if required else "`name` cannot be empty"
    if len(name.encode("utf-8")) > 255:
        return None, f"chat name length is {len(name.encode('utf-8'))} which is larger than 255"
    return name, None


def _reject_legacy_payload(req: dict[str, Any]) -> str | None:
    legacy_fields = sorted(_LEGACY_PAYLOAD_FIELDS.intersection(req))
    if not legacy_fields:
        return None
    fields = ", ".join(legacy_fields)
    return f"Unsupported legacy chat payload fields: {fields}. Use icon, llm_id, llm_setting, prompt_config, and do_refer."


def _normalize_chat_retrieval_fields(req: dict[str, Any]) -> str | None:
    for key in ("similarity_threshold", "vector_similarity_weight", "top_n"):
        if key not in req:
            continue
        value = req[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"Invalid {key}"
        if key == "top_n":
            if not 0 <= value < 2**31 or int(value) != value:
                return "Invalid top_n"
            req[key] = int(value)
        elif not 0 <= value <= 1:
            return f"Invalid {key}"
    if "do_refer" in req:
        if req["do_refer"] not in (0, 1, "0", "1"):
            return "Invalid do_refer"
        req["do_refer"] = "1" if req["do_refer"] in (1, "1") else "0"
    return None


def _normalize_search_mode_field(req: dict[str, Any]) -> str | None:
    """Store the documented ``{"type": ...}`` request shape in the keyed form retrieval reads."""
    if "search_mode" not in req:
        return None
    try:
        req["search_mode"] = normalize_search_mode(req["search_mode"])
    except ValueError:
        return '`search_mode` must be an object such as {"type": "hybrid", "weight_dense": 0.7, "weight_sparse": 0.3}; type is one of dense, sparse, hybrid, fusion.'
    return None


def _bind_chat_models(db: Session, tenant_id: str, req: dict[str, Any], current: dict[str, Any] | None = None) -> str | None:
    """Bind only submitted references, using the effective settings after a PATCH."""
    previous = (current or {}).get("llm_setting")
    capability = chat_model_type(req.get("llm_setting", previous))
    for field, kind in (("llm_id", capability), ("rerank_id", LLMType.RERANK)):
        column = f"tenant_{field}"
        req.pop(column, None)
        if field not in req:
            # A capability change cannot turn the saved model into a vision model.
            if field == "llm_id" and current and capability != chat_model_type(previous):
                existing = current.get(field)
                if existing and not TenantLLMService.get_api_key(db, tenant_id, existing, kind):
                    return f"`{field}` does not support the selected model type"
            continue
        reference = req[field]
        if reference is None or reference == "":
            req[field] = ""
            req[column] = None
            continue
        if not isinstance(reference, str):
            return f"`{field}` should be a string"
        model = TenantLLMService.get_api_key(db, tenant_id, reference, kind)
        if not model:
            return f"`{field}` {reference} doesn't exist"
        req[column] = model.id
    return None


def _validate_dataset_ids(db: Session, tenant_id: str, dataset_ids: list[str] | None) -> list[str] | str:
    if dataset_ids is None:
        return []
    if not isinstance(dataset_ids, list):
        return "`dataset_ids` should be a list"

    normalized_ids = [dataset_id for dataset_id in dataset_ids if dataset_id]
    kbs = []
    for dataset_id in normalized_ids:
        if not KnowledgebaseService.accessible(db, kb_id=dataset_id, user_id=tenant_id):
            return f"you don't own the dataset {dataset_id}"
        matches = KnowledgebaseService.query(db, id=dataset_id)
        if not matches:
            return f"you don't own the dataset {dataset_id}"
        kb = matches[0]
        if kb.chunk_num == 0:
            return f"the dataset {dataset_id} doesn't own parsed file"
        kbs.append(kb)

    try:
        KnowledgebaseService.ensure_same_embedding_model(kbs, db=db)
    except EmbeddingModelMismatchError as e:
        return str(e)
    return normalized_ids


def _apply_prompt_defaults(req: dict[str, Any]) -> None:
    prompt_config = req.setdefault("prompt_config", {})
    for key, value in _DEFAULT_PROMPT_CONFIG.items():
        if key == "system" and not prompt_config.get(key):
            prompt_config[key] = deepcopy(value)
        elif key not in prompt_config:
            prompt_config[key] = deepcopy(value)

    if req.get("kb_ids") and not prompt_config.get("parameters") and _has_knowledge_placeholder(prompt_config):
        prompt_config["parameters"] = [{"key": "knowledge", "optional": False}]
    parameters = prompt_config.get("parameters")
    if parameters is None:
        parameters = []
    if isinstance(parameters, list) and not any(isinstance(param, dict) and param.get("key") == "date" for param in parameters):
        prompt_config["parameters"] = [*parameters, {"key": "date", "optional": True}]


def _filter_persisted(req: dict[str, Any]) -> dict[str, Any]:
    return {field: value for field, value in req.items() if field in _PERSISTED_FIELDS and field not in _READONLY_FIELDS}


def _prepare_create_payload(db: Session, tenant_id: str, req: dict[str, Any]) -> tuple[bool, dict[str, Any] | str]:
    if err := _reject_legacy_payload(req):
        return False, err

    if err := _normalize_chat_retrieval_fields(req):
        return False, err
    if "top_k" in req and not valid_chat_top_k(req["top_k"]):
        return False, "`top_k` must be an integer between 1 and 2048."

    if req.get("meta_data_filter") is None:
        req["meta_data_filter"] = {}
    elif not isinstance(req["meta_data_filter"], dict):
        return False, "`meta_data_filter` should be an object"

    if req.get("tenant_id"):
        return False, "`tenant_id` must not be provided"

    name, err = _normalize_name(req.get("name"), required=True)
    if err:
        return False, err
    req["name"] = name

    tenant = TenantService.get_by_id(db, tenant_id)
    if not tenant:
        return False, "tenant not found"

    dataset_ids = req.pop("dataset_ids", req.get("kb_ids", []))
    kb_ids = _validate_dataset_ids(db, tenant_id, dataset_ids)
    if isinstance(kb_ids, str):
        return False, kb_ids
    req["kb_ids"] = kb_ids

    llm_setting = req.get("llm_setting")
    if llm_setting is None:
        req["llm_setting"] = {}
    elif not isinstance(llm_setting, dict):
        return False, "`llm_setting` should be an object"
    if err := _normalize_search_mode_field(req):
        return False, err

    if req.get("llm_id") in (None, ""):
        req["llm_id"] = tenant.tenant_llm_id or ""

    req.setdefault("description", "A helpful Assistant")
    req.setdefault("icon", "")
    req.setdefault("language", "English")
    req.setdefault("top_n", 6)
    req.setdefault("top_k", 1024)
    req.setdefault("rerank_id", "")
    req.setdefault("similarity_threshold", 0.1)
    req.setdefault("vector_similarity_weight", 0.3)
    req.setdefault("do_refer", "1")

    if err := _bind_chat_models(db, tenant_id, req):
        return False, err

    if "prompt_config" in req and not isinstance(req["prompt_config"], dict):
        return False, "`prompt_config` should be an object"
    try:
        resolve_reference_metadata_preferences(None, req.get("prompt_config"))
    except ValueError as exc:
        return False, str(exc)
    _apply_prompt_defaults(req)

    if DialogService.name_conflicts(db, tenant_id, req["name"]):
        return False, "duplicated chat name in creating chat"

    req = _filter_persisted(req)
    req["id"] = get_uuid()
    req["tenant_id"] = tenant_id
    return True, req


def _prepare_update_payload(
    db: Session,
    tenant_id: str,
    chat_id: str,
    req: dict[str, Any],
    *,
    merge_nested: bool,
) -> tuple[bool, dict[str, Any] | str]:
    if err := _reject_legacy_payload(req):
        return False, err

    if not merge_nested and req.get("tenant_id"):
        return False, "`tenant_id` must not be provided"

    current_chat = DialogService.get_by_id(db, chat_id)
    if not current_chat:
        return False, "chat not found"
    current = current_chat.to_dict()
    if req.get("meta_data_filter", current.get("meta_data_filter")) is None:
        req["meta_data_filter"] = {}
    elif "meta_data_filter" in req and not isinstance(req["meta_data_filter"], dict):
        return False, "`meta_data_filter` should be an object"
    if err := _normalize_chat_retrieval_fields(req):
        return False, err
    if "top_k" in req and not valid_chat_top_k(req["top_k"]):
        value = req["top_k"]
        if type(value) is not int or not 2048 < value <= 10000 or value != current.get("top_k"):
            return False, "`top_k` must be an integer between 1 and 2048."
        # Full form saves may echo an unchanged legacy value. Do not rewrite it.
        req.pop("top_k")

    if "name" in req:
        name, err = _normalize_name(req.get("name"), required=not merge_nested)
        if err:
            return False, err
        if name is not None:
            req["name"] = name
        else:
            req.pop("name")

    if "dataset_ids" in req:
        kb_ids = _validate_dataset_ids(db, tenant_id, req.pop("dataset_ids"))
        if isinstance(kb_ids, str):
            return False, kb_ids
        req["kb_ids"] = kb_ids
    elif "kb_ids" in req:
        kb_ids = _validate_dataset_ids(db, tenant_id, req.get("kb_ids"))
        if isinstance(kb_ids, str):
            return False, kb_ids
        req["kb_ids"] = kb_ids

    if "llm_setting" in req:
        if req["llm_setting"] is None:
            # Same as create: null means no overrides, and chat generation reads a dict.
            req["llm_setting"] = {}
        elif not isinstance(req["llm_setting"], dict):
            return False, "`llm_setting` should be an object"
    if err := _normalize_search_mode_field(req):
        return False, err

    if "prompt_config" in req:
        if not isinstance(req["prompt_config"], dict):
            return False, "`prompt_config` should be an object"
        try:
            resolve_reference_metadata_preferences(None, req["prompt_config"])
        except ValueError as exc:
            return False, str(exc)
        if merge_nested:
            prompt_config = deepcopy(current.get("prompt_config") or {})
            prompt_config.update(req.get("prompt_config") or {})
            req["prompt_config"] = prompt_config

    if "llm_setting" in req and merge_nested:
        llm_setting = deepcopy(current.get("llm_setting") or {})
        llm_setting.update(req.get("llm_setting") or {})
        req["llm_setting"] = llm_setting

    if "name" in req and req["name"] != current.get("name") and DialogService.name_conflicts(db, tenant_id, req["name"], exclude_id=chat_id):
        return False, "duplicated chat name"

    if err := _bind_chat_models(db, tenant_id, req, current):
        return False, err
    return True, _filter_persisted(req)


def _owned_chat_exists(db: Session, tenant_id: str, chat_id: str) -> bool:
    return bool(DialogService.query(db, tenant_id=tenant_id, id=chat_id, status=StatusEnum.VALID.value))


def _build_default_completion_dialog(db: Session, tenant_id: str, llm_id: str) -> Dialog:
    """直连聊天(无 chat_id)用的临时 dialog。

    未显式传 llm_id 时回退租户默认 chat 模型:我方模型解析链拒绝空名,
    须在此显式取 tenant 默认(上游在解析层隐式回退,语义一致)。
    """
    tenant_llm_id = None
    if not llm_id:
        default_model = get_tenant_default_model_by_type(db, tenant_id, LLMType.CHAT.value)
        llm_id = tenant_llm_id = default_model["id"]
    return Dialog(
        tenant_id=tenant_id,
        llm_id=llm_id,
        tenant_llm_id=tenant_llm_id,
        llm_setting={},
        prompt_config=deepcopy(_DEFAULT_DIRECT_CHAT_PROMPT_CONFIG),
        kb_ids=[],
        top_n=6,
        top_k=1024,
        rerank_id="",
        similarity_threshold=0.1,
        vector_similarity_weight=0.3,
        meta_data_filter=None,
        # 无 KB 聊天在我方走主管线(无 solo 回退),这两个字段也会被读到
        search_mode=None,
        tenant_rerank_id=None,
    )


def _create_session_for_completion(db: Session, chat_id: str, dialog: Any, user_id: str) -> Any:
    conv = {
        "id": get_uuid(),
        "dialog_id": chat_id,
        "name": "New session",
        "message": [{"role": "assistant", "content": (dialog.prompt_config or {}).get("prologue", "")}],
        "user_id": user_id,
        "reference": [],
    }
    # Persist only after successful generation, together with the first answer.
    return _CompletionSession(**conv)


@router.post("/chats", summary="Create chat")
async def create_chat(
    request: ChatRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    def _create(s: Session) -> Response:
        try:
            ok, payload = _prepare_create_payload(s, tenant_id, request.model_dump(exclude_unset=True))
            if not ok:
                return _error(payload)  # type: ignore[arg-type]
            if not DialogService.save(s, **payload):  # type: ignore[arg-type]
                return _error("failed to create chat")
            chat = DialogService.get_by_id(s, payload["id"])  # type: ignore[index]
            if not chat:
                return _error("failed to retrieve created chat")
            return get_result(data=build_chat_response(s, chat))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_create)  # TODO(async-phase4)


@router.get("/chats", summary="List chats", dependencies=[Depends(parse_pagination)])
async def list_chats(
    id: str | None = Query(None, description="Chat ID filter"),
    name: str | None = Query(None, description="Chat name filter"),
    keywords: str | None = Query("", description="Keyword filter"),
    page: PageQuery = 1,
    page_size: PageSizeQuery = 30,
    orderby: str = Query("create_time", description="Sort field"),
    desc: bool = Query(True, description="Sort descending"),
    owner_ids: list[str] | None = Query(None, description="Filter active member tenant IDs; omitted selects all authorized tenants"),
    owner_id: list[str] | None = Query(None, description="Alias for owner_ids"),
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    if orderby not in {"create_time", "update_time", "name"}:
        return _error(f"invalid orderby field: {orderby}", RetCode.ARGUMENT_ERROR)
    try:
        owners = await resolve_list_owner_ids(db, principal.platform_user_id, owner_ids if owner_ids is not None else owner_id)
    except PermissionError as exc:
        return _error(str(exc), RetCode.OPERATING_ERROR)
    except Exception as exc:
        logger.exception(exc)
        return _error("Internal server error")

    def _list(s: Session) -> Response:
        try:
            exact_keywords = "" if id or name else (keywords or "")
            chats, total = DialogService.get_by_tenant_ids(s, owners, principal.platform_user_id, page, page_size, orderby, desc, exact_keywords, id=id, name=name, owner_ids_only=True)
            return get_result(data={"chats": [build_chat_response(s, chat) for chat in chats], "total": total})
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_list)  # TODO(async-phase4)


@router.get("/chats/{chat_id}", summary="Get chat")
async def get_chat(
    chat_id: str,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    def _get(s: Session) -> Response:
        try:
            chat = DialogService.get_visible_by_id(s, tenant_id, chat_id)
            if chat is None:
                return _chat_access_denied()
            return get_result(data=build_chat_response(s, chat))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_get)  # TODO(async-phase4)


@router.put("/chats/{chat_id}", summary="Update chat")
async def update_chat(
    chat_id: str,
    request: ChatRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    def _update(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _chat_access_denied()
        try:
            ok, payload = _prepare_update_payload(s, tenant_id, chat_id, request.model_dump(exclude_unset=True), merge_nested=False)
            if not ok:
                return _error(payload)  # type: ignore[arg-type]
            if not DialogService.update_by_id(s, chat_id, payload):  # type: ignore[arg-type]
                return _error("chat not found")
            chat = DialogService.get_by_id(s, chat_id)
            if not chat:
                return _error("failed to retrieve updated chat")
            return get_result(data=build_chat_response(s, chat))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_update)  # TODO(async-phase4)


@router.patch("/chats/{chat_id}", summary="Patch chat")
async def patch_chat(
    chat_id: str,
    request: ChatRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    def _patch(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _chat_access_denied()
        try:
            ok, payload = _prepare_update_payload(s, tenant_id, chat_id, request.model_dump(exclude_unset=True), merge_nested=True)
            if not ok:
                return _error(payload)  # type: ignore[arg-type]
            if not DialogService.update_by_id(s, chat_id, payload):  # type: ignore[arg-type]
                return _error("failed to update chat")
            chat = DialogService.get_by_id(s, chat_id)
            if not chat:
                return _error("failed to retrieve updated chat")
            return get_result(data=build_chat_response(s, chat))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_patch)  # TODO(async-phase4)


def _delete_owned_chat(db: Session, tenant_id: str, chat_id: str) -> bool:
    # Keep authorization and the status transition in one conditional write.
    return DialogService.filter_update(
        db,
        [Dialog.id == chat_id, Dialog.tenant_id == tenant_id, Dialog.status == StatusEnum.VALID.value],
        {"status": StatusEnum.INVALID.value},
    )


@router.delete("/chats/{chat_id}", summary="Delete chat")
async def delete_chat(
    chat_id: str,
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    try:
        if not await db.run_sync(lambda s: _delete_owned_chat(s, principal.tenant_id, chat_id)):  # TODO(async-phase4)
            return _chat_access_denied()
        return get_result(data=True)
    except SQLAlchemyError as exc:
        logger.error("Failed to delete chat (%s)", type(exc).__name__)
        return _error("Internal server error")


@router.delete("/chats", summary="Bulk delete chats")
async def bulk_delete_chats(
    raw_request: Request,
    request: DeleteChatsRequest | None = None,
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    if request is None:
        return get_result(data={})
    # FastAPI has already parsed this object, retaining only the last value
    # for repeated keys. Never turn a duplicate selector into a destructive call.
    pairs = json.loads(await raw_request.body(), object_pairs_hook=list)
    if len(pairs) != len(request.model_fields_set):
        return JSONResponse(status_code=400, content={"code": 400, "message": "Duplicate selector"})
    if request.chat_id:
        return await delete_chat(request.chat_id, db, principal)

    def _bulk_delete(s: Session) -> Response:
        ids = [chat_id for chat_id in request.ids or [] if chat_id]
        if request.delete_all:
            ids = [chat.id for chat in DialogService.query(s, tenant_id=principal.tenant_id, status=StatusEnum.VALID.value)]
        if not ids:
            return get_result(data={})

        unique_ids = Counter(ids)
        errors = [f"Duplicate chat ids: {chat_id}" for chat_id, count in unique_ids.items() if count > 1]
        failed_ids: list[str] = []
        for chat_id in unique_ids:
            try:
                if _delete_owned_chat(s, principal.tenant_id, chat_id):
                    continue
                errors.append(f"Chat({chat_id}) not found.")
            except SQLAlchemyError as exc:
                # filter_update rolls back this ID. Earlier commits remain visible.
                logger.error("Failed to delete chat (%s)", type(exc).__name__)
                errors.append(f"Failed to delete chat {chat_id}")
            failed_ids.append(chat_id)
        success_count = len(unique_ids) - len(failed_ids)
        if not success_count:
            return _error("; ".join(errors))
        if errors:
            return JSONResponse(
                content={
                    "code": RetCode.SUCCESS,
                    "data": {"success_count": success_count, "errors": errors, "failed_ids": failed_ids},
                    "message": f"Partially deleted {success_count} chats with {len(errors)} errors",
                }
            )
        return get_result(data={"success_count": success_count})

    try:
        return await db.run_sync(_bulk_delete)  # TODO(async-phase4)
    except SQLAlchemyError as exc:
        logger.error("Failed to list chats for deletion (%s)", type(exc).__name__)
        return _error("Internal server error")


@router.post("/chat/audio/speech", summary="Text to speech")
async def tts(
    request: TTSRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    if not request.text.strip():
        return _error("Text is required")
    try:
        tts_config = await db.run_sync(lambda s: get_tenant_default_model_by_type(s, tenant_id, LLMType.TTS))  # TODO(async-phase4)
        tts_mdl = await db.run_sync(lambda s: LLMBundle(s, tenant_id, tts_config))  # TODO(async-phase4)
    except Exception as exc:
        logger.warning("TTS model unavailable (%s)", type(exc).__name__)
        return _error("Speech synthesis is unavailable")
    tts_mdl.db = None
    await db.rollback()

    def stream_audio() -> Generator[bytes, None, None]:
        for txt in tts_mdl.speech_parts(request.text):
            try:
                for chunk in tts_mdl.tts(txt):
                    if isinstance(chunk, bytes) and chunk:
                        yield chunk
            except Exception as exc:
                # A failed clause must not corrupt the MP3 stream with a JSON error.
                logger.warning("Speech segment failed (%s)", type(exc).__name__)

    audio = stream_audio()
    first = await run_in_threadpool(next, audio, None)
    if not first:
        return _error("Speech synthesis produced no audio")

    async def chunks(start: bytes) -> AsyncIterator[bytes]:
        yield start
        async for block in iterate_in_threadpool(audio):
            yield block

    async def close() -> None:
        await run_in_threadpool(audio.close)

    return AgentStreamingResponse(chunks(first), media_type="audio/mpeg", headers=_AUDIO_STREAM_HEADERS, close_callback=close)


def _transcript_events(model: LLMBundle, path: str, form_stream: bool) -> Generator[str, None, None]:
    def event(data: dict[str, Any]) -> str:
        return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"

    # Existing query clients understand delta/partial + final. The multipart
    # stream emits partial text followed by one done marker instead.
    emitted = ""
    received_text = False
    try:
        with closing(model.stream_transcription(path)) as events:
            for item in events:
                kind, text = item.get("event"), item.get("text")
                if kind == "error" or not isinstance(text, str):
                    break
                if kind == "final":
                    if not text.strip():
                        break
                    if form_stream:
                        extra = text.removeprefix(emitted)
                        if extra:
                            yield event({"event": "partial", "text": extra})
                        yield event({"event": "done", "text": "[DONE]"})
                    else:
                        yield event(item)
                    return
                if text and kind in {"partial", "delta"}:
                    received_text = received_text or bool(text.strip())
                    if form_stream:
                        # Some ASR drivers send cumulative partials, others deltas.
                        extra = text.removeprefix(emitted)
                        if extra:
                            emitted += extra
                            yield event({"event": "partial", "text": extra})
                    else:
                        yield event(item)
            else:
                # Some drivers finish normally after their last delta. Only the
                # multipart protocol needs an extra terminator in that case.
                if received_text:
                    if form_stream:
                        yield event({"event": "done", "text": "[DONE]"})
                    return
    except Exception as exc:
        logger.warning("Speech recognition stream failed (%s)", type(exc).__name__)
    yield event({"event": "error", "text": "Speech recognition failed"})


@router.post("/chat/audio/transcription", summary="Transcribe audio")
async def transcription(
    request: Request,
    file: UploadFile = File(...),
    stream: str | None = None,
    form_stream: str | None = Form(None, alias="stream"),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    fields = await request.form()
    if len(fields.getlist("file")) != 1 or len(fields.getlist("stream")) > 1 or len(request.query_params.getlist("stream")) > 1:
        return _error("Expected one audio file and at most one stream option")
    if stream is not None and form_stream is not None and stream.lower() != form_stream.lower():
        return _error("Conflicting stream options")
    stream_mode = (form_stream or stream or "false").lower()
    if stream_mode not in {"true", "false"}:
        return _error("Invalid stream option")

    suffix = os.path.splitext(file.filename or "")[-1].lower()
    if suffix not in {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".webm", ".opus", ".wma"}:
        return _error("Unsupported audio format")
    if file.size is None or not 0 < file.size <= _AUDIO_FILE_LIMIT:
        return _error("Expected a nonempty audio file up to 20 MiB")
    try:
        asr_config = await db.run_sync(lambda s: get_tenant_default_model_by_type(s, tenant_id, LLMType.SPEECH2TEXT))  # TODO(async-phase4)
        asr_mdl = await db.run_sync(lambda s: LLMBundle(s, tenant_id, asr_config))  # TODO(async-phase4)
    except Exception as exc:
        logger.warning("ASR model unavailable (%s)", type(exc).__name__)
        if isinstance(exc, LookupError):
            return _error("No default speech2text model is available.")
        return _error("Speech recognition is unavailable")
    asr_mdl.db = None
    await db.rollback()

    fd, temp_audio_path = tempfile.mkstemp(suffix=suffix)
    stream_owns_file = False
    try:
        with os.fdopen(fd, "wb") as dest:
            await run_in_threadpool(shutil.copyfileobj, file.file, dest)
        if stream_mode == "false":
            try:
                text = await run_in_threadpool(asr_mdl.transcription, temp_audio_path)
                if text.strip():
                    return get_result(data={"text": text})
            except Exception as exc:
                logger.warning("Speech recognition failed (%s)", type(exc).__name__)
            return _error("Speech recognition failed")

        events = _transcript_events(asr_mdl, temp_audio_path, form_stream is not None)

        closed = False

        async def close() -> None:
            nonlocal closed
            if not closed:
                try:
                    await run_in_threadpool(events.close)
                finally:
                    os.unlink(temp_audio_path)
                    closed = True

        async def frames() -> AsyncIterator[str]:
            async for frame in iterate_in_threadpool(events):
                yield frame
            # Finish cleanup before the HTTP end-of-body reaches the client.
            # The close callback also covers disconnects before the first frame.
            await close()

        response = AgentStreamingResponse(frames(), media_type="text/event-stream", headers=_AUDIO_STREAM_HEADERS, close_callback=close)
        stream_owns_file = True
        return response
    finally:
        if not stream_owns_file:
            os.unlink(temp_audio_path)


def _search_configuration(s: Session, search_id: str, tenant_id: str) -> tuple[str, dict[str, Any]]:
    search_app = SearchService.get_detail(s, search_id)
    owner_id = search_app.get("tenant_id") if search_app else None
    if not isinstance(owner_id, str) or not owner_id:
        raise PermissionError("No authorization for the search app.")
    if TenantService.get_or_none(s, id=owner_id, status=StatusEnum.VALID.value) is None:
        raise PermissionError("No authorization for the search app.")
    membership = UserTenantService.get_membership(s, tenant_id=owner_id, user_id=tenant_id)
    if membership is None or not UserTenantService.can_access_tenant_resources(membership.role):
        raise PermissionError("No authorization for the search app.")
    config = search_app.get("search_config", {})
    if not isinstance(config, dict):
        raise ValueError("Invalid search configuration.")
    return owner_id, deepcopy(config)


@router.post("/chat/mindmap", summary="Generate mindmap")
async def mindmap(
    request: MindmapRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    if not request.question.strip() or (request.search_id and request.search_id.strip() != request.search_id):
        return _error("Invalid mind map request.")
    try:
        owner, config = tenant_id, {}
        if request.search_id:
            owner, config = await db.run_sync(_search_configuration, request.search_id, tenant_id)  # TODO(async-phase4)
        search_config = validate_search_config(config)
        kb_ids = list(dict.fromkeys([*search_config.get("kb_ids", []), *request.kb_ids]))
        if not kb_ids or len(kb_ids) > 100 or any(not key or key != key.strip() for key in kb_ids):
            return _error("Invalid dataset selection.")
        if not await db.run_sync(lambda s: all(KnowledgebaseService.accessible(s, key, tenant_id) for key in kb_ids)):  # TODO(async-phase4)
            return _error("No authorization for the selected dataset.", RetCode.AUTHENTICATION_ERROR)
        mind_map = await gen_mindmap(db, request.question, kb_ids, owner, search_config)
        if "error" in mind_map:
            return _error(mind_map["error"])
        return get_result(data=mind_map)
    except PermissionError:
        return _error("No authorization for the search app.", RetCode.AUTHENTICATION_ERROR)
    except ValueError:
        return _error("Invalid mind map configuration.")
    except Exception as exc:
        logger.error("Mind map generation failed (%s)", type(exc).__name__)
        return _error("Internal server error")


@router.post("/chat/recommendation", summary="Generate related questions")
async def recommendation(
    request: RelatedQuestionsRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    try:
        req = request.model_dump()
        question = req.get("question")
        if not isinstance(question, str) or not question.strip():
            return _error("`question` is required.")

        search_id = req.get("search_id", "")
        if not isinstance(search_id, str) or search_id != search_id.strip():
            return _error("`search_id` must be a search identifier.")
        model_tenant_id = tenant_id
        search_config: dict[str, Any] = {}
        if search_id:
            model_tenant_id, search_config = await db.run_sync(_search_configuration, search_id, tenant_id)  # TODO(async-phase4)

        chat_id = search_config.get("chat_id", "")
        if chat_id != "" and parse_model_id(chat_id) is None:
            return _error("Invalid search model reference.")
        try:
            gen_conf = search_generation(search_config)
        except ValueError:
            return _error("Invalid search generation configuration.")
        if chat_id:
            chat_config = await db.run_sync(lambda s: get_model_config_by_type_and_name(s, model_tenant_id, LLMType.CHAT.value, chat_id))  # TODO(async-phase4)
        else:
            chat_config = await db.run_sync(lambda s: get_tenant_default_model_by_type(s, model_tenant_id, LLMType.CHAT))  # TODO(async-phase4)

        def build_bundle(s: Session) -> LLMBundle:
            bundle = LLMBundle(s, model_tenant_id, chat_config)
            bundle.db = None  # run_sync 的 facade 不得逸出 greenlet（AGENTS.md 规约）
            return bundle

        chat_mdl = await db.run_sync(build_bundle)  # TODO(async-phase4)

        prompt = load_prompt("related_question")
        related_terms = await generate_related_questions(chat_mdl.async_chat, question, prompt, gen_conf)
        return get_result(data=related_terms)
    except PermissionError as error:
        return _error(str(error), RetCode.AUTHENTICATION_ERROR)
    except Exception as e:
        logger.exception(e)
        return _error("Internal server error")


@router.post("/chats/{chat_id}/sessions", summary="Create chat session")
async def create_session(
    chat_id: str,
    request: CreateSessionRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    def _create(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _error("no authorization", RetCode.AUTHENTICATION_ERROR)

        try:
            req = request.model_dump(exclude_unset=True)
            dialog = DialogService.get_by_id(s, chat_id)
            if not dialog:
                return _error("chat not found")

            name = req.get("name", "New session")
            if not isinstance(name, str) or not name.strip():
                return _error("`name` can not be empty")
            name = name.strip()[:255]

            conv = {
                "id": get_uuid(),
                "dialog_id": chat_id,
                "name": name,
                "message": [{"role": "assistant", "content": (dialog.prompt_config or {}).get("prologue", "")}],
                # user_id 一律取认证身份,不收 body(会话归属可被伪造)
                "user_id": tenant_id,
                "reference": [],
            }
            ConversationService.save(s, **conv)
            saved = ConversationService.get_by_id(s, conv["id"])
            if not saved:
                return _error("fail to create a session")
            return get_result(data=build_session_response(saved))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_create)  # TODO(async-phase4)


@router.get("/chats/{chat_id}/sessions", summary="List chat sessions", dependencies=[Depends(parse_pagination)])
async def list_sessions(
    chat_id: str,
    id: str | None = Query(None, description="Session ID filter"),
    name: str | None = Query(None, description="Session name filter"),
    page: PageQuery = 1,
    page_size: PageSizeQuery = 30,
    orderby: str = Query("create_time", description="Sort field"),
    desc: bool = Query(True, description="Sort descending"),
    user_id: str | None = Query(None, description="Session user ID filter"),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    if orderby not in {"create_time", "update_time", "name"}:
        return _error(f"invalid orderby field: {orderby}", RetCode.ARGUMENT_ERROR)

    def _list(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _error("no authorization", RetCode.AUTHENTICATION_ERROR)

        try:
            sessions = ConversationService.get_list(s, chat_id, page, page_size, orderby, desc, id, name, user_id)
            return get_result(data=[build_session_response(session) for session in sessions])
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_list)  # TODO(async-phase4)


@router.get("/chats/{chat_id}/sessions/{session_id}", summary="Get chat session")
async def get_session(
    chat_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    def _get(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _error("no authorization", RetCode.AUTHENTICATION_ERROR)

        try:
            conv = ConversationService.get_by_id(s, session_id)
            if not conv:
                return _error("session not found")
            if conv.dialog_id != chat_id:
                return _error("session does not belong to this chat")

            dialog = DialogService.get_by_id(s, chat_id)
            result = build_session_response(conv)
            result["avatar"] = dialog.icon if dialog else ""
            references = result.get("reference") or []
            if isinstance(references, list):
                for ref in references:
                    if isinstance(ref, dict):
                        ref["chunks"] = chunks_format(ref)
            return get_result(data=result)
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_get)  # TODO(async-phase4)


@router.patch("/chats/{chat_id}/sessions/{session_id}", summary="Update chat session")
async def update_session(
    chat_id: str,
    session_id: str,
    request: UpdateSessionRequest = Body(default_factory=UpdateSessionRequest),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    def _update(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _error("no authorization", RetCode.AUTHENTICATION_ERROR)

        try:
            req = request.model_dump(exclude_unset=True)
            if not ConversationService.query(s, id=session_id, dialog_id=chat_id):
                return _error("session not found")
            if "message" in req or "messages" in req:
                return _error("`messages` cannot be changed")
            if "reference" in req:
                return _error("`reference` cannot be changed")

            # Keep the strict unknown-field contract before constructing SQL.
            # Recognized identity fields retain their existing filtering below.
            unknown = set(req).difference(ConversationService.model.__table__.columns.keys(), {"chat_id"})
            if unknown:
                return _error(f'Unrecognized field name: "{sorted(unknown)[0]}"', RetCode.EXCEPTION_ERROR)

            name = req.get("name")
            if name is not None:
                if not isinstance(name, str) or not name.strip():
                    return _error("`name` can not be empty")
                req["name"] = name.strip()[:255]

            update_fields = {k: v for k, v in req.items() if k not in {"id", "dialog_id", "chat_id", "user_id"}}
            if update_fields and not ConversationService.update_by_id(s, session_id, update_fields):
                return _error("session not found")
            conv = ConversationService.get_by_id(s, session_id)
            if not conv:
                return _error("fail to update a session")
            return get_result(data=build_session_response(conv))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_update)  # TODO(async-phase4)


@router.delete("/chats/{chat_id}/sessions", summary="Delete chat sessions")
async def delete_sessions(
    raw_request: Request,
    chat_id: str,
    request: DeleteSessionsRequest = Body(default_factory=DeleteSessionsRequest),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
    user: Principal = Depends(async_current_user),
) -> Response:
    if not await db.run_sync(lambda s: _owned_chat_exists(s, tenant_id, chat_id)):  # TODO(async-phase4)
        return _error("no authorization", RetCode.AUTHENTICATION_ERROR)

    pairs = json.loads(await raw_request.body() or b"{}", object_pairs_hook=list)
    if not isinstance(pairs, list) or len(pairs) != len(request.model_fields_set):
        return JSONResponse(status_code=400, content={"code": 400, "message": "Duplicate selector"})

    try:
        session_ids = request.ids
        if not session_ids:
            if request.delete_all:
                session_ids = await db.run_sync(lambda s: [conv.id for conv in ConversationService.query(s, dialog_id=chat_id)])  # TODO(async-phase4)
                if not session_ids:
                    return get_result(data={})
            else:
                return get_result(data={})

        unique_ids, duplicate_messages = check_duplicate_ids(session_ids, "session")
        errors: list[str] = []
        success_count = 0
        cleanup_failed = False
        for sid in unique_ids:
            try:
                if not await ConversationService.delete_with_runtime_uploads(db, tenant_id=tenant_id, chat_id=chat_id, session_id=sid, owner_id=user.platform_user_id):
                    errors.append(f"The chat doesn't own the session {sid}")
                    continue
                success_count += 1
            except RuntimeUploadCleanupError:
                logger.exception("Session upload cleanup failed")
                cleanup_failed = True
                errors.append(f"Session {sid} upload cleanup could not be confirmed; retry deletion.")

        all_errors = errors + duplicate_messages
        if all_errors:
            if success_count > 0:
                return get_result(
                    data={"success_count": success_count, "errors": all_errors},
                    retmsg=f"Partially deleted {success_count} sessions with {len(all_errors)} errors",
                )
            return _error("; ".join(all_errors), RetCode.EXCEPTION_ERROR if cleanup_failed else RetCode.DATA_ERROR)
        return get_result(data=True)
    except Exception as e:
        await db.rollback()
        logger.exception(e)
        return _error("Internal server error")


@router.delete(
    "/chats/{chat_id}/sessions/{session_id}/messages/{msg_id}",
    summary="Delete chat session message",
)
async def delete_session_message(
    chat_id: str,
    session_id: str,
    msg_id: str,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    def _delete(s: Session) -> Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _error("no authorization", RetCode.AUTHENTICATION_ERROR)

        try:
            conv = ConversationService.get_for_update(s, chat_id, session_id)
            if not conv or conv.dialog_id != chat_id:
                return _error("session not found")

            payload = deepcopy(conv.to_dict())
            messages = _stored_session_messages(payload.get("message"))
            if not _unique_answer(messages, msg_id):
                return _error("Message not found!")
            references = payload.get("reference")
            if references is None:
                references = []
            if not isinstance(references, list):
                return _error("Invalid stored references")
            for index, msg in enumerate(messages):
                if not index or msg.get("id") != msg_id or msg.get("role") != "assistant":
                    continue
                if messages[index - 1].get("role") != "user" or messages[index - 1].get("id") != msg_id:
                    return _error("Invalid message pair.")
                slot = _reference_slot(messages, index)
                del messages[index - 1 : index + 1]
                if slot < len(references):
                    references.pop(slot)
                break
            else:
                return _error("Message not found!")
            payload["reference"] = references
            ConversationService.update_by_id(s, payload["id"], {"message": payload["message"], "reference": references})
            return get_result(data=build_session_response(payload))
        except Exception as e:
            logger.exception(e)
            return _error("Internal server error")

    return await db.run_sync(_delete)  # TODO(async-phase4)


@router.put(
    "/chats/{chat_id}/sessions/{session_id}/messages/{msg_id}/feedback",
    summary="Update chat session message feedback",
)
async def update_message_feedback(
    chat_id: str,
    session_id: str,
    msg_id: str,
    request: ChatRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    def _load_payload(s: Session) -> dict[str, Any] | Response:
        if not _owned_chat_exists(s, tenant_id, chat_id):
            return _error("no authorization", RetCode.AUTHENTICATION_ERROR)
        conv = ConversationService.get_for_update(s, chat_id, session_id)
        if not conv or conv.dialog_id != chat_id:
            return _error("session not found")
        # JSON attributes may still alias the ORM instance. Only detached data
        # may enter the worker; the request session stays on its greenlet.
        return deepcopy(conv.to_dict())

    try:
        payload = await db.run_sync(_load_payload)  # TODO(async-phase4)
        if isinstance(payload, Response):
            return payload
        req = request.model_dump(exclude_unset=True)
        thumbup = req.get("thumbup")
        if not isinstance(thumbup, bool):
            return _error("thumbup must be a boolean")
        # Chunk feedback opens its own SQL connection and calls the synchronous
        # document store. run_sync cannot offload either of those operations.
        feedback = req.get("feedback", "")
        if not isinstance(feedback, str):
            return _error("feedback must be a string")
        if not await asyncio.to_thread(apply_feedback_to_session_payload, tenant_id, payload, msg_id, thumbup, feedback):
            return _error("Message not found!")
        await db.run_sync(lambda s: ConversationService.update_by_id(s, payload["id"], {"message": payload["message"]}))  # TODO(async-phase4)
        return get_result(data=build_session_response(payload))
    except Exception as e:
        logger.exception(e)
        return _error("Internal server error")


@router.post("/chat/completions", summary="Chat completion")
async def session_completion(
    request: SessionCompletionRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    """聊天补全统一入口。

    - 无 chat_id:直连 LLM 聊天(临时默认 dialog,不落库);
    - 有 chat_id 无 session_id:默认自动创建会话。临时对比需完整传入历史及 store_history_messages=false，不写入会话;
    - 两者齐全:在既有会话上补全;
    - 仅有 session_id:参数错误。
    - 普通会话默认追加最新 user 消息，显式 pass_all_history_messages 使用提交的分支历史。临时对比不传此字段。
    - doc_ids 只限定本次提问的检索范围，随该条 user 消息保存。
    """
    req = request.model_dump(exclude_unset=True)
    raw_messages = req.pop("messages", None)
    question = req.pop("question", None)
    files = req.pop("files", None)
    if raw_messages is None:
        if question is None:
            return _error("Either `messages` or `question` is required.", RetCode.ARGUMENT_ERROR)
        raw_messages = [{"role": "user", "content": question}]
    # A client may branch the conversation but cannot declare server-generated attachments.
    for message in raw_messages:
        message.pop(GENERATED_FILES, None)
    if files is not None:
        raw_messages[-1]["files"] = files
    # Kept on the question, so the saved session shows what each answer was limited to.
    if doc_ids := req.pop("doc_ids", None):
        raw_messages[-1]["doc_ids"] = doc_ids.split(",")
    messages = _model_messages(raw_messages)
    if not messages:
        return _error("No valid messages found!")
    if not messages[-1].get("id"):
        messages[-1]["id"] = get_uuid()
    message_id = messages[-1]["id"]
    chat_id = req.pop("chat_id", "") or ""
    session_id = req.pop("session_id", "") or ""
    session_id = session_id or req.pop("conversation_id", "") or ""
    req.pop("conversation_id", None)
    pass_all_history_messages = req.pop("pass_all_history_messages", False)
    store_history = req.pop("store_history_messages", True)
    # Identity is always resolved from the request's authenticated credential.
    req.pop("user_id", None)
    chat_model_id = req.pop("llm_id", "")
    stream_mode = req.pop("stream", True)
    legacy = req.pop("legacy", False)
    text_only = req.pop("audio_output", "configured") == "none"

    chat_model_config = pop_generation_config(req)
    if (thinking := req.pop("thinking", None)) is not None:
        chat_model_config["thinking"] = "disabled" if thinking == "default" else thinking

    if session_id and not chat_id:
        return _error("`chat_id` is required when `session_id` is provided")

    try:
        conv = None
        new_session = bool(chat_id and not session_id)
        if chat_id:
            if not await db.run_sync(lambda s: _owned_chat_exists(s, tenant_id, chat_id)):  # TODO(async-phase4)
                return _error("no authorization", RetCode.AUTHENTICATION_ERROR)
            dialog = await db.run_sync(lambda s: DialogService.get_by_id(s, chat_id))  # TODO(async-phase4)
            if not dialog:
                return _error("chat not found")
            if messages[-1].get("doc_ids") and not dialog.kb_ids:
                return _error("This chat has no datasets to select documents from.")
            if session_id:
                conv = await db.run_sync(lambda s: ConversationService.get_by_id(s, session_id))  # TODO(async-phase4)
                if not conv:
                    return _error("session not found")
                if conv.dialog_id != chat_id:
                    return _error("session does not belong to this chat")
            else:
                # user_id 一律取认证身份,不收 body(会话归属可被伪造)
                conv = await db.run_sync(lambda s: _create_session_for_completion(s, chat_id, dialog, tenant_id))  # TODO(async-phase4)
                session_id = conv.id if store_history else ""
            if session_id and not new_session:
                stored_session = deepcopy(_model_to_dict(conv))
                stored_session["message"] = _stored_session_messages(stored_session.get("message"))
                conv = _CompletionSession(**stored_session)
            for message in raw_messages:
                if message.get("files"):
                    message["files"] = await FileService.resolve_runtime_uploads(tenant_id, [file["id"] for file in message["files"]])
            if not store_history or pass_all_history_messages:
                old_answers = [message for message in _model_messages(conv.message or []) if message["role"] == "assistant"]
                known_references = {message["id"]: reference for message, reference in zip(old_answers, conv.reference or [], strict=False) if message.get("id")}
                conv.reference = [deepcopy(known_references.get(message.get("id"), {"chunks": [], "doc_aggs": []})) for message in messages if message["role"] == "assistant"]
                conv.message = deepcopy(raw_messages)
                known_images = {
                    (answer["id"], answer["content"]): answer[GENERATED_FILES]
                    for answer in old_answers
                    if isinstance(answer.get("id"), str) and isinstance(answer.get("content"), str) and isinstance(answer.get(GENERATED_FILES), list)
                }
                for answer in conv.message:
                    if answer.get("role") == "assistant" and (published := known_images.pop((answer.get("id"), answer.get("content")), None)):
                        answer[GENERATED_FILES] = deepcopy(published)
            else:
                conv.message = deepcopy(conv.message or []) + [deepcopy(messages[-1])]
                conv.reference = deepcopy(conv.reference or [])
            messages = [{key: value for key, value in message.items() if key != GENERATED_FILES} for message in _model_messages(conv.message)]
            conv.reference.append({"chunks": [], "doc_aggs": []})
        else:
            for message in raw_messages:
                if message.get("files"):
                    message["files"] = await FileService.resolve_runtime_uploads(tenant_id, [file["id"] for file in message["files"]])
            dialog = await db.run_sync(lambda s: _build_default_completion_dialog(s, tenant_id, chat_model_id))  # TODO(async-phase4)

        # Downstream generation may adjust JSON settings (for example token caps).
        # Keep both those edits and request overrides outside the persisted ORM.
        dialog = Dialog(**deepcopy(_model_to_dict(dialog)))
        if text_only:
            dialog.prompt_config = {**(dialog.prompt_config or {}), "tts": False}
        if chat_model_id:
            try:
                override_model_types = await db.run_sync(lambda s: resolve_model_type(s, dialog.tenant_id, chat_model_id))  # TODO(async-phase4)
                model_type = LLMType.IMAGE2TEXT.value if "image2text" in override_model_types else LLMType.CHAT.value
                override_model_config = await db.run_sync(lambda s: get_model_config_by_type_and_name(s, dialog.tenant_id, model_type, chat_model_id))  # TODO(async-phase4)
            except Exception:
                return _error(f"Cannot use specified model {chat_model_id}.")
            dialog.llm_id = chat_model_id
            dialog.tenant_llm_id = override_model_config.get("id")
        elif not dialog.llm_id:
            default_model = await db.run_sync(lambda s: get_tenant_default_model_by_type(s, dialog.tenant_id, LLMType.CHAT.value))  # TODO(async-phase4)
            dialog.llm_id = dialog.tenant_llm_id = default_model["id"]
        merge_generation_config(dialog, chat_model_config)
        # merge_generation_config makes a request-local copy of saved settings.
        # Keep existing native options intact when no override was supplied.
        mode = dialog.llm_setting.get("thinking")
        if mode is None or mode == "default" or isinstance(mode, bool):
            dialog.llm_setting["thinking"] = "enabled" if mode is True else "disabled"
        req["session_id"] = session_id or None
        req["trace_user_id"] = tenant_id

        def _format_answer(ans: dict[str, Any]) -> dict[str, Any]:
            formatted = structure_answer(conv, ans, message_id, session_id)
            if chat_id:
                formatted["chat_id"] = chat_id
            return formatted

        async def persist_answer() -> None:
            if not store_history or conv is None:
                return
            payload = conv.to_dict()
            if new_session:
                await db.run_sync(lambda s: ConversationService.save(s, **payload))  # TODO(async-phase4)
            elif not await db.run_sync(lambda s: ConversationService.update_by_id(s, conv.id, payload)):  # TODO(async-phase4)
                raise RuntimeError("Session could not be saved.")

        async def stream_response() -> AsyncIterator[str]:
            answered = False
            answer_parts: list[str] = []
            final_answer: dict[str, Any] | None = None
            try:
                async with aclosing(async_chat(dialog, messages, db, True, **req)) as answers:
                    async for ans in answers:
                        answer = ans.get("answer")
                        starts_thinking = ans.get("start_to_think")
                        ends_thinking = ans.get("end_to_think")
                        answered = answered or (isinstance(answer, str) and not starts_thinking and not ends_thinking)
                        chunk = _format_answer(ans)
                        if ans.get("final"):
                            if legacy:
                                final_answer = chunk
                                continue
                            # The final text may add citations or replace the streamed text.
                            # Persist the original final answer and omit its wire text only if already sent.
                            if answer and answer == "".join(answer_parts):
                                chunk = {**chunk, "answer": ""}
                        else:
                            text = "<think>" if starts_thinking else "</think>" if ends_thinking else answer
                            if text:
                                answer_parts.append(text)
                            if legacy:
                                if not text and not chunk.get("audio_binary"):
                                    continue
                                chunk = {**chunk, "answer": "".join(answer_parts)}
                                chunk.pop("start_to_think", None)
                                chunk.pop("end_to_think", None)
                        yield "data:" + json.dumps(sanitize_chat_json({"code": 0, "message": "", "data": chunk}), ensure_ascii=False, allow_nan=False) + "\n\n"
                if not answered:
                    raise RuntimeError("Chat completion returned no answer.")
                if final_answer is not None:
                    final_chunk = {**final_answer, "answer": final_answer.get("answer") or "".join(answer_parts)}
                    final_chunk.pop("start_to_think", None)
                    final_chunk.pop("end_to_think", None)
                    yield "data:" + json.dumps(sanitize_chat_json({"code": 0, "message": "", "data": final_chunk}), ensure_ascii=False, allow_nan=False) + "\n\n"
                await persist_answer()
            except asyncio.CancelledError:
                await db.rollback()
                raise
            except Exception as e:
                await db.rollback()
                # A search tool may report the provider URL, query or private
                # excerpts in its exception. Keep these out of logs and SSE.
                if _research_depth((dialog.prompt_config or {}).get("reasoning"), req.get("reasoning")):
                    logger.error("Research request failed (%s)", type(e).__name__)
                    detail = "Research request failed."
                else:
                    logger.exception(e)
                    detail = str(e)
                yield (
                    "data:"
                    + json.dumps(
                        {
                            "code": 500,
                            "message": detail,
                            "data": {"answer": "**ERROR**: " + detail, "reference": []},
                        },
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
                return
            yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"

        if stream_mode:
            resp = AgentStreamingResponse(stream_response(), keep_alive_seconds=None, media_type="text/event-stream")
            resp.headers["Cache-control"] = "no-cache"
            resp.headers["Connection"] = "keep-alive"
            resp.headers["X-Accel-Buffering"] = "no"
            resp.headers["Content-Type"] = "text/event-stream; charset=utf-8"
            return resp

        answer = None
        async with aclosing(async_chat(dialog, messages, db, False, **req)) as answers:
            async for ans in answers:
                answer = _format_answer(ans)
                break
        if answer is None:
            raise RuntimeError("Chat completion returned no answer.")
        response = get_result(data=sanitize_chat_json(answer))
        await persist_answer()
        return response
    except RuntimeAttachmentError as e:
        await db.rollback()
        return _error(str(e), RetCode.ARGUMENT_ERROR)
    except asyncio.CancelledError:
        await db.rollback()
        raise
    except Exception as e:
        await db.rollback()
        logger.exception(e)
        return _error("Internal server error")
