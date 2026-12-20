"""Built-in templates and tenant-owned template groups."""

import asyncio
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import CompilationTemplateGroup as Group
from api.db.db_models import Document, Knowledgebase, get_async_db
from api.db.services.compilation_template_group_service import GroupCreate, GroupPatch, builtin_templates, default_model, load_wiki_presets_from_files, render_group, render_templates, save_group
from api.utils.api_utils import async_current_tenant_id, get_error_data_result, get_result

router = APIRouter()
DB = Annotated[AsyncSession, Depends(get_async_db)]
TenantID = Annotated[str, Depends(async_current_tenant_id)]
GROUPS = "/compilation_template_groups"
GROUP = GROUPS + "/{group_id}"


@router.get("/compilation_templates/builtins")
async def builtins(db: DB, tenant: TenantID) -> Response:
    return get_result(data=render_templates(builtin_templates(), await default_model(db, tenant)))


@router.get("/compilation_templates/wiki_presets")
async def list_wiki_presets(tenant: TenantID) -> Response:
    return get_result(data=await asyncio.to_thread(load_wiki_presets_from_files))


@router.get(GROUPS)
async def groups(
    db: DB,
    tenant: TenantID,
    keywords: str = "",
    scope: Literal["", "file", "dataset"] = "",
    page: int = Query(0, ge=0),
    page_size: int = Query(0, ge=0, le=1000),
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
    if page and page_size:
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
    # Saving a document takes a shared lock on the group. Once this
    # exclusive lock is held, no new assignment can race this check.
    bound = (
        select(Document.id)
        .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
        .where(
            Knowledgebase.tenant_id == tenant,
            or_(
                Document.parser_config["compilation_template_group_id"].contains([group_id]),
                Document.parser_config["compilation_template_group_id"].astext == group_id,
                Document.parser_config["ext"]["compilation_template_group_id"].contains([group_id]),
                Document.parser_config["ext"]["compilation_template_group_id"].astext == group_id,
            ),
        )
        .limit(1)
    )
    if await db.scalar(bound):
        return get_error_data_result(retmsg="Remove this template group from its documents before deleting it.")
    await db.delete(group)
    await db.commit()
    return get_result(data=True)
