"""
@project: multirag
@file: file_api.py
@desc: File API 网关层 - RESTful 风格的文件管理接口，挂在 /api/v1 下。

对标 ragflow `api/apps/restful_apis/file_api.py`（#13741）。路由 + 鉴权 + 参数校验，
业务逻辑委托给 services/file_api_service.py。

鉴权：复用统一异步鉴权依赖 async_current_tenant_id（同时接受 web 会话 JWT 与 SDK API-key），
      运行时附件另校验个人属主，与聊天消费使用同一身份。

旧 ``file_app.py`` 已随 RESTful 迁移删除；本模块是文件管理的唯一网关。
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from collections.abc import AsyncGenerator
from io import BytesIO
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as MultipartFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.responses import StreamingResponse

from api.apps.deps import get_storage
from api.apps.restful_apis.skill_api import failure
from api.apps.services import file_api_service
from api.db import FileType
from api.db.db_models import get_async_db
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService, UploadInfoArgumentError, UploadInfoCleanupError
from api.skills import core_files
from api.skills.package import MAX_FILE_SIZE, MAX_FILES, MAX_TOTAL_SIZE
from api.skills.schemas import SkillError
from api.utils.api_utils import async_current_tenant_id, async_runtime_upload_owner, construct_json_result, get_error_argument_result, get_error_data_result, get_result, server_error_response
from api.utils.browser_fetch import BrowserFetchError
from api.utils.pagination_utils import PageQuery, PageSizeQuery, parse_pagination
from api.utils.web_utils import CONTENT_TYPE_MAP, apply_safe_file_response_headers
from common.constants import RetCode
from common.misc_utils import thread_pool_exec

router = APIRouter()
logger = logging.getLogger(__name__)


# ==================== Pydantic Models (V2 风格) ====================


class CreateFolderReq(BaseModel):
    name: str = Field(..., min_length=1, max_length=255, description="文件夹名")
    parent_id: str | None = Field(None, description="父文件夹ID")
    type: str | None = Field(None, description="文件类型（folder / virtual）")


class DeleteFileReq(BaseModel):
    ids: list[str] = Field(..., min_length=1, description="待删除的文件ID列表")

    @model_validator(mode="before")
    @classmethod
    def aliases(cls, value: Any) -> Any:
        if isinstance(value, dict) and "file_ids" in value:
            if "ids" in value:
                raise ValueError("Supply ids or file_ids, not both")
            return {**value, "ids": value["file_ids"]}
        return value


class MoveFileReq(BaseModel):
    src_file_ids: list[str] = Field(..., min_length=1, description="源文件ID列表")
    dest_file_id: str | None = Field(None, description="目标文件夹ID；省略表示原地重命名")
    new_name: str | None = Field(None, min_length=1, max_length=255, description="新文件名；仅对单个源文件有效")

    @model_validator(mode="after")
    def check_operation(self):
        if not self.dest_file_id and not self.new_name:
            raise ValueError("At least one of dest_file_id or new_name must be provided")
        if self.new_name and len(self.src_file_ids) > 1:
            raise ValueError("new_name can only be used with a single file")
        return self


# ==================== 响应映射 ====================


def _respond(success: bool, result: Any):
    """成功 -> get_result(data)，失败 -> get_error_data_result(retmsg)。"""
    if success:
        return get_result(data=result)
    if isinstance(result, JSONResponse):
        return result
    return get_error_data_result(retmsg=result)


# ==================== API Endpoints ====================


class _UploadTooLarge(MultiPartException):
    pass


class _UploadParser(MultiPartParser):
    complete = False

    def on_end(self) -> None:
        self.complete = True


async def _upload_form(request: Request, limit: int) -> FormData:
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
            raise MultiPartException("Invalid Content-Length.")
        if len(lengths[0].lstrip("0")) > 19 or int(lengths[0].lstrip("0") or "0") > limit:
            raise _UploadTooLarge("Request exceeds deployment upload limit.")

    async def limited() -> AsyncGenerator[bytes, None]:
        remaining = limit
        async for chunk in request.stream():
            remaining -= len(chunk)
            if remaining < 0:
                raise _UploadTooLarge("Request exceeds deployment upload limit.")
            yield chunk
        # Raise inside parse() so Starlette closes even a partially spooled file.
        if not parser.complete:
            raise MultiPartException("Missing multipart closing boundary.")

    parser = _UploadParser(request.headers, limited())
    return await parser.parse()


@router.post("/files", summary="上传文件或创建文件夹")
async def create_or_upload(
    request: Request,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> Response:
    """按 Content-Type 分发：multipart/form-data 上传文件，否则创建文件夹。"""
    content_type = request.headers.get("content-type") or ""
    try:
        if content_type.partition(";")[0].strip().lower() == "multipart/form-data":
            limit = file_api_service.deployment_upload_max_bytes()
            form = await _upload_form(request, limit)
            try:
                pf_id = form.get("parent_id")
                if pf_id is not None and not isinstance(pf_id, str):
                    return get_error_argument_result("Invalid parent folder.")
                file_objs = form.getlist("file")
                if not file_objs:
                    return get_error_argument_result("No file part!")

                core = await core_files.resolve(db, tenant_id, pf_id or None)
                await db.rollback()
                if core is not None and len(file_objs) > MAX_FILES:
                    raise SkillError(413, "PACKAGE_TOO_LARGE", "Too many upload files")
                total_size = 0
                file_contents = []
                for file_obj in file_objs:
                    if not isinstance(file_obj, MultipartFile) or not file_obj.filename:
                        return get_error_argument_result("No file selected!")
                    remaining = limit - total_size
                    if core is not None:
                        remaining = min(remaining, MAX_FILE_SIZE, MAX_TOTAL_SIZE - total_size)
                    blob = await file_obj.read(min(remaining + 1, sys.maxsize))
                    if len(blob) > remaining:
                        if core is not None:
                            raise SkillError(413, "PACKAGE_TOO_LARGE", "Upload exceeds limits")
                        raise _UploadTooLarge("Request exceeds deployment upload limit.")
                    total_size += len(blob)
                    file_contents.append((blob, file_obj.filename))
            finally:
                await form.close()
            if core is not None:
                return get_result(data=await core.upload(tenant_id, str(pf_id), file_contents))
            success, result = await file_api_service.upload_file_async(tenant_id, pf_id, file_contents)
            return _respond(success, result)

        body = await request.json()
        try:
            req = CreateFolderReq.model_validate(body)
        except ValidationError as ve:
            return get_error_argument_result(str(ve))

        core = await core_files.resolve(db, tenant_id, req.parent_id)
        if core is not None:
            return get_result(data=await core.create_folder(tenant_id, req.parent_id or "", req.name))
        success, result = await db.run_sync(lambda s: file_api_service.create_folder(s, tenant_id, req.name, req.parent_id, req.type))  # TODO(async-phase4)
        return _respond(success, result)
    except _UploadTooLarge:
        return JSONResponse(status_code=413, content={"code": RetCode.ARGUMENT_ERROR, "message": "Request exceeds deployment upload limit.", "data": None})
    except MultiPartException:
        return get_error_argument_result("Invalid multipart request.")
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.get("/files", summary="列出文件夹下的文件", dependencies=[Depends(parse_pagination)])
async def list_files(
    parent_id: str | None = Query(None, description="父文件夹ID"),
    keywords: str = Query("", description="搜索关键字"),
    page: PageQuery = 1,
    page_size: PageSizeQuery = 30,
    orderby: str = Query("create_time", description="排序字段"),
    desc: bool = Query(True, description="是否降序"),
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    args = {
        "parent_id": parent_id,
        "keywords": keywords,
        "page": page,
        "page_size": page_size,
        "orderby": orderby,
        "desc": desc,
    }
    try:
        core = await core_files.resolve(db, tenant_id, parent_id)
        if core is not None:
            return get_result(data=await core_files.listing(core, tenant_id, parent_id or "", args))
        success, result = await db.run_sync(lambda s: file_api_service.list_files(s, tenant_id, args))  # TODO(async-phase4)
        return _respond(success, result)
    except file_api_service.ManagedFileHiddenError:
        return JSONResponse(status_code=404, content={"code": RetCode.DATA_ERROR, "message": "File not found", "data": None})
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


# ---------------------------------------------------------------------------
# multirag 专有端点（ragflow #13741 无对应），收编自退役的 sdk/files.py，
# 鉴权统一为 async_current_tenant_id（web 会话 + SDK key 皆可）。
# 注意：GET /files/root 必须在 GET /files/{file_id} 之前注册，否则会被路径参数吞掉。
# ---------------------------------------------------------------------------


@router.post("/files/upload_info", summary="上传运行时文件元数据（SDK 会话用）")
async def upload_info(
    files: list[UploadFile | str] | None = File(None),
    url: str | None = Query(None),
    db: AsyncSession = Depends(get_async_db),
    owner_id: str = Depends(async_runtime_upload_owner),
) -> JSONResponse:
    """为 SDK chat completions 上传运行时文件元数据；multipart 文件与 URL 互斥、须其一。"""
    try:
        return get_result(data=await FileService.upload_infos(db, owner_id, files, url))
    except UploadInfoArgumentError as exc:
        return get_error_argument_result(str(exc))
    except BrowserFetchError as exc:
        return get_result(retcode=RetCode.SERVER_ERROR, retmsg=str(exc))
    except UploadInfoCleanupError as exc:
        return get_result(retcode=RetCode.EXCEPTION_ERROR, retmsg=str(exc))
    except Exception:
        logger.exception("Runtime SDK file upload failed")
        return get_result(retcode=RetCode.EXCEPTION_ERROR, retmsg="Failed to upload file.")


@router.get("/files/root", summary="获取根文件夹")
async def get_root_folder(
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    """获取用户根文件夹。"""
    try:
        root_folder = await db.run_sync(lambda s: FileService.get_root_folder(s, tenant_id))  # TODO(async-phase4)
        return get_result(data={"root_folder": root_folder})
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        return server_error_response(e)


@router.delete("/files", summary="删除文件或文件夹")
async def delete(
    request_body: DeleteFileReq,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
) -> JSONResponse:
    try:
        # 存储 rm 与 remove_document（内混 Redis/存储/doc-store）交错：整块在工作线程 + 自开短会话执行
        success, result = await core_files.delete_files(core_files.service(db), tenant_id, request_body.ids)
        return construct_json_result(
            code=RetCode.SUCCESS if success else RetCode.DATA_ERROR,
            message="success" if success else f"Deleted {result['success_count']} files with {len(result['errors'])} errors",
            data=result,
        )
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.post("/files/move", summary="移动并/或重命名文件")
async def move(
    request_body: MoveFileReq,
    tenant_id: str = Depends(async_current_tenant_id),
):
    """遵循 Linux mv 语义：dest_file_id 与 new_name 至少给一个。
    - 仅 dest_file_id：移动到新文件夹（保持文件名）
    - 仅 new_name：原地重命名（不动存储）
    - 两者都给：同时移动并重命名
    """
    try:
        # 跨文件夹移动时存储 obj_exist/move 与 DB 更新交错：整块在工作线程 + 自开短会话执行
        success, result = await file_api_service.move_files_async(tenant_id, request_body.src_file_ids, request_body.dest_file_id, request_body.new_name)
        return _respond(success, result)
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.get("/files/{file_id}", summary="下载文件")
async def download(
    file_id: str,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
    storage: Any = Depends(get_storage),
):
    try:

        def _file_meta(s: Session) -> tuple[dict | None, str]:
            success, result = file_api_service.get_file_content(s, tenant_id, file_id)
            if not success:
                return None, result
            return {"parent_id": result.parent_id, "location": result.location, "name": result.name, "type": result.type}, ""

        core = await core_files.resolve(db, tenant_id, file_id)
        if core is not None:
            from api.db.db_models import File as FileModel

            row = await db.get(FileModel, file_id)
            if row is None or row.type == "folder":
                raise SkillError(404, "NOT_FOUND", "File not found")
            meta = {"parent_id": row.parent_id, "location": row.location, "name": row.name, "type": row.type}
            size = row.size
            await db.rollback()
            core.storage.require_supported()
            blob = await asyncio.to_thread(core.storage.storage.get_bytes, meta["parent_id"], meta["location"])
            if blob is None or len(blob) != size:
                raise SkillError(503, "CONTENT_INTEGRITY", "File readback failed")
            if await core.file_space(tenant_id, file_id) is None:
                raise SkillError(404, "NOT_FOUND", "File not found")
            response = StreamingResponse(BytesIO(blob), media_type="application/octet-stream")
            response.headers["Content-Disposition"] = f"attachment; filename={quote(meta['name'])}"
            apply_safe_file_response_headers(response, "application/octet-stream", None)
            return response
        meta, err = await db.run_sync(_file_meta)  # TODO(async-phase4)
        if meta is None:
            return get_error_data_result(retmsg=err)

        # Only a strict read can distinguish absent content from backend failure.
        try:
            read = getattr(storage, "get_bytes", None)
            if not callable(read):
                raise TypeError("Storage does not support strict object reads")
            blob = await asyncio.to_thread(read, meta["parent_id"], meta["location"])
            if blob is None:
                b, n = await db.run_sync(lambda s: File2DocumentService.get_storage_address(s, file_id=file_id))  # TODO(async-phase4)
                blob = await asyncio.to_thread(read, b, n)
            if blob is not None and not isinstance(blob, bytes):
                raise TypeError("Invalid file bytes")
        except Exception:
            return JSONResponse(status_code=503, content={"code": RetCode.SERVER_ERROR, "message": "File could not be read", "data": None})
        if blob is None:
            return JSONResponse(status_code=404, content={"code": RetCode.DATA_ERROR, "message": "File not found in storage", "data": None})

        ext = re.search(r"\.([^.]+)$", meta["name"].lower())
        ext = ext.group(1) if ext else None
        content_type = None
        if ext:
            fallback_prefix = "image" if meta["type"] == FileType.VISUAL.value else "application"
            content_type = CONTENT_TYPE_MAP.get(ext, f"{fallback_prefix}/{ext}")
        encoded_filename = quote(meta["name"])

        response = StreamingResponse(BytesIO(blob), media_type=content_type or "application/octet-stream")
        response.headers["Content-Disposition"] = f"attachment; filename={encoded_filename}"
        apply_safe_file_response_headers(response, content_type, ext)
        return response
    except file_api_service.ManagedFileHiddenError:
        return JSONResponse(status_code=404, content={"code": RetCode.DATA_ERROR, "message": "File not found", "data": None})
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.get("/files/{file_id}/parent", summary="获取文件的父文件夹")
async def parent_folder(
    file_id: str,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    try:
        success, result = await db.run_sync(lambda s: file_api_service.get_parent_folder(s, file_id, user_id=tenant_id))  # TODO(async-phase4)
        return _respond(success, result)
    except file_api_service.ManagedFileHiddenError:
        return JSONResponse(status_code=404, content={"code": RetCode.DATA_ERROR, "message": "File not found", "data": None})
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.get("/files/{file_id}/ancestors", summary="获取文件的全部祖先文件夹")
async def ancestors(
    file_id: str,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
):
    try:
        success, result = await db.run_sync(lambda s: file_api_service.get_all_parent_folders(s, file_id, user_id=tenant_id))  # TODO(async-phase4)
        return _respond(success, result)
    except file_api_service.ManagedFileHiddenError:
        return JSONResponse(status_code=404, content={"code": RetCode.DATA_ERROR, "message": "File not found", "data": None})
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception as e:
        logger.exception(e)
        return get_error_data_result(retmsg="Internal server error")


@router.get("/file/download/{attachment_id}", summary="下载 attachment 文件（SDK）")
async def download_attachment(
    attachment_id: str,
    ext: str = Query("markdown"),
    tenant_id: str = Depends(async_current_tenant_id),
    storage: Any = Depends(get_storage),
) -> Response:
    """下载当前认证租户的 message 生成附件。"""
    try:
        data = await thread_pool_exec(storage.get_bytes, tenant_id, attachment_id)
        if data is not None and not isinstance(data, bytes):
            raise TypeError("Invalid attachment bytes")
    except SkillError as exc:
        return failure(exc.status, exc.code, exc.message)
    except Exception:
        logger.exception("Attachment storage read failed")
        return JSONResponse(status_code=503, content={"code": RetCode.SERVER_ERROR, "message": "Attachment could not be read", "data": None})
    if not data:
        return JSONResponse(status_code=404, content={"code": RetCode.DATA_ERROR, "message": "Attachment not found!", "data": None})

    content_type = CONTENT_TYPE_MAP.get(ext, f"application/{ext}")
    response = StreamingResponse(BytesIO(data), media_type=content_type)
    apply_safe_file_response_headers(response, content_type, ext)
    return response
