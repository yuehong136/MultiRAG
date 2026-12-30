"""RESTful endpoint for linking managed files to datasets."""

from __future__ import annotations

import json
from typing import Any, Literal, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.services.file_convert_service import convert_files_with_new_session
from api.common.check_team_permission import check_file_team_permission, check_kb_team_permission
from api.db import FileType
from api.db.db_models import File, get_async_db
from api.db.services.document_service import DocumentService
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.skills.file_guard import is_python_core, is_skill_managed
from api.utils.api_utils import async_current_tenant_id, get_error_data_result, get_json_result, server_error_response
from common.constants import RetCode
from common.misc_utils import thread_pool_exec_long_time

router = APIRouter()


class LinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    file_ids: list[str] = Field(min_length=1)
    kb_ids: list[str]
    remove_kb_ids: list[str] = Field(default_factory=list, description="Omit to replace all unselected links. An empty list preserves them.")

    @field_validator("file_ids", "kb_ids", "remove_kb_ids")
    @classmethod
    def validate_ids(cls, values: list[str]) -> list[str]:
        if any(not value or value != value.strip() or len(value.encode()) > 256 or any(c in value for c in "/\\\x00") for value in values):
            raise ValueError("Invalid file or dataset identifier.")
        return values


def _unique_fields(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    unique = dict(fields)
    if len(unique) != len(fields):
        raise HTTPException(status_code=422, detail="Duplicate conversion field.")
    return unique


@router.post("/files/link-to-datasets", summary="关联文件到知识库")
async def link_to_datasets(
    payload: LinkRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_async_db),
    tenant_id: str = Depends(async_current_tenant_id),
    mode: Literal["replace", "add"] = Query("replace"),
) -> JSONResponse:
    """把文件（含文件夹内最内层文件）转换/关联为指定知识库的文档。"""
    # FastAPI's JSON decoding keeps the last duplicate key, which is unsafe
    # when an empty kb_ids can explicitly clear all associations.
    json.loads(await request.body(), object_pairs_hook=_unique_fields)
    query = request.query_params
    if set(query) - {"mode"} or len(query.getlist("mode")) > 1:
        raise HTTPException(status_code=422, detail="Invalid conversion mode.")
    file_ids, kb_ids = payload.file_ids, payload.kb_ids
    removals = set(payload.remove_kb_ids) if "remove_kb_ids" in payload.model_fields_set else None
    if removals and (mode == "add" or removals.intersection(kb_ids)):
        raise HTTPException(status_code=422, detail="Invalid dataset removal scope.")

    try:

        def _collect(session: Session) -> tuple[list[str] | None, JSONResponse | None]:
            selected = list(dict.fromkeys(file_ids))
            files = cast(list[File], FileService.get_by_ids(session, selected))
            files_by_id = {file.id: file for file in files}
            for file_id in selected:
                if file_id not in files_by_id:
                    return None, get_json_result(retmsg="File not found!", retcode=RetCode.NOT_FOUND)
                if not check_file_team_permission(session, files_by_id[file_id], tenant_id) or is_skill_managed(session, file_id) or is_python_core(session, file_id):
                    return None, get_error_data_result(retmsg="no authorization")

            knowledgebases = {}
            for kb_id in dict.fromkeys([*kb_ids, *payload.remove_kb_ids]):
                knowledgebase = KnowledgebaseService.get_by_id(session, kb_id)
                if not knowledgebase:
                    return None, get_json_result(retmsg="Can't find this dataset!", retcode=RetCode.NOT_FOUND)
                knowledgebases[kb_id] = knowledgebase

            expanded_file_ids: list[str] = []
            for file_id in selected:
                file = files_by_id[file_id]
                if file.type == FileType.FOLDER.value:
                    try:
                        expanded_file_ids.extend(FileService.get_all_innermost_file_ids(session, file_id, []))
                    except PermissionError:
                        return None, get_error_data_result(retmsg="no authorization")
                else:
                    expanded_file_ids.append(file_id)

            expanded_file_ids = list(dict.fromkeys(expanded_file_ids))
            expanded_files = cast(list[File], FileService.get_by_ids(session, expanded_file_ids))
            expanded_files_by_id = {file.id: file for file in expanded_files}
            for file_id in expanded_file_ids:
                leaf = expanded_files_by_id.get(file_id)
                if not leaf:
                    return None, get_json_result(retmsg="File not found!", retcode=RetCode.NOT_FOUND)
                if not check_file_team_permission(session, leaf, tenant_id) or is_skill_managed(session, file_id) or is_python_core(session, file_id):
                    return None, get_error_data_result(retmsg="no authorization")
            for knowledgebase in knowledgebases.values():
                if not check_kb_team_permission(session, knowledgebase, tenant_id):
                    return None, get_error_data_result(retmsg="no authorization")
            if mode == "replace" and removals is None:
                for file_id in expanded_file_ids:
                    for link in File2DocumentService.get_by_file_id(session, file_id):
                        document = DocumentService.get_by_id(session, link.document_id)
                        if document is not None and document.kb_id not in knowledgebases:
                            source = KnowledgebaseService.get_by_id(session, document.kb_id)
                            if source is None or not check_kb_team_permission(session, source, tenant_id):
                                return None, get_error_data_result(retmsg="no authorization")
            return expanded_file_ids, None

        expanded_file_ids, error = await db.run_sync(_collect)  # TODO(async-phase4)
        if error is not None:
            return error

        if expanded_file_ids:
            if mode == "add":
                background_tasks.add_task(convert_files_with_new_session, expanded_file_ids, kb_ids, tenant_id, mode)
            else:
                await thread_pool_exec_long_time(convert_files_with_new_session, expanded_file_ids, kb_ids, tenant_id, mode, payload.remove_kb_ids if removals is not None else None)
        return get_json_result(data=True)
    except PermissionError:
        return get_error_data_result(retmsg="no authorization")
    except Exception as exc:
        return server_error_response(exc)
