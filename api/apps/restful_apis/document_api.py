"""RESTful document API endpoints mounted under /api/v1."""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictStr, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.services import document_api_service
from api.apps.services.document_file_http import DocumentFileRoute, document_file_response, download_generated_attachment
from api.apps.services.document_image_http import ImageReadRoute, thumbnail_url
from api.apps.services.document_update_http import DocumentUpdateRoute
from api.apps.services.sandbox_artifact_service import download_artifact
from api.common.check_team_permission import check_kb_team_permission
from api.constants import FILE_NAME_LEN_LIMIT
from api.db import VALID_FILE_TYPES
from api.db.db_models import Document, get_async_db
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.document_file_service import read_document_file
from api.db.services.document_image_service import list_thumbnails, read_dataset_image, read_runtime_image
from api.db.services.document_ingest_service import IngestError, ingest_documents
from api.db.services.document_parser_service import update_document_parser
from api.db.services.document_service import DocumentService
from api.db.services.document_status_service import batch_document_status, writable_dataset
from api.db.services.file_service import FileService, UploadInfoArgumentError, UploadInfoCleanupError
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.identity.document_reader import DocumentReader
from api.utils.api_utils import (
    Principal,
    async_current_tenant_id,
    async_current_user,
    async_document_reader,
    check_duplicate_ids,
    construct_json_result,
    get_error_argument_result,
    get_error_data_result,
    get_result,
    server_error_response,
)
from api.utils.browser_fetch import BrowserFetchError
from api.utils.document_update_contract import DocumentUpdatePatch
from api.utils.pagination_utils import REST_API_MAX_PAGE_SIZE, document_size, first_page, require_unique_pagination
from api.utils.validation_utils import DocumentIngestRequest, validate_upload_parser_config
from common.constants import RetCode, TaskStatus
from common.metadata_config import MetadataField
from common.metadata_utils import convert_conditions, meta_filter, turn2jsonschema

MAXIMUM_OF_UPLOADING_FILES = 256

router = APIRouter()
image_router = APIRouter(route_class=ImageReadRoute)
update_router = APIRouter(route_class=DocumentUpdateRoute)
logger = logging.getLogger(__name__)


@image_router.get("/thumbnails", summary="获取已授权文档的缩略图")
async def thumbnails(doc_ids: list[str] = Query(...), db: AsyncSession = Depends(get_async_db), principal: DocumentReader = Depends(async_document_reader)) -> Response:
    return JSONResponse(content={"code": 0, "message": "success", "data": await list_thumbnails(db, principal, doc_ids)})


@image_router.get("/documents/images/{image_id:path}", summary="读取已登记的数据集图片")
async def dataset_image(image_id: str, db: AsyncSession = Depends(get_async_db), principal: DocumentReader = Depends(async_document_reader)) -> Response:
    result = await read_dataset_image(db, principal, image_id)
    return Response(content=result.data, media_type=result.media_type)


@image_router.get("/documents/runtime/{file_id}/image", summary="读取本人的运行时附件图片")
async def runtime_image(file_id: str, principal: Principal = Depends(async_current_user), db: AsyncSession = Depends(get_async_db)) -> Response:
    result = await read_runtime_image(principal, file_id, db)
    return Response(content=result.data, media_type=result.media_type)


file_router = APIRouter(route_class=DocumentFileRoute)


@file_router.get("/documents/{doc_id}/preview", summary="预览已授权知识库文档")
async def preview_document(doc_id: str, db: AsyncSession = Depends(get_async_db), principal: DocumentReader = Depends(async_document_reader)) -> Response:
    return document_file_response(await read_document_file(db, principal, doc_id))


@file_router.get("/documents/{doc_id}/download", summary="下载知识库文档（owner/admin）")
async def download_document_file(doc_id: str, db: AsyncSession = Depends(get_async_db), principal: Principal = Depends(async_current_user)) -> Response:
    return document_file_response(await read_document_file(db, principal, doc_id, download=True), download=True)


file_router.add_api_route("/documents/runtime/{attachment_id}/download", download_generated_attachment, methods=["GET"], summary="下载本人生成的附件")
router.include_router(file_router)
router.include_router(image_router)


@router.post("/documents/ingest", summary="启动、重置或取消文档解析")
async def ingest(
    request: DocumentIngestRequest,
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    """Success acknowledges submission/reuse; it does not assert worker completion."""
    try:
        result = await ingest_documents(db, request.doc_ids, principal.platform_user_id, request.run, request.delete, request.apply_kb)
        if result is not True:
            raise IngestError("Document ingestion effect could not be confirmed.", RetCode.SERVER_ERROR)
        return construct_json_result(data=result)
    except IngestError as exc:
        return JSONResponse(content={"code": exc.code, "message": str(exc), "data": exc.result})
    except Exception:
        logger.exception("Document ingest failed")
        return JSONResponse(content={"code": RetCode.SERVER_ERROR, "message": "Document ingestion failed; retry to reconcile.", "data": None})


@router.post("/documents/upload", summary="上传聊天附件并获取运行时元数据")
async def upload_info(
    file: list[UploadFile | str] | None = File(None),
    url: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    """Accept repeated file fields or one URL; upload does not create dataset documents."""
    try:
        return get_result(data=await FileService.upload_infos(db, principal.platform_user_id, file, url))
    except UploadInfoArgumentError as exc:
        return get_error_argument_result(str(exc))
    except BrowserFetchError as exc:
        return get_result(retcode=RetCode.SERVER_ERROR, retmsg=str(exc))
    except UploadInfoCleanupError as exc:
        return get_result(retcode=RetCode.EXCEPTION_ERROR, retmsg=str(exc))
    except Exception:
        logger.exception("Runtime document upload failed")
        return get_result(retcode=RetCode.EXCEPTION_ERROR, retmsg="Failed to upload document.")


@router.get("/documents/artifact/{filename}", summary="下载沙箱产物", response_description="成功获取沙箱产物文件")
async def get_artifact(
    filename: str,
    run_id: str | None = None,
    session_id: str | None = None,
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    """Download a sandbox artifact bound to the current user and run."""
    try:
        return await download_artifact(filename, principal.platform_user_id, db, run_id=run_id, session_id=session_id)
    except Exception as exc:
        logger.exception("Failed to download sandbox artifact")
        return server_error_response(exc)


class UpdateDocumentRequest(DocumentUpdatePatch):
    pass


class DeleteDocumentsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str] | None = None
    delete_all: StrictBool = False


class UpdateMetadataConfigRequest(BaseModel):
    # 元数据模板既可以是字段定义数组（前端保存时发的形状：[{key, type, description, enum}, ...]），
    # 也可以是 JSON schema 对象（{type, properties, ...}，历史数据与 turn2jsonschema 的产物）。
    # 读侧两种都吃，写侧就不能只收其中一种——只标 dict 会让数组载荷 422。
    metadata: list[MetadataField] | dict[str, Any]


class MetadataBatchUpdateRequest(BaseModel):
    # A misspelled selector must never become an unrestricted update.
    model_config = ConfigDict(extra="forbid")
    selector: Any = Field(default_factory=dict)
    updates: Any = Field(default_factory=list)
    deletes: Any = Field(default_factory=list)


class DocumentIdsRequest(BaseModel):
    document_ids: list[str] = Field(min_length=1)


def document_status_value(value: Any) -> str:
    if type(value) is str and value in {"0", "1"}:
        return value
    if type(value) is int and value in {0, 1}:
        return str(int(value))
    raise ValueError("status must be 0 or 1")


class BatchDocumentStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    doc_ids: list[StrictStr] = Field(min_length=1)
    status: str

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, value: Any) -> str:
        return document_status_value(value)

    @field_validator("doc_ids")
    @classmethod
    def validate_ids(cls, value: list[str]) -> list[str]:
        if any(not identifier.strip() for identifier in value):
            raise ValueError("doc_ids must contain non-empty document IDs")
        return value


@router.post("/datasets/{dataset_id}/documents/batch-update-status", summary="批量更改文档启用状态")
async def batch_update_document_status(
    dataset_id: str, request: BatchDocumentStatusRequest, db: AsyncSession = Depends(get_async_db), principal: Principal = Depends(async_current_user)
) -> JSONResponse:
    if await writable_dataset(db, dataset_id, principal.id) is None:
        await db.rollback()
        return JSONResponse({"code": RetCode.AUTHENTICATION_ERROR, "message": "Dataset unavailable or no authorization.", "data": {}})
    result = await batch_document_status(db, request.doc_ids, request.status, principal.id, dataset_id)
    failed = any("error" in item for item in result.values())
    return JSONResponse({"code": RetCode.SERVER_ERROR if failed else RetCode.SUCCESS, "message": "Partial failure" if failed else "success", "data": result})


@router.post("/datasets/{dataset_id}/metadata/update", summary="批量更新文档元数据")
@router.patch("/datasets/{dataset_id}/documents/metadatas", summary="批量更新文档元数据")
async def update_metadata(
    dataset_id: str,
    request: MetadataBatchUpdateRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    req = request.model_dump()

    def _update(s: Session) -> Response:
        try:
            result = document_api_service.batch_update_document_metadata(
                s,
                dataset_id,
                tenant_id,
                req["selector"],
                req["updates"],
                req["deletes"],
            )
            return get_result(data=result)
        except document_api_service.MetadataBatchUpdateError as e:
            return get_error_data_result(retmsg=str(e))
        except Exception as e:
            logger.exception(e)
            return server_error_response(e)

    return await db.run_sync(_update)  # TODO(async-phase4)


@update_router.patch("/datasets/{dataset_id}/documents/{document_id}", summary="更新文档")
async def update_document(
    dataset_id: str,
    document_id: str,
    request: UpdateDocumentRequest,
    db: AsyncSession = Depends(get_async_db),
    principal: Principal = Depends(async_current_user),
) -> Response:
    document = await update_document_parser(db, dataset_id, document_id, principal.platform_user_id, request)
    mapped = document_api_service.map_doc_keys(db.sync_session, document)
    mapped.update(state=mapped.get("run"), enabled=document.get("status") == "1")
    return JSONResponse(content=jsonable_encoder({"code": 0, "message": "success", "data": mapped}))


router.include_router(update_router)


@router.put("/datasets/{dataset_id}/documents/{document_id}/metadata/config", summary="更新文档元数据配置")
async def update_metadata_config(
    dataset_id: str,
    document_id: str,
    request: UpdateMetadataConfigRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    """更新单个文档的元数据模板配置（写入 parser_config.metadata）。"""

    def _authorize_config(s: Session, lock: bool = False) -> Response | None:
        if KnowledgebaseService.get_for_settings(s, dataset_id, tenant_id, lock=lock, document_metadata=True) is None:
            if not KnowledgebaseService.get_by_id(s, dataset_id):
                return get_error_data_result(retmsg=f"You don't own the dataset {dataset_id}.")
            return get_result(data=False, retmsg="no authorization", retcode=RetCode.AUTHENTICATION_ERROR)
        return None

    error = await db.run_sync(_authorize_config)  # TODO(async-phase4): existing permission helpers.
    if error is not None:
        return error
    try:
        # Share PATCH's document row lock and refresh any dependency-loaded
        # identity-map snapshot before composing this metadata-only change.
        doc = await db.scalar(select(Document).where(Document.id == document_id, Document.kb_id == dataset_id).with_for_update().execution_options(populate_existing=True))
        if doc is None:
            return get_error_data_result(retmsg=f"document {document_id} not found in dataset {dataset_id}")
        # Match PATCH's document-first lock order and recheck access after
        # waiting for a concurrent writer or a membership revocation.
        error = await db.run_sync(_authorize_config, True)
        if error is not None:
            await db.rollback()
            return error
        # PUT replaces the complete template, including deleted properties/[],
        # while all other parser fields come from the current locked row.
        doc.parser_config = {**(doc.parser_config or {}), "metadata": request.model_dump(exclude_unset=True)["metadata"]}
        doc.update_time = max(DocumentService.current_timestamp(), (doc.update_time or 0) + 1)
        doc.update_date = DocumentService.current_datetime()
        await db.commit()
        await db.refresh(doc)
    except Exception as e:
        await db.rollback()
        logger.exception(e)
        return get_error_data_result(retmsg="Failed to update metadata config", retcode=RetCode.EXCEPTION_ERROR)
    return await db.run_sync(lambda s: get_result(data=document_api_service.map_doc_keys(s, doc)))  # TODO(async-phase4): existing serialization helper.


@router.get("/datasets/{dataset_id}/metadata/summary", summary="获取元数据汇总")
async def metadata_summary(
    dataset_id: str,
    doc_ids: str = Query("", description="逗号分隔的文档 ID，按文档过滤汇总"),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    """获取数据集中文档元数据的汇总统计。

    返回每个元数据键下各值的出现次数，按次数降序排列，
    格式: {"summary": {key: [[value, count], ...], ...}}
    """
    doc_id_list = doc_ids.split(",") if doc_ids else None

    def _summary(s: Session) -> Response:
        if not KnowledgebaseService.accessible(s, kb_id=dataset_id, user_id=tenant_id):
            return get_error_data_result(retmsg=f"You don't own the dataset {dataset_id}.")
        try:
            summary = DocMetadataService.get_metadata_summary(s, dataset_id, doc_id_list)
            return get_result(data={"summary": summary})
        except Exception as e:
            return server_error_response(e)

    return await db.run_sync(_summary)  # TODO(async-phase4)


@router.post("/datasets/{dataset_id}/documents", summary="创建文档（本地文件、网页或空白文档）")
async def upload_documents(
    dataset_id: str,
    request: Request,
    file: list[UploadFile] | None = File(None, description="上传的文件（与 files 等价，至少提供其一）"),
    files: list[UploadFile] | None = File(None, description="上传的文件"),
    name: str | None = Form(None, description="type=web 时的文档名称"),
    url: str | None = Form(None, description="type=web 时的网页 URL"),
    parent_path: str | None = Form(None, description="父文件夹下的可选嵌套路径，使用 '/' 分隔"),
    parser_config: str | None = Form(None, description="文档表格列角色覆盖 JSON，仅 table_column_mode/table_column_roles"),
    creation_type: str = Query("local", alias="type", description="local / web / empty"),
    return_raw_files: bool = Query(False, description="跳过文档键名映射，返回原始文档数据"),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    """统一创建数据集文档（web 会话与 API token 共用入口）。

    - ``type=local`` 或省略时沿用文件上传契约；
    - ``type=web`` 接收 multipart 的 ``name``、``url``；
    - ``type=empty`` 接收 JSON 的 ``name``。
    - multipart 字段 ``file`` 与 ``files`` 等价：``file`` 为正典字段名，
      ``files`` 兼容既有 SDK 消费方，二者可混用、按序合并。
    - ``return_raw_files=true`` 返回原始文档字段（web/admin 消费格式）；
      默认返回映射后的键名（chunk_count/dataset_id/... + run=UNSTART）。
    - ``parser_config`` 只接受 table_column_mode/table_column_roles，逐文档覆盖数据集默认值；非法覆盖在存储和 SQL 写入前拒绝。
    - 只负责上传和创建文档，不自动启动解析任务。
    """
    mode = creation_type.lower()
    if mode not in {"local", "web", "empty"}:
        return get_error_data_result(retmsg='`type` must be one of "local", "web", or "empty".', retcode=RetCode.ARGUMENT_ERROR)

    if mode == "web":
        document_name = (name or "").strip()
        if not document_name:
            return get_error_data_result(retmsg='Lack of "name"', retcode=RetCode.ARGUMENT_ERROR)
        if len(document_name.encode("utf-8")) > FILE_NAME_LEN_LIMIT:
            return get_error_data_result(retmsg=f"File name must be {FILE_NAME_LEN_LIMIT} bytes or less.", retcode=RetCode.ARGUMENT_ERROR)
        if not url:
            return get_error_data_result(retmsg='Lack of "url"', retcode=RetCode.ARGUMENT_ERROR)
        try:
            result = await document_api_service.create_web_document_async(dataset_id, tenant_id, document_name, url)
            return get_result(data=result)
        except document_api_service.DocumentCreationError as e:
            return get_error_data_result(retmsg=str(e), retcode=e.retcode)
        except BrowserFetchError as exc:
            return get_error_data_result(retmsg=str(exc), retcode=RetCode.SERVER_ERROR)
        except Exception as exc:
            logger.error("Web document creation failed (%s)", type(exc).__name__)
            return get_error_data_result(retmsg="Web document creation failed.", retcode=RetCode.SERVER_ERROR)

    if mode == "empty":
        try:
            payload = await request.json()
        except ValueError:
            return get_error_data_result(retmsg="Request body must be a JSON object.", retcode=RetCode.ARGUMENT_ERROR)
        if not isinstance(payload, dict):
            return get_error_data_result(retmsg="Request body must be a JSON object.", retcode=RetCode.ARGUMENT_ERROR)
        raw_name = payload.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            return get_error_data_result(retmsg="File name can't be empty.", retcode=RetCode.ARGUMENT_ERROR)
        document_name = raw_name.strip()
        if len(document_name.encode("utf-8")) > FILE_NAME_LEN_LIMIT:
            return get_error_data_result(retmsg=f"File name must be {FILE_NAME_LEN_LIMIT} bytes or less.", retcode=RetCode.ARGUMENT_ERROR)
        try:
            result = await db.run_sync(lambda s: document_api_service.create_empty_document(s, dataset_id, tenant_id, document_name))  # TODO(async-phase4)
            return get_result(data=result)
        except document_api_service.DocumentCreationError as e:
            return get_error_data_result(retmsg=str(e), retcode=e.retcode)
        except Exception:
            logger.exception("Empty document creation failed")
            return get_error_data_result(retmsg="Internal server error")

    try:
        parser_config_override = validate_upload_parser_config(json.loads(parser_config)) if parser_config is not None else None
    except (ValueError, TypeError) as exc:
        return get_error_data_result(retmsg=str(exc), retcode=RetCode.ARGUMENT_ERROR)

    file_objs = (file or []) + (files or [])
    if not file_objs:
        return get_error_data_result(retmsg="No file part!", retcode=RetCode.ARGUMENT_ERROR)
    if len(file_objs) > MAXIMUM_OF_UPLOADING_FILES:
        return get_error_data_result(retmsg=f"You try to upload {len(file_objs)} files, which exceeds the maximum number: {MAXIMUM_OF_UPLOADING_FILES}", retcode=RetCode.ARGUMENT_ERROR)

    file_contents: list[tuple[bytes, str]] = []
    for file_obj in file_objs:
        if not file_obj.filename:
            return get_error_data_result(retmsg="No file selected!", retcode=RetCode.ARGUMENT_ERROR)
        if len(file_obj.filename.encode("utf-8")) > FILE_NAME_LEN_LIMIT:
            return get_error_data_result(retmsg=f"File name must be {FILE_NAME_LEN_LIMIT} bytes or less.", retcode=RetCode.ARGUMENT_ERROR)
        file_contents.append((await file_obj.read(), file_obj.filename))

    def _upload(s: Session) -> Response:
        kb = KnowledgebaseService.get_by_id(s, dataset_id)
        if not kb:
            return get_error_data_result(retmsg=f"Can't find the dataset with ID {dataset_id}!", retcode=RetCode.DATA_ERROR)
        if not check_kb_team_permission(s, kb, tenant_id):
            return get_error_data_result(retmsg="no authorization", retcode=RetCode.AUTHENTICATION_ERROR)

        err, uploaded = FileService.upload_document(s, kb, file_contents, tenant_id, parent_path=parent_path, parser_config_override=parser_config_override)
        if not uploaded:
            if err:
                return get_error_data_result(retmsg="\n".join(err), retcode=RetCode.SERVER_ERROR)
            return get_error_data_result(retmsg="There seems to be an issue with your file format. Please verify it is correct and not corrupted.", retcode=RetCode.DATA_ERROR)

        docs = [item[0] for item in uploaded]
        if not return_raw_files:
            docs = [document_api_service.map_doc_keys_with_run_status(doc, "0") for doc in docs]
        if err:
            return JSONResponse(content=jsonable_encoder({"code": RetCode.SERVER_ERROR, "message": "\n".join(err), "data": docs}))
        return get_result(data=docs)

    return await db.run_sync(_upload)  # TODO(async-phase4)


def _parse_object_query_param(raw_value: str | None, name: str) -> tuple[dict[str, Any], Response | None]:
    if not raw_value:
        return {}, None
    try:
        value = json.loads(raw_value)
    except json.JSONDecodeError:
        return {}, get_error_data_result(retmsg=f"{name} must be valid JSON.")
    if not isinstance(value, dict):
        return {}, get_error_data_result(retmsg=f"{name} must be an object.")
    return value, None


def _metadata_document_ids(
    db: Session,
    dataset_id: str,
    metadata_condition: dict[str, Any],
    metadata: dict[str, Any],
) -> list[str] | None:
    """Resolve metadata filters, distinguishing no filter (None) from no matches ([])."""
    if not metadata_condition and not metadata:
        return None

    metas = DocMetadataService.get_flatted_meta_by_kbs(db, [dataset_id])
    doc_ids: set[str] | None = None

    if metadata_condition.get("conditions"):
        doc_ids = set(meta_filter(metas, convert_conditions(metadata_condition), metadata_condition.get("logic", "and")))
        if not doc_ids:
            return []

    if metadata:
        metadata_doc_ids: set[str] | None = None
        for key, raw_values in metadata.items():
            if raw_values is None:
                continue
            values = raw_values if isinstance(raw_values, list) else [raw_values]
            normalized_values = [str(value) for value in values if value is not None and str(value).strip()]
            if not normalized_values:
                continue
            key_doc_ids: set[str] = set()
            for value in normalized_values:
                key_doc_ids.update(metas.get(key, {}).get(value, []))
            metadata_doc_ids = key_doc_ids if metadata_doc_ids is None else metadata_doc_ids & key_doc_ids
            if not metadata_doc_ids:
                return []

        if metadata_doc_ids is not None:
            doc_ids = metadata_doc_ids if doc_ids is None else doc_ids & metadata_doc_ids

    return list(doc_ids) if doc_ids is not None else None


def _document_query_values(*groups: list[str] | None) -> list[str]:
    return [value.strip() for group in groups for value in group or [] if value.strip()]


def _merge_metadata_query(request: Request, metadata: dict[str, Any]) -> Response | None:
    """The Web serializer may repeat metadata[key] or metadata[key][] alongside JSON."""
    for key, value in request.query_params.multi_items():
        if not key.startswith("metadata[") or not value.strip():
            continue
        name = key.removeprefix("metadata[").removesuffix("[]").removesuffix("]")
        if not key.endswith("]") or not name or "[" in name or "]" in name:
            return get_error_data_result(retmsg="Invalid metadata filter key.")
        prior = metadata.setdefault(name, [])
        if not isinstance(prior, list):
            prior = metadata[name] = [prior]
        prior.append(value.strip())
    return None


@router.get("/datasets/{dataset_id}/documents", summary="获取文档列表", dependencies=[Depends(require_unique_pagination)])
async def list_documents(
    dataset_id: str,
    request: Request,
    page: Annotated[int, Query(ge=1), BeforeValidator(first_page)] = 1,
    page_size: Annotated[int, Query(ge=1, le=REST_API_MAX_PAGE_SIZE), BeforeValidator(document_size)] = 30,
    orderby: str = Query("create_time"),
    desc: bool = Query(True),
    list_type: str | None = Query(None, alias="type", description="filter=返回过滤面板聚合统计（忽略分页）"),
    keywords: str | None = Query(None),
    document_id: str | None = Query(None, alias="id"),
    document_ids: list[str] | None = Query(None, alias="ids", description="按文档 ID 批量过滤（与 id 互斥）"),
    document_ids_array: list[str] | None = Query(None, alias="ids[]"),
    document_name: str | None = Query(None, alias="name"),
    suffix: list[str] | None = Query(None),
    suffix_array: list[str] | None = Query(None, alias="suffix[]"),
    file_types_array: list[str] | None = Query(None, alias="types[]"),
    file_types: list[str] | None = Query(None, alias="types"),
    run: list[str] | None = Query(None),
    run_status: list[str] | None = Query(None),
    run_array: list[str] | None = Query(None, alias="run[]"),
    run_status_array: list[str] | None = Query(None, alias="run_status[]"),
    create_time_from: int = Query(0),
    create_time_to: int = Query(0),
    metadata_condition: str | None = Query(None, description="元数据复合过滤条件（JSON 对象）"),
    metadata: str | None = Query(None, description="元数据精确过滤条件（JSON 对象）"),
    return_empty_metadata: bool = Query(False, description="仅返回无元数据文档"),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    """统一 web 会话与 API token 的 RESTful 文档列表入口；``type=filter`` 返回过滤面板聚合统计。"""
    if orderby not in {"create_time", "update_time", "name"}:
        return get_error_data_result(retmsg=f"invalid orderby field: {orderby}", retcode=RetCode.ARGUMENT_ERROR)
    if (page - 1) * page_size > 2**63 - 1:
        return get_error_data_result(retmsg="Invalid page offset", retcode=RetCode.ARGUMENT_ERROR)
    keywords = keywords.strip() if keywords else None
    if len(request.query_params.getlist("id")) > 1:
        return get_error_data_result(retmsg="Use ids for multiple document IDs.")
    if any(not value.strip() for key in ("id", "ids", "ids[]") for value in request.query_params.getlist(key)):
        return get_error_data_result(retmsg="Document IDs cannot be blank")
    document_id = document_id.strip() if document_id else None
    document_ids = _document_query_values(document_ids, document_ids_array)
    suffix = _document_query_values(suffix, suffix_array)
    file_types = _document_query_values(file_types, file_types_array)
    invalid_types = {file_type for file_type in file_types if file_type not in VALID_FILE_TYPES}
    if invalid_types:
        invalid = ", ".join(sorted(invalid_types))
        return get_error_data_result(retmsg=f"Invalid filter conditions: {invalid} type{'s' if len(invalid_types) > 1 else ''}")

    status_text_to_numeric = {status.name: status.value for status in TaskStatus}
    raw_statuses = _document_query_values(run, run_status, run_array, run_status_array)
    converted_statuses = [status_text_to_numeric.get(status.upper(), status) for status in raw_statuses]
    valid_statuses = set(status_text_to_numeric.values())
    invalid_statuses = {status for status in converted_statuses if status not in valid_statuses}
    if invalid_statuses:
        return get_error_data_result(retmsg=f"Invalid filter run status conditions: {', '.join(sorted(invalid_statuses))}")

    if document_id and document_ids:
        return get_error_data_result(retmsg=f"Should not provide both 'id':{document_id} and 'ids':{document_ids}")

    metadata_condition_value, error = _parse_object_query_param(metadata_condition, "metadata_condition")
    if error is not None:
        return error
    conditions = metadata_condition_value.get("conditions", [])
    if metadata_condition_value.get("logic", "and") not in ("and", "or") or not isinstance(conditions, list):
        return get_error_data_result(retmsg="Invalid metadata condition.")
    for condition in conditions:
        if (
            not isinstance(condition, dict)
            or not isinstance(condition.get("name"), str)
            or not condition["name"].strip()
            or not isinstance(condition.get("comparison_operator"), str)
            or "value" not in condition
        ):
            return get_error_data_result(retmsg="Invalid metadata condition.")
    metadata_value, error = _parse_object_query_param(metadata, "metadata")
    if error is not None:
        return error
    for values in metadata_value.values():
        if any(isinstance(value, (dict, list)) for value in (values if isinstance(values, list) else [values])):
            return get_error_data_result(retmsg="Metadata values must be scalars or arrays of scalars.")
    error = _merge_metadata_query(request, metadata_value)
    if error is not None:
        return error
    empty_flags = metadata_value.pop("empty_metadata", [])
    for flag in empty_flags if isinstance(empty_flags, list) else [empty_flags]:
        if flag is None or not str(flag).strip():
            continue
        value = str(flag).strip().lower()
        if value not in {"true", "false", "1", "0", "t", "f"}:
            return get_error_data_result(retmsg="Invalid empty_metadata filter.")
        return_empty_metadata = return_empty_metadata or value in {"true", "1", "t"}
    if return_empty_metadata:
        metadata_condition_value = {}
        metadata_value = {}

    def _list(sync_db: Session) -> Response:
        if not KnowledgebaseService.accessible(sync_db, kb_id=dataset_id, user_id=tenant_id):
            return get_error_data_result(retmsg=f"You don't own the dataset {dataset_id}.")

        if document_id and not DocumentService.query(sync_db, id=document_id, kb_id=dataset_id):
            return get_error_data_result(retmsg=f"you don't own the document {document_id}")
        if document_name and not DocumentService.query(sync_db, name=document_name, kb_id=dataset_id):
            return get_error_data_result(retmsg=f"you don't own the document {document_name}")

        doc_ids = _metadata_document_ids(sync_db, dataset_id, metadata_condition_value, metadata_value)
        if document_id:
            doc_ids = [document_id] if doc_ids is None or document_id in doc_ids else []
        if document_ids:
            matches = set(doc_ids) if doc_ids is not None else None
            doc_ids = [candidate for candidate in document_ids if matches is None or candidate in matches]

        if list_type == "filter":
            try:
                docs_filter, filter_total = DocumentService.get_filter_by_kb_id(
                    sync_db,
                    dataset_id,
                    keywords or "",
                    converted_statuses,
                    file_types,
                    suffix,
                    name=document_name,
                    doc_ids=doc_ids,
                    return_empty_metadata=return_empty_metadata,
                    create_time_from=create_time_from,
                    create_time_to=create_time_to,
                )
                return get_result(data={"total": filter_total, "filter": docs_filter})
            except Exception as exc:
                logger.error("Document filter aggregation failed (%s)", type(exc).__name__)
                return get_error_data_result(retmsg="Document filters are unavailable.")

        docs, total = DocumentService.get_by_kb_id(
            sync_db,
            dataset_id,
            page,
            page_size,
            orderby,
            desc,
            keywords,
            converted_statuses,
            file_types,
            suffix,
            name=document_name,
            doc_ids=doc_ids,
            return_empty_metadata=return_empty_metadata,
            create_time_from=create_time_from,
            create_time_to=create_time_to,
        )

        output_docs = [document_api_service.map_doc_keys(sync_db, doc) for doc in docs]
        for doc in output_docs:
            thumbnail = doc.get("thumbnail")
            doc["thumbnail"] = thumbnail_url(dataset_id, thumbnail)
            if doc.get("source_type"):
                doc["source_type"] = doc["source_type"].split("/")[0]
            parser_config = doc.get("parser_config") or {}
            if parser_config.get("metadata"):
                parser_config["metadata"] = turn2jsonschema(parser_config["metadata"])
                doc["parser_config"] = parser_config

        return get_result(data={"total": total, "docs": output_docs})

    try:
        return await db.run_sync(_list)  # TODO(async-phase4)
    except Exception as exc:
        logger.error("Document list failed (%s)", type(exc).__name__)
        return get_error_data_result(retmsg="failed to get documents")


@router.delete("/datasets/{dataset_id}/documents", summary="批量删除文档")
async def delete_documents(
    dataset_id: str,
    request: DeleteDocumentsRequest,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    """删除数据集中的文档（web 会话与 API token 统一入口）。

    - ``ids`` 与 ``delete_all=true`` 互斥，且必须提供其一。
    - 只能删除属于本数据集的文档，其余 ID 一律拒绝。
    - 删除范围包含文档记录、文件关联、存储对象与解析任务。
    """

    if request.ids and len(set(request.ids)) != len(request.ids):
        return get_error_data_result(retmsg="Duplicate document ids.", retcode=RetCode.ARGUMENT_ERROR)

    def _delete(s: Session) -> Response:
        if not KnowledgebaseService.accessible(s, kb_id=dataset_id, user_id=tenant_id):
            return get_error_data_result(retmsg=f"You don't own the dataset {dataset_id}.")

        doc_ids = request.ids or []
        if not request.delete_all and not doc_ids:
            return get_error_data_result(retmsg=f"should either provide doc ids or set delete_all(true), dataset: {dataset_id}.")
        if request.delete_all and "ids" in request.model_fields_set:
            return get_error_data_result(retmsg=f"should not provide both doc ids and delete_all(true), dataset: {dataset_id}.")

        dataset_doc_ids = {doc.id for doc in DocumentService.query(s, kb_id=dataset_id)}
        if request.delete_all:
            doc_ids = list(dataset_doc_ids)
        else:
            invalid_ids = [doc_id for doc_id in doc_ids if doc_id not in dataset_doc_ids]
            if invalid_ids:
                return get_error_data_result(retmsg=f"These documents do not belong to dataset {dataset_id} or Document not found: {', '.join(invalid_ids)}")

        try:
            errors = FileService.delete_docs(s, doc_ids, tenant_id)
        except Exception as exc:
            return server_error_response(exc)
        if errors:
            return get_error_data_result(retmsg=str(errors))

        return get_result(data={"deleted": len(doc_ids)})

    return await db.run_sync(_delete)  # TODO(async-phase4)


@router.post("/datasets/{dataset_id}/documents/parse", summary="解析数据集中的文档")
async def parse_documents(
    dataset_id: str,
    request: DocumentIdsRequest,
    principal: Principal = Depends(async_current_user),
) -> Response:
    unique_doc_ids, duplicate_messages = check_duplicate_ids(request.document_ids, "document")
    try:
        result = await document_api_service.parse_dataset_documents_async(dataset_id, principal.platform_user_id, unique_doc_ids, list(duplicate_messages))
        return get_result(data=result)
    except document_api_service.DocumentParseError as e:
        if e.result is not None:
            return JSONResponse(content={"code": int(RetCode.DATA_ERROR), "message": str(e), "data": e.result})
        return get_error_data_result(retmsg=str(e))
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.post("/datasets/{dataset_id}/documents/stop", summary="停止解析数据集中的文档")
async def stop_parse_documents(
    dataset_id: str,
    request: DocumentIdsRequest,
    principal: Principal = Depends(async_current_user),
) -> Response:
    unique_doc_ids, duplicate_messages = check_duplicate_ids(request.document_ids, "document")
    try:
        result = await document_api_service.stop_dataset_documents_async(dataset_id, principal.platform_user_id, unique_doc_ids, list(duplicate_messages))
        return get_result(data=result)
    except document_api_service.DocumentParseError as e:
        if e.result is not None:
            return JSONResponse(content={"code": int(RetCode.DATA_ERROR), "message": str(e), "data": e.result})
        return get_error_data_result(retmsg=str(e))
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")
