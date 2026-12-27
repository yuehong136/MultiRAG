"""
@project: multirag
@Author：龙
@file： memory_api.py
@date：2026/03/18
@desc: Memory API 网关层 - 负责路由和参数解析，业务逻辑委托给service层
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictStr
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps.services import memory_api_service, memory_context_service
from api.apps.services.memory_revision_service import LegacyStateReconciliationRequired
from api.constants import MEMORY_NAME_LIMIT, MEMORY_SIZE_LIMIT
from api.db.db_models import get_async_db
from api.db.model_contract import ModelID
from api.identity.principal import AuthenticationSource
from api.utils.api_utils import Principal, async_current_user, get_error_argument_result, get_json_result
from api.utils.pagination_utils import REST_API_MAX_PAGE_SIZE, validate_rest_api_page_size, validate_rest_api_pagination
from common import settings
from common.constants import RetCode
from common.exceptions import ArgumentException, NotFoundException
from memory.revisions.domain import RevisionConflict
from memory.revisions.identifiers import wire_message_identifiers

router = APIRouter()
logger = logging.getLogger(__name__)


# ==================== Pydantic Models (V2 风格) ====================


def _configured_embedding(value: str) -> str:
    if not settings.builtin_embedding_name(value):
        raise ValueError("A registered embedding model ID or configured Builtin reference is required.")
    return value


MemoryEmbedding = ModelID | Annotated[StrictStr, Field(max_length=128), AfterValidator(_configured_embedding)]


class CreateMemoryRequest(BaseModel):
    """创建Memory请求模型"""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(..., min_length=1, max_length=MEMORY_NAME_LIMIT, description="Memory名称")
    memory_type: list[str] = Field(..., min_length=1, description="Memory类型列表，如['raw', 'semantic']")
    embd_id: MemoryEmbedding = Field(..., description="嵌入模型ID")
    llm_id: ModelID = Field(..., description="LLM模型ID")


class UpdateMemoryRequest(BaseModel):
    """更新Memory请求模型"""

    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(None, max_length=MEMORY_NAME_LIMIT, description="Memory名称")
    avatar: str | None = Field(None, description="头像base64字符串")
    description: str | None = Field(None, description="描述")
    embd_id: MemoryEmbedding | None = Field(None, description="嵌入模型ID")
    memory_type: list[str] | None = Field(None, min_length=1, description="Memory类型列表")
    llm_id: ModelID | None = Field(None, description="LLM模型ID")
    permissions: str | None = Field(None, description="权限范围：me|team")
    memory_size: int | None = Field(None, gt=0, le=MEMORY_SIZE_LIMIT, description="最大Memory大小（字节）")
    forgetting_policy: str | None = Field(None, description="遗忘策略：fifo|lru")
    temperature: float | None = Field(None, ge=0, le=1, description="LLM温度参数")
    system_prompt: str | None = Field(None, description="系统提示词")
    user_prompt: str | None = Field(None, description="用户提示词")
    tenant_llm_id: ModelID | None = Field(None, description="租户LLM模型关联ID")
    tenant_embd_id: ModelID | None = Field(None, description="租户嵌入模型关联ID")


# ==================== API Endpoints ====================


@router.post("/memories", summary="创建Memory", response_description="成功创建Memory")
async def create_memory(request_body: CreateMemoryRequest, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    memory_info = {
        "name": request_body.name,
        "memory_type": request_body.memory_type,
        "embd_id": request_body.embd_id,
        "llm_id": request_body.llm_id,
    }
    try:
        memory_info = await db.run_sync(lambda s: memory_api_service.resolve_memory_models(s, user.id, memory_info))  # TODO(async-phase4)
        success, result = await db.run_sync(lambda s: memory_api_service.create_memory(s, user.id, memory_info))  # TODO(async-phase4)
        if success:
            return get_json_result(data=result)
        else:
            return get_json_result(data=False, retmsg=result, retcode=RetCode.SERVER_ERROR)
    except ArgumentException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.ARGUMENT_ERROR)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.put("/memories/{memory_id}", summary="更新Memory", response_description="成功更新Memory")
async def update_memory(memory_id: str, request_body: UpdateMemoryRequest, user: Principal = Depends(async_current_user)) -> JSONResponse:
    new_settings = dict(request_body.model_dump(exclude_unset=True).items())
    try:
        # msg_store 占用检查与 DB 交错：整块在工作线程 + 自开短会话执行
        success, result = await memory_api_service.update_memory_async(memory_id, new_settings, user_id=user.id)
        if success:
            return get_json_result(data=result)
        else:
            return get_json_result(data=False, retmsg=result, retcode=RetCode.SERVER_ERROR)
    except RevisionConflict as error:
        return get_json_result(data=False, retmsg=error.code, retcode=RetCode.CONFLICT)
    except memory_api_service.MemoryPermissionDenied as error:
        return get_json_result(data=False, retmsg=str(error), retcode=RetCode.FORBIDDEN)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except ArgumentException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.ARGUMENT_ERROR)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.delete("/memories/{memory_id}", summary="删除Memory", response_description="成功删除Memory")
async def delete_memory(memory_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    try:
        # msg_store 索引删除与 DB 交错：整块在工作线程 + 自开短会话执行
        await memory_api_service.delete_memory_async(memory_id, user_id=user.id, db=db)
        return get_json_result(data=True)
    except LegacyStateReconciliationRequired as error:
        return get_json_result(data={"operation_id": error.operation_id, "error_code": error.code, "requires_reconciliation": True}, retmsg=error.code, retcode=RetCode.CONFLICT)
    except RevisionConflict as error:
        return get_json_result(data=False, retmsg=error.code, retcode=RetCode.CONFLICT)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.get("/memories", summary="获取Memory列表", response_description="成功获取Memory列表", dependencies=[Depends(validate_rest_api_pagination)])
async def list_memory(
    tenant_id: list[str] | None = Query(None, description="租户ID列表"),
    owner_ids: list[str] | None = Query(None, description="所有者租户ID列表；仅缩小可见范围"),
    memory_type: list[str] | None = Query(None, description="Memory类型列表"),
    storage_type: str | None = Query(None, description="存储类型"),
    keywords: str | None = Query(None, description="搜索关键词"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(50, description="每页数量", ge=1, le=REST_API_MAX_PAGE_SIZE),
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    filter_params = {}
    if tenant_id is not None:
        filter_params["tenant_id"] = tenant_id
    if owner_ids is not None:
        filter_params["owner_ids"] = owner_ids
    if memory_type is not None:
        filter_params["memory_type"] = memory_type
    if storage_type is not None:
        filter_params["storage_type"] = storage_type
    try:
        result = await db.run_sync(lambda s: memory_api_service.list_memory(s, user.id, filter_params, keywords or "", page, page_size))  # TODO(async-phase4)
        return get_json_result(data=result)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.get("/memories/{memory_id}/config", summary="获取Memory配置", response_description="成功获取Memory配置")
async def get_memory_config(memory_id: str, db: AsyncSession = Depends(get_async_db), user: Principal = Depends(async_current_user)) -> JSONResponse:
    try:
        result = await db.run_sync(lambda s: memory_api_service.get_memory_config(s, memory_id, user_id=user.id))  # TODO(async-phase4)
        return get_json_result(data=result)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.get("/memories/{memory_id}", summary="获取Memory详情", response_description="成功获取Memory详情及消息列表", dependencies=[Depends(validate_rest_api_pagination)])
async def get_memory_messages(
    memory_id: str,
    agent_id: list[str] | None = Query(None, description="Agent ID列表"),
    keywords: str | None = Query(None, description="搜索关键词"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(50, description="每页数量", ge=1, le=REST_API_MAX_PAGE_SIZE),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    if agent_id and len(agent_id) == 1 and "," in agent_id[0]:
        agent_id = agent_id[0].split(",")
    try:
        # msg_store 列表与 DB 富化交错：整块在工作线程 + 自开短会话执行
        result = await memory_api_service.get_memory_messages_async(memory_id, agent_id or [], keywords.strip() if keywords else "", page, page_size, user_id=user.id)
        return get_json_result(data=result)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


# ==================== Message Endpoints ====================


class AddMessageRequest(BaseModel):
    """添加消息请求模型"""

    memory_id: str | list[str] = Field(..., description="Memory ID or list of Memory IDs")
    agent_id: str = Field(..., description="Agent ID")
    session_id: str = Field(..., description="Session ID")
    user_input: str = Field(..., description="User input message")
    agent_response: str = Field(..., description="Agent response message")
    user_id: str = Field(default="", description="External subject for API-key authentication; otherwise the authenticated user is used")
    operation_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


class UpdateMessageRequest(BaseModel):
    """更新消息状态请求模型"""

    status: bool = Field(..., description="Message status (True=active, False=inactive)")


@router.post("/messages", summary="添加消息到记忆")
async def add_message(
    request_body: AddMessageRequest,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    memory_ids = request_body.memory_id
    if isinstance(memory_ids, str):
        memory_ids = [memory_ids]

    message_dict = {
        "user_id": request_body.user_id if user.authentication.source is AuthenticationSource.SDK_API_TOKEN else user.id,
        "agent_id": request_body.agent_id,
        "session_id": request_body.session_id,
        "user_input": request_body.user_input,
        "agent_response": request_body.agent_response,
    }

    from api.db.joint_services.memory_write_runtime import supports_coordinated_writes

    operations: list[dict[str, Any]] = []
    if supports_coordinated_writes():
        res, msg = await memory_api_service.add_message(db, memory_ids, message_dict, user_id=user.id, operation_id=request_body.operation_id, operation_results=operations)
    else:
        if request_body.operation_id is not None:
            return get_json_result(retcode=RetCode.ARGUMENT_ERROR, retmsg="This backend does not support operation-based memory appends.")
        res, msg = await memory_api_service.add_message(db, memory_ids, message_dict, user_id=user.id)
    if res:
        if request_body.operation_id is not None:
            return get_json_result(retmsg=msg, data=wire_message_identifiers({"operations": operations}))
        return get_json_result(retmsg=msg)
    if operations:
        return get_json_result(retcode=RetCode.CONFLICT, retmsg=msg, data=wire_message_identifiers({"operations": operations, "requires_reconciliation": True}))
    return get_json_result(retcode=RetCode.SERVER_ERROR, retmsg="Some messages failed to add. Detail:" + msg)


@router.delete("/messages/{memory_id}:{message_id}", summary="忘记（软删除）消息")
async def forget_message(
    memory_id: str,
    message_id: int,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    try:
        # DB 读 + msg_store 更新交错：整块在工作线程 + 自开短会话执行
        await memory_api_service.forget_message_async(memory_id, message_id, user_id=user.id, db=db)
        return get_json_result(data=True)
    except LegacyStateReconciliationRequired as error:
        return get_json_result(data={"operation_id": error.operation_id, "error_code": error.code, "requires_reconciliation": True}, retmsg=error.code, retcode=RetCode.CONFLICT)
    except RevisionConflict as error:
        return get_json_result(data=False, retmsg=error.code, retcode=RetCode.CONFLICT)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.put("/messages/{memory_id}:{message_id}", summary="更新消息状态")
async def update_message(
    memory_id: str,
    message_id: int,
    request_body: UpdateMessageRequest,
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    if not isinstance(request_body.status, bool):
        return get_error_argument_result("Status must be a boolean.")
    try:
        # DB 读 + msg_store 更新交错：整块在工作线程 + 自开短会话执行
        update_succeed = await memory_api_service.update_message_status_async(memory_id, message_id, request_body.status, user_id=user.id, db=db)
        if update_succeed:
            return get_json_result(data=update_succeed)
        else:
            return get_json_result(data=False, retcode=RetCode.SERVER_ERROR, retmsg=f"Failed to set status for message '{message_id}' in memory '{memory_id}'.")
    except LegacyStateReconciliationRequired as error:
        return get_json_result(data={"operation_id": error.operation_id, "error_code": error.code, "requires_reconciliation": True}, retmsg=error.code, retcode=RetCode.CONFLICT)
    except RevisionConflict as error:
        return get_json_result(data=False, retmsg=error.code, retcode=RetCode.CONFLICT)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.get("/messages/search", summary="搜索记忆中的消息")
async def search_message(
    memory_id: list[str] = Query(..., description="List of Memory IDs"),
    query: str = Query(..., description="Search query"),
    similarity_threshold: float = Query(default=0.2, description="Minimum similarity threshold"),
    keywords_similarity_weight: float = Query(default=0.7, description="Weight for keyword similarity"),
    top_n: int = Query(default=5, description="Maximum number of results"),
    agent_id: str = Query(default="", description="Optional Agent ID filter"),
    session_id: str = Query(default="", description="Optional Session ID filter"),
    user_id: str = Query(default="", description="Optional User ID filter"),
    include_sources: bool = Query(default=False, description="Include bounded provenance diagnostics"),
    db: AsyncSession = Depends(get_async_db),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    try:
        top_n = validate_rest_api_page_size(top_n)
        if top_n < 1:
            raise ValueError(f"top_n must be between 1 and {REST_API_MAX_PAGE_SIZE}")
    except ValueError as exc:
        return get_error_argument_result(str(exc))
    if len(memory_id) == 1 and "," in memory_id[0]:
        memory_id = memory_id[0].split(",")
    if include_sources:
        if len(memory_api_service._split_filter_values(memory_id)) > 100 or not query.strip() or len(query) > 8192 or not 0 <= similarity_threshold <= 1 or not 0 <= keywords_similarity_weight <= 1:
            return get_error_argument_result("Invalid bounded source-search parameters.")
        try:
            enriched = await memory_context_service.search_with_sources(
                db,
                memory_id,
                query.strip(),
                actor_id=user.id,
                top_n=top_n,
                subject_id=user_id or None,
                agent_id=agent_id or None,
                session_id=session_id or None,
                similarity_threshold=similarity_threshold,
                keywords_similarity_weight=keywords_similarity_weight,
            )
            return get_json_result(data=enriched)
        except Exception as error:
            logger.error("Memory source search failed (%s)", type(error).__name__)
            return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)
    filter_dict = {"memory_id": memory_id, "agent_id": agent_id, "session_id": session_id, "user_id": user_id}
    params = {
        "query": query,
        "similarity_threshold": similarity_threshold,
        "keywords_similarity_weight": keywords_similarity_weight,
        "top_n": top_n,
    }
    # query_message：DB + embedding HTTP + msg_store 检索交错：整块在工作线程 + 自开短会话执行
    res = await memory_api_service.search_message_async(filter_dict, params, user_id=user.id)
    return get_json_result(data=res)


@router.get("/messages", summary="获取最近的消息")
async def get_messages(
    memory_id: list[str] = Query(..., description="List of Memory IDs"),
    agent_id: str = Query(default="", description="Agent ID"),
    session_id: str = Query(default="", description="Session ID"),
    limit: int = Query(default=10, description="Maximum number of messages"),
    message_type: Literal["raw", "semantic", "episodic", "procedural"] | None = Query(default=None, description="Optional memory type filter"),
    user_id: str | None = Query(default=None, max_length=256, description="Optional message subject filter"),
    status: bool | None = Query(default=None, description="Optional active-state filter"),
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    try:
        limit = validate_rest_api_page_size(limit)
        if limit < 1:
            raise ValueError(f"limit must be between 1 and {REST_API_MAX_PAGE_SIZE}")
    except ValueError as exc:
        return get_error_argument_result(str(exc))
    if len(memory_id) == 1 and "," in memory_id[0]:
        memory_id = memory_id[0].split(",")
    if not memory_id:
        return get_error_argument_result("memory_ids is required.")
    try:
        # DB 读 + msg_store 最近消息交错：整块在工作线程 + 自开短会话执行
        options: dict[str, str | bool] = {}
        if message_type is not None:
            options["message_type"] = message_type
        if user_id is not None:
            options["subject_id"] = user_id
        if status is not None:
            options["status"] = status
        res = await memory_api_service.get_messages_async(memory_id, agent_id, session_id, limit, user_id=user.id, **options)
        return get_json_result(data=res)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)


@router.get("/messages/{memory_id}:{message_id}/content", summary="获取消息内容")
async def get_message_content(
    memory_id: str,
    message_id: int,
    user: Principal = Depends(async_current_user),
) -> JSONResponse:
    try:
        # DB 读 + msg_store 取内容交错：整块在工作线程 + 自开短会话执行
        res = await memory_api_service.get_message_content_async(memory_id, message_id, user_id=user.id)
        return get_json_result(data=res)
    except NotFoundException as e:
        logger.error(e)
        return get_json_result(data=False, retmsg=str(e.msg), retcode=RetCode.NOT_FOUND)
    except Exception as e:
        logger.error(e)
        return get_json_result(data=False, retmsg="Internal server error", retcode=RetCode.SERVER_ERROR)
