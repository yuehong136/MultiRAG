"""Canonical RESTful agent management and runtime API."""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import hmac
import inspect
import ipaddress
import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from functools import partial
from typing import Annotated, Any, Literal
from uuid import uuid4

import jwt
from anyio import CancelScope
from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, BeforeValidator, Field, field_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.convertors import StringConvertor, register_url_convertor
from starlette.datastructures import UploadFile as FormUploadFile
from starlette.types import Message

from api.apps import manager
from api.apps.services.agent_background_tasks import start_agent_task
from api.apps.services.agent_db_probe import DatabaseProbePolicyError, probe_database
from api.apps.services.agent_file_auth import read_agent_download, require_agent_file_user, require_agent_upload_owner
from api.apps.services.canvas_replica_service import CanvasReplicaService
from api.apps.services.document_file_http import DocumentFileRoute
from api.db import VALID_CANVAS_CATEGORIES, CanvasCategory
from api.db.db_models import API4Conversation, User, UserCanvas, UserCanvasVersion, async_db_connection, get_async_db, get_db
from api.db.services.agent_execution_service import execution_context, save_agent_session, save_agent_session_turn
from api.db.services.canvas_service import (
    API4ConversationService,
    CanvasTemplateService,
    InvalidLogMessageID,
    PublishedAgentVersionUnavailable,
    UserCanvasService,
    agent_event_error,
    completion_openai,
    is_ingestion_canvas,
    prepare_agent_run,
    read_canvas_logs,
    require_agent_access,
)
from api.db.services.canvas_service import (
    completion as agent_completion,
)
from api.db.services.document_file_service import DocumentFileUnavailable, read_generated_attachment
from api.db.services.file_service import FileService, RuntimeAttachmentError, RuntimeUploadCleanupError, UploadInfoArgumentError, UploadInfoCleanupError
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.runtime_attachment_service import GENERATED_FILES, RuntimeAttachmentService
from api.db.services.task_cancellation_service import bind_canvas_task, require_canvas
from api.db.services.task_service import CANVAS_DEBUG_DOC_ID, queue_dataflow
from api.db.services.user_canvas_version import UserCanvasVersionService
from api.db.services.user_service import TenantService
from api.identity.mcp_delegation.contracts import DelegationErrorCode, McpDelegationError
from api.run_platform.reading import Holding, holding
from api.utils.agent_completion import BUILDER_ONLY_EVENTS, TOOL_EVENTS, AgentCompletionAccumulator, normalize_agent_event, public_agent_event
from api.utils.agent_streaming import AgentStreamingResponse
from api.utils.api_utils import BusinessError, Principal, async_current_user, get_data_error_result, get_json_result, server_error_response
from api.utils.browser_fetch import BrowserFetchError
from api.utils.compiler_selector import validate_compiler_selectors
from api.utils.file_response import apply_download_file_response_headers, apply_preview_file_response_headers, resolve_attachment_content_type
from api.utils.pagination_utils import PageQuery, PageSizeQuery, parse_pagination
from common.constants import RetCode
from common.misc_utils import get_uuid
from core.utils.task_runtime import finish_runtime, require_runtime_finish


class _CanvasID(StringConvertor):
    # A retired collection action is not a canvas ID. Otherwise the dynamic
    # GET/PUT/DELETE routes match it partially and turn POST into a 405.
    regex = r"(?!rerun$)[^/]+"


register_url_convertor("canvas_id", _CanvasID())
router = APIRouter()


async def _require_canvas_access(
    canvas_id: str,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> UserCanvas:
    """Bind the path and authenticated caller explicitly before handler work."""
    try:
        return await require_agent_access(db, canvas_id, user.id)
    except (LookupError, PermissionError) as error:
        raise BusinessError("Make sure you have permission to access the agent.", RetCode.OPERATING_ERROR) from error


def _mcp_delegation_error_response(error: McpDelegationError) -> JSONResponse:
    """Report a safe delegation refusal before sending streaming headers."""
    message = "MCP delegation rejected."
    if error.code is DelegationErrorCode.CONTEXT_REQUIRED:
        message = "This MCP server requires an authenticated run context with a verified published Agent revision or an authorized development snapshot; this run has no complete delegation context."
    unavailable = error.code in {DelegationErrorCode.SNAPSHOT_INVALID, DelegationErrorCode.TOKEN_ISSUANCE_FAILED}
    return JSONResponse(
        status_code=503 if unavailable else 403,
        headers={"Cache-Control": "no-store"},
        content={"retcode": RetCode.EXCEPTION_ERROR if unavailable else RetCode.OPERATING_ERROR, "retmsg": message, "data": False, "error_code": error.code.value},
    )


# ==================== Pydantic Models ====================


class UpdateAgentTagsRequest(BaseModel):
    model_config = {"extra": "forbid"}
    tags: str | list[str] = Field(..., description="Comma-separated tags or a list of tag strings; empty clears tags")


def _normalize_canvas_permission(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Canvas permission must be me or team.")
    return value.strip().lower()


CanvasPermission = Annotated[Literal["me", "team"], BeforeValidator(_normalize_canvas_permission)]


class SaveCanvasRequest(BaseModel):
    id: str | None = Field(None, description="Canvas ID，更新时必填")
    dsl: str | dict = Field(..., description="Canvas DSL配置")
    title: str = Field(..., description="Canvas标题")
    description: str | None = Field(None, description="描述")
    avatar: str | None = Field(None, description="头像URL")
    permission: CanvasPermission = Field("me", description="权限设置")
    canvas_type: str | None = Field("", max_length=32, description="Canvas label; independent of execution category")
    canvas_category: str | None = Field(None, description="Canvas类别")
    release: bool | str = Field(default="", description="是否发布")


class UpdateAgentRequest(BaseModel):
    dsl: str | dict | None = None
    title: str | None = None
    description: str | None = None
    avatar: str | None = None
    permission: CanvasPermission = Field("me", description="省略时保留画布当前权限")
    canvas_type: str | None = Field(None, max_length=32, description="Canvas label; empty clears, omitted preserves")
    canvas_category: str | None = None
    release: bool | None = None

    @field_validator("release", mode="before", json_schema_input_type=bool | str | None)
    @classmethod
    def normalize_release(cls, value: Any) -> bool | None:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1"}:
                return True
            if normalized in {"false", "0", ""}:
                return False
        raise ValueError("release must be a boolean or true/false/1/0 string.")


class RemoveCanvasRequest(BaseModel):
    canvas_ids: list[str] = Field(..., description="要删除的Canvas ID列表")


class CompletionRequest(BaseModel):
    id: str = Field(..., description="Canvas ID")
    query: str | None = Field("", description="查询文本")
    files: list[dict] | None = Field([], description="文件列表")
    inputs: dict | None = Field({}, description="输入参数")
    user_id: str | None = Field(None, description="用户ID")


class ResetRequest(BaseModel):
    id: str = Field(..., description="Canvas ID")


class DebugRequest(BaseModel):
    params: dict = Field(..., description="调试参数")


class TestDBConnectRequest(BaseModel):
    db_type: str = Field(..., description="数据库类型")
    database: str = Field(..., description="数据库名")
    username: str = Field(..., description="用户名")
    host: str = Field(..., description="主机地址")
    port: int = Field(..., description="端口号")
    password: str = Field(..., description="密码")


def _normalize_agent_reference_entry(reference: Any) -> dict[str, Any]:
    if not isinstance(reference, dict):
        return {"chunks": [], "doc_aggs": []}
    chunks = reference.get("chunks", reference.get("reference", []))
    doc_aggs = reference.get("doc_aggs", [])
    return {"chunks": chunks if isinstance(chunks, (dict, list)) else [], "doc_aggs": doc_aggs if isinstance(doc_aggs, list) else []}


def _normalize_agent_reference_chunk(chunk: Any) -> dict[str, Any] | None:
    if not isinstance(chunk, dict):
        # Stored legacy references may contain opaque chunk IDs instead of
        # metadata. Keep those IDs, including numeric zero, without treating
        # null, booleans or arbitrary JSON containers as citations.
        if not ((isinstance(chunk, str) and chunk.strip()) or type(chunk) is int):
            return None
        return {"id": chunk, "content": str(chunk), "document_id": None, "document_name": None, "dataset_id": None, "image_id": None, "positions": None}
    return {
        "id": chunk.get("chunk_id", chunk.get("id")),
        "content": chunk.get("content_with_weight", chunk.get("content")),
        "document_id": chunk.get("doc_id", chunk.get("document_id")),
        "document_name": chunk.get("docnm_kwd", chunk.get("document_name")),
        "dataset_id": chunk.get("kb_id", chunk.get("dataset_id")),
        "image_id": chunk.get("image_id", chunk.get("img_id")),
        "positions": chunk.get("positions", chunk.get("position_int")),
        **{key: chunk[key] for key in ("doc_type", "doc_type_kwd") if key in chunk},
    }


def _normalize_agent_session(conversation: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(conversation)
    normalized["messages"] = normalized.pop("message", normalized.get("messages", [])) or []
    for message in normalized["messages"]:
        message.pop("prompt", None)
    normalized["agent_id"] = normalized.pop("dialog_id", normalized.get("agent_id"))

    references = normalized.pop("reference", [])
    if isinstance(references, dict):
        if "chunks" in references or "reference" in references or "doc_aggs" in references:
            references = [references]
        else:
            # Only decimal turn keys belong to the legacy numeric map.
            turns = [(str(key), value) for key, value in references.items() if str(key).isascii() and str(key).isdecimal()]
            references = [value for _, value in sorted(turns, key=lambda item: (len(item[0].lstrip("0")), item[0].lstrip("0")))]
    references = [_normalize_agent_reference_entry(reference) for reference in references] if isinstance(references, list) else []
    assistant_messages = [message for index, message in enumerate(normalized["messages"]) if index != 0 and message.get("role") == "assistant"]
    for message, reference in zip(assistant_messages, references or []):
        chunks = reference.get("chunks", [])
        items = chunks.items() if isinstance(chunks, dict) else enumerate(chunks) if isinstance(chunks, list) else []
        normalized_references = []
        source_ids = []
        keyed = isinstance(chunks, dict)
        for citation_id, chunk in items:
            item = _normalize_agent_reference_chunk(chunk)
            if item is None:
                continue
            if isinstance(chunks, list) and isinstance(chunk, dict):
                explicit_id = chunk.get("citation_id")
                if (isinstance(explicit_id, str) and explicit_id.strip()) or type(explicit_id) is int:
                    citation_id = explicit_id
                    keyed = True
            source_ids.append(str(citation_id))
            normalized_references.append(item)
        # Filtering malformed list entries must not rebind later [ID:n] markers.
        if keyed or any(source_id != str(index) for index, source_id in enumerate(source_ids)):
            for item, source_id in zip(normalized_references, source_ids, strict=True):
                item["citation_id"] = source_id
        message["reference"] = normalized_references
    return normalized


# ==================== API Endpoints ====================


@router.get("/agents/templates", summary="获取Canvas模板列表", response_description="成功获取模板列表")
def templates(db: Session = Depends(get_db), user: User = Depends(manager)) -> JSONResponse:
    """
    获取所有Agent类型的Canvas模板

    概要：返回系统预定义的Canvas模板列表，用户可以基于这些模板快速创建新的Canvas。

    返回：
    - list: Canvas模板列表，每个模板包含：
        - id: 模板ID
        - title: 模板标题
        - description: 模板描述
        - dsl: 模板DSL配置
        - avatar: 模板图标
        - canvas_category: 模板类别

    功能：
    1. 查询所有Agent类别的模板
    2. 返回模板详细信息

    业务场景：
    - 用户创建新Canvas时选择模板
    - 快速复制常用配置
    - 学习Canvas的DSL结构
    """
    # Binding an active slot is an explicit choice made when creating a copy.
    return get_json_result(data=[row.to_dict() for row in CanvasTemplateService.list_templates(db)])


def _held_by_runs(held: Holding) -> JSONResponse:
    reason = f"This agent has {held.running} unfinished reliable runs and {held.unsettled} actions with an unknown outcome."
    return get_json_result(data={"running": held.running, "unsettled": held.unsettled}, retmsg=reason, retcode=RetCode.OPERATING_ERROR)


@router.delete("/agents/{agent_id:canvas_id}", summary="删除Canvas", response_description="成功删除Canvas")
async def rm(agent_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    """
    删除Canvas

    概要：删除指定的Canvas及其全部会话，只有Canvas所有者有权限执行此操作。

    返回：
    - dict: 操作结果
        - data: True 表示删除成功

    功能：
    1. 验证用户是Canvas的所有者
    2. 逐个删除它的会话：先确认删除该会话独占的运行时文件（用户上传的附件、工具生成的图片），再删会话
    3. 删除Canvas

    异常处理：
    - 如果用户无权限，返回 OPERATING_ERROR
    - 有未结束的可靠运行，或有结果不明的动作时（包括团队成员发起的），返回 OPERATING_ERROR，data 给出数量
    - 文件清理无法确认时返回 EXCEPTION_ERROR：已清理的会话已删除，其余会话和Canvas保留，可重试

    注意：
    - 删除操作不可逆
    - Canvas删除后没有接口能再打开或删除它的会话，所以会话随Canvas一起删除
    - 版本快照不在此接口删除
    """
    owned = select(UserCanvas.user_id).where(UserCanvas.id == agent_id, UserCanvas.user_id == user.id)
    owner_id = await db.scalar(owned)
    held = await holding(db, owner_id, agent_id) if owner_id is not None else None
    await db.rollback()
    if owner_id is None:
        return get_json_result(data=False, retmsg="Only owner of canvas authorized for this operation.", retcode=RetCode.OPERATING_ERROR)
    if held:
        return _held_by_runs(held)
    try:
        await RuntimeAttachmentService.delete_agent_sessions(db, agent_id=agent_id, agent_owner_id=owner_id, deleter_id=user.platform_user_id)
    except RuntimeUploadCleanupError:
        logging.exception("Agent session file cleanup failed")
        return get_json_result(retcode=RetCode.EXCEPTION_ERROR, retmsg="Session file cleanup could not be confirmed; retry deletion.", data=False)
    try:
        # A run that was accepted since then shares this row. From here on no other can be.
        await db.scalar(owned.with_for_update())
        if held := await holding(db, owner_id, agent_id):
            await db.rollback()
            return _held_by_runs(held)
        await db.execute(delete(UserCanvas).where(UserCanvas.id == agent_id, UserCanvas.user_id == owner_id))
        await db.commit()
    except BaseException:
        await db.rollback()
        raise
    return get_json_result(data=True)


def _agent_title_conflict(error: Exception) -> bool:
    return isinstance(error, IntegrityError) and getattr(getattr(error.orig, "diag", None), "constraint_name", None) == "idx_user_canvas_user_category_title"


def _agent_title_exists(db: Session, owner_id: str, category: str, title: str, exclude_id: str | None = None) -> bool:
    # A new name has no row to lock. Serialize claims on that name through the insert/update commit.
    normalized = title.strip().lower()
    lock_scope = json.dumps(["agent-title", owner_id, category, normalized])
    db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(lock_scope, 0))))
    titles = select(UserCanvas.title).where(UserCanvas.user_id == owner_id, UserCanvas.canvas_category == category)
    if exclude_id is not None:
        titles = titles.where(UserCanvas.id != exclude_id)
    return any(existing is not None and existing.strip().lower() == normalized for existing in db.scalars(titles))


@router.post("/agents", summary="保存Canvas", response_description="成功保存Canvas")
def save(request_body: SaveCanvasRequest, db: Session = Depends(get_db), user: Any = Depends(manager)) -> JSONResponse:
    """
    创建或更新Canvas配置

    概要：保存Canvas的DSL配置、标题等信息，支持创建新Canvas或更新现有Canvas。

    参数：
    - **request_body**: 请求体
        - id: Canvas ID（更新时必填，创建时可选）
        - dsl: Canvas的DSL配置，可以是字符串或字典
        - title: Canvas标题
        - description: 描述（可选）
        - avatar: 头像URL（可选）
        - permission: 权限设置（可选）
        - canvas_category: Canvas类别（可选，默认为Agent）

    返回：
    - dict: 保存后的Canvas信息

    功能：
    1. **创建模式**（无id）：
       - 检查标题是否重复
       - 生成新的Canvas ID
       - 保存Canvas配置
       - 创建版本历史记录
    2. **更新模式**（有id）：
       - 验证用户权限
       - 更新Canvas配置
       - 创建版本历史记录
       - 清理旧版本（保留有限数量）

    DSL处理：
    - 如果DSL是字典，会自动转换为JSON字符串
    - 保存前会确保DSL格式正确

    版本管理：
    - 每次保存都会创建版本快照
    - 版本命名格式：{title}_{timestamp}
    - 自动清理过期版本

    权限要求：
    - 创建：任何登录用户都可创建
    - 更新：只有所有者可更新

    异常处理：
    - 如果标题重复，返回 "{title} already exists"
    - 如果保存失败，返回 "Fail to save canvas"
    - 如果无权限更新，返回 OPERATING_ERROR

    注意：
    - 标题会自动去除首尾空格
    - DSL配置会被序列化存储
    - 支持增量更新（只传需要更新的字段）
    """
    req = request_body.model_dump()
    if req.pop("id", None) is not None:
        return get_data_error_result(retmsg="Use PUT /agents/{agent_id} to update an agent.")
    req["release"] = bool(req.get("release", ""))
    req["canvas_type"] = req.get("canvas_type") or ""

    # 处理DSL格式
    try:
        req["dsl"] = CanvasReplicaService.normalize_dsl(req["dsl"])
        if req["release"]:
            validate_compiler_selectors(req["dsl"], required=True)
    except ValueError as e:
        return get_data_error_result(retmsg=str(e))

    cate = req.get("canvas_category") or CanvasCategory.Agent
    req["canvas_category"] = cate

    req["user_id"] = user.id
    req["title"] = req["title"].strip()
    if _agent_title_exists(db, user.id, cate, req["title"]):
        return get_data_error_result(retmsg=f"{req['title']} already exists.")
    req["id"] = get_uuid()
    try:
        if not UserCanvasService.save(db, **req):
            return get_data_error_result(retmsg="Fail to save canvas.")
    except IntegrityError as error:
        if _agent_title_conflict(error):
            return get_data_error_result(retmsg=f"{req['title']} already exists.")
        raise

    # 保存版本
    UserCanvasVersionService.save_or_replace_latest(
        db,
        user_canvas_id=req["id"],
        dsl=req["dsl"],
        title=UserCanvasVersionService.build_version_title(getattr(user, "nickname", user.id), req.get("title")),
        release=req.get("release"),
    )
    replica_ok = CanvasReplicaService.replace_for_set(
        canvas_id=req["id"],
        tenant_id=str(user.id),
        runtime_user_id=str(user.id),
        dsl=req["dsl"],
        canvas_category=req.get("canvas_category", cate),
        title=req.get("title", ""),
    )
    if not replica_ok:
        return get_data_error_result(retmsg="canvas saved, but replica sync failed.")
    return get_json_result(data=req)


@router.put("/agents/{agent_id:canvas_id}", summary="更新Agent", response_description="成功更新Agent")
def update_agent(
    agent_id: str,
    request_body: UpdateAgentRequest,
    db: Session = Depends(get_db),
    user: Any = Depends(manager),
) -> JSONResponse:
    updates = request_body.model_dump(exclude_unset=True, exclude_none=True)
    if "title" in updates:
        updates["title"] = updates["title"].strip()
    if "dsl" in updates:
        try:
            updates["dsl"] = CanvasReplicaService.normalize_dsl(updates["dsl"])
        except ValueError as error:
            return get_data_error_result(retmsg=str(error))

    save_snapshot = "dsl" in updates or "release" in updates
    try:
        # Serialize saves for this owner and keep the canvas and snapshot in one
        # request transaction; CommonService writes commit independently.
        current = db.scalar(select(UserCanvas).where(UserCanvas.id == agent_id, UserCanvas.user_id == user.id).with_for_update())
        if current is None:
            return get_json_result(data=False, retmsg="Only owner of canvas authorized for this operation.", retcode=RetCode.OPERATING_ERROR)
        if "permission" in updates and updates["permission"] == current.permission.strip().lower():
            updates.pop("permission")
        if not updates:
            return get_json_result(data={"update_time": current.update_time})

        title = updates.get("title", current.title) or ""
        category = updates.get("canvas_category", current.canvas_category)
        if ("title" in updates or "canvas_category" in updates) and _agent_title_exists(db, current.user_id, category, title, exclude_id=agent_id):
            return get_data_error_result(retmsg=f"{title} already exists.")
        if save_snapshot:
            updates.setdefault("release", False)
            try:
                dsl = CanvasReplicaService.normalize_dsl(updates.get("dsl", current.dsl))
                if updates["release"]:
                    validate_compiler_selectors(dsl, required=True)
            except ValueError as error:
                db.rollback()
                return get_data_error_result(retmsg=str(error))
            _, created = UserCanvasVersionService.save_or_replace_latest(
                db,
                user_canvas_id=agent_id,
                dsl=dsl,
                title=UserCanvasVersionService.build_version_title(getattr(user, "nickname", user.id), title),
                release=updates["release"],
                commit=False,
            )
            if created is None:
                raise RuntimeError("Failed to save agent version.")
        for key, value in updates.items():
            setattr(current, key, value)
        current.update_time = UserCanvasService.current_timestamp()
        current.update_date = UserCanvasService.current_datetime()
        # before_update may set the final timestamp during flush. Capture it
        # before commit releases the lock and expires the ORM instance.
        db.flush()
        saved_at = current.update_time
        db.commit()
    except Exception as error:
        db.rollback()
        if _agent_title_conflict(error):
            return get_data_error_result(retmsg=f"{title} already exists.")
        logging.exception("Failed to save agent %s", agent_id)
        return get_data_error_result(retmsg="Failed to save agent.")

    if save_snapshot:
        if not CanvasReplicaService.replace_for_set(
            canvas_id=agent_id,
            tenant_id=str(user.id),
            runtime_user_id=str(user.id),
            dsl=dsl,
            canvas_category=category,
            title=title,
        ):
            return get_data_error_result(retmsg="agent saved, but replica sync failed.")

    return get_json_result(data={"update_time": saved_at})


def get(canvas_id: str, db: Session = Depends(get_db), user: Any = Depends(manager)) -> JSONResponse:
    """
    获取指定Canvas的详细信息

    概要：根据Canvas ID查询并返回Canvas的完整配置信息。

    参数：
    - **canvas_id**: Canvas ID

    返回：
    - dict: Canvas详细信息

    权限要求：
    - 用户必须有权限访问该Canvas

    异常处理：
    - 如果Canvas不存在或无权限，返回 "canvas not found"
    """
    if not UserCanvasService.accessible(db, canvas_id, user.id):
        return get_data_error_result(retmsg="canvas not found.")

    exists, canvas = UserCanvasService.get_by_canvas_id(db, canvas_id)
    if not exists or not canvas:
        return get_data_error_result(retmsg="canvas not found.")
    from agent.dsl_migration import normalize_chunker_dsl

    canvas["dsl"] = normalize_chunker_dsl(canvas.get("dsl", {}))
    try:
        CanvasReplicaService.bootstrap(
            canvas_id=canvas_id,
            tenant_id=str(user.id),
            runtime_user_id=str(user.id),
            dsl=canvas.get("dsl"),
            canvas_category=canvas.get("canvas_category", CanvasCategory.Agent),
            title=canvas.get("title", ""),
        )
    except ValueError as e:
        return get_data_error_result(retmsg=str(e))

    # Get the last publication time (latest released version's update_time)
    last_publish_time = None
    versions = UserCanvasVersionService.list_by_canvas_id(db, canvas_id)
    if versions:
        released_versions = [v for v in versions if v.release]
        if released_versions:
            released_versions.sort(key=lambda x: x.update_time, reverse=True)
            last_publish_time = released_versions[0].update_time

    canvas["last_publish_time"] = last_publish_time

    if canvas.get("canvas_category") == CanvasCategory.DataFlow:
        datasets = KnowledgebaseService.query(db, pipeline_id=canvas_id)
        canvas["datasets"] = [{"id": dataset.id, "name": dataset.name, "avatar": dataset.avatar} for dataset in datasets]

    return get_json_result(data=canvas)


@router.post("/agents/chat/completions", summary="运行Canvas", response_description="成功执行Canvas")
async def run(request_body: dict[str, Any], db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> Response:
    """
    执行Canvas推理任务

    概要：运行指定的Canvas，支持Agent和DataFlow两种类型，使用SSE流式返回结果。

    参数：
    - **request_body**: 请求体
        - agent_id: Canvas ID
        - query: 查询文本（Agent模式使用）
        - files: 文件列表（DataFlow模式使用）
        - inputs: Begin 节点变量名到输入值的字典
        - release: true 选择发布版本；已有 session 始终恢复其首次执行版本
        - return_trace: true 在结果中包含节点执行 trace，并保存到会话消息
        - stream: 是否使用 SSE（默认 false）
        - audio_output: none 只返回文字，不为开了自动播放的 Message 合成语音；默认 configured
        - user_id: 实验用户标记（可选），不改变认证身份

    返回：
    - **Agent模式**: SSE流，实时返回推理过程
    - **DataFlow模式**: JSON，包含任务ID

    功能：
    1. **Agent模式**（canvas_category == Agent）：
       - 初始化Canvas
       - 流式执行推理
       - 实时返回结果（SSE格式）
       - 更新Canvas状态

    2. **DataFlow模式**（canvas_category == DataFlow）：
       - 创建Pipeline
       - 提交异步任务到队列
       - 返回任务ID用于追踪

    SSE事件格式：
    - data: {JSON对象}
    - event类型：message, message_end, error等
    - 包含session_id、content等字段

    权限要求：
    - 用户必须有权限访问该Canvas

    异常处理：
    - 如果无权限，返回 OPERATING_ERROR
    - 如果Canvas不存在，返回 "canvas not found"
    - Agent执行错误通过SSE返回错误事件
    - DataFlow错误直接返回错误信息

    注意：
    - Agent模式使用SSE流式响应，连接保持打开
    - DataFlow模式异步执行，不阻塞请求
    - 执行完成后会自动保存Canvas状态
    - 支持文件上传和多轮对话
    """
    req = dict(request_body)
    if req.get("chat_template_kwargs") is not None and not isinstance(req["chat_template_kwargs"], dict):
        return get_data_error_result(retmsg="chat_template_kwargs must be a JSON object or null.")
    if req.setdefault("audio_output", "configured") not in ("configured", "none"):
        return get_data_error_result(retmsg="audio_output must be configured or none.")
    if not req.get("stream", False):
        # The complete answer has no place for sound, so none is made.
        req["audio_output"] = "none"
    req.pop("run_context", None)
    req.pop("prepared_run", None)
    agent_id = req.pop("agent_id", None)
    openai_compatible = bool(req.pop("openai-compatible", False))
    if not agent_id:
        return get_data_error_result(retmsg="`agent_id` is required.")

    session_id = req.get("session_id")

    if openai_compatible:
        messages = req.pop("messages", [])
        if not messages:
            return get_data_error_result(retmsg="You must provide at least one message.")
        question = next((message.get("content", "") for message in reversed(messages) if message.get("role") == "user"), "")
        stream = bool(req.pop("stream", False))
        try:
            prepared = await prepare_agent_run(db, agent_id, user.id, session_id=req.get("session_id"), release_mode=str(req.get("release", "")).strip().lower() == "true", principal=user)
        except PermissionError as error:
            await db.rollback()
            return JSONResponse(status_code=403, content={"retcode": RetCode.OPERATING_ERROR, "retmsg": str(error), "data": False})
        except PublishedAgentVersionUnavailable as error:
            await db.rollback()
            return JSONResponse(status_code=409, content={"retcode": RetCode.DATA_ERROR, "retmsg": str(error), "data": False})
        except LookupError as error:
            await db.rollback()
            return JSONResponse(status_code=404, content={"retcode": RetCode.DATA_ERROR, "retmsg": str(error), "data": False})
        completion = completion_openai(
            db,
            user.id,
            agent_id,
            question,
            session_id=req.pop("session_id", None),
            stream=stream,
            prepared_run=prepared,
            **req,
        )
        try:
            first = await anext(completion)
        except McpDelegationError as error:
            await db.rollback()
            return _mcp_delegation_error_response(error)
        except StopAsyncIteration:
            return get_data_error_result(retmsg="Agent completion returned no response.")

        async def openai_events() -> AsyncGenerator[str, None]:
            try:
                yield str(first)
                async for event in completion:
                    yield str(event)
            finally:
                await completion.aclose()

        if stream:
            return AgentStreamingResponse(
                openai_events(),
                close_callback=completion.aclose,
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
            )
        await completion.aclose()
        return JSONResponse(content=first)

    if session_id or str(req.get("release", "")).strip().lower() == "true":
        return await exp_agent_completion(agent_id, req, db, user)

    req["id"] = agent_id
    if any(req.get(field) is not None and not isinstance(req[field], str) for field in ("query", "question", "name")):
        return get_data_error_result(retmsg="query, question and name must be strings or null.")
    query = req.get("query") or req.get("question") or ""
    files = req.get("files", [])
    inputs = req.get("inputs", {})
    tenant_id = str(user.id)
    runtime_user_id = req.get("user_id") or tenant_id
    user_id = str(runtime_user_id)

    if not await db.run_sync(lambda s: UserCanvasService.accessible(s, req["id"], tenant_id)):  # TODO(async-phase4)
        return get_json_result(data=False, retmsg="Only owner of canvas authorized for this operation.", retcode=RetCode.OPERATING_ERROR)

    stored = (await db.execute(select(UserCanvas.dsl, UserCanvas.title, UserCanvas.canvas_category, UserCanvas.user_id).where(UserCanvas.id == req["id"]))).one_or_none()
    if stored is None:
        return get_data_error_result(retmsg="canvas not found.")
    draft_dsl, draft_title, stored_category, resource_owner_id = stored
    try:
        await require_canvas(db, req["id"], resource_owner_id, tenant_id)
        if stored_category != CanvasCategory.DataFlow and resource_owner_id != tenant_id:
            raise PermissionError("Only the owner can run a draft agent.")
    except PermissionError as error:
        await db.rollback()
        return JSONResponse(status_code=403, content={"retcode": RetCode.OPERATING_ERROR, "retmsg": str(error), "data": False})

    try:
        replica_payload = await asyncio.to_thread(CanvasReplicaService.load_for_run, canvas_id=req["id"], tenant_id=tenant_id, runtime_user_id=user_id)
        if stored_category != CanvasCategory.DataFlow:
            runtime_dsl = replica_payload["dsl"] if replica_payload is not None else draft_dsl
            if is_ingestion_canvas(stored_category, runtime_dsl):
                return get_data_error_result(retmsg="Document processing requires a dataflow preview.")
            files, inputs = await FileService.resolve_agent_runtime_inputs(user.id, files, inputs, dsl=runtime_dsl)
        if replica_payload is None:
            replica_payload = await asyncio.to_thread(
                CanvasReplicaService.bootstrap,
                canvas_id=req["id"],
                tenant_id=tenant_id,
                runtime_user_id=user_id,
                dsl=draft_dsl,
                canvas_category=stored_category,
                title=draft_title,
            )
    except ValueError as error:
        return get_data_error_result(retmsg=str(error))
    except Exception as error:
        return server_error_response(error)
    if not replica_payload:
        return get_data_error_result(retmsg="canvas replica initialization failed.")

    replica_dsl = replica_payload.get("dsl", {})
    canvas_title = replica_payload.get("title", "")
    canvas_category = replica_payload.get("canvas_category", CanvasCategory.Agent)
    dsl_str = json.dumps(replica_dsl, ensure_ascii=False)
    if stored_category != CanvasCategory.DataFlow:
        try:
            # Bootstrap can observe a concurrently created replica. Validate the
            # executable snapshot as well before creating or scheduling Canvas.
            if is_ingestion_canvas(stored_category, replica_dsl):
                return get_data_error_result(retmsg="Document processing requires a dataflow preview.")
            await asyncio.to_thread(FileService.validate_agent_file_inputs, user.id, inputs, replica_dsl)
        except RuntimeAttachmentError as error:
            return get_data_error_result(retmsg=str(error))

    # DataFlow模式（只取所需字段，不让 ORM 对象活到流式期）
    if stored_category == CanvasCategory.DataFlow:
        from core.flow.pipeline import Pipeline

        task_id = get_uuid()
        if files is not None and not isinstance(files, list):
            return get_data_error_result(retmsg="files must be an array.")
        try:
            # File/Parser reads created_by and id directly from the queued
            # descriptor. Restore both from the authenticated upload namespace.
            files, _ = await FileService.resolve_agent_runtime_inputs(tenant_id, files, None)
            await asyncio.to_thread(Pipeline, dsl_str, tenant_id=resource_owner_id, doc_id=CANVAS_DEBUG_DOC_ID, task_id=task_id, flow_id=req["id"])
        except RuntimeAttachmentError as error:
            return get_data_error_result(retmsg=str(error))
        except (ValueError, KeyError, TypeError, AttributeError):
            return get_data_error_result(retmsg="Invalid dataflow definition.")
        await bind_canvas_task(db, task_id, tenant_id, req["id"], "dataflow")
        try:
            ok, error_message = await db.run_sync(lambda s: queue_dataflow(s, resource_owner_id, req["id"], task_id, CANVAS_DEBUG_DOC_ID, files if files else None, 0))  # TODO(async-phase4)
        except BaseException:
            await asyncio.to_thread(finish_runtime, task_id)
            raise
        if not ok:
            await asyncio.to_thread(finish_runtime, task_id)
            return get_data_error_result(retmsg=error_message)
        return get_json_result(data={"message_id": task_id})

    # Agent模式 - SSE流式响应
    try:
        if resource_owner_id != tenant_id:
            raise PermissionError("Only the owner can run a draft agent.")
        run_context = execution_context(principal=user, tenant_id=resource_owner_id, agent_id=req["id"], dsl=dsl_str)
        from agent.canvas import Canvas

        # 组件 __init__ 各自开连接查模型配置——整体入线程池
        canvas = await asyncio.to_thread(
            Canvas,
            dsl_str,
            resource_owner_id,
            task_id=uuid4().hex,
            canvas_id=req["id"],
            custom_header=req.get("custom_header", ""),
            run_context=run_context,
        )
        canvas.globals["sys.user_id"] = ""
        session_id = get_uuid()
        canvas.artifact_session_id = session_id
    except PermissionError as error:
        await db.rollback()
        return JSONResponse(status_code=403, content={"retcode": RetCode.OPERATING_ERROR, "retmsg": str(error), "data": False})
    except McpDelegationError as error:
        await db.rollback()
        return _mcp_delegation_error_response(error)
    except Exception as e:
        return server_error_response(e)
    finish_attempted = False
    runtime_closed = False
    runtime_bound = False
    session_saved = False
    round_persisted = False
    conversation: dict[str, Any] = {}
    prior_history = copy.deepcopy(canvas.history)
    prior_sys_history = copy.deepcopy(canvas.globals["sys.history"])
    if not isinstance(prior_sys_history, list):
        raise ValueError("Invalid Agent runtime history.")

    async def persist_failure(message: str) -> None:
        nonlocal round_persisted
        conversation["message"] = conversation["message"][:1]
        if canvas.run_files and conversation["message"]:
            # No answer is kept for a failed attempt; what it made stays the session's to remove.
            conversation["message"][-1] = {**conversation["message"][-1], GENERATED_FILES: copy.deepcopy(canvas.run_files)}
        conversation["reference"] = []
        conversation["errors"] = message
        canvas.history = prior_history + [entry for entry in canvas.history[len(prior_history) :] if entry[0] == "user"]
        current_sys_history = canvas.globals["sys.history"]
        if not isinstance(current_sys_history, list):
            raise ValueError("Invalid Agent runtime history.")
        canvas.globals["sys.history"] = prior_sys_history + [entry for entry in current_sys_history[len(prior_sys_history) :] if entry.startswith("user: ")]
        conversation["dsl"] = json.loads(str(canvas))
        await save_agent_session_turn(db, conversation)
        round_persisted = True

    async def close_runtime() -> None:
        nonlocal finish_attempted, runtime_closed
        if runtime_closed:
            return
        runtime_closed = True
        with CancelScope(shield=True):
            try:
                message = "Agent completion disconnected."
                if not finish_attempted:
                    finish_attempted = True
                    outcome = await asyncio.to_thread(finish_runtime, canvas.task_id)
                    if outcome == "cancel_requested":
                        message = "Task canceled while Agent completion disconnected."
                if session_saved and not round_persisted:
                    await db.rollback()
                    await persist_failure(message)
            finally:
                if runtime_bound:
                    canvas.cancel_task()

    # setup 产物已全是纯值（无 ORM 对象存活）——结束 autobegin 的读事务，避免连接在
    # 下方分钟级的 SSE 流式期间以 idle-in-transaction 状态钉死
    try:
        await bind_canvas_task(db, canvas.task_id, tenant_id, req["id"], session_id=session_id)
        runtime_bound = True
        snapshot = json.loads(str(canvas))
        version_title = await db.scalar(
            select(UserCanvasVersion.title).where(UserCanvasVersion.user_canvas_id == agent_id).order_by(UserCanvasVersion.create_time.desc(), UserCanvasVersion.id.desc()).limit(1)
        )
        user_message = {"role": "user", "content": query, "id": canvas.task_id, "files": files, "created_at": time.time()}
        conversation = await save_agent_session(
            db,
            {
                "id": session_id,
                "dialog_id": agent_id,
                "user_id": user.id,
                "exp_user_id": user_id,
                "name": req.get("name") or query[:250],
                "message": [user_message] if query or files or inputs else [],
                "reference": [],
                "source": "agent",
                "dsl": snapshot,
                "version_title": version_title,
            },
            context=run_context,
            snapshot=snapshot,
        )
        # An empty turn only belongs in history if the runtime actually ran.
        conversation["message"] = [user_message]
        session_saved = True
        await db.rollback()
    except BaseException:
        await close_runtime()
        raise

    aggregate = AgentCompletionAccumulator(return_trace=bool(req.get("return_trace", False)))

    async def runtime_events() -> AsyncGenerator[dict[str, Any], None]:
        nonlocal finish_attempted, round_persisted
        terminal_frames: list[dict[str, Any]] = []
        runtime_pause: dict[str, Any] | None = None
        a2ui_commands: list[dict[str, Any]] = []
        a2ui_surface_ids: set[str] = set()
        logged_content = ""
        try:
            async with aclosing(canvas.run(query=query, files=files, inputs=inputs, chat_template_kwargs=req.get("chat_template_kwargs"), audio_output=req["audio_output"])) as run_events:
                async for raw in run_events:
                    ans = normalize_agent_event(raw)
                    ans.update(session_id=session_id, task_id=session_id, run_id=canvas.task_id)
                    failure = agent_event_error(ans) or (canvas.public_error if canvas.error else None)
                    if failure:
                        raise RuntimeError(failure)
                    aggregate.add(ans)
                    if ans.get("event") == "message":
                        logged_content += ans["data"].get("content", "")
                        if ans["data"].get("start_to_think", False):
                            logged_content += "<think>"
                        elif ans["data"].get("end_to_think", False):
                            logged_content += "</think>"
                    if ans.get("event") == "node_finished" and aggregate.return_trace:
                        ans["data"]["trace"] = copy.deepcopy(aggregate.trace)
                    if ans.get("event") in {"message_end", "workflow_finished", "user_inputs"}:
                        if ans["event"] == "user_inputs":
                            runtime_pause = {
                                "inputs": copy.deepcopy(ans["data"].get("inputs", {})),
                                "tips": ans["data"].get("tips", ""),
                                "answer_completed": any(frame["event"] == "message_end" for frame in terminal_frames),
                            }
                        terminal_frames.append(ans)
                        continue
                    if ans.get("event") == "a2ui_command":
                        data = ans["data"]
                        if isinstance(data.get("commands"), list):
                            a2ui_commands.extend(data["commands"])
                        if isinstance(data.get("surface_ids"), list):
                            a2ui_surface_ids.update(value for value in data["surface_ids"] if isinstance(value, str))
                        elif isinstance(data.get("surface_id"), str):
                            a2ui_surface_ids.add(data["surface_id"])
                    yield ans
            if canvas.error and canvas.model_failure:
                raise RuntimeError(canvas.model_failure)
            # An idle canvas may have no work for an empty opening request.
            # The session and its immutable snapshot were committed at setup.
            # Never turn an execution error or an unanswered input into success.
            if not aggregate.final and not (query or files or inputs or canvas.error or canvas.run_files):
                finish_attempted = True
                await asyncio.to_thread(require_runtime_finish, canvas.task_id)
                round_persisted = True
                yield {"session_id": session_id, "data": {}}
                return
            result = aggregate.finish(require_terminal=True)
            finish_attempted = True
            await asyncio.to_thread(require_runtime_finish, canvas.task_id)
            assistant: dict[str, Any] = {"role": "assistant", "content": logged_content, "id": canvas.task_id, "created_at": time.time()}
            if canvas.run_files:
                assistant[GENERATED_FILES] = copy.deepcopy(canvas.run_files)
            for field in ("structured", "trace"):
                if field in result["data"]:
                    assistant[field] = copy.deepcopy(result["data"][field])
            if runtime_pause is not None:
                assistant["runtime_pause"] = runtime_pause
            if a2ui_commands:
                assistant["a2ui"] = {"commands": a2ui_commands, "surface_ids": sorted(a2ui_surface_ids)}
            conversation["message"].append(assistant)
            reference = canvas.get_reference()
            conversation["reference"] = [copy.deepcopy(reference) if isinstance(reference, dict) else {}]
            conversation["dsl"] = json.loads(str(canvas))
            conversation["errors"] = ""
            # SQL is authoritative. A failed SQL commit must never update the
            # shared draft replica; replica failure is persisted as a failed
            # attempt before any successful terminal is released.
            with CancelScope(shield=True):
                await save_agent_session_turn(db, conversation)
                commit_ok = await asyncio.to_thread(
                    CanvasReplicaService.commit_after_run,
                    canvas_id=req["id"],
                    tenant_id=tenant_id,
                    runtime_user_id=user_id,
                    dsl=json.loads(str(canvas)),
                    canvas_category=canvas_category,
                    title=canvas_title,
                )
                if not commit_ok:
                    await persist_failure("Failed to persist Canvas runtime replica.")
                    raise RuntimeError("Failed to persist Canvas runtime replica.")
                round_persisted = True
            for terminal in terminal_frames:
                yield terminal
        except Exception as error:
            if not round_persisted:
                await db.rollback()
                await persist_failure(str(error))
            raise
        finally:
            await close_runtime()

    if not req.get("stream", False):
        try:
            async with aclosing(runtime_events()) as events:
                async for _ in events:
                    pass
            if not aggregate.final:
                return get_json_result(data={"session_id": session_id})
            return get_json_result(data=aggregate.finish(require_terminal=True))
        except Exception:
            logging.error("Agent runtime completion failed")
            return JSONResponse(
                content={"retcode": RetCode.DATA_ERROR, "retmsg": "Agent runtime completion failed.", "data": False, "session_id": session_id, "task_id": session_id, "run_id": canvas.task_id}
            )

    async def sse() -> AsyncGenerator[str, None]:
        try:
            async with aclosing(runtime_events()) as events:
                async for event in events:
                    yield "data:" + json.dumps(event, ensure_ascii=False) + "\n\n"
        except Exception as error:
            logging.error("Agent runtime stream failed")
            yield (
                "data:"
                + json.dumps({"event": "error", "code": 500, "message": str(error), "data": False, "session_id": session_id, "task_id": session_id, "run_id": canvas.task_id}, ensure_ascii=False)
                + "\n\n"
            )
            return
        yield "data:[DONE]\n\n"

    return AgentStreamingResponse(sse(), close_callback=close_runtime, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"})


async def exp_agent_completion(
    canvas_id: str,
    request_body: dict[str, Any],
    db: AsyncSession,
    user: Principal,
) -> Response:
    """Run an authorized, fixed snapshot and preserve execution failures."""
    req = dict(request_body)
    # Only the authenticated route can supply this internal preparation value.
    req.pop("prepared_run", None)
    req.pop("run_context", None)
    req.setdefault("user_id", user.id)
    return_trace = bool(req.get("return_trace", False))
    release_mode = str(req.get("release", "")).strip().lower() == "true"

    def preparation_error(message: str, code: RetCode, status: int) -> JSONResponse:
        return JSONResponse(status_code=status, content={"retcode": code, "retmsg": message, "data": False})

    try:
        prepared = await prepare_agent_run(
            db,
            canvas_id,
            user.id,
            session_id=req.get("session_id"),
            release_mode=release_mode,
            principal=user,
        )
        answers = agent_completion(db=db, tenant_id=user.id, agent_id=canvas_id, prepared_run=prepared, **req)
        # Setup and Canvas construction run before sending SSE headers. The
        # generator consumes the prepared snapshot, without selecting it again.
        first = await anext(answers)
    except McpDelegationError as error:
        await db.rollback()
        return _mcp_delegation_error_response(error)
    except PermissionError as error:
        await db.rollback()
        return preparation_error(str(error), RetCode.OPERATING_ERROR, 403)
    except PublishedAgentVersionUnavailable as error:
        await db.rollback()
        return preparation_error(str(error), RetCode.DATA_ERROR, 409)
    except LookupError as error:
        await db.rollback()
        return preparation_error(str(error), RetCode.DATA_ERROR, 404)
    except StopAsyncIteration:
        return preparation_error("Agent completion returned no events.", RetCode.EXCEPTION_ERROR, 500)
    except Exception:
        await db.rollback()
        logging.error("Failed to prepare agent completion")
        return preparation_error("Agent completion failed.", RetCode.EXCEPTION_ERROR, 500)

    def parse_answer(answer: str | dict[str, Any]) -> dict[str, Any]:
        parsed = json.loads(answer[5:]) if isinstance(answer, str) else answer
        if not isinstance(parsed, dict):
            raise ValueError("Invalid agent completion event.")
        return parsed

    async def with_first() -> AsyncGenerator[str | dict[str, Any], None]:
        yield first
        async for answer in answers:
            yield answer

    if not req.get("stream", False):
        aggregate = AgentCompletionAccumulator(return_trace=return_trace)
        try:
            async for answer in with_first():
                parsed = normalize_agent_event(parse_answer(answer))
                failure = agent_event_error(parsed)
                if failure:
                    return JSONResponse(content={"retcode": RetCode.DATA_ERROR, "retmsg": failure, "data": False, "session_id": parsed.get("session_id")})
                if parsed.keys() == {"session_id", "data"} and parsed["session_id"] and parsed["data"] == {}:
                    return get_json_result(data={"session_id": parsed["session_id"]})
                aggregate.add(parsed)
            answer = aggregate.finish()
            return get_json_result(data=answer if prepared.builder else public_agent_event(answer))
        except Exception:
            logging.error("Agent completion failed")
            return get_data_error_result(retmsg="Agent completion failed.")
        finally:
            await answers.aclose()

    async def generate() -> AsyncGenerator[str, None]:
        trace_items: list[dict[str, Any]] = []
        runtime_ids: dict[str, str] = {}
        try:
            async for answer in with_first():
                ans = normalize_agent_event(parse_answer(answer))
                runtime_ids = {key: ans[key] for key in ("session_id", "task_id", "run_id") if key in ans}
                failure = agent_event_error(ans)
                if failure:
                    ans.update(event="error", code=100, message=failure, data={"error": failure})
                    yield "data:" + json.dumps(ans, ensure_ascii=False) + "\n\n"
                    return
                event = ans.get("event")
                if ans.keys() == {"session_id", "data"} and ans["session_id"] and ans["data"] == {}:
                    yield "data:" + json.dumps(ans, ensure_ascii=False) + "\n\n"
                elif event == "node_finished":
                    # Project before building cumulative traces so a later
                    # failure cannot replay private inputs from earlier steps.
                    if not prepared.builder:
                        ans = public_agent_event(ans)
                    if return_trace:
                        data = ans.get("data", {})
                        trace_items.append({"component_id": data.get("component_id"), "trace": [copy.deepcopy(data)]})
                        ans.setdefault("data", {})["trace"] = trace_items
                    yield "data:" + json.dumps(ans, ensure_ascii=False) + "\n\n"
                elif event in ("message", "message_end", "a2ui_command", "user_inputs", "workflow_finished"):
                    yield "data:" + json.dumps(ans if prepared.builder else public_agent_event(ans), ensure_ascii=False) + "\n\n"
                elif event == "node_started" or event in TOOL_EVENTS:
                    # A step is shown from when it starts and a tool call while it runs, as the draft run shows them.
                    # Whether the caller is the builder is the run's own record, not a flag of this request: later
                    # turns of a published session arrive without `release`.
                    yield "data:" + json.dumps(ans if prepared.builder else public_agent_event(ans), ensure_ascii=False) + "\n\n"
                elif event in BUILDER_ONLY_EVENTS and prepared.builder:
                    # How a node is set up is its builder's to correct; a viewer of the published Agent is not told.
                    yield "data:" + json.dumps(ans, ensure_ascii=False) + "\n\n"
        except Exception:
            logging.error("Agent stream failed")
            yield "data:" + json.dumps({"event": "error", "code": 100, "message": "Agent completion failed.", "data": {"error": "Agent completion failed."}, **runtime_ids}) + "\n\n"
            return
        finally:
            await answers.aclose()
        # Successful completion only. A failed execution ends after its error.
        yield "data:[DONE]\n\n"

    return AgentStreamingResponse(
        generate(), close_callback=answers.aclose, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}
    )


@router.post("/agents/{agent_id}/reset", summary="重置Canvas", response_description="成功重置Canvas")
def reset(agent_id: str, db: Session = Depends(get_db), user: Any = Depends(manager)) -> JSONResponse:
    """
    重置Canvas状态

    概要：清除Canvas的运行时状态，恢复到初始配置。

    参数：
    - **request_body**: 请求体
        - id: Canvas ID

    返回：
    - dict: 重置后的DSL配置

    功能：
    1. 验证用户权限
    2. 加载Canvas配置
    3. 调用Canvas.reset()清除状态
    4. 保存重置后的配置
    5. 返回新的DSL

    重置内容：
    - 清除对话历史
    - 重置组件状态
    - 清除临时变量
    - 保留DSL结构

    权限要求：
    - 用户必须是Canvas的所有者

    异常处理：
    - 如果无权限，返回 OPERATING_ERROR
    - 如果Canvas不存在，返回 "canvas not found"

    注意：
    - 重置不会删除历史会话记录
    - 只影响当前Canvas的运行时状态
    """
    req = {"id": agent_id}

    if not UserCanvasService.accessible(db, req["id"], user.id):
        return get_json_result(data=False, retmsg="Only owner of canvas authorized for this operation.", retcode=RetCode.OPERATING_ERROR)

    try:
        user_canvas = UserCanvasService.get_by_id(db, req["id"])
        if not user_canvas:
            return get_data_error_result(retmsg="canvas not found.")

        from agent.canvas import Canvas

        canvas = Canvas(json.dumps(user_canvas.dsl), user.id, canvas_id=user_canvas.id)
        canvas.reset()
        req["dsl"] = json.loads(str(canvas))
        UserCanvasService.update_by_id(db, req["id"], {"dsl": req["dsl"]})

        return get_json_result(data=req["dsl"])
    except Exception as e:
        return server_error_response(e)


@router.post("/agents/{canvas_id}/upload", summary="上传文件到Canvas", response_description="成功上传文件")
async def upload(
    canvas_id: str,
    url: str | None = Query(None, description="URL地址，用于下载网页内容"),
    file: list[UploadFile] | None = File(None),
    db: AsyncSession = Depends(get_async_db),
    owner_id: str = Depends(require_agent_upload_owner),
) -> JSONResponse:
    """
    上传文件到Canvas或从URL下载内容

    概要：支持两种方式：1) 直接上传文件，2) 通过URL抓取网页内容。

    参数：
    - **canvas_id**: Canvas ID
    - **url**: URL地址（可选），用于爬取网页内容
    - **file**: 上传的文件（可选）

    返回：
    - dict: 文件信息
        - id: 文件唯一标识
        - name: 文件名
        - size: 文件大小
        - extension: 文件扩展名
        - mime_type: MIME类型
        - created_by: 创建者ID
        - created_at: 创建时间
        - preview_url: 预览URL

    功能：
    1. **URL模式**（提供url参数）：
       - 使用crawl4ai爬取网页
       - 支持生成PDF和Markdown
       - 自动识别内容类型
       - 存储到文件系统

    2. **文件上传模式**（提供file参数）：
       - 接收上传的文件
       - 检查文件健康状态
       - 存储到文件系统
       - 返回文件元信息

    支持的文件类型：
    - PDF文档
    - HTML文件
    - Office文档
    - 图片文件
    - 文本文件

    URL爬取特性：
    - 自动生成PDF
    - 提取Markdown格式内容
    - 内容剪枝优化
    - 支持动态页面

    异常处理：
    - 如果Canvas不存在，返回 "canvas not found"
    - 如果URL爬取失败，返回错误信息
    - 如果文件健康检查失败，返回错误信息

    注意：
    - URL爬取可能需要较长时间
    - 文件会存储在用户的存储空间中
    - 自动检测PDF文件的完整性
    """
    try:
        return get_json_result(data=await FileService.upload_infos(db, owner_id, file, url))
    except UploadInfoArgumentError as error:
        return get_data_error_result(retmsg=str(error))
    except BrowserFetchError as error:
        return get_json_result(data=False, retmsg=str(error), retcode=RetCode.SERVER_ERROR)
    except Exception:
        logging.warning("Agent runtime file upload failed")
        return get_json_result(data=False, retmsg="Unable to upload agent file.", retcode=RetCode.EXCEPTION_ERROR)


@router.get("/agents/{id}/components/{component_id}/input-form", summary="获取组件输入表单", response_description="成功获取输入表单")
def input_form(id: str, component_id: str, db: Session = Depends(get_db), user: Any = Depends(manager)) -> JSONResponse:
    """
    获取Canvas组件的输入表单配置

    概要：返回指定组件的输入参数定义，用于动态生成表单界面。

    参数：
    - **id**: Canvas ID
    - **component_id**: 组件ID

    返回：
    - dict: 输入表单配置
        - 参数名称和类型
        - 默认值
        - 验证规则
        - 描述信息

    功能：
    1. 验证Canvas访问权限
    2. 加载Canvas配置
    3. 获取指定组件
    4. 返回组件的输入表单定义

    业务场景：
    - 动态生成参数配置界面
    - 验证用户输入
    - 提供参数说明

    权限要求：
    - 用户必须是Canvas的所有者

    异常处理：
    - 如果Canvas不存在，返回 "canvas not found"
    - 如果无权限，返回 OPERATING_ERROR
    """
    try:
        user_canvas = UserCanvasService.get_by_id(db, id)
        if not user_canvas:
            return get_data_error_result(retmsg="canvas not found.")

        if not UserCanvasService.query(db, user_id=user.id, id=id):
            return get_json_result(data=False, retmsg="Only owner of canvas authorized for this operation.", retcode=RetCode.OPERATING_ERROR)

        from agent.canvas import Canvas

        canvas = Canvas(json.dumps(user_canvas.dsl), user.id, canvas_id=user_canvas.id)
        return get_json_result(data=canvas.get_component_input_form(component_id))
    except Exception as e:
        return server_error_response(e)


@router.post("/agents/{agent_id}/components/{component_id}/debug", summary="调试组件", response_description="成功执行组件调试")
async def debug(
    agent_id: str,
    component_id: str,
    request_body: DebugRequest,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    """
    调试单个Canvas组件

    概要：独立运行指定组件，用于测试组件配置和参数。

    参数：
    - **request_body**: 请求体
        - id: Canvas ID
        - component_id: 要调试的组件ID
        - params: 调试参数

    返回：
    - dict: 组件的输出结果

    功能：
    1. 验证Canvas访问权限
    2. 重置Canvas状态
    3. 获取指定组件
    4. 设置调试输入
    5. 执行组件
    6. 返回输出结果

    调试特性：
    - 不影响Canvas的实际状态
    - 支持LLM组件的流式输出聚合
    - 可以多次调试不同参数

    权限要求：
    - 用户必须是Canvas的所有者

    异常处理：
    - 如果无权限，返回 OPERATING_ERROR
    - 执行错误返回详细错误信息

    注意：
    - 调试模式下输出会完整返回，不是流式
    - LLM组件的流式输出会被聚合
    - 不会保存到Canvas状态中
    """
    req = request_body.model_dump()
    req["id"] = agent_id
    req["component_id"] = component_id

    if not await db.run_sync(lambda s: UserCanvasService.accessible(s, req["id"], user.id)):  # TODO(async-phase4)
        return get_json_result(data=False, retmsg="Only owner of canvas authorized for this operation.", retcode=RetCode.OPERATING_ERROR)

    try:
        stored = await db.get(UserCanvas, agent_id)
        if stored is None:
            return get_data_error_result(retmsg="Canvas not found.")
        if is_ingestion_canvas(stored.canvas_category, stored.dsl):
            return get_data_error_result(retmsg="Document processing requires a dataflow preview.")
        dsl_str, stored_canvas_id = json.dumps(stored.dsl), stored.id

        from agent.canvas import Canvas
        from agent.component.llm import LLM

        caller_id = user.id
        for key in ("sys.tenant_id", "sys.user_id"):
            if key in req["params"]:
                req["params"][key] = {"value": caller_id}

        def _build_canvas() -> Canvas:
            canvas = Canvas(dsl_str, caller_id, canvas_id=stored_canvas_id)
            canvas.reset()
            # Message and other non-LLM components resolve references from
            # this temporary canvas. Keep identity bound to the caller.
            canvas.globals.update({"sys.user_id": caller_id, "sys.tenant_id": caller_id})
            if "sys.query" in req["params"]:
                canvas.globals["sys.query"] = req["params"]["sys.query"]["value"]
            return canvas

        # 组件 __init__ 各自开连接查模型配置（reset 还打 Redis）——整体入线程池
        canvas = await asyncio.to_thread(_build_canvas)
        canvas.message_id = get_uuid()

        # setup 产物已全是纯值——结束读事务，避免连接在下方组件执行（可能分钟级 LLM）期间钉死
        await db.rollback()

        async with canvas.mcp_sessions():
            component = canvas.get_component(req["component_id"])["obj"]
            component.reset()

            if isinstance(component, LLM):
                component.set_debug_inputs(req["params"])

            # 同步 invoke 会在事件循环上 asyncio.run 组件的 async 实现（靠 nest_asyncio 补丁），
            # 直接走组件自己的 async 入口
            await component.invoke_async(**{k: o["value"] for k, o in req["params"].items()})
            outputs = component.output()

            # 处理流式输出
            for k in outputs.keys():
                if isinstance(outputs[k], partial):
                    txt = ""
                    iter_obj = outputs[k]()
                    if inspect.isasyncgen(iter_obj):
                        async for c in iter_obj:
                            txt += c
                    else:
                        for c in iter_obj:
                            txt += c
                    outputs[k] = txt

            return get_json_result(data=outputs)
    except Exception as e:
        return server_error_response(e)


@router.post("/agents/test_db_connection", summary="测试数据库连接", response_description="成功测试数据库连接")
def test_db_connect(request_body: TestDBConnectRequest, user: User = Depends(manager)) -> JSONResponse:
    """Probe a public database destination and release every acquired resource."""
    try:
        probe_database(**request_body.model_dump())
    except DatabaseProbePolicyError as error:
        return get_data_error_result(retmsg=str(error))
    except Exception:
        logging.warning("Database connection probe failed")
        return get_json_result(data=False, retmsg="Database connection failed.", retcode=RetCode.EXCEPTION_ERROR)
    return get_json_result(data="Database Connection Successful!")


@router.get("/agents/{canvas_id}/versions", summary="获取Canvas版本历史", response_description="成功获取版本列表")
async def getlistversion(canvas_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user), canvas: UserCanvas = Depends(_require_canvas_access)) -> JSONResponse:
    """
    获取Canvas的所有历史版本

    概要：返回指定Canvas的版本历史列表，按时间倒序排列。

    参数：
    - **canvas_id**: Canvas ID

    返回：
    - list: 版本列表，每个版本包含：
        - id: 版本ID
        - user_canvas_id: Canvas ID
        - dsl: 该版本的DSL配置
        - title: 版本标题（包含时间戳）
        - create_time: 创建时间
        - update_time: 更新时间

    功能：
    1. 查询Canvas的所有版本记录
    2. 按更新时间倒序排序
    3. 返回版本列表

    版本命名：
    - 格式：{Canvas标题}_{时间戳}
    - 例如：MyAgent_2024_01_15_10_30_45

    业务场景：
    - 查看Canvas的修改历史
    - 恢复到之前的版本
    - 比较不同版本的配置

    异常处理：
    - 如果查询失败，返回错误信息

    注意：
    - 版本按时间倒序排列，最新的在前
    - 系统会自动清理过期版本
    """
    try:
        versions = (await db.scalars(select(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == canvas_id))).all()
        version_list = sorted([v.to_dict() for v in versions], key=lambda x: x["update_time"] * -1)
        return get_json_result(data=version_list)
    except Exception as e:
        return get_data_error_result(retmsg=f"Error getting history files: {e}")


@router.get("/agents/{canvas_id}/versions/{version_id}", summary="获取特定版本详情", response_description="成功获取版本详情")
async def getversion(
    canvas_id: str, version_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user), canvas: UserCanvas = Depends(_require_canvas_access)
) -> JSONResponse:
    """
    获取Canvas特定版本的详细配置

    概要：根据版本ID查询并返回该版本的完整DSL配置。

    参数：
    - **version_id**: 版本ID

    返回：
    - dict: 版本详细信息

    业务场景：
    - 查看历史版本的具体配置
    - 恢复到指定版本
    - 比较版本差异

    异常处理：
    - 如果版本不存在，返回 None
    - 查询错误返回错误信息
    """
    try:
        version = await db.get(UserCanvasVersion, version_id)
        if version and str(version.user_canvas_id) == str(canvas_id):
            return get_json_result(data=version.to_dict())
        return get_data_error_result(retmsg="Version not found.")
    except Exception as e:
        return get_data_error_result(retmsg=f"Error getting history file: {e}")


@router.get("/agents/tags", summary="Aggregate visible Agent tags")
async def list_agent_tags(
    canvas_category: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    return get_json_result(data=await UserCanvasService.list_tags(db, user.id, canvas_category))


@router.put("/agents/{canvas_id}/tags", summary="Update tags on an owned Agent")
async def update_agent_tags(
    canvas_id: str,
    request_body: UpdateAgentTagsRequest,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    if not await UserCanvasService.update_tags(db, canvas_id, user.id, request_body.tags):
        return get_json_result(data=False, retmsg="Agent not found or no permission.", retcode=RetCode.OPERATING_ERROR)
    return get_json_result(data=True)


@router.get("/agents", summary="列出Canvas", response_description="成功获取Canvas列表", dependencies=[Depends(parse_pagination)])
def list_canvas(
    keywords: str = Query("", description="搜索关键词"),
    page: PageQuery = 1,
    page_size: PageSizeQuery = 30,
    orderby: str = Query("update_time", description="排序字段"),
    desc: bool = Query(True, description="是否降序"),
    canvas_category: str | None = Query(None, description="Canvas类别"),
    canvas_type: str | None = Query(None, max_length=32, description="Canvas 类型标签，精确匹配"),
    owner_ids: str = Query("", description="所有者ID列表，逗号分隔"),
    tags: str = Query("", description="Exact comma-separated tags, matched with OR"),
    db: Session = Depends(get_db),
    user: User = Depends(manager),
) -> JSONResponse:
    """
    获取Canvas列表

    概要：查询用户可访问的Canvas列表，支持搜索、筛选、排序和分页。

    参数：
    - **keywords**: 搜索关键词，匹配Canvas标题
    - **page**: 页码，从 1 开始
    - **page_size**: 每页数量，默认为 30，最多 100
    - **orderby**: 排序字段，默认按更新时间
    - **desc**: 是否降序排列
    - **canvas_category**: 逗号分隔的画布类别，可包含 compilation_template_group
    - **canvas_type**: 自定义类型标签，与类别独立
    - **owner_ids**: 所有者ID列表，逗号分隔
    - **tags**: 标签列表，逗号分隔；多个标签为 OR，按完整 token 匹配

    返回：
    - dict: 包含以下字段
        - canvas: 带 type 的画布和本人编译模板组摘要
        - total: 总数量

    功能：
    1. **默认模式**（无owner_ids）：
       - 获取用户加入的所有租户
       - 查询这些租户下的Canvas
       - 包括用户自己创建的Canvas

    2. **指定所有者模式**（有owner_ids）：
       - 只查询指定所有者的Canvas
       - 按相同分页条件返回筛选结果

    权限逻辑：
    - 可以看到同租户下其他人的Canvas（如果设置为TEAM权限）
    - 可以看到自己创建的所有Canvas

    业务场景：
    - Canvas管理界面
    - 团队Canvas浏览
    - 搜索特定Canvas

    注意：
    - owner_ids为空时使用默认权限逻辑
    - 支持跨租户查询（如果在多个租户中）
    """
    categories = {value.strip() for value in (canvas_category or "").split(",") if value.strip()}
    if (canvas_category and not categories) or categories - {*VALID_CANVAS_CATEGORIES, UserCanvasService.GROUP_CATEGORY}:
        return get_json_result(data=False, retmsg="Invalid canvas_category.", retcode=RetCode.ARGUMENT_ERROR)
    if orderby not in {"create_time", "update_time", "title", "id"}:
        return get_json_result(data=False, retmsg="Invalid orderby.", retcode=RetCode.ARGUMENT_ERROR)
    owner_id_list = [owner_id.strip() for owner_id in owner_ids.strip().split(",") if owner_id.strip()]
    tenants = TenantService.get_joined_tenants_by_user_id(db, user.id)
    authorized_owner_ids = {member.tenant_id for member in tenants}
    authorized_owner_ids.add(user.id)
    if set(owner_id_list) - authorized_owner_ids:
        return get_json_result(data=False, retmsg="Only authorized owner_ids can be queried.", retcode=RetCode.OPERATING_ERROR)
    canvas, total = UserCanvasService.get_by_tenant_ids(db, owner_id_list or list(authorized_owner_ids), user.id, page, page_size, orderby, desc, keywords, categories, tags, canvas_type)
    return get_json_result(data={"canvas": canvas, "total": total})


@router.get("/agents/{canvas_id}/logs/{message_id}", summary="追踪Canvas执行日志", response_description="成功获取执行日志")
async def trace(
    canvas_id: str, message_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user), canvas: UserCanvas = Depends(_require_canvas_access)
) -> JSONResponse:
    """
    获取Canvas执行过程的详细日志

    概要：查询指定消息的执行日志，用于调试和追踪Canvas的运行过程。

    参数：
    - **canvas_id**: Canvas ID
    - **message_id**: 消息ID（任务ID）

    返回：
    - dict: 执行日志，包含：
        - 组件执行顺序
        - 每个组件的输入输出
        - 执行时间
        - 错误信息

    功能：
    1. 从Redis获取日志数据
    2. 解析JSON格式的日志
    3. 返回结构化日志

    日志内容：
    - 执行路径
    - 组件状态
    - 中间结果
    - 性能指标

    业务场景：
    - 调试Canvas执行问题
    - 分析性能瓶颈
    - 追踪数据流

    注意：
    - 日志有过期时间
    - 如果日志不存在返回空对象
    - 日志存储在Redis中
    """
    if canvas.canvas_category != CanvasCategory.DataFlow and canvas.user_id != user.id:
        return get_json_result(data=False, retcode=RetCode.OPERATING_ERROR, retmsg="Only the builder can inspect private tool calls.")
    try:
        response = get_json_result(data=await read_canvas_logs(canvas, message_id, shared=False))
    except PermissionError:
        response = get_data_error_result(retmsg="Agent not found.")
    except InvalidLogMessageID:
        response = get_data_error_result(retmsg="Invalid message ID.")
    except Exception:
        logging.exception("Failed to read Agent logs")
        response = get_data_error_result(retcode=RetCode.SERVER_ERROR, retmsg="Agent log storage is unavailable.")
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/agents/{canvas_id}/sessions", summary="获取Canvas会话列表", response_description="成功获取会话列表", dependencies=[Depends(parse_pagination)])
async def sessions(
    canvas_id: str,
    request: Request,
    session_id: str | None = Query(None, alias="id", description="会话 ID 精确匹配"),
    user_id: str | None = Query(None, description="会话用户 ID"),
    page: PageQuery = 1,
    page_size: PageSizeQuery = 30,
    orderby: str = Query("update_time", description="排序字段"),
    desc: bool = Query(True, description="是否降序"),
    keywords: str | None = Query(None, description="匹配会话 ID 或已保存的名称"),
    from_date: str | None = Query(None, description="开始日期"),
    to_date: str | None = Query(None, description="结束日期"),
    dsl: bool = Query(True, description="是否包含 DSL"),
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
    canvas: UserCanvas = Depends(_require_canvas_access),
) -> JSONResponse:
    """返回当前页 data 和符合筛选条件的总数 total。所有者可见详细日志，成员仅可见本人会话的 ID 和名称。"""
    query = request.query_params
    controls = ("id", "user_id", "keywords", "from_date", "to_date", "orderby", "desc", "dsl")
    if "exp_user_id" in query or any(len(query.getlist(key)) > 1 for key in controls):
        return get_data_error_result(retmsg="Invalid session query parameter.")
    if orderby not in {"id", "name", "create_time", "create_date", "update_time", "update_date", "tokens", "duration", "round", "thumb_up"}:
        return get_data_error_result(retmsg="Invalid session order.")
    if any(key in query and query[key] not in {"true", "false", "True", "False"} for key in ("desc", "dsl")):
        return get_data_error_result(retmsg="Invalid session flag.")
    owner = canvas.user_id == user.platform_user_id
    try:
        count, rows = API4ConversationService.page_queries(
            canvas_id,
            page,
            page_size,
            orderby,
            desc,
            session_id=session_id,
            user_id=user_id,
            include_dsl=dsl,
            keywords=keywords or "",
            from_date=from_date,
            to_date=to_date,
            source="agent",
            runner_id=None if owner else user.platform_user_id,
        )
    except (ValueError, OverflowError):
        return get_data_error_result(retmsg="Invalid session date range.")
    total = (await db.execute(count)).scalar_one()
    records = (await db.execute(rows)).mappings()
    items = [_normalize_agent_session(dict(row)) if owner else dict(row) for row in records]
    return JSONResponse(content=jsonable_encoder({"code": RetCode.SUCCESS, "message": "success", "data": items, "total": total}))


@router.post("/agents/{canvas_id}/sessions", summary="创建Canvas会话", response_description="成功创建会话")
async def set_session(
    canvas_id: str,
    request_body: dict[str, Any],
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> Response:
    """Create a session with a server-selected immutable execution origin."""
    try:
        prepared = await prepare_agent_run(db, canvas_id, user.id, release_mode=str(request_body.get("release", "")).strip().lower() == "true", principal=user)
        if prepared.runtime_tenant_id != user.id:
            raise PermissionError("Only the owner can create an agent session here.")

        from agent.canvas import Canvas

        def build_canvas() -> Canvas:
            canvas = Canvas(prepared.dsl, prepared.runtime_tenant_id, canvas_id=canvas_id, run_context=prepared.run_context)
            canvas.reset()
            canvas.globals["sys.user_id"] = ""
            return canvas

        canvas = await asyncio.to_thread(build_canvas)
        conv = {
            "id": get_uuid(),
            "name": request_body.get("name", ""),
            "dialog_id": canvas_id,
            "user_id": user.id,
            "exp_user_id": request_body.get("user_id") or user.id,
            "message": [{"role": "assistant", "content": canvas.get_prologue()}],
            "source": "agent",
            "dsl": json.loads(str(canvas)),
            "reference": [],
            "version_title": prepared.version_title,
        }
        assert prepared.run_context is not None
        saved = await save_agent_session(db, conv, context=prepared.run_context, snapshot=conv["dsl"])
        return get_json_result(data=_normalize_agent_session(saved))
    except McpDelegationError as error:
        await db.rollback()
        return _mcp_delegation_error_response(error)
    except PermissionError as error:
        await db.rollback()
        return JSONResponse(status_code=403, content={"retcode": RetCode.OPERATING_ERROR, "retmsg": str(error), "data": False})
    except PublishedAgentVersionUnavailable as error:
        await db.rollback()
        return JSONResponse(status_code=409, content={"retcode": RetCode.DATA_ERROR, "retmsg": str(error), "data": False})
    except LookupError as error:
        await db.rollback()
        return JSONResponse(status_code=404, content={"retcode": RetCode.DATA_ERROR, "retmsg": str(error), "data": False})


@router.get("/agents/{canvas_id}/sessions/{session_id}", summary="获取单个Canvas会话", response_description="成功获取会话详情")
async def get_session(
    canvas_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
    canvas: UserCanvas = Depends(_require_canvas_access),
) -> JSONResponse:
    """
    获取指定Canvas下的单个会话详情。

    参数：
    - **canvas_id**: Canvas ID
    - **session_id**: 会话 ID

    返回：
    - dict: 会话的完整信息
    """
    query = select(API4Conversation).where(API4Conversation.id == session_id, API4Conversation.dialog_id == canvas_id, API4Conversation.source == "agent")
    if canvas.user_id != user.platform_user_id:
        query = query.where(API4ConversationService.runner_scope(user.platform_user_id))
    conv = await db.scalar(query)
    if conv is None:
        return get_data_error_result(retmsg="Session not found.")
    return get_json_result(data=_normalize_agent_session(conv.to_dict()))


@router.delete("/agents/{canvas_id}/sessions/{session_id}", summary="删除Canvas会话", response_description="成功删除会话")
async def del_session(
    canvas_id: str,
    session_id: str,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
    canvas: UserCanvas = Depends(_require_canvas_access),
) -> JSONResponse:
    agent_owner_id = canvas.user_id
    try:
        # The files the session alone refers to go first: once its row is gone nothing names them.
        if not await RuntimeAttachmentService.delete_agent_session(db, agent_id=canvas_id, agent_owner_id=agent_owner_id, session_id=session_id, deleter_id=user.platform_user_id):
            return get_data_error_result(retmsg="Session not found.")
    except RuntimeUploadCleanupError:
        logging.exception("Agent session file cleanup failed")
        return get_json_result(retcode=RetCode.EXCEPTION_ERROR, retmsg="Session file cleanup could not be confirmed; retry deletion.", data=False)
    return get_json_result(data=1)


@router.get("/agents/prompts", summary="获取系统提示词", response_description="成功获取提示词")
def prompts(db: Session = Depends(get_db), user=Depends(manager)):
    """
    获取系统预定义的提示词模板

    概要：返回Agent推理过程中使用的各种提示词模板。

    返回：
    - dict: 提示词集合，包含：
        - task_analysis: 任务分析提示词
        - plan_generation: 计划生成提示词
        - reflection: 反思提示词
        - citation_guidelines: 引用指南

    功能：
    1. 从prompts模块导入提示词
    2. 组合成字典返回

    提示词类型：
    - **task_analysis**: 分析用户任务的系统提示词
    - **plan_generation**: 生成执行计划的提示词
    - **reflection**: 反思执行结果的提示词
    - **citation_guidelines**: 引用来源的格式指南

    业务场景：
    - Agent配置界面
    - 自定义提示词参考
    - 理解Agent推理流程

    注意：
    - 这些是默认提示词，可以被覆盖
    - 提示词包含占位符，使用时需要替换
    """
    from core.prompts.generator import ANALYZE_TASK_SYSTEM, ANALYZE_TASK_USER, CITATION_PROMPT_TEMPLATE, NEXT_STEP, REFLECT

    return get_json_result(
        data={"task_analysis": ANALYZE_TASK_SYSTEM + "\n\n" + ANALYZE_TASK_USER, "plan_generation": NEXT_STEP, "reflection": REFLECT, "citation_guidelines": CITATION_PROMPT_TEMPLATE}
    )


def _agent_attachment_response(data: bytes, *, inline: bool, ext: str | None, mime_type: str | None, filename: str | None) -> Response:
    if not data:
        raise DocumentFileUnavailable()
    content_type, suffix = resolve_attachment_content_type(ext, mime_type)
    headers = apply_preview_file_response_headers if inline else apply_download_file_response_headers
    return headers(Response(content=data), content_type, suffix, filename)


async def preview_attachment(attachment_id: str, ext: str | None = None, mime_type: str | None = None, filename: str | None = None, principal: Principal = Depends(async_current_user)) -> Response:
    return _agent_attachment_response(await read_generated_attachment(principal, attachment_id), inline=True, ext=ext, mime_type=mime_type, filename=filename)


async def download_attachment(data: bytes = Depends(read_agent_download), disposition: str = "", ext: str | None = None, mime_type: str | None = None, filename: str | None = None) -> Response:
    return _agent_attachment_response(data, inline=disposition.lower() == "inline", ext=ext, mime_type=mime_type, filename=filename)


router.add_api_route("/agents/attachments/{attachment_id}/preview", preview_attachment, methods=["GET"], route_class_override=DocumentFileRoute, summary="预览本人生成的附件")
router.add_api_route("/agents/attachments/{attachment_id}/download", download_attachment, methods=["GET"], route_class_override=DocumentFileRoute, summary="下载本人或已授权会话生成的附件")


@router.get("/agents/download", summary="下载文件", response_description="成功下载文件")
async def download(id: str = Query(..., pattern=r"^[0-9a-f]{32}$", description="上传文件ID"), user: Principal = Depends(require_agent_file_user)) -> Response:
    """Download a runtime upload from the authenticated caller's namespace."""
    try:
        descriptors = await FileService.resolve_runtime_uploads(user.id, [id])
        blob = await asyncio.to_thread(FileService.get_blob, user.id, descriptors[0]["id"])
    except RuntimeAttachmentError:
        return Response(status_code=404, headers={"Cache-Control": "no-store"})
    except Exception:
        logging.warning("Agent runtime file download failed")
        return get_json_result(data=False, retmsg="Unable to download agent file.", retcode=RetCode.EXCEPTION_ERROR)
    if not isinstance(blob, bytes):
        return get_json_result(data=False, retmsg="Unable to download agent file.", retcode=RetCode.EXCEPTION_ERROR)
    return Response(content=blob, media_type="application/octet-stream", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/agents/{canvas_id:canvas_id}", summary="获取Canvas详情", response_description="成功获取Canvas详情")
def get_agent(canvas_id: str, db: Session = Depends(get_db), user=Depends(manager)):
    return get(canvas_id, db, user)


def _is_truthy(value: object) -> bool:
    if isinstance(value, int):
        return value != 0
    return isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}


_WEBHOOK_SECURITY_REQUIRED = "webhook security is required. Set allow_anonymous to true to permit unauthenticated webhooks"


def _allow_anonymous_webhook(security_cfg: object) -> bool:
    return isinstance(security_cfg, dict) and _is_truthy(security_cfg.get("allow_anonymous"))


@router.api_route("/agents/{agent_id}/webhook", methods=["POST", "GET", "PUT", "PATCH", "DELETE", "HEAD"], summary="Webhook触发代理")
async def webhook(agent_id: str, request: Request, db: AsyncSession = Depends(get_async_db)) -> Response:
    return await _webhook_impl(agent_id, request, db, test_owner_id=None)


@router.api_route("/agents/{agent_id}/webhook/test", methods=["POST", "GET", "PUT", "PATCH", "DELETE", "HEAD"], summary="Webhook测试")
async def webhook_test(agent_id: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> Response:
    return await _webhook_impl(agent_id, request, db, test_owner_id=user.id)


async def _webhook_impl(agent_id: str, request: Request, db: AsyncSession, *, test_owner_id: str | None) -> Response:
    """
    通过Webhook触发代理执行（增强版）

    特性：
    - 支持多种HTTP方法（POST/GET/PUT/PATCH/DELETE/HEAD）
    - 安全验证（max_body_size, IP白名单, 速率限制, 认证）
    - 文件上传支持
    - 统一的Content-Type处理
    - Schema-based提取和类型验证
    - 两种执行模式：立即返回/流式返回

    Args:
        agent_id: 代理ID
        request: HTTP请求对象
        db: 数据库会话

    Returns:
        根据执行模式返回响应或SSE流
    """
    is_test = test_owner_id is not None
    start_ts = time.time()

    # 1. Fetch canvas by agent_id
    cvs = await db.get(UserCanvas, agent_id)
    if is_test and (cvs is None or cvs.user_id != test_owner_id):
        return get_json_result(retcode=RetCode.OPERATING_ERROR, retmsg="Only the owner of the agent is authorized for this operation.", data=False)

    if cvs is None:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg="Canvas not found.")

    # 2. Check canvas category
    if is_ingestion_canvas(cvs.canvas_category, cvs.dsl):
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg="Dataflow can not be triggered by webhook.")

    # 3. Load DSL from canvas
    dsl = getattr(cvs, "dsl", None)
    if not isinstance(dsl, dict):
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg="Invalid DSL format.")

    # Release the read transaction before waiting on an external sender.
    owner_id = cvs.user_id
    await db.rollback()

    # 4. Check webhook configuration in DSL
    webhook_cfg = {}
    components = dsl.get("components", {})
    for k in components:
        cpn_obj = components[k]["obj"]
        if cpn_obj["component_name"].lower() == "begin" and cpn_obj["params"].get("mode") == "Webhook":
            webhook_cfg = cpn_obj["params"]
            break

    if not webhook_cfg:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg="Webhook not configured for this agent.")

    # 5. Validate request method against webhook_cfg.methods
    allowed_methods = webhook_cfg.get("methods", [])
    request_method = request.method.upper()
    if allowed_methods and request_method not in allowed_methods:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg=f"HTTP method '{request_method}' not allowed for this webhook.")

    # 6. Validate webhook security
    async def validate_webhook_security(security_cfg: dict[str, Any]) -> int:
        """Validate webhook security rules and return the bound on actual received bytes."""
        if not isinstance(security_cfg, dict):
            raise ValueError(_WEBHOOK_SECURITY_REQUIRED)

        # 1. Validate max body size
        limit = _validate_max_body_size(security_cfg)

        # 2. Validate IP whitelist
        _validate_ip_whitelist(security_cfg)

        auth_type = security_cfg.get("auth_type", "none")
        if auth_type == "none" and not _allow_anonymous_webhook(security_cfg):
            raise ValueError(_WEBHOOK_SECURITY_REQUIRED)

        # 3. Validate rate limiting
        await asyncio.to_thread(_validate_rate_limit, security_cfg)

        # 4. Validate credentials for authenticated webhook policies.
        if auth_type == "token":
            _validate_token_auth(security_cfg)
        elif auth_type == "basic":
            _validate_basic_auth(security_cfg)
        elif auth_type == "jwt":
            _validate_jwt_auth(security_cfg)
        elif auth_type != "none":
            raise ValueError("Unsupported webhook authentication type")
        return limit

    def _validate_max_body_size(security_cfg: dict[str, Any]) -> int:
        """Check declared length, including the default for old canvases."""
        max_size = security_cfg.get("max_body_size") or "10MB"

        # Convert "10MB" → bytes
        units = {"kb": 1024, "mb": 1024**2}
        size_str = max_size.lower()

        limit = None
        for suffix, factor in units.items():
            if size_str.endswith(suffix):
                limit = int(size_str.replace(suffix, "")) * factor
                break

        if limit is None or limit <= 0:
            raise ValueError("Invalid max_body_size format")

        MAX_LIMIT = 10 * 1024 * 1024  # 10MB
        if limit > MAX_LIMIT:
            raise Exception("max_body_size exceeds maximum allowed size (10MB)")

        content_length = request.headers.get("content-length")
        if content_length and int(content_length) > limit:
            raise ValueError(f"Request body too large: {content_length} > {limit}")
        return limit

    def _validate_ip_whitelist(security_cfg):
        """Allow only IPs listed in ip_whitelist."""
        whitelist = security_cfg.get("ip_whitelist", [])
        if not whitelist:
            return

        client_ip = request.client.host if request.client else "unknown"

        for rule in whitelist:
            if "/" in rule:
                # CIDR notation
                if ipaddress.ip_address(client_ip) in ipaddress.ip_network(rule, strict=False):
                    return
            else:
                # Single IP
                if client_ip == rule:
                    return

        raise Exception(f"IP {client_ip} is not allowed by whitelist")

    def _validate_rate_limit(security_cfg: dict[str, Any]) -> None:
        """Limit all methods of a webhook with the same Redis token bucket."""
        rl = security_cfg.get("rate_limit") or {"limit": 60, "per": "minute"}

        limit = int(rl.get("limit", 60))
        if limit <= 0:
            raise Exception("rate_limit.limit must be > 0")
        per = rl.get("per", "minute")

        window = {
            "second": 1,
            "minute": 60,
            "hour": 3600,
            "day": 86400,
        }.get(per)

        if not window:
            raise Exception(f"Invalid rate_limit.per: {per}")

        capacity = limit
        rate = limit / window
        cost = 1

        key = f"rl:tb:{agent_id}"
        now = time.time()

        try:
            from core.utils.redis_conn import REDIS_CONN

            res = REDIS_CONN.lua_token_bucket(
                keys=[key],
                args=[capacity, rate, now, cost],
                client=REDIS_CONN.REDIS,
            )

            allowed = int(res[0])
        except Exception as e:
            raise ValueError("Webhook rate limit service unavailable.") from e
        if allowed != 1:
            raise ValueError("Too many requests (rate limit exceeded)")

    def _validate_token_auth(security_cfg: dict[str, Any]) -> None:
        """Validate header-based token authentication."""
        token_cfg = security_cfg.get("token", {})
        header = token_cfg.get("token_header")
        token_value = token_cfg.get("token_value")

        if not header or not token_value:
            raise ValueError("invalid token authentication")
        if is_test and header.lower() == "authorization":
            header = "x-webhook-authorization"
        provided = request.headers.get(header)
        if not provided or not hmac.compare_digest(provided.encode(), token_value.encode()):
            raise Exception("invalid token authentication")

    def _validate_basic_auth(security_cfg: dict[str, Any]) -> None:
        """Validate HTTP Basic Auth credentials."""
        auth_cfg = security_cfg.get("basic_auth", {})
        username = auth_cfg.get("username")
        password = auth_cfg.get("password")

        auth_header = request.headers.get("x-webhook-authorization" if is_test else "authorization", "")
        if not auth_header.startswith("Basic "):
            raise Exception("Missing Basic Auth")

        try:
            encoded = auth_header[6:]
            decoded = base64.b64decode(encoded).decode("utf-8")
            provided_user, provided_pass = decoded.split(":", 1)
            if not username or not password or not hmac.compare_digest(provided_user.encode(), username.encode()) or not hmac.compare_digest(provided_pass.encode(), password.encode()):
                raise Exception("invalid basic auth credentials")
        except Exception:
            raise Exception("invalid basic auth credentials")

    def _validate_jwt_auth(security_cfg: dict[str, Any]) -> dict[str, Any]:
        """Validate JWT token in Authorization header."""
        jwt_cfg = security_cfg.get("jwt", {})
        secret = jwt_cfg.get("secret")
        if not secret:
            raise Exception("JWT secret not configured")

        auth_header = request.headers.get("x-webhook-authorization" if is_test else "authorization", "")
        if not auth_header.startswith("Bearer "):
            raise Exception("Missing Bearer token")

        token = auth_header[len("Bearer ") :].strip()
        if not token:
            raise Exception("Empty Bearer token")

        alg = (jwt_cfg.get("algorithm") or "HS256").upper()

        decode_kwargs = {
            "key": secret,
            "algorithms": [alg],
        }
        options = {}
        if jwt_cfg.get("audience"):
            decode_kwargs["audience"] = jwt_cfg["audience"]
            options["verify_aud"] = True
        else:
            options["verify_aud"] = False

        if jwt_cfg.get("issuer"):
            decode_kwargs["issuer"] = jwt_cfg["issuer"]
            options["verify_iss"] = True
        else:
            options["verify_iss"] = False

        try:
            decoded = jwt.decode(
                token,
                options=options,
                **decode_kwargs,
            )
        except Exception as e:
            raise Exception(f"Invalid JWT: {e!s}")

        raw_required_claims = jwt_cfg.get("required_claims", [])
        if isinstance(raw_required_claims, str):
            required_claims = [raw_required_claims]
        elif isinstance(raw_required_claims, (list, tuple, set)):
            required_claims = list(raw_required_claims)
        else:
            required_claims = []

        required_claims = [c for c in required_claims if isinstance(c, str) and c.strip()]

        RESERVED_CLAIMS = {"exp", "sub", "aud", "iss", "nbf", "iat"}
        for claim in required_claims:
            if claim in RESERVED_CLAIMS:
                raise Exception(f"Reserved JWT claim cannot be required: {claim}")

        for claim in required_claims:
            if claim not in decoded:
                raise Exception(f"Missing JWT claim: {claim}")

        return decoded

    try:
        security_config = webhook_cfg.get("security", {})
        limit = await validate_webhook_security(security_config)
        # A sender may omit Content-Length. Reject oversized streams before
        # constructing the Canvas or passing any bytes to a file parser.
        received = bytearray()
        async for chunk in request.stream():
            if len(received) + len(chunk) > limit:
                raise ValueError("Request body too large")
            received.extend(chunk)
    except Exception as e:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg=str(e))

    async def receive() -> Message:
        return {"type": "http.request", "body": bytes(received), "more_body": False}

    request = Request(request.scope, receive)
    dsl_str = json.dumps(dsl, ensure_ascii=False)

    try:
        from agent.canvas import Canvas

        canvas = Canvas(
            dsl_str,
            owner_id,
            task_id=uuid4().hex,
            canvas_id=agent_id,
        )
        session_id = uuid4().hex
        canvas.artifact_session_id = session_id
    except Exception as e:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg=str(e))

    # 7. Parse request body
    async def parse_webhook_request(content_type: str | None) -> dict[str, Any]:
        """Parse request based on content-type and return structured data."""
        # 1. Query
        query_data = dict(request.query_params)

        # 2. Headers
        hidden = {"authorization", "proxy-authorization", "cookie", "x-api-key", "x-webhook-authorization"}
        token_cfg = security_config.get("token")
        if isinstance(token_cfg, dict) and isinstance(token_cfg.get("token_header"), str):
            hidden.add(token_cfg["token_header"].lower())
        header_data = {key: value for key, value in request.headers.items() if key.lower() not in hidden}

        # 3. Body
        ctype = request.headers.get("content-type", "").split(";")[0].strip()
        if ctype and content_type and ctype != content_type:
            raise ValueError(f"Invalid Content-Type: expect '{content_type}', got '{ctype}'")

        body_data: dict[str, Any] = {}
        if ctype == "application/json":
            if received:
                body_data = await request.json()
        elif ctype == "multipart/form-data":
            async with request.form(max_files=10, max_part_size=limit) as form:
                uploads: list[tuple[str, FormUploadFile]] = []
                for key, value in form.multi_items():
                    if isinstance(value, FormUploadFile):
                        uploads.append((key, value))
                    else:
                        body_data[key] = value
                if uploads:
                    uploaded = await FileService.upload_infos(db, owner_id, [file for _, file in uploads])
                    descriptors = uploaded if isinstance(uploaded, list) else [uploaded]
                    # Webhook inputs contain parsed values, never raw file IDs.
                    # Remove only the temporary uploads made by this request.
                    try:
                        await db.rollback()
                        contents = await canvas.get_files_async(descriptors)
                        for (key, _), content in zip(uploads, contents, strict=True):
                            body_data.setdefault(key, []).append(content)
                    finally:
                        with CancelScope(shield=True):
                            await asyncio.to_thread(FileService._remove_runtime_blobs, owner_id, [item["id"] for item in descriptors])
        elif ctype == "application/x-www-form-urlencoded":
            async with request.form() as form:
                body_data = dict(form)
        elif received:
            # Plain-text callers may supply JSON without a content type.
            try:
                body_data = json.loads(received)
            except (ValueError, UnicodeError):
                body_data = {}

        return {
            "query": query_data,
            "headers": header_data,
            "body": body_data,
            "content_type": ctype,
        }

    def extract_by_schema(data, schema, name="section"):
        """
        Extract only fields defined in schema.
        Required fields must exist.
        Optional fields default to type-based default values.
        Type validation included.
        """
        props = schema.get("properties", {})
        required = schema.get("required", [])

        extracted = {}

        for field, field_schema in props.items():
            field_type = field_schema.get("type")

            # 1. Required field missing
            if field in required and field not in data:
                raise Exception(f"{name} missing required field: {field}")

            # 2. Optional → default value
            if field not in data:
                extracted[field] = default_for_type(field_type)
                continue

            raw_value = data[field]

            # 3. Auto convert value
            try:
                value = auto_cast_value(raw_value, field_type)
            except Exception as e:
                raise Exception(f"{name}.{field} auto-cast failed: {e!s}")

            # 4. Type validation
            if not validate_type(value, field_type):
                raise Exception(f"{name}.{field} type mismatch: expected {field_type}, got {type(value).__name__}")

            extracted[field] = value

        return extracted

    def default_for_type(t):
        """Return default value for the given schema type."""
        if t == "file":
            return []
        if t == "object":
            return {}
        if t == "boolean":
            return False
        if t == "number":
            return 0
        if t == "string":
            return ""
        if t and t.startswith("array"):
            return []
        if t == "null":
            return None
        return None

    def auto_cast_value(value, expected_type):
        """Convert string values into schema type when possible."""
        # Non-string values already good
        if not isinstance(value, str):
            return value

        v = value.strip()

        # Boolean
        if expected_type == "boolean":
            if v.lower() in ["true", "1"]:
                return True
            if v.lower() in ["false", "0"]:
                return False
            raise Exception(f"Cannot convert '{value}' to boolean")

        # Number
        if expected_type == "number":
            # integer
            if v.isdigit() or (v.startswith("-") and v[1:].isdigit()):
                return int(v)

            # float
            try:
                return float(v)
            except Exception:
                raise Exception(f"Cannot convert '{value}' to number")

        # Object
        if expected_type == "object":
            try:
                parsed = json.loads(v)
                if isinstance(parsed, dict):
                    return parsed
                else:
                    raise Exception("JSON is not an object")
            except Exception:
                raise Exception(f"Cannot convert '{value}' to object")

        # Array <T>
        if expected_type.startswith("array"):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return parsed
                else:
                    raise Exception("JSON is not an array")
            except Exception:
                raise Exception(f"Cannot convert '{value}' to array")

        # String (accept original)
        if expected_type == "string":
            return value

        # File
        if expected_type == "file":
            return value

        # Default: do nothing
        return value

    def validate_type(value, t):
        """Validate value type against schema type t."""
        if t == "file":
            return isinstance(value, list)

        if t == "string":
            return isinstance(value, str)

        if t == "number":
            return isinstance(value, (int, float))

        if t == "boolean":
            return isinstance(value, bool)

        if t == "object":
            return isinstance(value, dict)

        # array<string> / array<number> / array<object>
        if t.startswith("array"):
            if not isinstance(value, list):
                return False

            if "<" in t and ">" in t:
                inner = t[t.find("<") + 1 : t.find(">")]

                # Check each element type
                for item in value:
                    if not validate_type(item, inner):
                        return False

            return True

        return True

    try:
        parsed = await parse_webhook_request(webhook_cfg.get("content_types"))
    except UploadInfoCleanupError:
        return get_data_error_result(retcode=RetCode.SERVER_ERROR, retmsg="Webhook upload cleanup could not be confirmed.")
    except Exception:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg="Invalid webhook request body.")
    SCHEMA = webhook_cfg.get("schema", {"query": {}, "headers": {}, "body": {}})

    # Extract strictly by schema
    try:
        query_clean = extract_by_schema(parsed["query"], SCHEMA.get("query", {}), name="query")
        header_clean = extract_by_schema(parsed["headers"], SCHEMA.get("headers", {}), name="headers")
        body_clean = extract_by_schema(parsed["body"], SCHEMA.get("body", {}), name="body")
    except Exception as e:
        return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg=str(e))

    clean_request = {"query": query_clean, "headers": header_clean, "body": body_clean, "input": parsed}

    execution_mode = webhook_cfg.get("execution_mode", "Immediately")
    response_cfg = webhook_cfg.get("response", {})

    def append_webhook_trace(agent_id: str, start_ts: float, event: dict[str, Any], ttl: int = 600) -> None:
        """Append event to webhook trace log in Redis."""
        from core.utils.redis_conn import REDIS_CONN

        key = f"webhook-trace-{agent_id}-logs"

        raw = REDIS_CONN.get(key)
        obj = json.loads(raw) if raw else {"webhooks": {}}

        ws = obj["webhooks"].setdefault(str(start_ts), {"start_ts": start_ts, "events": []})

        ws["events"].append({"ts": time.time(), **event, "session_id": session_id, "task_id": session_id, "run_id": canvas.task_id})

        REDIS_CONN.set_obj(key, obj, ttl)

    async def execute_webhook(*, background: bool) -> dict[str, Any]:
        bound = False
        contents: list[str] = []
        status = 200
        try:
            async with asyncio.timeout(300):
                if background:
                    # The request session may already be closed. Release the
                    # fresh read transaction before running model calls.
                    async with async_db_connection() as task_db:
                        await bind_canvas_task(task_db, canvas.task_id, owner_id, agent_id, session_id=session_id)
                        bound = True
                else:
                    await bind_canvas_task(db, canvas.task_id, owner_id, agent_id, session_id=session_id)
                    bound = True
                    await db.rollback()
                async with aclosing(canvas.run(query="", user_id=owner_id, webhook_payload=clean_request, audio_output="none")) as events:
                    async for ans in events:
                        if agent_event_error(ans) or canvas.error:
                            raise RuntimeError("Webhook execution failed.")
                        if is_test:
                            append_webhook_trace(agent_id, start_ts, normalize_agent_event(ans))
                        if background:
                            continue
                        if ans["event"] == "message":
                            content = ans["data"]["content"]
                            if ans["data"].get("start_to_think", False):
                                content = "<think>"
                            elif ans["data"].get("end_to_think", False):
                                content = "</think>"
                            if content:
                                contents.append(content)
                        if ans["event"] == "message_end":
                            status = int(ans["data"].get("status", status))
                if canvas.error:
                    raise RuntimeError("Webhook execution failed.")
                await asyncio.to_thread(require_runtime_finish, canvas.task_id)
                bound = False
                if background:
                    async with async_db_connection() as task_db:
                        await task_db.execute(
                            update(UserCanvas)
                            .where(UserCanvas.id == agent_id, UserCanvas.user_id == owner_id)
                            .values(dsl=json.loads(str(canvas)), update_time=UserCanvasService.current_timestamp(), update_date=UserCanvasService.current_datetime())
                        )
                        await task_db.commit()
            if is_test:
                append_webhook_trace(agent_id, start_ts, {"event": "finished", "elapsed_time": time.time() - start_ts, "success": True})
            return {"message": "".join(contents), "success": True, "code": status}
        except Exception:
            logging.error("Webhook execution failed")
            if is_test:
                try:
                    append_webhook_trace(agent_id, start_ts, {"event": "error", "message": "Webhook execution failed."})
                    append_webhook_trace(agent_id, start_ts, {"event": "finished", "elapsed_time": time.time() - start_ts, "success": False})
                except Exception:
                    logging.error("Failed to append webhook trace")
            return {"code": 400, "message": "Webhook execution failed.", "success": False}
        finally:
            if bound:
                with CancelScope(shield=True):
                    try:
                        await asyncio.to_thread(finish_runtime, canvas.task_id)
                    except Exception:
                        logging.error("Failed to finalize webhook runtime")

    if execution_mode == "Immediately":
        status = response_cfg.get("status", 200)
        try:
            status = int(status)
        except (TypeError, ValueError):
            return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg=f"Invalid response status code: {status}")

        if not (200 <= status <= 399):
            return get_data_error_result(retcode=RetCode.BAD_REQUEST, retmsg=f"Invalid response status code: {status}, must be between 200 and 399")

        body_tpl = response_cfg.get("body_template", "")

        def parse_body(body: str):
            if not body:
                return None, "application/json"

            try:
                parsed_body = json.loads(body)
                return parsed_body, "application/json"
            except (json.JSONDecodeError, TypeError):
                return body, "text/plain"

        body, content_type = parse_body(body_tpl)

        async def background_run() -> None:
            await execute_webhook(background=True)

        start_agent_task(background_run())

        if content_type == "application/json":
            return JSONResponse(content=body, status_code=status)
        else:
            return Response(content=body, status_code=status, media_type=content_type)

    else:  # Streaming mode
        result = await execute_webhook(background=False)
        return Response(
            json.dumps(result),
            status_code=result["code"],
            media_type="application/json",
        )


@router.get("/agents/{agent_id}/webhook/logs", summary="获取Webhook跟踪日志")
async def webhook_trace(agent_id: str, request: Request, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    """
    获取Webhook执行的跟踪日志

    Args:
        agent_id: 代理ID
        request: HTTP请求对象（用于获取查询参数）

    Returns:
        包含webhook执行事件的JSON响应
    """

    if await db.scalar(select(UserCanvas.user_id).where(UserCanvas.id == agent_id)) != user.id:
        return get_json_result(retcode=RetCode.OPERATING_ERROR, retmsg="Only the owner of the agent is authorized for this operation.", data=False)

    def encode_webhook_id(start_ts: str) -> str:
        WEBHOOK_ID_SECRET = "webhook_id_secret"
        sig = hmac.new(
            WEBHOOK_ID_SECRET.encode("utf-8"),
            start_ts.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        return base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")

    def decode_webhook_id(enc_id: str, webhooks: dict) -> str | None:
        for ts in webhooks.keys():
            if encode_webhook_id(ts) == enc_id:
                return ts
        return None

    since_ts = request.query_params.get("since_ts")
    if since_ts:
        since_ts = float(since_ts)
    webhook_id = request.query_params.get("webhook_id")

    from core.utils.redis_conn import REDIS_CONN

    key = f"webhook-trace-{agent_id}-logs"
    raw = await asyncio.to_thread(REDIS_CONN.get, key)

    if since_ts is None:
        now = time.time()
        return get_json_result(
            data={
                "webhook_id": None,
                "events": [],
                "next_since_ts": now,
                "finished": False,
            }
        )

    if not raw:
        return get_json_result(
            data={
                "webhook_id": None,
                "events": [],
                "next_since_ts": since_ts,
                "finished": False,
            }
        )

    obj = json.loads(raw)
    webhooks = obj.get("webhooks", {})

    if webhook_id is None:
        candidates = [float(k) for k in webhooks.keys() if float(k) > since_ts]

        if not candidates:
            return get_json_result(
                data={
                    "webhook_id": None,
                    "events": [],
                    "next_since_ts": since_ts,
                    "finished": False,
                }
            )

        start_ts_found = min(candidates)
        real_id = str(start_ts_found)
        webhook_id = encode_webhook_id(real_id)

        return get_json_result(
            data={
                "webhook_id": webhook_id,
                "events": [],
                "next_since_ts": start_ts_found,
                "finished": False,
            }
        )

    real_id = decode_webhook_id(webhook_id, webhooks)

    if not real_id:
        return get_json_result(
            data={
                "webhook_id": webhook_id,
                "events": [],
                "next_since_ts": since_ts,
                "finished": True,
            }
        )

    ws = webhooks.get(str(real_id))
    events = ws.get("events", [])
    new_events = [e for e in events if e.get("ts", 0) > since_ts]

    next_ts = since_ts
    for e in new_events:
        next_ts = max(next_ts, e["ts"])

    finished = any(e.get("event") == "finished" for e in new_events)

    return get_json_result(
        data={
            "webhook_id": webhook_id,
            "events": new_events,
            "next_since_ts": next_ts,
            "finished": finished,
        }
    )
