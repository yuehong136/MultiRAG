# services_canvas_sqlalchemy.py

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import tiktoken
from anyio import CancelScope
from sqlalchemy import Integer, Select, String, and_, asc, func, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import desc as sa_desc

from agent.a2ui import validate_client_a2ui_messages
from api.db import VALID_CANVAS_CATEGORIES, CanvasCategory, TenantPermission, UserTenantRole
from api.db.db_models import AgentExecutionOrigin, API4Conversation, CanvasTemplate, CompilationTemplateGroup, Tenant, User, UserCanvas, UserCanvasVersion, UserTenant, normalize_update_data
from api.db.services.agent_execution_service import execution_context, principal_for_resource_tenant, restore_execution_snapshot, save_agent_session, snapshot_digest
from api.db.services.api_service import API4ConversationService
from api.db.services.common_service import CommonService
from api.db.services.file_service import FileService
from api.db.services.runtime_attachment_service import GENERATED_FILES
from api.db.services.task_cancellation_service import bind_canvas_task
from api.db.services.user_canvas_version import UserCanvasVersionService
from api.identity.mcp_delegation.contracts import McpDelegationError
from api.identity.principal import Principal
from api.identity.run_context import RunContext
from api.utils.agent_completion import AgentCompletionAccumulator, normalize_agent_event
from api.utils.api_utils import get_data_openai
from common.constants import LLMType, StatusEnum
from common.misc_utils import get_uuid
from core.utils.task_runtime import finish_runtime, require_runtime_finish


def is_ingestion_canvas(category: str, dsl: object) -> bool:
    """Classify the executable snapshot, including a relabelled or resumed pipeline."""
    if category == CanvasCategory.DataFlow:
        return True
    if isinstance(dsl, str):
        try:
            dsl = json.loads(dsl)
        except ValueError:
            # Malformed definitions are rejected by the relevant DSL validator.
            return False
    components = dsl.get("components") if isinstance(dsl, dict) else None
    if not isinstance(components, dict):
        return False

    from agent.component import component_class
    from core.flow.base import ProcessBase

    for node in components.values():
        obj = node.get("obj") if isinstance(node, dict) else None
        name = obj.get("component_name") if isinstance(obj, dict) else None
        if not isinstance(name, str):
            continue
        try:
            component = component_class(name)
        except AssertionError:
            continue
        if isinstance(component, type) and issubclass(component, ProcessBase):
            return True
    return False


class InvalidLogMessageID(ValueError):
    """An untrusted URL segment cannot be part of an execution key."""


async def read_canvas_logs(canvas: UserCanvas, message_id: str, *, shared: bool) -> list[dict[str, Any]] | dict[str, Any]:
    """Read an authorized execution. Only the preview queue owns canvas-scoped keys."""
    from core.utils.redis_conn import REDIS_CONN

    if not re.fullmatch(r"[0-9a-f]{32}", message_id):
        raise InvalidLogMessageID("Invalid message ID.")
    dataflow = canvas.canvas_category == CanvasCategory.DataFlow
    if (shared or not dataflow) and is_ingestion_canvas(canvas.canvas_category, canvas.dsl):
        raise PermissionError("Agent not found.")

    redis = REDIS_CONN.REDIS
    if redis is None:
        raise RuntimeError("Agent log storage is unavailable.")
    if dataflow:
        task_id = canvas.id
    else:
        index = await asyncio.to_thread(redis.get, f"agent-log-task:{canvas.id}:{message_id}")
        if index is None:
            return {}
        task_id = json.loads(index)
        if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{32}", task_id):
            raise RuntimeError("Invalid Agent log mapping.")

    raw = await asyncio.to_thread(redis.get, f"{task_id}-{message_id}-logs")
    if raw is None:
        return {}
    steps = json.loads(raw)
    if not isinstance(steps, list):
        raise RuntimeError("Invalid Agent log.")
    timeline = []
    for step in steps:
        if not isinstance(step, dict) or not isinstance(step.get("component_id"), str) or not step["component_id"] or not isinstance(step.get("trace"), list) or not step["trace"]:
            raise RuntimeError("Invalid Agent log step.")
        calls = []
        for call in step["trace"]:
            if not isinstance(call, dict):
                raise RuntimeError("Invalid Agent log record.")
            if dataflow:
                continue
            elapsed = call.get("elapsed_time")
            if not isinstance(call.get("tool_name"), str) or not call["tool_name"].strip() or not isinstance(call.get("path"), str):
                raise RuntimeError("Invalid Agent tool log.")
            if elapsed is not None and (type(elapsed) not in (float, int) or not math.isfinite(elapsed) or elapsed < 0):
                raise RuntimeError("Invalid Agent tool duration.")
            if shared:
                calls.append({"path": call["path"], "tool_name": call["tool_name"], "elapsed_time": elapsed})
        timeline.append({"component_id": step["component_id"], "trace": calls} if shared else step)
    return timeline or {}


class CanvasTemplateService(CommonService):
    model = CanvasTemplate

    def __init__(self):
        super().__init__(CanvasTemplate)

    @classmethod
    def list_templates(cls, db: Session) -> list[CanvasTemplate]:
        """Keep multilingual data intact and order equal timestamps consistently."""
        statement = select(cls.model).order_by(cls.model.create_time.desc(), cls.model.id.asc())
        return list(db.scalars(statement).all())

    @classmethod
    def list_for_tenant(cls, db: Session, tenant_id: str) -> list[dict[str, Any]]:
        from api.db.joint_services.tenant_model_service import get_tenant_default_model_by_type

        rows = cls.list_templates(db)
        if not rows:
            return []
        defaults: dict[LLMType, str] = {}
        for capability in (LLMType.CHAT, LLMType.IMAGE2TEXT):
            try:
                defaults[capability] = get_tenant_default_model_by_type(db, tenant_id, capability)["id"] or ""
            except (LookupError, ValueError):
                defaults[capability] = ""
        result = []
        for row in rows:
            dto = row.to_dict()
            dsl = dto["dsl"] = copy.deepcopy(dto.get("dsl"))
            if isinstance(dsl, dict):
                forms = [component.get("obj", {}).get("params", {}) for component in dsl.get("components", {}).values()]
                forms.extend(node.get("data", {}).get("form", {}) for node in dsl.get("graph", {}).get("nodes", []))
                for form in forms:
                    if not isinstance(form, dict):
                        continue
                    form.pop("tenant_llm_id", None)
                    if "llm_id" in form:
                        ability = LLMType.IMAGE2TEXT if form.get("llm_filter") == "image2text" else LLMType.CHAT
                        form["llm_id"] = defaults[ability]
            result.append(dto)
        return result


class DataFlowTemplateService(CommonService):
    """
    Alias of CanvasTemplateService
    """

    model = CanvasTemplate

    def __init__(self):
        super().__init__(CanvasTemplate)


class UserCanvasService(CommonService):
    model = UserCanvas
    GROUP_CATEGORY = "compilation_template_group"

    def __init__(self):
        super().__init__(UserCanvas)

    @classmethod
    def get_list(
        cls, db: Session, tenant_id: str, page_number: int, items_per_page: int, orderby: str, desc: bool, id: str | None, title: str | None, canvas_category: str | None = None
    ) -> list[dict[str, Any]]:
        columns = list(cls.model.__table__.columns)

        base = select(*columns).select_from(cls.model).where(cls.model.user_id == tenant_id)
        if id:
            base = base.where(cls.model.id == id)
        if title:
            base = base.where(cls.model.title == title)
        if canvas_category:
            base = base.where(cls.model.canvas_category == canvas_category)

        order_col = getattr(cls.model, orderby)
        base = base.order_by(sa_desc(order_col) if desc else asc(order_col))

        # 分页
        stmt = base.offset((page_number - 1) * items_per_page).limit(items_per_page)

        rows = db.execute(stmt).mappings().all()
        return [dict(r) for r in rows]

    @classmethod
    def get_all_agents_by_tenant_ids(cls, db: Session, tenant_ids: list, user_id: str):
        # will get all permitted agents, be cautious
        fields = [cls.model.id, cls.model.avatar, cls.model.title, cls.model.permission, cls.model.canvas_type, cls.model.canvas_category]
        # find team agents and owned agents
        query = (
            db.query(*fields)
            .filter(or_(and_(cls.model.user_id.in_(tenant_ids), cls.model.permission == TenantPermission.TEAM.value), cls.model.user_id == user_id))
            .order_by(cls.model.create_time.asc())
        )

        # maybe cause slow query by deep paginate, optimize later
        offset, limit = 0, 50
        res = []
        while True:
            ag_batch = query.offset(offset).limit(limit).all()
            if not ag_batch:
                break
            # 将查询结果转换为字典
            for agent in ag_batch:
                res.append({"avatar": agent.avatar, "title": agent.title, "permission": agent.permission, "canvas_type": agent.canvas_type, "canvas_category": agent.canvas_category})
            offset += limit
        return res

    @classmethod
    def get_by_canvas_id(cls, db: Session, pid: str) -> tuple[bool, dict[str, Any] | None]:
        try:
            fields = [
                cls.model.id,
                cls.model.avatar,
                cls.model.title,
                cls.model.dsl,
                cls.model.description,
                cls.model.permission,
                cls.model.release,
                cls.model.update_time,
                cls.model.user_id,
                cls.model.create_time,
                cls.model.create_date,
                cls.model.update_date,
                cls.model.canvas_category,
                cls.model.canvas_type,
                cls.model.tags,
                User.nickname,
                User.avatar.label("tenant_avatar"),
            ]
            stmt = select(*fields).select_from(cls.model).join(User, cls.model.user_id == User.id).where(cls.model.id == pid)
            row = db.execute(stmt).mappings().first()
            if not row:
                return False, None
            return True, dict(row)
        except Exception as e:
            logging.exception(e)
            return False, None

    @classmethod
    def get_basic_info_by_canvas_ids(cls, db: Session, canvas_ids: list[str]):
        """
        Get basic info for multiple canvases by their IDs.

        Args:
            db: Database session
            canvas_ids: List of canvas IDs

        Returns:
            List of canvas info dicts with id, avatar, user_id, title, permission, canvas_category
        """
        fields = [cls.model.id, cls.model.avatar, cls.model.user_id, cls.model.title, cls.model.permission, cls.model.canvas_category]
        stmt = select(*fields).where(cls.model.id.in_(canvas_ids))
        rows = db.execute(stmt).mappings().all()
        return [dict(r) for r in rows]

    @classmethod
    def get_by_tenant_ids(
        cls,
        db: Session,
        joined_tenant_ids: list[str],
        user_id: str,
        page_number: int,
        items_per_page: int,
        orderby: str,
        desc: bool,
        keywords: str | None,
        canvas_categories: set[str] | None = None,
        tags: str | None = None,
        canvas_type: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Order the visible catalog before paging. Template bodies are fetched only by their owner in the editor."""
        categories = canvas_categories or {*VALID_CANVAS_CATEGORIES, cls.GROUP_CATEGORY}
        agent_categories = categories - {cls.GROUP_CATEGORY}
        tag_list = [tag.strip() for tag in (tags or "").split(",") if tag.strip()]
        branches: list[Select[Any]] = []
        if agent_categories:
            canvases = (
                select(
                    cls.model.id,
                    cls.model.avatar,
                    cls.model.title,
                    cls.model.description,
                    cls.model.permission,
                    cls.model.user_id.label("tenant_id"),
                    User.nickname,
                    User.avatar.label("tenant_avatar"),
                    cls.model.create_time,
                    cls.model.update_time,
                    cls.model.canvas_category,
                    cls.model.canvas_type,
                    cls.model.tags,
                    literal("agent").label("type"),
                    literal(None, String).label("scope"),
                    literal(None, Integer).label("template_count"),
                )
                .select_from(cls.model)
                .join(User, cls.model.user_id == User.id)
                .where(
                    cls.model.user_id.in_(joined_tenant_ids),
                    or_(cls.model.permission == TenantPermission.TEAM.value, cls.model.user_id == user_id),
                    cls.model.canvas_category.in_(agent_categories),
                )
            )
            if keywords:
                canvases = canvases.where(func.lower(cls.model.title).contains(keywords.lower(), autoescape=True))
            if canvas_type:
                canvases = canvases.where(cls.model.canvas_type == canvas_type)
            if tag_list:
                # Older imports retain whitespace around commas. Match whole trimmed tokens.
                canvases = canvases.where(or_(*(cls.model.tags.regexp_match(rf"(^|,)\s*{re.escape(tag)}\s*(,|$)") for tag in tag_list)))
            branches.append(canvases)
        if cls.GROUP_CATEGORY in categories and user_id in joined_tenant_ids and not canvas_type and not tag_list:
            group = CompilationTemplateGroup
            groups = (
                select(
                    group.id,
                    literal(None, String).label("avatar"),
                    group.name.label("title"),
                    group.description,
                    literal(TenantPermission.ME.value).label("permission"),
                    group.tenant_id,
                    User.nickname,
                    User.avatar.label("tenant_avatar"),
                    group.create_time,
                    group.update_time,
                    literal(cls.GROUP_CATEGORY).label("canvas_category"),
                    literal(None, String).label("canvas_type"),
                    literal("").label("tags"),
                    literal(cls.GROUP_CATEGORY).label("type"),
                    group.scope,
                    func.jsonb_array_length(group.templates).label("template_count"),
                )
                .select_from(group)
                .join(User, User.id == group.tenant_id)
                .join(Tenant, Tenant.id == group.tenant_id)
                .where(group.tenant_id == user_id, Tenant.status == "1", User.status == "1", User.is_active.is_(True))
            )
            if keywords:
                groups = groups.where(func.lower(group.name).contains(keywords.lower(), autoescape=True))
            branches.append(groups)
        if not branches:
            return [], 0

        catalog = union_all(*branches).subquery()
        total = db.scalar(select(func.count()).select_from(catalog)) or 0
        direction = sa_desc if desc else asc
        stmt = select(catalog).order_by(direction(catalog.c[orderby]).nulls_last(), direction(catalog.c.id), catalog.c.type)
        if page_number and items_per_page:
            stmt = stmt.offset((page_number - 1) * items_per_page).limit(items_per_page)
        agents_list = [dict(row) for row in db.execute(stmt).mappings()]

        canvas_ids = [row["id"] for row in agents_list if row["type"] == "agent"]
        release_time_map: dict[str, int | None] = {}
        if canvas_ids:
            release_stmt = (
                select(UserCanvasVersion.user_canvas_id, func.max(UserCanvasVersion.create_time).label("release_time"))
                .where(UserCanvasVersion.user_canvas_id.in_(canvas_ids), UserCanvasVersion.release.is_(True))
                .group_by(UserCanvasVersion.user_canvas_id)
            )
            release_time_map = {row.user_canvas_id: row.release_time for row in db.execute(release_stmt)}
        for row in agents_list:
            row["user_id"] = row["tenant_id"]
            if row["type"] == "agent":
                row.pop("scope")
                row.pop("template_count")
                row["release_time"] = release_time_map.get(row["id"])
            else:
                row["name"] = row["title"]
        return agents_list, total

    TAGS_FIELD_MAX = 512
    TAG_MAX_LEN = 64

    @classmethod
    def normalize_tags(cls, tags: str | list[str]) -> str:
        """Keep whole tokens, first spelling and order within the storage cap."""
        cleaned = [tag.replace(",", " ").strip() for tag in tags] if isinstance(tags, list) else [tag.strip() for tag in tags.split(",")]
        normalized: list[str] = []
        seen: set[str] = set()
        used = 0
        for tag in cleaned:
            tag = tag[: cls.TAG_MAX_LEN]
            key = tag.lower()
            if not tag or key in seen:
                continue
            extra = len(tag) + bool(normalized)
            if used + extra > cls.TAGS_FIELD_MAX:
                break
            seen.add(key)
            normalized.append(tag)
            used += extra
        return ",".join(normalized)

    @classmethod
    async def list_tags(cls, db: AsyncSession, user_id: str, canvas_category: str | None = None) -> list[dict[str, str | int]]:
        """Count tags within the same active own/team scope as Agent listing."""
        joined_ids = (
            select(UserTenant.tenant_id)
            .join(Tenant, Tenant.id == UserTenant.tenant_id)
            .where(
                UserTenant.user_id == user_id,
                UserTenant.status == StatusEnum.VALID.value,
                UserTenant.role.in_([UserTenantRole.NORMAL, UserTenantRole.ADMIN]),
                Tenant.status == StatusEnum.VALID.value,
            )
        )
        stmt = (
            select(cls.model.tags)
            .join(User, User.id == cls.model.user_id)
            .where(or_(cls.model.user_id == user_id, and_(cls.model.user_id.in_(joined_ids), cls.model.permission == TenantPermission.TEAM.value)))
        )
        if canvas_category:
            stmt = stmt.where(cls.model.canvas_category == canvas_category)
        counts: dict[str, int] = {}
        for value in await db.scalars(stmt):
            for tag in {token.strip() for token in (value or "").split(",") if token.strip()}:
                counts[tag] = counts.get(tag, 0) + 1
        return [{"tag": tag, "count": count} for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]

    @classmethod
    async def update_tags(cls, db: AsyncSession, canvas_id: str, user_id: str, tags: str | list[str]) -> bool:
        """Authorize in the write itself; readers cannot mutate team Agents."""
        values = normalize_update_data(cls.model, {"tags": cls.normalize_tags(tags)})
        updated_id = await db.scalar(update(cls.model).where(cls.model.id == canvas_id, cls.model.user_id == user_id).values(values).returning(cls.model.id))
        if updated_id is None:
            return False
        await db.commit()
        return True

    @classmethod
    def accessible(cls, db: Session, canvas_id: str, tenant_id: str) -> bool:
        """Check whether the given tenant can access the canvas."""
        exists, canvas = UserCanvasService.get_by_canvas_id(db, canvas_id)
        if not exists or not canvas:
            return False

        if canvas["user_id"] == tenant_id:
            return True
        if canvas["permission"] != TenantPermission.TEAM.value:
            return False
        return db.scalar(_agent_membership_query(tenant_id, canvas["user_id"])) is not None

    @classmethod
    def get_agent_dsl_with_release(
        cls,
        db: Session,
        agent_id: str,
        release_mode: bool = False,
        tenant_id: str | None = None,
    ) -> tuple[UserCanvas, str]:
        cvs = cls.get_by_id(db, agent_id)
        if not cvs:
            raise LookupError("Agent not found.")
        if tenant_id and cvs.user_id != tenant_id:
            raise PermissionError("You do not own the agent.")

        if release_mode:
            released_version = UserCanvasVersionService.get_latest_released(db, agent_id)
            if not released_version:
                raise PermissionError("No available published version")
            dsl = released_version.dsl
        else:
            dsl = cvs.dsl

        if is_ingestion_canvas(cvs.canvas_category, dsl):
            raise PermissionError("Document processing requires a dataflow preview.")
        if not isinstance(dsl, str):
            dsl = json.dumps(dsl, ensure_ascii=False)

        return cvs, dsl


@dataclass(frozen=True, slots=True)
class AgentShareScope:
    """Created by the authenticated share endpoint, never by JSON parameters."""

    tenant_id: str
    agent_id: str


@dataclass(frozen=True)
class PreparedAgentRun:
    agent_id: str
    caller_id: str
    runtime_tenant_id: str
    dsl: str
    version_title: str | None
    conversation: dict[str, Any] | None = None
    run_context: RunContext | None = None
    # The caller is running their own draft, so the run's events may show them what the model was asked and what a
    # provider answered. A published run, and a session whose origin was never recorded, shows a viewer neither.
    builder: bool = False


class PublishedAgentVersionUnavailable(LookupError):
    """The authorized Agent has no published snapshot to run."""


def _agent_membership_query(caller_id: str, owner_id: str) -> Select[tuple[str]]:
    """Only joined, active normal/admin members inherit TEAM access."""
    return (
        select(UserTenant.id)
        .where(
            UserTenant.user_id == caller_id,
            UserTenant.tenant_id == owner_id,
            UserTenant.status == StatusEnum.VALID.value,
            UserTenant.role.in_([UserTenantRole.NORMAL, UserTenantRole.ADMIN]),
        )
        .limit(1)
    )


async def require_agent_access(db: AsyncSession, agent_id: str, caller_id: str) -> UserCanvas:
    """Resolve the resource owner and authorize using the request's session."""
    canvas = await db.scalar(select(UserCanvas).join(User, UserCanvas.user_id == User.id).where(UserCanvas.id == agent_id))
    if canvas is None:
        raise LookupError("Agent not found.")
    if canvas.user_id != caller_id:
        if canvas.permission != TenantPermission.TEAM.value or await db.scalar(_agent_membership_query(caller_id, canvas.user_id)) is None:
            raise PermissionError("Only authorized users can access this agent.")
    return canvas


async def prepare_agent_run(db: AsyncSession, agent_id: str, caller_id: str, *, session_id: str | None = None, release_mode: bool = False, principal: Principal | None = None) -> PreparedAgentRun:
    """Authorize the REST run and select its exact DSL before any stream starts.

    Require active, joined TEAM members for non-owner runs. The owner-only SDK
    and canvas update helpers retain their separate authorization contracts.
    """
    if principal is not None and principal.platform_user_id != caller_id:
        raise PermissionError("Authenticated run identity is inconsistent.")
    canvas = await require_agent_access(db, agent_id, caller_id)
    conversation = None
    run_context = None
    revision_id = None
    builder = False
    if session_id:
        conv = await db.get(API4Conversation, session_id)
        if conv is None:
            raise LookupError("Session not found!")
        if conv.dialog_id != agent_id or conv.source != "agent":
            raise PermissionError("Session does not belong to the requested agent.")
        conversation = copy.deepcopy(conv.to_dict())
        dsl, version_title = conv.dsl, conv.version_title
        if principal is not None:
            origin = await db.get(AgentExecutionOrigin, session_id)
            if origin is not None:
                if origin.agent_id != agent_id or origin.tenant_id != canvas.user_id or origin.platform_user_id != caller_id:
                    raise PermissionError("Session execution origin does not belong to the caller.")
                if snapshot_digest(origin.snapshot_dsl) != origin.snapshot_digest:
                    raise PermissionError("Session execution snapshot is inconsistent.")
                if origin.execution_mode == "draft" and canvas.user_id != caller_id:
                    raise PermissionError("Only the owner can run a draft agent.")
                builder = origin.execution_mode == "draft"
                if origin.execution_mode == "published":
                    version = await db.get(UserCanvasVersion, origin.agent_revision_id)
                    if version is None or version.user_canvas_id != agent_id or not version.release:
                        raise PublishedAgentVersionUnavailable("The session's published version is unavailable.")
                    revision_id = origin.agent_revision_id
                dsl = restore_execution_snapshot(origin.snapshot_dsl, conv.dsl)
                run_context = execution_context(principal=principal, tenant_id=canvas.user_id, agent_id=agent_id, dsl=origin.snapshot_dsl, published_revision_id=revision_id)
            else:
                # No historical title/DSL/latest-release inference can prove
                # a delegated session's original execution authority.
                run_context = RunContext(tenant_id=canvas.user_id, principal=principal_for_resource_tenant(principal, canvas.user_id), mcp_read_only=True)
    elif release_mode:
        version = await db.scalar(
            select(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == agent_id, UserCanvasVersion.release.is_(True)).order_by(UserCanvasVersion.create_time.desc()).limit(1)
        )
        if version is None:
            raise PublishedAgentVersionUnavailable("No available published version")
        dsl, version_title = version.dsl, version.title
        revision_id = version.id
    else:
        if principal is not None and canvas.user_id != caller_id:
            raise PermissionError("Only the owner can run a draft agent.")
        dsl, version_title = canvas.dsl, None
        builder = canvas.user_id == caller_id
        if principal is not None:
            latest = await db.scalar(select(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == agent_id).order_by(UserCanvasVersion.create_time.desc()).limit(1))
            version_title = latest.title if latest is not None else None
    if is_ingestion_canvas(canvas.canvas_category, dsl):
        raise PermissionError("Document processing requires a dataflow preview.")
    if principal is not None and run_context is None:
        run_context = execution_context(principal=principal, tenant_id=canvas.user_id, agent_id=agent_id, dsl=dsl, published_revision_id=revision_id)
    return PreparedAgentRun(agent_id, caller_id, canvas.user_id, dsl if isinstance(dsl, str) else json.dumps(dsl, ensure_ascii=False), version_title, conversation, run_context, builder)


def agent_event_error(event: dict[str, Any]) -> str | None:
    """Read explicit execution failures without confusing trace warnings."""
    if event.get("event") != "error" and event.get("code", event.get("retcode", 0)) in (0, None):
        return None
    data = event.get("data")
    detail = data.get("error") or data.get("message") or data.get("content") if isinstance(data, dict) else data
    return str(event.get("message") or event.get("retmsg") or detail or "Agent execution failed.")


# ---------------------------
# 推理流程（SSE / OpenAI 兼容）
# ---------------------------
async def completion(
    db: AsyncSession,
    tenant_id: str,
    agent_id: str,
    session_id: str | None = None,
    run_context: RunContext | None = None,
    prepared_run: PreparedAgentRun | None = None,
    share_scope: AgentShareScope | None = None,
    **kwargs: Any,
) -> AsyncGenerator[str, None]:
    """
    FastAPI 里可直接作为 StreamingResponse 的迭代器：
        return StreamingResponse(completion(db, tenant_id, agent_id, **payload), media_type="text/event-stream")

    逻辑 1: 复用/创建会话
    逻辑 2: 逐步 run 并 SSE 输出
    逻辑 3: 写入消息/引用/错误，并更新会话 DSL
    """
    query = kwargs.get("query", "") or kwargs.get("question", "") or ""
    files = kwargs.get("files", []) or []
    inputs = kwargs.get("inputs", {}) or {}
    chat_template_kwargs = kwargs.get("chat_template_kwargs")
    if chat_template_kwargs is not None and not isinstance(chat_template_kwargs, dict):
        raise ValueError("chat_template_kwargs must be a JSON object or null.")
    a2ui_messages = validate_client_a2ui_messages(kwargs.get("a2ui"))
    metadata = kwargs.get("metadata") if isinstance(kwargs.get("metadata"), dict) else {}
    if prepared_run is not None and prepared_run.run_context is not None:
        if run_context is not None and run_context != prepared_run.run_context:
            raise PermissionError("Prepared run context is inconsistent.")
        run_context = prepared_run.run_context
    runtime_tenant_id = prepared_run.runtime_tenant_id if prepared_run is not None else tenant_id
    if run_context is not None and run_context.tenant_id != runtime_tenant_id:
        raise PermissionError("run identity context is inconsistent")
    legacy_user_id = kwargs.get("user_id", "") or ""
    user_id = run_context.platform_user_id if run_context is not None and run_context.principal is not None else legacy_user_id
    custom_header = kwargs.get("custom_header", "")
    release_mode = str(kwargs.get("release", "")).strip().lower()
    is_new_session = not session_id
    if prepared_run is not None and (prepared_run.agent_id != agent_id or prepared_run.caller_id != tenant_id):
        raise PermissionError("Prepared run identity is inconsistent.")

    # A channel continuation is a server-prepared, self-scoped working copy
    # of the published Agent. Retain the channel owner's authorization check.
    private_candidate = (
        bool(session_id)
        and prepared_run is not None
        and prepared_run.conversation is not None
        and prepared_run.conversation.get("id") == session_id
        and prepared_run.conversation.get("dialog_id") == session_id
        and prepared_run.conversation.get("user_id") == session_id
        and prepared_run.run_context is not None
        and prepared_run.run_context.agent_id == agent_id
    )
    if prepared_run is None or private_candidate:
        # Beta/ordinary SDK runs have an owner credential, not TEAM authority.
        # Validate the path even on resume before restoring any uploaded bytes.
        canvas_category = await db.scalar(select(UserCanvas.canvas_category).where(UserCanvas.id == agent_id, UserCanvas.user_id == runtime_tenant_id))
        if canvas_category is None:
            raise PermissionError("Agent does not belong to the authenticated tenant.")
        if canvas_category == CanvasCategory.DataFlow:
            raise PermissionError("Document processing requires a dataflow preview.")
    runtime_dsl = prepared_run.dsl if prepared_run is not None else None
    if session_id:
        session = await db.get(API4Conversation, session_id)
        if session is None:
            raise LookupError("Session not found!")
        expected_dialog_id = session_id if private_candidate else agent_id
        if session.dialog_id != expected_dialog_id or session.source != "agent" or (private_candidate and session.user_id != session_id):
            raise PermissionError("Session does not belong to the requested agent.")
        if runtime_dsl is None:
            runtime_dsl = session.dsl if isinstance(session.dsl, str) else json.dumps(session.dsl, ensure_ascii=False)
        del session
    if runtime_dsl is None:
        runtime_dsl = await db.run_sync(lambda s: UserCanvasService.get_agent_dsl_with_release(s, agent_id, release_mode=release_mode == "true", tenant_id=tenant_id)[1])  # TODO(async-phase4)
    if prepared_run is None and session_id and is_ingestion_canvas(CanvasCategory.Agent, runtime_dsl):
        raise PermissionError("Document processing requires a dataflow preview.")
    files, inputs = await FileService.resolve_agent_runtime_inputs(prepared_run.caller_id if prepared_run is not None else tenant_id, files, inputs, dsl=runtime_dsl)

    def _setup(s: Session) -> tuple[dict[str, Any], str, str]:
        """会话与 DSL 装配。产物**只有纯 dict/str**——ORM 对象不得跨下方的流式期存活。"""
        if prepared_run is not None:
            if session_id:
                if prepared_run.conversation is None or prepared_run.conversation["id"] != session_id:
                    raise PermissionError("Prepared session is inconsistent.")
                return dict(prepared_run.conversation), prepared_run.dsl, agent_id
            return (
                {
                    "id": get_uuid(),
                    "dialog_id": agent_id,
                    "user_id": user_id,
                    "message": [],
                    "source": "agent",
                    "dsl": prepared_run.dsl,
                    "reference": [],
                    "version_title": prepared_run.version_title,
                },
                prepared_run.dsl,
                agent_id,
            )
        if session_id:
            conv = API4ConversationService.get_by_id(s, session_id)
            if not conv:
                raise LookupError("Session not found!")
            if conv.dialog_id != agent_id or conv.source != "agent":
                raise PermissionError("Session does not belong to the requested agent.")
            if not conv.message:
                conv.message = []
            if not isinstance(conv.dsl, str):
                conv.dsl = json.dumps(conv.dsl, ensure_ascii=False)
            return conv.to_dict(), runtime_dsl, agent_id

        dsl = runtime_dsl
        # 记录建会话时 canvas 的版本标题（按 release_mode 取已发布/最新版本）
        version_title = UserCanvasVersionService.get_latest_version_title(s, agent_id, release_mode=release_mode == "true")
        # Use the persisted instance so SQLAlchemy-side defaults are populated.
        conv = API4ConversationService.save(
            s,
            id=get_uuid(),
            dialog_id=agent_id,
            user_id=user_id,
            message=[],
            source="agent",
            dsl=dsl,
            reference=[],
            version_title=version_title,
        )
        if not conv.message:
            conv.message = []
        return conv.to_dict(), dsl, agent_id

    conv, dsl, canvas_id = await db.run_sync(_setup)  # TODO(async-phase4)
    session_id = conv["id"]

    from agent.canvas import Canvas

    def _build_canvas() -> Canvas:
        # A task id identifies one execution attempt, not the reusable Agent.
        # Reusing agent_id here made concurrent runs share cancel/log Redis keys.
        canvas = Canvas(
            dsl,
            prepared_run.runtime_tenant_id if prepared_run is not None else tenant_id,
            task_id=uuid4().hex,
            canvas_id=canvas_id,
            custom_header=custom_header,
            run_context=run_context,
        )
        canvas.artifact_session_id = session_id
        if run_context is not None and run_context.principal is not None:
            # The trusted platform user is carried only by RunContext.  Clear
            # any persisted/attacker-controlled DSL value instead of making it
            # model-visible through ``sys.user_id``.
            canvas.globals["sys.user_id"] = ""
        if is_new_session:
            canvas.reset()
        # A shared viewer may run the published graph, but cannot append
        # memories as its owner, including on subsequent conversation turns.
        canvas.memory_read_only = share_scope is not None
        return canvas

    # 组件 __init__ 各自开连接查模型配置（reset 还打 Redis）——整体入线程池
    canvas = await asyncio.to_thread(_build_canvas)

    def failure_frame(message: str) -> str:
        return (
            "data:"
            + json.dumps({"event": "error", "code": 100, "message": message, "data": {"error": message}, "session_id": session_id, "task_id": session_id, "run_id": canvas.task_id}, ensure_ascii=False)
            + "\n\n"
        )

    # A failed attempt is stored with the user's input but without a final
    # assistant message. Its executed suffix is not a queue of pending work.
    # Reject before registering a task or appending another conversation turn.
    messages = conv.get("message") or []
    last_message = messages[-1] if messages else {}
    failed_attempt = bool(conv.get("errors") and last_message.get("role") == "user")
    if (failed_attempt or last_message.get("runtime_pause")) and not canvas.prepare_form_attempt(failed_attempt=failed_attempt):
        await db.rollback()
        yield failure_frame("This form was already submitted. Check the previous attempt before starting a new session.")
        return

    task_principal_id = prepared_run.caller_id if prepared_run is not None else run_context.platform_user_id if run_context is not None and run_context.principal is not None else tenant_id
    task_bound = False
    try:
        await bind_canvas_task(db, canvas.task_id, task_principal_id, canvas_id, session_id=session_id)
        task_bound = True
        if prepared_run is not None and is_new_session:
            # Invalid Canvas construction must not leave a successful session.
            if run_context is not None:
                conv = await save_agent_session(db, conv, context=run_context, snapshot=json.loads(str(canvas)))
            else:
                conv = await db.run_sync(lambda s: API4ConversationService.save(s, **conv).to_dict())  # TODO(async-phase4)
    except BaseException:
        with CancelScope(shield=True):
            try:
                await db.rollback()
            finally:
                try:
                    await asyncio.to_thread(finish_runtime, canvas.task_id)
                finally:
                    # Execution has not started. A rejected registration must
                    # not create an orphan cancellation marker.
                    if task_bound:
                        canvas.cancel_task()
        raise
    conv["message"] = conv.get("message") or []

    # setup 产物已全是纯 dict/str（无 ORM 对象存活、save 自带 commit）——此处安全结束
    # autobegin 的读事务，把连接还回池：canvas.run 是分钟级流式，不能让连接全程以
    # idle-in-transaction 钉死（AGENTS.md 判例：有 ORM 对象存活时 rollback 会过期状态）
    await db.rollback()

    # 记录用户消息
    message_id = str(uuid4())
    user_message = {"role": "user", "content": query, "id": message_id, "files": files}
    if a2ui_messages:
        user_message["a2ui"] = a2ui_messages
    if metadata:
        user_message["metadata"] = metadata
    conv["message"].append(user_message)
    attempted_message_count = len(conv["message"])
    prior_references = copy.deepcopy(conv.get("reference"))

    # 流式运行
    txt = ""
    a2ui_commands = []
    a2ui_surface_ids = set()
    run_kwargs: dict[str, Any] = {
        "query": query,
        "files": files,
        "inputs": inputs,
        "a2ui": a2ui_messages,
        "metadata": metadata,
        "chat_template_kwargs": chat_template_kwargs,
        "audio_output": kwargs.get("audio_output"),
    }
    if run_context is None or run_context.principal is None:
        run_kwargs["user_id"] = legacy_user_id
    terminal_frames: list[dict[str, Any]] = []
    runtime_pause: dict[str, Any] | None = None
    aggregate = AgentCompletionAccumulator(return_trace=bool(kwargs.get("return_trace", False)))
    finish_attempted = False
    round_persisted = False
    prior_history = copy.deepcopy(canvas.history)
    prior_sys_history = copy.deepcopy(canvas.globals["sys.history"])

    async def persist_failure(message: str) -> None:
        nonlocal round_persisted
        # Keep the attempted user input and failure, without an assistant success.
        conv["message"] = conv["message"][:attempted_message_count]
        if canvas.run_files and conv["message"]:
            # No answer is kept for a failed attempt; what it made stays the session's to remove.
            conv["message"][-1] = {**conv["message"][-1], GENERATED_FILES: copy.deepcopy(canvas.run_files)}
        conv["reference"] = copy.deepcopy(prior_references)
        conv["errors"] = message
        # Canvas EOF has already appended its assistant output. Only a
        # successful SQL round may expose that output to the next model run.
        # Restore the existing prefix, retaining this attempt's user input.
        canvas.history = prior_history + [entry for entry in canvas.history[len(prior_history) :] if entry[0] == "user"]
        canvas.globals["sys.history"] = prior_sys_history + [entry for entry in canvas.globals["sys.history"][len(prior_sys_history) :] if entry.startswith("user: ")]
        conv["dsl"] = str(canvas)
        written = await db.run_sync(lambda s: API4ConversationService.append_message(s, conv["id"], conv))
        if written != 1:
            raise RuntimeError("Failed to persist agent failure.")
        round_persisted = True

    try:
        # Pair packages with actual answers, excluding the opening greeting.
        # Fail before running tools if the stored shape cannot be appended safely.
        references = prior_references
        if references is None:
            references = []
        if isinstance(references, dict):
            if "chunks" in references or "reference" in references or "doc_aggs" in references:
                references = [references]
            else:
                if not all(str(key).isascii() and str(key).isdecimal() for key in references):
                    raise ValueError("Invalid stored Agent references.")
                turns = [(str(key).lstrip("0"), value) for key, value in references.items()]
                references = [value for _, value in sorted(turns, key=lambda item: (len(item[0]), item[0]))]
        answer_count = sum(message.get("role") == "assistant" for message in conv["message"][1:])
        if not isinstance(references, list) or len(references) > answer_count:
            raise ValueError("Invalid stored Agent references.")
        # Some legacy histories lack packages for the last few answers.
        # Keep their slots empty so the current citations stay on this turn.
        references = references + [{} for _ in range(answer_count - len(references))]

        async with aclosing(canvas.run(**run_kwargs)) as run_events:
            async for ans in run_events:
                ans = normalize_agent_event(ans)
                ans.update(session_id=session_id, task_id=session_id, run_id=canvas.task_id)
                failure = agent_event_error(ans) or (canvas.public_error if canvas.error else None)
                if failure:
                    await persist_failure(failure)
                    yield failure_frame(failure)
                    return
                aggregate.add(ans)
                if ans.get("event") in {"message_end", "workflow_finished", "user_inputs"}:
                    if ans["event"] == "user_inputs":
                        runtime_pause = {
                            "inputs": copy.deepcopy(ans["data"].get("inputs", {})),
                            "tips": ans["data"].get("tips", ""),
                            "answer_completed": any(frame["event"] == "message_end" for frame in terminal_frames),
                        }
                    terminal_frames.append(ans)
                    continue
                if ans["event"] == "message":
                    txt += ans["data"]["content"]
                    if ans["data"].get("start_to_think", False):
                        txt += "<think>"
                    elif ans["data"].get("end_to_think", False):
                        txt += "</think>"
                elif ans["event"] == "a2ui_command":
                    data = ans.get("data") or {}
                    commands = data.get("commands") if isinstance(data, dict) else None
                    surface_ids = data.get("surface_ids") if isinstance(data, dict) else None
                    if isinstance(commands, list):
                        a2ui_commands.extend(commands)
                    if isinstance(surface_ids, list):
                        a2ui_surface_ids.update(x for x in surface_ids if isinstance(x, str))
                    elif isinstance(data, dict) and isinstance(data.get("surface_id"), str):
                        a2ui_surface_ids.add(data["surface_id"])
                yield "data:" + json.dumps(ans, ensure_ascii=False) + "\n\n"
        if canvas.error:
            failure = canvas.public_error
            await persist_failure(failure)
            yield failure_frame(failure)
            return

        if prepared_run is not None and not aggregate.final and not (query or files or inputs or a2ui_messages or metadata or canvas.run_files):
            # Empty polls recover the authorized session without writing a
            # synthetic answer, advancing the turn counter or changing the DSL.
            finish_attempted = True
            await asyncio.to_thread(require_runtime_finish, canvas.task_id)
            round_persisted = True
            yield "data:" + json.dumps({"session_id": session_id, "data": {}}) + "\n\n"
            return

        # Resolve the lifecycle race before any successful append. A cancelled
        # winner follows the failure path once, without an extra session round.
        aggregate.finish()
        finish_attempted = True
        await asyncio.to_thread(require_runtime_finish, canvas.task_id)
        # Validate terminal payloads before a successful SQL commit as well.
        # Pauses retain the Canvas order so clients can separate a completed
        # answer from its next input form. Completed workflows keep their
        # existing workflow_finished -> message_end delivery contract.
        ordered_terminals = terminal_frames if runtime_pause is not None else sorted(terminal_frames, key=lambda frame: frame["event"] == "message_end")
        success_frames = ["data:" + json.dumps(terminal, ensure_ascii=False) + "\n\n" for terminal in ordered_terminals]

        # 结束：写入 assistant 消息、引用、错误，并更新持久层
        assistant_message = {"role": "assistant", "content": txt, "created_at": time.time(), "id": message_id}
        if canvas.run_files:
            assistant_message[GENERATED_FILES] = copy.deepcopy(canvas.run_files)
        if aggregate.downloads:
            # Message templates may also carry caller-supplied descriptors. A
            # public session can expose only the IDs this execution generated.
            shared = share_scope == AgentShareScope(tenant_id, agent_id)
            assistant_message["downloads"] = [{**item, "shared": True} if shared and key in canvas.generated_attachment_ids else item for key, item in aggregate.downloads.items()]
        if aggregate.attachment:
            assistant_message["attachment"] = copy.deepcopy(aggregate.attachment)
        if aggregate.structured:
            assistant_message["structured"] = copy.deepcopy(aggregate.structured)
        if aggregate.return_trace:
            assistant_message["trace"] = copy.deepcopy(aggregate.trace)
        if runtime_pause is not None:
            assistant_message["runtime_pause"] = runtime_pause
        if a2ui_commands:
            assistant_message["a2ui"] = {
                "commands": a2ui_commands,
                "surface_ids": sorted(a2ui_surface_ids),
            }
        conv["message"].append(assistant_message)
        current_reference = canvas.get_reference()
        references.append(copy.deepcopy(current_reference) if isinstance(current_reference, dict) else {})
        conv["reference"] = references
        conv["errors"] = canvas.error
        conv["dsl"] = str(canvas)

        written = await db.run_sync(lambda s: API4ConversationService.append_message(s, conv["id"], conv))  # TODO(async-phase4)
        if written != 1:
            raise RuntimeError("Failed to persist agent result.")
        round_persisted = True
        # Successful terminal frames become visible only after persistence.
        for frame in success_frames:
            yield frame
    except (asyncio.CancelledError, GeneratorExit):
        if not round_persisted:
            # Await cancellation and close-at-yield are both failed delivery.
            # Persist once without yielding during close, then propagate it.
            with CancelScope(shield=True):
                message = "Agent completion disconnected."
                finish_attempted = True
                try:
                    outcome = await asyncio.to_thread(finish_runtime, canvas.task_id)
                    if outcome == "cancel_requested":
                        message = "Task canceled while Agent completion disconnected."
                    elif outcome == "unbound":
                        message += " Task runtime ownership is unavailable."
                except Exception:
                    logging.error("Failed to finalize disconnected Agent runtime")
                    message += " Task runtime finalization failed."
                await db.rollback()
                await persist_failure(message)
        raise
    except Exception as error:
        if not round_persisted:
            await db.rollback()
            await persist_failure(str(error))
        yield failure_frame(str(error))
    finally:
        with CancelScope(shield=True):
            try:
                if not finish_attempted:
                    await asyncio.to_thread(finish_runtime, canvas.task_id)
            finally:
                canvas.cancel_task()


async def completion_openai(
    db: AsyncSession,
    tenant_id: str,
    agent_id: str,
    question: str,
    session_id: str | None = None,
    stream: bool = True,
    **kwargs: Any,
) -> AsyncGenerator[str | dict[str, Any], None]:
    """
    OpenAI 兼容适配器，基于 completion() 函数封装。
    - 调用 completion() 获取内部 SSE 流
    - 解析并转换为 OpenAI 格式
    - 流模式成功才发送 [DONE]；失败发送 error 对象，不伪造 choices
    - 非流模式：成功返回完整对象；失败返回 error 对象
    """
    tiktoken_encoder = tiktoken.get_encoding("cl100k_base")
    prompt_tokens = len(tiktoken_encoder.encode(str(question)))
    # The answer has no place for sound, so none is made.
    run_kwargs = {**kwargs, "query": question, "audio_output": "none"}
    run_kwargs.setdefault("user_id", "")
    received_event = False

    async def responses() -> AsyncGenerator[dict[str, Any], None]:
        nonlocal received_event
        async with aclosing(completion(db=db, tenant_id=tenant_id, agent_id=agent_id, session_id=session_id, **run_kwargs)) as answers:
            async for answer in answers:
                received_event = True
                parsed = json.loads(answer[5:]) if isinstance(answer, str) else answer
                if not isinstance(parsed, dict):
                    raise ValueError("Invalid agent completion event.")
                failure = agent_event_error(parsed)
                if failure:
                    raise RuntimeError(failure)
                yield parsed

    def error_payload(error: Exception) -> dict[str, Any]:
        return {"error": {"message": str(error) or "Agent completion failed.", "type": "server_error", "code": 100}}

    if stream:
        created = int(time.time())
        response_id = session_id or str(uuid4())
        pieces: list[str] = []
        references: dict[str, Any] = {}
        try:
            async with aclosing(responses()) as response_events:
                async for ans in response_events:
                    if ans.get("event") not in ("message", "message_end"):
                        continue
                    data = ans["data"]
                    if ans["event"] == "message_end":
                        if data.get("reference"):
                            references.update(data["reference"])
                        continue
                    pieces.append(data["content"])
                    openai_data = get_data_openai(id=response_id, created=created, model=agent_id, content=data["content"], stream=True)
                    if data.get("reference"):
                        openai_data["choices"][0]["delta"]["reference"] = data["reference"]
                    yield "data: " + json.dumps(openai_data, ensure_ascii=False) + "\n\n"

            # Only the successfully exhausted stream may publish usage. A workflow
            # can emit more than one message_end or fail after an interim message.
            terminal = get_data_openai(
                id=response_id,
                created=created,
                model=agent_id,
                content="",
                prompt_tokens=prompt_tokens,
                completion_tokens=len(tiktoken_encoder.encode("".join(pieces))),
                finish_reason="stop",
                stream=True,
            )
            if references:
                terminal["choices"][0]["delta"]["reference"] = references
            yield "data: " + json.dumps(terminal, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        except Exception as e:
            if isinstance(e, McpDelegationError) and not received_event:
                raise
            logging.error("Agent operation failed kind=%s", type(e).__name__)
            yield "data: " + json.dumps(error_payload(e), ensure_ascii=False) + "\n\n"

    else:
        # 非流模式：聚合所有内容后一次性返回
        try:
            all_content = ""
            reference = {}
            async with aclosing(responses()) as response_events:
                async for ans in response_events:
                    if ans.get("event") not in ["message", "message_end"]:
                        continue

                    if ans["event"] == "message":
                        all_content += ans["data"]["content"]

                    if ans.get("data", {}).get("reference", None):
                        reference.update(ans["data"]["reference"])

            completion_tokens = len(tiktoken_encoder.encode(all_content))

            openai_data = get_data_openai(
                id=session_id or str(uuid4()), model=agent_id, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, content=all_content, finish_reason="stop", param=None
            )

            if reference:
                openai_data["choices"][0]["message"]["reference"] = reference

            yield openai_data
        except Exception as e:
            if isinstance(e, McpDelegationError) and not received_event:
                raise
            logging.error("Agent operation failed kind=%s", type(e).__name__)
            yield error_payload(e)
