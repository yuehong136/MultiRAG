"""Built-in templates and tenant-owned template groups."""

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from api.db.db_models import CompilationTemplateGroup as Group
from api.db.db_models import Document, Knowledgebase, get_async_db
from api.db.services.compilation_template_group_service import (
    GROUP_FIELD,
    GroupCreate,
    GroupPatch,
    builtin_templates,
    default_model,
    load_wiki_presets_from_files,
    render_group,
    render_templates,
    save_group,
)
from api.utils.api_utils import async_current_tenant_id, get_error_data_result, get_result
from api.utils.pagination_utils import PageQuery, PageSizeQuery, parse_pagination

router = APIRouter()
DB = Annotated[AsyncSession, Depends(get_async_db)]
TenantID = Annotated[str, Depends(async_current_tenant_id)]
GROUPS = "/compilation-template-groups"
GROUP = GROUPS + "/{group_id}"


@router.get("/compilation-templates/builtins")
async def builtins(db: DB, tenant: TenantID) -> Response:
    return get_result(data=render_templates(builtin_templates(), await default_model(db, tenant)))


@router.get("/compilation-templates/wiki-presets")
async def list_wiki_presets(tenant: TenantID) -> Response:
    return get_result(data=await asyncio.to_thread(load_wiki_presets_from_files))


@router.get(GROUPS, dependencies=[Depends(parse_pagination)])
async def groups(
    db: DB,
    tenant: TenantID,
    keywords: str = "",
    scope: Literal["", "file", "dataset"] = "",
    page: PageQuery = 1,
    page_size: PageSizeQuery = 30,
    orderby: str = "create_time",
    desc: bool = True,
) -> Response:
    query = select(Group).where(Group.tenant_id == tenant)
    if keywords:
        query = query.where(Group.name.contains(keywords, autoescape=True))
    if scope:
        query = query.where(Group.scope == scope)
    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    column = getattr(Group, orderby) if orderby in ("name", "create_time", "update_time") else Group.create_time
    query = query.order_by(column.desc() if desc else column.asc(), Group.id)
    query = query.offset((page - 1) * page_size).limit(page_size)
    model = await default_model(db, tenant)
    return get_result(data={"groups": [render_group(group, model) for group in await db.scalars(query)], "total": total})


async def _group(db: DB, tenant: TenantID, group_id: str, *, lock: bool = False) -> Group | None:
    stmt = select(Group).where(Group.id == group_id, Group.tenant_id == tenant)
    return await db.scalar(stmt.with_for_update() if lock else stmt)


@router.get(GROUP)
async def group_detail(db: DB, tenant: TenantID, group_id: str) -> Response:
    group = await _group(db, tenant, group_id)
    if group is None:
        return get_error_data_result(retmsg="Unknown compilation group")
    return get_result(data=render_group(group, await default_model(db, tenant)))


@router.post(GROUPS)
async def create(db: DB, tenant: TenantID, body: GroupCreate) -> Response:
    try:
        return get_result(data=await save_group(db, tenant, Group(tenant_id=tenant), body))
    except ValueError as exc:
        await db.rollback()
        return get_error_data_result(retmsg=str(exc))


@router.put(GROUP)
async def update(db: DB, tenant: TenantID, group_id: str, body: GroupPatch) -> Response:
    group = await _group(db, tenant, group_id, lock=True)
    if not group:
        return get_error_data_result(retmsg="Unknown compilation group")
    try:
        return get_result(data=await save_group(db, tenant, group, body))
    except ValueError as exc:
        await db.rollback()
        return get_error_data_result(retmsg=str(exc))


@router.delete(GROUP)
async def delete_group(db: DB, tenant: TenantID, group_id: str) -> Response:
    group = await _group(db, tenant, group_id, lock=True)
    if not group:
        return get_error_data_result(retmsg="Unknown compilation group")

    # Match the same root-over-ext precedence as compilation_group_ids.
    # A shared lock on assignment serializes with the exclusive deletion lock.
    def references(config: InstrumentedAttribute[dict[str, Any]]) -> ColumnElement[bool]:
        selected = func.coalesce(config[GROUP_FIELD], config["ext"][GROUP_FIELD])
        return selected.contains([group_id]) | (selected == func.to_jsonb(group_id))

    dataset = select(Knowledgebase.id).where(Knowledgebase.tenant_id == tenant, Knowledgebase.status == "1", references(Knowledgebase.parser_config)).limit(1)
    if await db.scalar(dataset):
        return get_error_data_result(retmsg="Remove this template group from its datasets before deleting it.")
    bound = select(Document.id).join(Knowledgebase, Knowledgebase.id == Document.kb_id).where(Knowledgebase.tenant_id == tenant, references(Document.parser_config)).limit(1)
    if await db.scalar(bound):
        return get_error_data_result(retmsg="Remove this template group from its documents before deleting it.")
    await db.delete(group)
    await db.commit()
    return get_result(data=True)
