from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Select, and_, func, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from api.constants import DATASET_NAME_LIMIT
from api.db import TenantPermission, UserTenantRole
from api.db.db_models import Document, DocumentMetadata, Knowledgebase, Task, Tenant, TenantModel, TenantModelInstance, TenantModelProvider, User, UserCanvas, UserTenant
from api.db.model_contract import MODEL_TYPE_BITS, parse_model_id
from api.db.services.common_service import CommonService
from api.db.services.table_discovery import TableColumns, active_ranges, task_owners
from api.db.services.user_service import TenantService
from api.utils.api_utils import get_data_error_result
from common import settings
from common.constants import StatusEnum, TaskStatus
from common.misc_utils import get_uuid
from common.time_utils import current_timestamp, datetime_format


class EmbeddingModelMismatchError(ValueError):
    """同一批知识库引用了不止一种 embedding 模型（向量空间不兼容，无法联合检索）。"""


def embedding_space_keys(db: Session, bindings: Sequence[tuple[str, str | None, str]]) -> set[tuple[str, ...]]:
    """Compare resolved base names across instances without loading credentials."""
    return set(resolve_embedding_spaces(db, bindings))


def resolve_embedding_spaces(db: Session, bindings: Sequence[tuple[str, str | None, str]], *, require_active: bool = False) -> list[tuple[str, ...]]:
    """Resolve one comparison key per input, preserving order and duplicate bindings."""
    registrations = [(owner, model_id or parse_model_id(reference)) for owner, model_id, reference in bindings]
    selected = {(owner, model_id) for owner, model_id in registrations if model_id}
    names: dict[tuple[str, str], str] = {}
    if selected:
        query = (
            select(TenantModelProvider.tenant_id, TenantModel.id, TenantModel.model_name)
            .select_from(TenantModelProvider)
            .join(TenantModel, TenantModel.provider_id == TenantModelProvider.id)
            .join(TenantModelInstance, and_(TenantModelInstance.id == TenantModel.instance_id, TenantModelInstance.provider_id == TenantModel.provider_id))
            .where(tuple_(TenantModelProvider.tenant_id, TenantModel.id).in_(selected), TenantModel.model_type.bitwise_and(MODEL_TYPE_BITS["embedding"]) != 0)
        )
        if require_active:
            active = query.add_columns(TenantModelProvider.provider_name, TenantModelInstance.base_url, TenantModelInstance.region).where(
                TenantModel.status == "active", TenantModelInstance.status == "active", TenantModelProvider.status == "active"
            )
            # Two independently registered deployments can use the same model label.
            # Never include the actual endpoint (or any credentials) in client errors.
            spaces = set()
            for owner, identifier, name, provider, endpoint, region in db.execute(active):
                names[owner, identifier] = name
                spaces.add((provider.casefold(), name, endpoint.strip().rstrip("/"), region.strip() or "default"))
            if len(spaces) > 1:
                raise EmbeddingModelMismatchError("Datasets use different embedding models or deployments.")
        else:
            names = {(owner, identifier): name for owner, identifier, name in db.execute(query)}
    keys: list[tuple[str, ...]] = []
    for (owner, identifier), (_, _, reference) in zip(registrations, bindings, strict=True):
        if identifier:
            name = names.get((owner, identifier))
            keys.append(("embedding", name) if name else ("unavailable", owner, identifier))
        elif reference:
            if builtin := settings.builtin_embedding_name(reference):
                keys.append(("builtin", builtin))
            else:
                keys.append(("embedding", reference.rsplit("@", 2)[0]))
        else:
            keys.append(("default", owner))
    return keys


class KnowledgebaseService(CommonService):
    model = Knowledgebase

    @classmethod
    def name_exists(cls, db: Session, *, tenant_id: str, name: str, exclude_id: str | None = None) -> bool:
        """Compare active names with the same database folding as the unique index."""
        query = select(cls.model.id).where(cls.model.tenant_id == tenant_id, cls.model.status == StatusEnum.VALID.value, func.lower(cls.model.name) == func.lower(name))
        if exclude_id is not None:
            query = query.where(cls.model.id != exclude_id)
        return db.scalar(query.limit(1)) is not None

    @classmethod
    def available_name(cls, db: Session, *, tenant_id: str, name: str) -> str:
        """Allocate a creation suffix. The partial unique index decides concurrent races."""
        if not cls.name_exists(db, tenant_id=tenant_id, name=name):
            return name
        # Query all suffixes once, using the index's case folding. Do not treat
        # underscores or percent signs in a user's name as SQL wildcards.
        n = len(name)
        rows = select(func.substr(cls.model.name, n + 1)).where(
            cls.model.tenant_id == tenant_id,
            cls.model.status == StatusEnum.VALID.value,
            func.lower(func.substr(cls.model.name, 1, n)) == func.lower(name),
        )
        used = set(db.scalars(rows))
        number = 1
        while f"({number})" in used:
            number += 1
        candidate = f"{name}({number})"
        if len(candidate.encode()) > DATASET_NAME_LIMIT:
            raise ValueError("Dataset name is too long to append a numeric suffix")
        return candidate

    @staticmethod
    def is_name_conflict(error: IntegrityError) -> bool:
        return getattr(getattr(error.orig, "diag", None), "constraint_name", None) == "idx_kb_tenant_name_ci"

    @classmethod
    def _visible_membership(cls, user_id: str) -> ColumnElement[bool]:
        """A team member, creator or manager must still hold an active membership."""
        return and_(
            UserTenant.tenant_id == cls.model.tenant_id,
            UserTenant.user_id == user_id,
            UserTenant.status == StatusEnum.VALID.value,
            UserTenant.role.in_([UserTenantRole.OWNER, UserTenantRole.ADMIN, UserTenantRole.NORMAL]),
            or_(
                UserTenant.role.in_([UserTenantRole.OWNER, UserTenantRole.ADMIN]),
                cls.model.created_by == user_id,
                cls.model.permission == TenantPermission.TEAM.value,
            ),
        )

    @classmethod
    def _visibility_and_status_filter(cls, user_id: str, tenant_ids: Sequence[str] | Select[str] | None = None) -> ColumnElement[bool]:
        """Caller-supplied tenant lists only narrow visibility, never grant access."""
        membership = select(UserTenant.id).where(cls._visible_membership(user_id))
        if tenant_ids is not None:
            membership = membership.where(or_(cls.model.tenant_id.in_(tenant_ids), cls.model.created_by == user_id, UserTenant.role == UserTenantRole.OWNER))
        return and_(
            cls.model.status == StatusEnum.VALID.value,
            cls.model.permission.in_([TenantPermission.ME.value, TenantPermission.TEAM.value]),
            membership.correlate(cls.model).exists(),
        )

    @classmethod
    def get_for_settings(cls, db: Session, kb_id: str, user_id: str, *, lock: bool = False, document_metadata: bool = False) -> tuple[Knowledgebase, bool] | None:
        """Resolve the actor separately from the tenant that owns models, files and connectors."""
        # The tenant's personal workspace can predate explicit owner roles.
        owner = or_(UserTenant.role == UserTenantRole.OWNER, and_(cls.model.tenant_id == user_id, cls.model.created_by == user_id))
        allowed = or_(owner, cls.model.permission == TenantPermission.TEAM.value)
        if document_metadata:
            # Private dataset administrators can change individual document templates.
            allowed = or_(allowed, UserTenant.role == UserTenantRole.ADMIN)
        stmt = (
            select(cls.model, owner)
            .join(Tenant, Tenant.id == cls.model.tenant_id)
            .join(UserTenant, cls._visible_membership(user_id))
            .where(
                cls.model.id == kb_id,
                cls.model.status == StatusEnum.VALID.value,
                cls.model.permission.in_([TenantPermission.ME.value, TenantPermission.TEAM.value]),
                allowed,
                Tenant.status == StatusEnum.VALID.value,
            )
            .execution_options(populate_existing=True)
        )
        if lock:
            # Document writers need a stable membership, but do not edit the dataset.
            stmt = stmt.with_for_update(read=document_metadata)
        row = db.execute(stmt).first()
        if row is None:
            return None
        kb, is_owner = row
        return kb, bool(is_owner)

    @classmethod
    async def get_existing_ids_async(cls, db: AsyncSession, kb_ids: list[str]) -> set[str]:
        if not kb_ids:
            return set()
        stmt = select(cls.model.id).where(cls.model.id.in_(list(dict.fromkeys(kb_ids))), cls.model.status == StatusEnum.VALID.value)
        return set((await db.scalars(stmt)).all())

    @classmethod
    def ensure_same_embedding_model(cls, kbs: Sequence[Knowledgebase], *, db: Session) -> None:
        """Check vector-space equality for authorized datasets."""
        if len(kbs) < 2:
            return
        bound = [kb for kb in kbs if kb.tenant_embd_id or kb.embd_id]
        if not bound:
            # Datasets without a binding use lexical retrieval, even across owners.
            # Memories continue to compare owner-scoped default embedding spaces.
            return
        if len(bound) != len(kbs):
            raise EmbeddingModelMismatchError("Cannot search across datasets where some have embedding models and others do not.")
        keys = set(resolve_embedding_spaces(db, [(kb.tenant_id, kb.tenant_embd_id, kb.embd_id) for kb in kbs], require_active=True))
        if len(keys) > 1 or any(key[0] == "unavailable" for key in keys):
            detail = sorted(str(kb.tenant_embd_id or kb.embd_id) for kb in kbs)
            raise EmbeddingModelMismatchError(f"Datasets use different embedding models: {detail}")

    @classmethod
    def is_parsed_done(cls, db, kb_id):
        """
        Check if all documents in the dataset have completed parsing

        Args:
            kb_id: dataset ID

        Returns:
            If all documents are parsed successfully, returns (True, None)
            If any document is not fully parsed, returns (False, error_message)
        """
        from api.db.services.document_service import DocumentService
        from common.constants import TaskStatus

        # Get dataset information
        kbs = cls.query(db, id=kb_id)
        if not kbs:
            return False, "dataset not found"
        kb = kbs[0]

        # Get all documents in the dataset
        # docs, _ = DocumentService.get_by_kb_id(db, kb_id, 1, 1000, "create_time", True, "")
        docs, _ = DocumentService.get_by_kb_id(db, kb_id, 1, 1000, "create_time", True, "", [], [])

        # Check parsing status of each document
        for doc in docs:
            # If document is being parsed, don't allow chat creation
            if doc["run"] == TaskStatus.RUNNING.value or doc["run"] == TaskStatus.CANCEL.value or doc["run"] == TaskStatus.FAIL.value:
                return False, f"Document '{doc['name']}' in dataset '{kb.name}' is still being parsed. Please wait until all documents are parsed before starting a chat."
            # If document is not yet parsed and has no chunks, don't allow chat creation
            if doc["run"] == TaskStatus.UNSTART.value and doc["chunk_num"] == 0:
                return False, f"Document '{doc['name']}' in dataset '{kb.name}' has not been parsed yet. Please parse all documents before starting a chat."

        return True, None

    @classmethod
    def list_documents_by_ids(cls, db: Session, kb_ids):
        doc_ids = db.query(Document.id.label("document_id")).filter(Document.kb_id.in_(kb_ids)).all()

        # 提取查询结果中的文档ID并返回列表
        return [doc.document_id for doc in doc_ids]

    @classmethod
    def get_by_tenant_ids(
        cls, db: Session, joined_tenant_ids: Sequence[str], user_id: str, page_number: int, items_per_page: int, orderby: str, desc: bool, keywords: str | None = None, parser_id: str | None = None
    ) -> tuple[list[dict], int]:
        fields = [
            cls.model.id,
            cls.model.avatar,
            cls.model.name,
            cls.model.language,
            cls.model.description,
            cls.model.tenant_id,
            cls.model.permission,
            cls.model.doc_num,
            cls.model.token_num,
            cls.model.chunk_num,
            cls.model.parser_id,
            cls.model.embd_id,
            User.nickname,
            User.avatar.label("tenant_avatar"),
            cls.model.update_time,
        ]

        # 构建查询表达式
        query = db.query(*fields).join(User, cls.model.tenant_id == User.id).filter(cls._visibility_and_status_filter(user_id, joined_tenant_ids))
        if parser_id:
            query = query.filter(cls.model.parser_id == parser_id)
        # 如果提供了关键词，则增加模糊搜索条件
        if keywords:
            query = query.filter(func.lower(cls.model.name).ilike(f"%{keywords}%"))
        # 根据desc参数确定排序方式
        if desc:
            query = query.order_by(getattr(cls.model, orderby).desc(), cls.model.id.desc())
        else:
            query = query.order_by(getattr(cls.model, orderby).asc(), cls.model.id.asc())

        # 获取总记录数
        total = query.count()

        # 条件分页：当设置了每页数量时执行分页，page_number<=0 时回退为第1页
        if items_per_page:
            page_number = max(1, int(page_number) if page_number is not None else 1)
            kbs = query.offset((page_number - 1) * items_per_page).limit(items_per_page).all()
        else:
            kbs = query.all()

        # 将结果转换为字典列表
        result = []
        for kb in kbs:
            kb_dict = {
                "id": kb[0],
                "avatar": kb[1],
                "name": kb[2],
                "language": kb[3],
                "description": kb[4],
                "tenant_id": kb[5],
                "permission": kb[6],
                "doc_num": kb[7],
                "token_num": kb[8],
                "chunk_num": kb[9],
                "parser_id": kb[10],
                "embd_id": kb[11],
                "nickname": kb[12],
                "tenant_avatar": kb[13],
                "update_time": kb[14],
            }
            result.append(kb_dict)

        # 返回结果和总记录数
        return result, total

    @classmethod
    def get_by_tenant_ids_by_offset(cls, db: Session, joined_tenant_ids: Sequence[str], user_id: str, offset: int, count: int, orderby: str, desc: bool) -> list[dict]:
        """
        根据租户ID列表和用户ID，通过偏移量和计数获取知识库列表。

        :param db: 数据库会话对象。
        :param joined_tenant_ids: 用户加入的租户ID列表。
        :param user_id: 用户ID。
        :param offset: 数据偏移量。
        :param count: 获取数据的数量。
        :param orderby: 排序字段。
        :param desc: 是否降序排序。
        :return: 符合条件的知识库列表的字典形式。
        """
        # 根据条件构建查询表达式
        query = db.query(cls.model).filter(cls._visibility_and_status_filter(user_id, joined_tenant_ids))

        # 根据desc参数确定排序方式
        if desc:
            query = query.order_by(getattr(cls.model, orderby).desc(), cls.model.id.desc())
        else:
            query = query.order_by(getattr(cls.model, orderby).asc(), cls.model.id.asc())

        # 获取所有匹配的数据
        kbs = query.all()
        kbs_length = len(kbs)

        # 检查偏移量是否有效
        if offset < 0 or offset >= kbs_length:
            raise IndexError("Offset is out of the valid range.")

        # 根据count参数返回数据子集的字典形式
        if count == -1:
            return [kb.to_dict() for kb in kbs[offset:]]
        return [kb.to_dict() for kb in kbs[offset : offset + count]]

    @classmethod
    def get_all_kb_by_tenant_ids(cls, db: Session, tenant_ids: list[str], user_id: str) -> list[dict]:
        """
        根据租户ID列表获取所有有权限的知识库

        Args:
            db: 数据库会话
            tenant_ids: 租户ID列表
            user_id: 用户ID

        Returns:
            list: 知识库字典列表
        """
        # will get all permitted kb, be cautious.
        fields = [
            cls.model.name,
            cls.model.avatar,
            cls.model.language,
            cls.model.permission,
            cls.model.doc_num,
            cls.model.token_num,
            cls.model.chunk_num,
            cls.model.status,
            cls.model.create_date,
            cls.model.update_date,
        ]
        # find team kb and owned kb
        query = db.query(*fields).filter(cls._visibility_and_status_filter(user_id, tenant_ids)).order_by(cls.model.create_time.asc())
        # maybe cause slow query by deep paginate, optimize later.
        offset, limit = 0, 50
        res = []
        while True:
            kb_batch = query.offset(offset).limit(limit).all()
            if not kb_batch:
                break
            # 将查询结果转换为字典
            for kb in kb_batch:
                res.append(
                    {
                        "name": kb.name,
                        "avatar": kb.avatar,
                        "language": kb.language,
                        "permission": kb.permission,
                        "doc_num": kb.doc_num,
                        "token_num": kb.token_num,
                        "chunk_num": kb.chunk_num,
                        "status": kb.status,
                        "create_date": kb.create_date,
                        "update_date": kb.update_date,
                    }
                )
            offset += limit
        return res

    @classmethod
    def get_kb_ids(cls, db: Session, tenant_id):
        fields = [cls.model.id]
        kbs = db.query(*fields).filter(cls.model.tenant_id == tenant_id)
        kb_ids = [kb.id for kb in kbs]
        return kb_ids

    @classmethod
    def get_kb_names(cls, db: Session, tenant_id):
        fields = [cls.model.name]
        kbs = db.query(*fields).filter(cls.model.tenant_id == tenant_id)
        kb_names = [kb.name for kb in kbs]
        return kb_names

    @classmethod
    def get_detail(cls, db: Session, kb_id):
        """
        Get detailed information about a dataset

        Args:
            db: Database session object
            kb_id: dataset ID

        Returns:
            Dictionary containing dataset details, or None if not found
        """
        # 定义查询的字段
        fields = [
            cls.model.id,
            cls.model.tenant_id,
            cls.model.embd_id,
            cls.model.avatar,
            cls.model.name,
            cls.model.language,
            cls.model.description,
            cls.model.permission,
            cls.model.doc_num,
            cls.model.token_num,
            cls.model.chunk_num,
            cls.model.parser_id,
            cls.model.pipeline_id,
            UserCanvas.title.label("pipeline_name"),
            UserCanvas.avatar.label("pipeline_avatar"),
            cls.model.parser_config,
            cls.model.pagerank,
            cls.model.graphrag_task_id,
            cls.model.graphrag_task_finish_at,
            cls.model.raptor_task_id,
            cls.model.raptor_task_finish_at,
            cls.model.mindmap_task_id,
            cls.model.mindmap_task_finish_at,
            cls.model.wiki_task_id,
            cls.model.wiki_task_finish_at,
            cls.model.skill_task_id,
            cls.model.skill_task_finish_at,
            cls.model.structure_graph_task_id,
            cls.model.structure_graph_task_finish_at,
            cls.model.structure_mindmap_task_id,
            cls.model.structure_mindmap_task_finish_at,
            cls.model.timeline_task_id,
            cls.model.timeline_task_finish_at,
            cls.model.session_graph_task_id,
            cls.model.session_graph_task_finish_at,
            cls.model.session_essence_task_id,
            cls.model.session_essence_task_finish_at,
            cls.model.structure_task_id,
            cls.model.structure_task_finish_at,
            cls.model.create_time,
            cls.model.update_time,
        ]

        # LEFT JOIN UserCanvas to get pipeline information
        query = db.query(*fields).outerjoin(UserCanvas, cls.model.pipeline_id == UserCanvas.id).filter(cls.model.id == kb_id, cls.model.status == StatusEnum.VALID.value).first()

        # 返回查询结果的字典形式
        if not query:
            return None

        # 使用 Row._mapping 转换为字典
        # 这会保留所有字段的键名，包括 .label() 定义的别名
        return dict(query._mapping)  # todo 用dict(query._mapping)替换原先手动访问所有字段方案，目前只在此处做了

    @staticmethod
    def _table_schemas(db: Session, configs: dict[str, dict[str, Any]], change: tuple[str, dict[str, dict[str, Any]]] | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
        """Return current schemas and any historical columns shadowed by this write."""
        current = {kb_id: TableColumns() for kb_id in configs}
        historical = {kb_id: TableColumns() for kb_id in configs}
        shadowed = {kb_id: TableColumns() for kb_id in configs}
        legacy = set()
        for kb_id, config in configs.items():
            historical[kb_id].add(config)
        state = DocumentMetadata.table_metadata_state
        owners = select(task_owners()).where(Task.doc_id == Document.id).correlate(Document).scalar_subquery()
        query = (
            select(Document.kb_id, Document.id, Document.status, Document.run, state["discovery"].label("discovery"), state["legacy_columns"].label("legacy_columns"), owners.label("task_ranges"))
            .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
            .outerjoin(DocumentMetadata, and_(DocumentMetadata.id == Document.id, DocumentMetadata.kb_id == Document.kb_id, DocumentMetadata.tenant_id == Knowledgebase.tenant_id))
            .where(Document.kb_id.in_(configs), Document.parser_id == "table")
            .order_by(Document.create_time, Document.id)
        )
        for row in db.execute(query):
            kb_id = row.kb_id
            discovery = row.discovery
            # Remove all previous contributions before restoring overlaps. Two
            # tracked files may independently hide the same pre-migration label.
            for snapshot in (discovery or {}).values():
                historical[kb_id].remove(snapshot)
            if row.legacy_columns:
                shadowed[kb_id].add(row.legacy_columns)
            if change is not None and row.id == change[0]:
                discovery = change[1]
            if discovery is None:
                # Persist disabled historical sources for re-enabling, but keep
                # them out of the live SQL prompt.
                if row.run == TaskStatus.DONE.value and (change is not None or row.status == StatusEnum.VALID.value):
                    legacy.add(kb_id)
                continue
            if row.status != StatusEnum.VALID.value:
                continue
            _, retained = active_ranges(row.task_ranges, discovery)
            for key, snapshot in discovery.items():
                if key in retained:
                    current[kb_id].add(snapshot)
        overlap = {}
        for kb_id in legacy:
            previous = historical[kb_id]
            previous.add(shadowed[kb_id].schema())
            if change is not None:
                incoming = TableColumns()
                for snapshot in change[1].values():
                    incoming.add(snapshot)
                overlap = previous.overlap(incoming)
            previous.add(current[kb_id].schema())
            current[kb_id] = previous
        return {kb_id: columns.schema() for kb_id, columns in current.items()}, overlap

    @classmethod
    def refresh_table_parser_fields(cls, db: Session, kb_id: str, doc_id: str, discovery: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Publish inside the caller's transaction, before replacing or deleting the old snapshot."""
        kb = db.scalar(select(cls.model).where(cls.model.id == kb_id).with_for_update().execution_options(populate_existing=True))
        if kb is None:
            raise LookupError("Table dataset disappeared.")
        config = kb.parser_config or {}
        # Publishers lock the dataset last. An ordinary read now sees prior commits
        # without taking any sibling document lock in reverse order.
        schemas, overlap = cls._table_schemas(db, {kb_id: config}, (doc_id, discovery))
        kb.parser_config = {**config, **schemas[kb_id]}
        return overlap

    @classmethod
    def update_table_parser_fields(cls, db: Session, kb_id: str, field_map: dict[str, str], column_names: list[str]) -> None:
        """Replace the table-owned discovery snapshot without retaining indexing-only fields."""
        kb = db.scalar(select(cls.model).where(cls.model.id == kb_id).with_for_update().execution_options(populate_existing=True))
        if kb is None:
            raise LookupError("Table dataset disappeared.")
        config = {**(kb.parser_config or {}), "field_map": field_map, "table_column_names": column_names}
        if not cls.update_by_id(db, kb_id, {"parser_config": config}):
            raise RuntimeError("Table column discovery could not be persisted.")

    @classmethod
    def update_parser_config(cls, db: Session, id, config):
        """
        更新知识库的解析配置。

        :param db: 数据库会话对象。
        :param id: 知识库ID。
        :param config: 新的解析配置。
        """
        # 根据ID获取知识库实例
        kb = cls.get_by_id(db, id)
        if not kb:
            raise LookupError(f"dataset({id}) not found.")

        # 递归更新解析配置
        def dfs_update(old, new):
            for k, v in new.items():
                if k not in old:
                    old[k] = v
                    continue
                if isinstance(v, dict):
                    assert isinstance(old[k], dict)
                    dfs_update(old[k], v)
                elif isinstance(v, list):
                    assert isinstance(old[k], list)
                    old[k] = list(set(old[k] + v))
                else:
                    old[k] = v

        dfs_update(kb.parser_config, config)
        # 更新知识库的解析配置
        cls.update_by_id(db, id, {"parser_config": kb.parser_config})

    @classmethod
    def delete_field_map(cls, db: Session, id: str):
        """
        删除知识库的字段映射配置。

        :param db: 数据库会话对象。
        :param id: 知识库ID。
        """
        # 根据ID获取知识库实例
        kb = cls.get_by_id(db, id)
        if not kb:
            raise LookupError(f"dataset({id}) not found.")

        # 从parser_config中删除field_map字段
        kb.parser_config.pop("field_map", None)
        # 更新知识库的解析配置
        cls.update_by_id(db, id, {"parser_config": kb.parser_config})

    @classmethod
    def get_field_map(cls, db: Session, ids: list[str]) -> dict[str, str]:
        """
        根据知识库ID列表获取字段映射配置。

        :param db: 数据库会话对象。
        :param ids: 知识库ID列表。
        :return: 字段映射配置的合并结果。
        """
        kbs = cls.get_by_ids(db, ids)
        tables = {kb.id: kb.parser_config for kb in kbs if kb.parser_config and ("table_column_names" in kb.parser_config or (kb.parser_id == "table" and "field_map" in kb.parser_config))}
        # A deleted or disabled document must disappear from the SQL prompt
        # immediately, even if no later upload refreshes the dataset cache.
        live = cls._table_schemas(db, tables)[0] if tables else {}
        fields: dict[str, str] = {}
        for kb in kbs:
            fields.update(live.get(kb.id, kb.parser_config or {}).get("field_map") or {})
        return fields

    @classmethod
    def get_by_name(cls, db: Session, kb_name, tenant_id):
        """
        根据知识库名称和租户ID获取知识库实例。

        :param db: 数据库会话对象。
        :param kb_name: 知识库名称。
        :param tenant_id: 租户ID。
        :return: 如果知识库存在，返回(True, dataset实例)；否则返回(False, None)。
        """
        # 根据名称、租户ID和状态查询知识库
        kb = db.query(cls.model).filter(cls.model.name == kb_name, cls.model.tenant_id == tenant_id, cls.model.status == StatusEnum.VALID.value).first()
        if kb:
            return True, kb
        return False, None

    @classmethod
    def get_all_ids(cls, db: Session):
        """
        获取所有知识库的ID列表。

        :param db: 数据库会话对象。
        :return: 所有知识库ID的列表。
        """
        ids = db.query(cls.model.id).all()
        return [id[0] for id in ids]

    @classmethod
    def create_with_name(cls, db: Session, *, name: str, tenant_id: str, parser_id: str | None = None, embd_id: str | None = None, parser_config: dict | None = None, **kwargs):
        """Create a dataset by name with the shared knowledge base defaults.

        RESTful endpoints and other service callers share this creation behavior.

        Args:
            db: Database session
            name: Dataset name
            tenant_id: Tenant ID
            parser_id: Parser ID (chunk method)
            embd_id: Embedding model ID (if None, uses tenant's default)
            parser_config: Parser configuration (must be provided by caller)
            **kwargs: Other fields (description, permission, etc.)

        Returns:
            tuple: (success, result)
                - success (bool): True if validation passed, False otherwise
                - result: payload dictionary if success, error response if failed
        """
        # Validate name (basic checks, MILVUS pattern check should be done by caller)
        if not isinstance(name, str):
            return False, get_data_error_result(retmsg="Dataset name must be string.")
        dataset_name = name.strip()
        if len(dataset_name) == 0:
            return False, get_data_error_result(retmsg="dataset name can't be empty")
        if len(dataset_name.encode("utf-8")) > DATASET_NAME_LIMIT:
            return False, get_data_error_result(retmsg=f"Dataset name length is {len(dataset_name)} which is larger than {DATASET_NAME_LIMIT}")

        # Verify tenant exists
        t = TenantService.get_by_id(db, tenant_id)
        if not t:
            return False, get_data_error_result(retmsg="Tenant not found.")

        # Build payload
        kb_id = get_uuid()
        payload = {"id": kb_id, "name": dataset_name, "tenant_id": tenant_id, "created_by": tenant_id, "parser_id": (parser_id or "naive"), **kwargs}

        # Handle embd_id: use tenant default if not provided
        if embd_id is None:
            payload["embd_id"] = t.embd_id
        else:
            payload["embd_id"] = embd_id

        # Parser config must be provided by caller to avoid circular import
        if parser_config is not None:
            payload["parser_config"] = parser_config
            payload["parser_config"]["llm_id"] = t.llm_id

        return True, payload

    @classmethod
    async def get_owner_filter(cls, db: AsyncSession, user_id: str) -> list[dict[str, Any]]:
        """Group by tenant ID even if two owners share a nickname or one profile is missing."""
        # The membership predicate already checks the actor and role. Apply the
        # active tenant condition from get_joined_tenants_by_user_id in SQL.
        active_tenants = select(Tenant.id).where(Tenant.status == StatusEnum.VALID.value)
        count = func.count(cls.model.id)
        statement = (
            select(cls.model.tenant_id.label("id"), func.coalesce(User.nickname, "").label("label"), count.label("count"))
            .outerjoin(User, User.id == cls.model.tenant_id)
            .where(cls._visibility_and_status_filter(user_id, active_tenants))
            .group_by(cls.model.tenant_id, User.nickname)
            .order_by(count.desc(), cls.model.tenant_id.asc())
        )
        return [dict(row) for row in (await db.execute(statement)).mappings()]

    @classmethod
    def can_list_all(cls, db: Session, joined_tenant_ids: Sequence[str], user_id: str, ids: Sequence[str]) -> bool:
        """Check every requested object independently of the display filters and page."""
        stmt = select(func.count(cls.model.id)).where(cls._visibility_and_status_filter(user_id, joined_tenant_ids), cls.model.id.in_(ids))
        return bool(ids) and db.scalar(stmt) == len(ids)

    @classmethod
    def get_list(
        cls,
        db: Session,
        joined_tenant_ids: Sequence[str],
        user_id: str,
        page_number: int,
        items_per_page: int,
        orderby: str,
        desc: bool,
        id: str | None,
        name: str | None,
        keywords: str | None = None,
        parser_id: str | None = None,
        owner_ids: Sequence[str] | None = None,
        ids: Sequence[str] | None = None,
    ) -> tuple[list[dict], int]:
        """
        # Get list of datasets with filtering and pagination
        # Args:
        #     joined_tenant_ids: List of tenant IDs
        #     user_id: Current user ID
        #     page_number: Page number for pagination
        #     items_per_page: Number of items per page
        #     orderby: Field to order by
        #     desc: Boolean indicating descending order
        #     id: Optional ID filter
        #     name: Optional name filter
        #     keywords: Optional fuzzy match on dataset name
        #     parser_id: Optional chunk method (parser_id) filter
        #     owner_ids: Limit the authorized rows to these tenants before pagination
        # Returns:
        #     Tuple of (List of datasets, Total count of datasets)
        """
        # 构建基础查询条件
        query = db.query(cls.model).filter(cls._visibility_and_status_filter(user_id, joined_tenant_ids))

        if owner_ids:
            query = query.filter(cls.model.tenant_id.in_(owner_ids))

        # 根据ID和名称进行进一步过滤（如果有提供）
        if ids is not None:
            query = query.filter(cls.model.id.in_(ids))
        if id:
            query = query.filter(cls.model.id == id)
        if name:
            query = query.filter(cls.model.name == name)
        if parser_id:
            query = query.filter(cls.model.parser_id == parser_id)
        if keywords:
            query = query.filter(func.lower(cls.model.name).ilike(f"%{keywords.lower()}%"))

        # 根据desc参数确定排序方式
        if desc:
            query = query.order_by(getattr(cls.model, orderby).desc(), cls.model.id.desc())
        else:
            query = query.order_by(getattr(cls.model, orderby).asc(), cls.model.id.asc())

        # 获取总数
        total = query.count()

        # 分页查询并返回结果的字典形式和总数
        kbs = query.offset((page_number - 1) * items_per_page).limit(items_per_page).all()
        return [kb.to_dict() for kb in kbs], total

    @classmethod
    def accessible(cls, db: Session, kb_id: str, user_id: str) -> bool:
        return db.scalar(select(cls.model.id).where(cls.model.id == kb_id, cls._visibility_and_status_filter(user_id)).limit(1)) is not None

    @classmethod
    async def accessible_async(cls, db: AsyncSession, kb_id: str, user_id: str) -> bool:
        return await db.scalar(select(cls.model.id).where(cls.model.id == kb_id, cls._visibility_and_status_filter(user_id)).limit(1)) is not None

    @classmethod
    def get_kb_by_id(cls, db: Session, kb_id: str, user_id: str) -> list[dict]:
        query = select(cls.model).where(cls.model.id == kb_id, cls._visibility_and_status_filter(user_id)).limit(1)
        return [kb.to_dict() for kb in db.scalars(query)]

    @classmethod
    def get_kb_by_name(cls, db: Session, kb_name: str, user_id: str) -> list[dict]:
        query = select(cls.model).where(cls.model.name == kb_name, cls._visibility_and_status_filter(user_id)).order_by(cls.model.id).limit(1)
        return [kb.to_dict() for kb in db.scalars(query)]

    @classmethod
    def accessible4deletion(cls, db: Session, kb_id, user_id):
        docs = db.query(cls.model.id).filter(cls.model.id == kb_id, cls.model.created_by == user_id).limit(1).all()

        if not docs:
            return False
        return True

    @classmethod
    def atomic_increase_doc_num_by_id(cls, db: Session, kb_id):
        current_ts = current_timestamp()
        current_date = datetime_format(datetime.now())
        data = {"update_time": current_ts, "update_date": current_date}
        # 在SQLAlchemy中，直接使用表达式来原子递增
        from sqlalchemy import update

        update_stmt = update(cls.model).where(cls.model.id == kb_id).values(doc_num=cls.model.doc_num + 1, **data)
        result = db.execute(update_stmt)
        db.commit()
        return result.rowcount > 0

    @classmethod
    def update_document_number_in_init(cls, db: Session, kb_id, doc_num):
        """
        Only use this function when init system

        注意：此方法使用纯 SQL 更新，不会触发 ORM 事件和时间戳更新。
        这是故意的设计，因为初始化时的文档计数同步不应该改变记录的 update_time。

        Args:
            db: 数据库会话对象
            kb_id: 知识库ID
            doc_num: 要设置的文档数量
        """
        try:
            # 直接使用 SQLAlchemy Core 的 update 语句
            # 不使用 get_by_id 加载对象，避免将对象放入 session 导致误触发 before_update 事件
            # 这样可以完全避免触发 ORM 事件和时间戳自动更新

            update_stmt = update(cls.model).where(cls.model.id == kb_id).values(doc_num=doc_num)

            result = db.execute(update_stmt)
            db.commit()

            # 检查是否实际更新了记录
            if result.rowcount == 0:
                # 知识库不存在或没有变化，这是正常情况
                pass

        except Exception as e:
            db.rollback()
            raise e

    @classmethod
    def decrease_document_num_in_delete(cls, db: Session, kb_id: str, doc_num_info: dict) -> int:
        """删除文档时减少知识库的统计数量（SQLAlchemy 2.0 Core 风格）"""
        try:
            # 获取知识库记录
            kb_row = cls.get_by_id(db, kb_id)
            if not kb_row:
                raise RuntimeError(f"kb_id {kb_id} does not exist")

            # 构造更新字典
            current_ts = current_timestamp()
            current_date = datetime_format(datetime.now())
            update_dict = {
                "doc_num": kb_row.doc_num - doc_num_info["doc_num"],
                "chunk_num": kb_row.chunk_num - doc_num_info["chunk_num"],
                "token_num": kb_row.token_num - doc_num_info["token_num"],
                "update_time": current_ts,
                "update_date": current_date,
            }

            # 执行更新
            stmt = update(cls.model).where(cls.model.id == kb_id).values(update_dict)
            result = db.execute(stmt)
            db.commit()
            return result.rowcount
        except Exception as e:
            db.rollback()
            raise e
