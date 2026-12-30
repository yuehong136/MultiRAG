import asyncio
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Generator, Iterator, Mapping
from contextlib import aclosing, suppress
from copy import deepcopy
from datetime import UTC, datetime
from functools import partial
from itertools import batched
from timeit import default_timer as timer
from typing import Any, Literal, overload
from uuid import UUID

from langfuse import Langfuse, LangfuseGeneration
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db import UserTenantRole
from api.db.db_models import CompilationRow, Dialog, Document, Knowledgebase, Tenant, UserTenant
from api.db.joint_services.tenant_model_service import detached_bundle, get_model_config_by_id, get_model_config_by_type_and_name, get_tenant_default_model_by_type, resolve_model_type
from api.db.services.common_service import CommonService
from api.db.services.dataset_structure_service import DOMAIN as STRUCTURE_DOMAIN
from api.db.services.dataset_structure_service import research_graphs
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.langfuse_service import TenantLangfuseService
from api.db.services.llm_service import LLMBundle, bundle_trace_scope, llm_bundle_scope
from api.db.services.tenant_llm_service import start_langfuse_observation
from api.identity.run_context import RunContext
from api.utils.dataset_search import normalize_search_mode, saved_search_mode, validate_search_config
from api.utils.reference_metadata import enrich_reference_metadata, enrich_reference_metadata_async, reference_dataset_id, resolve_reference_metadata_preferences
from api.utils.search_generation import search_generation
from common import settings
from common.constants import LLMType, ParserType, StatusEnum
from common.doc_store.retrieval_sql import scoped_select, source_select
from common.metadata_utils import apply_meta_data_filter
from common.string_utils import remove_redundant_spaces
from common.text_utils import normalize_arabic_digits
from common.time_utils import current_timestamp, datetime_format
from common.token_utils import num_tokens_from_string, truncate
from core.advanced_rag import RAGTools
from core.advanced_rag.knowlege_compile.mind_map_extractor import MindMapExtractor
from core.advanced_rag.knowlege_compile.wiki import WIKI_PAGE_COMPILE_KWD
from core.app.tag import label_question
from core.nlp.search import index_name
from core.prompts.generator import ASK_SUMMARY, PROMPT_JINJA_ENV, chunks_format, citation_prompt, cross_languages, full_question, kb_prompt, keyword_extraction, message_fit_in
from core.utils.answer_speech import SpeechText, Voice, clean_tts_text, read_aloud
from core.utils.tavily_conn import Tavily
from core.utils.tts_cache import TTSModel, synthesize_with_cache


async def _hydrate_chunk_vectors(retriever: Any, chunks: list[dict[str, Any]], kbs: list[Any]) -> None:
    """Load only selected citation vectors using server-authorized KB bindings.

    Operational errors remain failures; zero placeholders are a retrieval shape,
    not a successful replacement for an unavailable embedding read.
    """
    if settings.DOC_ENGINE.lower() not in {"elasticsearch", "opensearch"} or not chunks:
        return
    dim = next((len(chunk["vector"]) for chunk in chunks if isinstance(chunk.get("vector"), list) and chunk["vector"]), 0)
    if not dim:
        return
    for kb in kbs:
        candidates = [chunk for chunk in chunks if chunk.get("kb_id") == kb.id and chunk.get("chunk_id") and chunk.get("doc_id") and not any(chunk.get("vector") or [])]
        if not candidates:
            continue
        vectors = await retriever.fetch_chunk_vectors(
            [chunk.get("_citation_vector_chunk_id", chunk["chunk_id"]) for chunk in candidates], kb.tenant_id, [kb.id], dim, kb_names=[kb.name], doc_ids=list({chunk["doc_id"] for chunk in candidates})
        )
        for chunk in candidates:
            identifier = chunk.get("_citation_vector_chunk_id", chunk["chunk_id"])
            if identifier not in vectors:
                raise LookupError("A citation chunk is no longer available")
            chunk["vector"] = vectors[identifier]


def _normalize_internet_flag(value: object) -> bool | None:
    """Normalize supported request values without treating unknown input as enabled."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off", ""}:
            return False
    return None


def _web_search_key(prompt_config: Mapping[str, object]) -> str:
    key = prompt_config.get("tavily_api_key")
    return key.strip() if isinstance(key, str) else ""


def _should_use_web_search(prompt_config: Mapping[str, object], internet: object = None) -> bool:
    """Require both configured Tavily access and an explicit request opt-in."""
    if not _web_search_key(prompt_config):
        return False
    return _normalize_internet_flag(internet) is True


def _resolve_model_config(
    db: Session,
    tenant_id: str,
    tenant_model_id: str | None,
    model_type: str | LLMType,
    model_name: str,
) -> dict:
    model_type_value = model_type.value if isinstance(model_type, LLMType) else model_type
    if tenant_model_id:
        return get_model_config_by_id(db, tenant_model_id, tenant_id=tenant_id, model_type=model_type_value)
    return get_model_config_by_type_and_name(db, tenant_id, model_type_value, model_name)


def _chat_capability(model_types: list[str]) -> str:
    for capability in ("chat", "image2text"):
        if capability in model_types:
            return capability
    raise LookupError("A chat or vision model is required")


def _resolve_dialog_primary_model_config(db: Session, dialog: Any) -> dict[str, Any]:
    reference = str(dialog.tenant_llm_id) if dialog.tenant_llm_id else dialog.llm_id
    if not reference:
        return get_tenant_default_model_by_type(db, dialog.tenant_id, LLMType.CHAT)
    model_types = resolve_model_type(db, dialog.tenant_id, reference)
    llm_type = _chat_capability(model_types)
    model_type = LLMType.IMAGE2TEXT.value if llm_type == "image2text" else LLMType.CHAT.value
    return _resolve_model_config(db, dialog.tenant_id, dialog.tenant_llm_id, model_type, reference)


def sync_async_generator(async_gen: AsyncGenerator[Any, None]) -> Generator[Any, None, None]:
    """将异步生成器转换为同步生成器"""
    loop = asyncio.new_event_loop()
    try:
        while True:
            try:
                yield loop.run_until_complete(async_gen.__anext__())
            except StopAsyncIteration:
                break
    finally:
        loop.run_until_complete(async_gen.aclose())
        loop.close()


def _research_depth(configured: object, requested: object) -> int:
    """An explicit level overrides the chat. Legacy switches only opt in."""
    if type(requested) is int and 0 <= requested <= 4:
        return requested
    if type(configured) is int and 1 <= configured <= 4:
        return configured
    return 3 if requested is True or configured is True else 0


def _research_sources(db: Session, dialog: Any, depth: int) -> dict[str, tuple[str, list[dict[str, Any]]]]:
    """Snapshot authorized dataset bindings before any model work or parallel search."""
    if not dialog.kb_ids:
        return {}
    bindings: dict[str, tuple[str, list[dict[str, Any]]]] = {
        kb_id: (tenant_id, [])
        for kb_id, tenant_id in db.execute(
            select(Knowledgebase.id, Knowledgebase.tenant_id).where(Knowledgebase.id.in_(dialog.kb_ids), KnowledgebaseService._visibility_and_status_filter(dialog.tenant_id))
        )
    }
    if set(bindings) != set(dialog.kb_ids):
        raise PermissionError("Chat dataset unavailable")
    if not depth:
        return bindings
    # Only committed publications may guide the research tools. The worker's
    # staging index is never a source. Raw rows do not enter an LLM prompt.
    live = select(Document.id).where(Document.kb_id == CompilationRow.kb_id, Document.status == "1")
    products = (CompilationRow.domain == "structure") & CompilationRow.doc_id.in_(live)
    if depth < 3:
        # Direct search cannot dispatch navigation or graph tools. It only
        # uses these published products to recover original source chunks.
        products &= CompilationRow.kind.in_(("hypergraph", "knowledge_graph", "mind_map", "timeline", "tree", "page_index", "artifact_page", "essence"))
    else:
        products |= (CompilationRow.domain == "structure") & (CompilationRow.kind == "dataset_nav") & (CompilationRow.doc_id == CompilationRow.kb_id)
        products |= (CompilationRow.domain == "raptor") & (CompilationRow.kind == "raptor_graph") & CompilationRow.doc_id.in_(live)
        products |= (CompilationRow.domain == STRUCTURE_DOMAIN) & (CompilationRow.kind == "knowledge_graph") & (CompilationRow.doc_id == CompilationRow.kb_id)
    rows = db.execute(
        select(CompilationRow.kb_id, CompilationRow.doc_id, CompilationRow.kind, CompilationRow.payload, CompilationRow.id, CompilationRow.domain)
        .where(
            tuple_(CompilationRow.kb_id, CompilationRow.tenant_id).in_([(key, value[0]) for key, value in bindings.items()]),
            ((CompilationRow.domain == "wiki") & (CompilationRow.kind == WIKI_PAGE_COMPILE_KWD)) | products,
        )
        .order_by(CompilationRow.kb_id, CompilationRow.kind, CompilationRow.id)
        .limit(2048)
    )
    aggregates: dict[str, list[dict[str, Any]]] = {}
    # Cluster manifests are keyed by dataset rather than by a document.
    # Require all their members to be live in that same dataset. The source
    # retrieval checks document status and membership again after routing.
    clusters: list[tuple[str, list[str], dict[str, Any]]] = []
    for kb, doc, kind, payload, row_id, domain in rows.tuples():
        if payload.get("id") != row_id or payload.get("tenant_id", bindings[kb][0]) != bindings[kb][0] or payload.get("kb_id", kb) != kb:
            raise PermissionError("Invalid compiled row scope")
        if domain == STRUCTURE_DOMAIN:
            aggregates.setdefault(kb, []).append(payload)
            continue
        if payload.get("compile_kwd") != kind or (kind != WIKI_PAGE_COMPILE_KWD and payload.get("doc_id") != doc):
            raise PermissionError("Invalid compiled document scope")
        if kind == "dataset_nav":
            if doc == kb:
                members = payload.get("doc_ids_kwd")
                if isinstance(members, str):
                    members = [members]
                if isinstance(members, list) and members and all(isinstance(value, str) and value for value in members):
                    clusters.append((kb, members, payload))
                continue
        bindings[kb][1].append(payload)
    for kb, records in aggregates.items():
        bindings[kb][1].extend(research_graphs(db, db.get_one(Knowledgebase, kb), records))
    required = {(kb, doc) for kb, members, _ in clusters for doc in members}
    live_docs: set[tuple[str, str]] = set()
    for batch in batched(required, 1024):
        stmt = select(Document.kb_id, Document.id).where(tuple_(Document.kb_id, Document.id).in_(batch), Document.status == "1")
        live_docs.update((kb, doc) for kb, doc in db.execute(stmt))
    for kb, members, payload in clusters:
        if all((kb, doc) in live_docs for doc in members):
            bindings[kb][1].append(payload)
    return bindings


def _document_scope(options: dict[str, Any], last_message: dict[str, Any]) -> list[str] | None:
    """Use the intersection when both the caller and the current turn select documents."""
    selection: list[str] | None = None
    for source in (options, last_message):
        if "doc_ids" not in source:
            continue
        raw = source["doc_ids"]
        if isinstance(raw, str):
            raw = raw.split(",")
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise ValueError("Invalid document selection")
        values = dict.fromkeys(item for item in raw if item)
        selection = list(values) if selection is None else [doc for doc in selection if doc in values]
    return selection


def _research_tools(
    dialog: Any,
    messages: list[dict[str, Any]],
    chat_mdl: Any,
    retriever: Any,
    kbs: list[Any],
    embd_mdl: Any,
    rerank_mdl: Any,
    field_map: dict[str, str],
    filter_exp: str,
    attachments: list[str] | None,
    rank_feature: dict[str, Any] | None,
    sources: dict[str, tuple[str, list[dict[str, Any]]]],
    use_web_search: bool,
) -> RAGTools:
    ids = [kb.id for kb in kbs]
    names = [kb.name for kb in kbs]
    tenants = [kb.tenant_id for kb in kbs]
    if set(ids) != set(sources) or any(sources[kb.id][0] != kb.tenant_id for kb in kbs):
        raise PermissionError("Chat dataset binding changed")
    lookup = (
        partial(
            retriever.retrieval,
            filter_exp=filter_exp,
            embd_mdl=embd_mdl,
            tenant_id=tenants,
            kb_names=names,
            kb_ids=ids,
            page=1,
            page_size=dialog.top_n,
            similarity_threshold=dialog.similarity_threshold,
            vector_similarity_weight=dialog.vector_similarity_weight,
            doc_ids=attachments,
            search_mode=_retrieval_search_mode(dialog) if embd_mdl is not None else {"sparse": {}},
            top=_retrieval_top_k(dialog),
            aggs=True,
            rerank_mdl=rerank_mdl,
            rank_feature=rank_feature,
        )
        if kbs
        else None
    )
    tables = [kb for kb in kbs if (getattr(kb, "parser_config", None) or {}).get("field_map")]

    async def research_sql(question: str, *, doc_ids: list[str] | None) -> dict[str, Any] | None:
        return await use_sql(
            question,
            field_map=field_map,
            tenant_id=[kb.tenant_id for kb in tables],
            kb_names=[kb.name for kb in tables],
            chat_mdl=reasoner.chat_mdl,
            kb_ids=[kb.id for kb in tables],
            doc_ids=doc_ids,
            research=True,
        )

    sql = research_sql if field_map and tables and not filter_exp else None
    reasoner = RAGTools(
        chat_mdl, dialog.prompt_config, lookup, reader_id=dialog.tenant_id, internet_enabled=use_web_search, messages=messages, sql=sql, compilation={key: value[1] for key, value in sources.items()}
    )
    return reasoner


def _research_knowledge(kbinfos: dict[str, Any], max_tokens: int) -> list[str]:
    """Only the source prefix shown to the model may be cited or returned."""
    budget = int(max_tokens * 0.65)
    visible: list[str] = []
    for excerpt in kb_prompt(kbinfos, max_tokens):
        size = num_tokens_from_string(excerpt)
        if size > budget:
            if not visible:
                clipped = truncate(excerpt, budget)
                if clipped.partition("└── Content:")[2].strip():
                    visible.append(clipped)
            break
        visible.append(excerpt)
        budget -= size
    del kbinfos["chunks"][len(visible) :]
    presented = {chunk["doc_id"] for chunk in kbinfos["chunks"]}
    kbinfos["doc_aggs"] = [row for row in kbinfos["doc_aggs"] if row["doc_id"] in presented]
    return visible


async def _deep_research_events(
    reasoner: RAGTools,
    kbinfos: dict[str, Any],
    question: str,
    *,
    depth: int = 3,
) -> AsyncGenerator[str, None]:
    """Bridge request-local progress, including failure before the first callback."""
    queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def callback(message: str) -> None:
        queue.put_nowait(message + "<br/>")

    async def drive() -> None:
        try:
            await reasoner.research(kbinfos, question, question, depth=depth, callback=callback)
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(drive())
    try:
        while (event := await queue.get()) is not None:
            yield event
        await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


def valid_chat_top_k(value: object) -> bool:
    return type(value) is int and 1 <= value <= 2048


def _retrieval_top_k(dialog: Any) -> int:
    # Older forms accepted up to 10000. Retain those settings but keep the
    # previous production retrieval budget until the user selects a valid value.
    value = getattr(dialog, "top_k", None)
    return value if valid_chat_top_k(value) else 1024


def _retrieval_search_mode(dialog: Any) -> dict[str, Any] | None:
    """Chats saved through the REST API before it normalized writes hold the
    documented ``{"type": ...}`` shape; retrieval only accepts the keyed form."""
    return normalize_search_mode(dialog.search_mode)


def _deep_research_event_payload(message: str) -> dict[str, Any]:
    """Convert a RAGTools callback message to the chat stream contract."""
    if message.startswith("<START_DEEP_RESEARCH>"):
        return {"answer": "<retrieving>", "reference": {}, "audio_binary": None, "final": False}
    if message.startswith("<END_DEEP_RESEARCH>"):
        return {"answer": "</retrieving>", "reference": {}, "audio_binary": None, "final": False}
    return {"answer": message, "reference": {}, "audio_binary": None, "final": False}


class DialogService(CommonService):
    model = Dialog

    @classmethod
    def get_visible_by_id(cls, db: Session, user_id: str, chat_id: str) -> Dialog | None:
        """Resolve the active owner or team scope in the same query as the requested chat."""
        valid = StatusEnum.VALID.value
        member = select(UserTenant.id).where(
            UserTenant.tenant_id == Dialog.tenant_id,
            UserTenant.user_id == user_id,
            UserTenant.status == valid,
            UserTenant.role.in_([UserTenantRole.OWNER.value, UserTenantRole.ADMIN.value, UserTenantRole.NORMAL.value]),
        )
        return db.scalar(
            select(Dialog).join(Tenant, Tenant.id == Dialog.tenant_id).where(Dialog.id == chat_id, Dialog.status == valid, Tenant.status == valid, (Dialog.tenant_id == user_id) | member.exists())
        )

    @classmethod
    def name_conflicts(cls, db: Session, tenant_id: str, name: str, *, exclude_id: str | None = None) -> bool:
        """Serialize creates and renames under the same tenant until request commit."""
        valid = StatusEnum.VALID.value
        db.execute(select(Tenant.id).where(Tenant.id == tenant_id, Tenant.status == valid).with_for_update()).scalar_one()
        query = select(Dialog.id).where(Dialog.tenant_id == tenant_id, Dialog.status == valid, func.lower(Dialog.name) == func.lower(name))
        if exclude_id is not None:
            query = query.where(Dialog.id != exclude_id)
        return db.scalar(query.limit(1).with_for_update()) is not None

    @classmethod
    def save(cls, db: Session, **kwargs):
        """Save a new record to database.

        This method creates a new record in the database with the provided field values,
        forcing an insert operation rather than an update.

        Args:
            db (Session): Database session.
            **kwargs: Record field values as keyword arguments.

        Returns:
            Model instance: The created record object.
        """
        # # 添加创建时间字段
        # kwargs["create_time"] = current_timestamp()
        # kwargs["create_date"] = datetime_format(datetime.now())
        # kwargs["update_time"] = current_timestamp()
        # kwargs["update_date"] = datetime_format(datetime.now())

        # 创建新的实例
        sample_obj = cls.model(**kwargs)

        # 添加到数据库会话并提交
        db.add(sample_obj)
        db.commit()
        db.refresh(sample_obj)

        return sample_obj

    @classmethod
    def update_many_by_id(cls, db: Session, data_list):
        """Update multiple records by their IDs.

        This method updates multiple records in the database, identified by their IDs.
        It automatically updates the update_time and update_date fields for each record.

        Args:
            db (Session): Database session.
            data_list (list): List of dictionaries containing record data to update.
                             Each dictionary must include an 'id' field.
        """
        try:
            for data in data_list:
                if "id" not in data:
                    raise ValueError("Each data item must include an 'id' field")

                # 自动添加更新时间字段
                current_ts = current_timestamp()
                current_date = datetime_format(datetime.now())
                data["update_time"] = current_ts
                data["update_date"] = current_date

                # 获取要更新的记录ID
                record_id = data.pop("id")

                # 执行更新
                db.query(cls.model).filter(cls.model.id == record_id).update(data, synchronize_session=False)

            # 提交所有更改
            db.commit()

        except Exception as e:
            # 如果出现错误，回滚事务
            db.rollback()
            raise e

    @classmethod
    def get_list(cls, db: Session, tenant_id, page_number, items_per_page, orderby, is_desc, id, name):

        query = db.query(cls.model)

        if id:
            query = query.filter(cls.model.id == id)
        if name:
            query = query.filter(cls.model.name == name)

        query = query.filter((cls.model.tenant_id == tenant_id) & (cls.model.status == StatusEnum.VALID.value))

        # 根据 desc 参数确定排序方式
        order_col = getattr(cls.model, orderby)
        query = query.order_by(order_col.desc() if is_desc else order_col.asc())

        # Apply pagination
        query = query.offset((page_number - 1) * items_per_page).limit(items_per_page)

        # Fetch results and convert to dictionary format
        results = query.all()
        return [item.__dict__ for item in results]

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
        keywords: str | None = None,
        id: str | None = None,
        name: str | None = None,
        *,
        owner_ids_only: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        """
        获取对话列表（支持分页、搜索、排序）

        直接查询 update_date/create_date（DateTime 类型），与 ragflow 保持一致。
        SQLAlchemy 会自动将 DateTime 对象序列化为 ISO 格式字符串。
        """
        from api.db.db_models import User

        # 查询字段列表 - 使用 update_date/create_date 而不是 update_time/create_time
        fields = [
            cls.model.id,  # 0
            cls.model.tenant_id,  # 1
            cls.model.name,  # 2
            cls.model.description,  # 3
            cls.model.language,  # 4
            cls.model.llm_id,  # 5
            cls.model.llm_setting,  # 6
            cls.model.prompt_type,  # 7
            cls.model.prompt_config,  # 8
            cls.model.similarity_threshold,  # 9
            cls.model.vector_similarity_weight,  # 10
            cls.model.top_n,  # 11
            cls.model.top_k,  # 12
            cls.model.do_refer,  # 13
            cls.model.rerank_id,  # 14
            cls.model.kb_ids,  # 15
            cls.model.icon,  # 16
            cls.model.status,  # 17
            User.nickname,  # 18
            User.avatar.label("tenant_avatar"),  # 19
            cls.model.update_date,  # 20 - DateTime 类型
            cls.model.create_date,  # 21 - DateTime 类型
            cls.model.update_time,  # 22 - 毫秒时间戳（可选）
            cls.model.create_time,  # 23 - 毫秒时间戳（可选）
        ]

        # 构建查询表达式
        tenant_scope = cls.model.tenant_id.in_(joined_tenant_ids)
        if not owner_ids_only:
            tenant_scope = tenant_scope | (cls.model.tenant_id == user_id)
        query = db.query(*fields).outerjoin(User, (cls.model.tenant_id == User.id) & (User.status == StatusEnum.VALID.value)).filter(tenant_scope & (cls.model.status == StatusEnum.VALID.value))

        if id:
            query = query.filter(cls.model.id == id)

        if name:
            query = query.filter(cls.model.name == name)

        if keywords:
            query = query.filter(func.lower(cls.model.name).ilike(f"%{keywords.lower()}%"))

        # 根据 desc 参数确定排序方式
        if desc:
            query = query.order_by(getattr(cls.model, orderby).desc(), cls.model.id.desc())
        else:
            query = query.order_by(getattr(cls.model, orderby).asc(), cls.model.id.asc())

        # 获取总记录数
        total = query.count()

        # 条件分页
        if page_number and items_per_page:
            dialogs = query.offset((page_number - 1) * items_per_page).limit(items_per_page).all()
        else:
            dialogs = query.all()

        # 转换结果为字典 - 字段名与索引一一对应
        result = []
        for dlg in dialogs:
            dlg_dict = {
                "id": dlg[0],
                "tenant_id": dlg[1],
                "name": dlg[2],
                "description": dlg[3],
                "language": dlg[4],
                "llm_id": dlg[5],
                "llm_setting": dlg[6],
                "prompt_type": dlg[7],
                "prompt_config": dlg[8],
                "similarity_threshold": dlg[9],
                "vector_similarity_weight": dlg[10],
                "top_n": dlg[11],
                "top_k": dlg[12],
                "do_refer": dlg[13],
                "rerank_id": dlg[14],
                "kb_ids": dlg[15],
                "icon": dlg[16],
                "status": dlg[17],
                "nickname": (dlg[18] or "").strip() or dlg[1],
                "tenant_avatar": dlg[19],
                # DateTime 对象直接转为 ISO 格式字符串（与 ragflow 一致）
                "update_date": dlg[20].isoformat() if dlg[20] else None,
                "create_date": dlg[21].isoformat() if dlg[21] else None,
                "update_time": dlg[22],
                "create_time": dlg[23],
            }
            result.append(dlg_dict)

        return result, total

    @classmethod
    def get_all_dialogs_by_tenant_id(cls, db: Session, tenant_id: str) -> list[dict]:
        """根据tenant_id批量查询所有对话ID，使用分页避免内存溢出"""
        stmt = select(cls.model.id).where(cls.model.tenant_id == tenant_id).order_by(cls.model.create_time.asc())

        offset, limit = 0, 100
        res = []

        while True:
            try:
                d_batch = db.execute(stmt.offset(offset).limit(limit)).scalars().all()

                if not d_batch:
                    break

                res.extend([{"id": dialog_id} for dialog_id in d_batch])
                offset += limit
            except Exception:
                logging.exception("Failed to get dialog IDs for tenant_id=%s at offset %d", tenant_id, offset)
                break

        return res


def chat_solo(
    db: Session, dialog: Any, messages: list[dict[str, Any]], stream: bool = True, *, session_id: str | None = None, trace_user_id: str | None = None
) -> Generator[dict[str, Any], None, None]:
    llm_model_config = _resolve_dialog_primary_model_config(db, dialog)
    llm_type = _chat_capability([llm_model_config["mdl_type"]])
    attachments = ""
    image_attachments = []
    image_files = []
    if "files" in messages[-1]:
        if llm_type == "chat":
            text_attachments, image_attachments = split_file_attachments(messages[-1]["files"])
        else:
            text_attachments, image_files = split_file_attachments(messages[-1]["files"], raw=True)
        attachments = "\n\n".join(text_attachments)

    factory = llm_model_config.get("llm_factory", "") if llm_model_config else ""

    chat_mdl = LLMBundle(db, dialog.tenant_id, llm_model_config, langfuse_session_id=session_id, langfuse_user_id=trace_user_id)

    prompt_config = dialog.prompt_config
    system_prompt = prompt_config.get("system", "").replace("{date}", datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"))
    tts_mdl = None
    if prompt_config.get("tts"):
        tts_model_config = get_tenant_default_model_by_type(db, dialog.tenant_id, LLMType.TTS)
        tts_mdl = LLMBundle(db, dialog.tenant_id, tts_model_config, trace_context=chat_mdl.trace_context, langfuse_session_id=session_id, langfuse_user_id=trace_user_id)
    msg = [{"role": m["role"], "content": re.sub(r"##\d+\$\$", "", m["content"])} for m in messages if m["role"] != "system"]
    if attachments and msg:
        msg[-1]["content"] += attachments
    if llm_type == "chat" and image_attachments:
        convert_last_user_msg_to_multimodal(msg, image_attachments, factory)
    vision_args = {"images": image_files} if llm_type == "image2text" else {}
    if stream:
        last_ans = ""
        delta_ans = ""
        for ans in chat_mdl.chat_streamly(system_prompt, msg, dialog.llm_setting, **vision_args):
            answer = ans
            delta_ans = ans[len(last_ans) :]
            if num_tokens_from_string(delta_ans) < 16:
                continue
            last_ans = answer
            yield {"answer": answer, "reference": {}, "audio_binary": tts(tts_mdl, delta_ans), "prompt": "", "created_at": time.time()}
            delta_ans = ""
        if delta_ans:
            yield {"answer": answer, "reference": {}, "audio_binary": tts(tts_mdl, delta_ans), "prompt": "", "created_at": time.time()}
    else:
        answer = chat_mdl.chat(system_prompt, msg, dialog.llm_setting, **vision_args)
        user_content = msg[-1].get("content", "[content not available]")
        logging.debug(f"User: {user_content}|Assistant: {answer}")
        yield {"answer": answer, "reference": {}, "audio_binary": tts(tts_mdl, answer), "prompt": "", "created_at": time.time()}


async def async_chat_solo(
    db: Session, dialog: Any, messages: list[dict[str, Any]], stream: bool = True, *, session_id: str | None = None, trace_user_id: str | None = None
) -> AsyncGenerator[dict[str, Any], None]:
    """异步版本的 chat_solo"""
    llm_model_config = _resolve_dialog_primary_model_config(db, dialog)
    llm_type = _chat_capability([llm_model_config["mdl_type"]])
    attachments = ""
    image_attachments = []
    image_files = []
    if "files" in messages[-1]:
        if llm_type == "chat":
            text_attachments, image_attachments = split_file_attachments(messages[-1]["files"])
        else:
            text_attachments, image_files = split_file_attachments(messages[-1]["files"], raw=True)
        attachments = "\n\n".join(text_attachments)

    factory = llm_model_config.get("llm_factory", "") if llm_model_config else ""

    chat_mdl = LLMBundle(db, dialog.tenant_id, llm_model_config, langfuse_session_id=session_id, langfuse_user_id=trace_user_id)

    prompt_config = dialog.prompt_config
    system_prompt = prompt_config.get("system", "").replace("{date}", datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S"))
    tts_mdl = None
    if prompt_config.get("tts"):
        tts_model_config = get_tenant_default_model_by_type(db, dialog.tenant_id, LLMType.TTS)
        tts_mdl = LLMBundle(db, dialog.tenant_id, tts_model_config, trace_context=chat_mdl.trace_context, langfuse_session_id=session_id, langfuse_user_id=trace_user_id)
        tts_mdl.db = None  # 合成在工作线程里进行，不得带着请求的 session
    msg = [{"role": m["role"], "content": re.sub(r"##\d+\$\$", "", m["content"])} for m in messages if m["role"] != "system"]
    if attachments and msg:
        msg[-1]["content"] += attachments
    if llm_type == "chat" and image_attachments:
        convert_last_user_msg_to_multimodal(msg, image_attachments, factory)
    if stream:
        if llm_type == "chat":
            stream_iter = chat_mdl.async_chat_streamly_delta(system_prompt, msg, dialog.llm_setting)
        else:
            stream_iter = chat_mdl.async_chat_streamly_delta(system_prompt, msg, dialog.llm_setting, images=image_files)
        speech = SpeechText(tts_mdl)
        async with Voice(tts_mdl) as voice:
            async for kind, value, state in _stream_with_think_delta(stream_iter):
                if kind == "marker":
                    speech.take_in(value)
                    flags = {"start_to_think": True} if value == "<think>" else {"end_to_think": True}
                    yield {"answer": "", "reference": {}, "audio_binary": None, "prompt": "", "created_at": time.time(), "final": False, **flags}
                    continue
                yield {"answer": value, "reference": {}, "audio_binary": None, "prompt": "", "created_at": time.time(), "final": False}
                voice.read(speech.due(value))
                for sound in voice.ready():
                    yield {"answer": "", "reference": {}, "audio_binary": sound, "prompt": "", "created_at": time.time(), "final": False}
            voice.read(speech.rest())
            async for sound in voice.rest():
                yield {"answer": "", "reference": {}, "audio_binary": sound, "prompt": "", "created_at": time.time(), "final": False}
    else:
        if llm_type == "chat":
            answer = await chat_mdl.async_chat(system_prompt, msg, dialog.llm_setting)
        else:
            answer = await chat_mdl.async_chat(system_prompt, msg, dialog.llm_setting, images=image_files)
        user_content = msg[-1].get("content", "[content not available]")
        logging.debug(f"User: {user_content}|Assistant: {answer}")
        yield {"answer": answer, "reference": {}, "audio_binary": await read_aloud(tts_mdl, answer), "prompt": "", "created_at": time.time()}


def _dataset_embedding(db: Session, kbs: list[Any], *, detached: bool = False) -> Any:
    """Use only the authorized dataset owner's binding. An empty binding is lexical."""
    if not kbs:
        return None
    kb = kbs[0]
    if not (kb.tenant_embd_id or kb.embd_id):
        return None
    config = _resolve_model_config(db, kb.tenant_id, kb.tenant_embd_id, LLMType.EMBEDDING.value, kb.embd_id)
    return detached_bundle(db, kb.tenant_id, config) if detached else LLMBundle(db, kb.tenant_id, config)


def get_models(db: Session, dialog: Any) -> tuple[list[Any], Any, Any, Any, Any]:
    rerank_mdl, tts_mdl = None, None
    kbs = KnowledgebaseService.get_by_ids(db, dialog.kb_ids)
    KnowledgebaseService.ensure_same_embedding_model(kbs, db=db)

    embd_mdl = _dataset_embedding(db, kbs)
    chat_model_config = _resolve_dialog_primary_model_config(db, dialog)
    chat_mdl = LLMBundle(db, dialog.tenant_id, chat_model_config)

    if dialog.rerank_id:
        rerank_model_config = _resolve_model_config(
            db,
            dialog.tenant_id,
            dialog.tenant_rerank_id,
            LLMType.RERANK.value,
            dialog.rerank_id,
        )
        rerank_mdl = LLMBundle(db, dialog.tenant_id, rerank_model_config)

    if dialog.prompt_config.get("tts"):
        tts_model_config = get_tenant_default_model_by_type(db, dialog.tenant_id, LLMType.TTS)
        tts_mdl = LLMBundle(db, dialog.tenant_id, tts_model_config)
    return kbs, embd_mdl, rerank_mdl, chat_mdl, tts_mdl


def get_detached_models(db: Session, dialog: Dialog) -> tuple[list[Any], LLMBundle | None, LLMBundle | None, LLMBundle, LLMBundle | None]:
    """Strip each facade before returning from AsyncSession.run_sync."""
    result = get_models(db, dialog)
    for bundle in result[1:]:
        if bundle is not None:
            bundle.db = None
    return result


@overload
def split_file_attachments(files: list[dict[str, Any]] | None, raw: Literal[False] = False) -> tuple[list[str], list[str]]: ...


@overload
def split_file_attachments(files: list[dict[str, Any]] | None, raw: Literal[True]) -> tuple[list[str], list[bytes]]: ...


def split_file_attachments(files: list[dict[str, Any]] | None, raw: bool = False) -> tuple[list[str], list[str] | list[bytes]]:
    if not files:
        return [], []

    text_attachments = []
    if raw:
        raw_files = FileService.get_files(files, raw=True)
        if not isinstance(raw_files, tuple):
            raise TypeError("Raw attachment data unavailable")
        file_contents, image_files = raw_files
        for content in file_contents:
            if not isinstance(content, str):
                content = str(content)
            text_attachments.append(content)
        return text_attachments, image_files

    image_attachments = []
    for content in FileService.get_files(files, raw=False):
        if not isinstance(content, str):
            content = str(content)
        if content.strip().startswith("data:"):
            image_attachments.append(content.strip())
            continue
        text_attachments.append(content)
    return text_attachments, image_attachments


def convert_last_user_msg_to_multimodal(msg: list[dict], image_data_uris: list[str], factory: str) -> None:
    """把最后一条 user 消息改写成 OpenAI 多模态格式（content 数组 + image_url）。

    统一产出 OpenAI 形态，不按厂商预转成 Anthropic / Gemini 的原生 block：
    这两家的 chat 通道都走 LiteLLM，而 LiteLLM 只接受 OpenAI 格式并会严格校验
    （原生 block 直接 "Invalid user message"），provider 侧的形态转换由它自己完成。

    factory 已不参与转换，保留形参是为了与上游签名一致（调用方无需改动）。
    """
    if not msg or not image_data_uris:
        return

    for idx in range(len(msg) - 1, -1, -1):
        if msg[idx].get("role") != "user":
            continue

        original_content = msg[idx].get("content", "")

        multimodal_content = []
        if isinstance(original_content, list):
            multimodal_content = deepcopy(original_content)
        else:
            text_content = "" if original_content is None else str(original_content)
            if text_content:
                multimodal_content.append({"type": "text", "text": text_content})

        for data_uri in image_data_uris:
            image_url = data_uri
            if not isinstance(image_url, str):
                image_url = str(image_url)
            if not image_url.startswith("data:"):
                image_url = f"data:image/png;base64,{image_url}"
            multimodal_content.append({"type": "image_url", "image_url": {"url": image_url}})

        msg[idx]["content"] = multimodal_content
        return


BAD_CITATION_PATTERNS = [
    re.compile(r"\(\s*ID\s*[: ]*\s*(\d+)\s*\)"),  # (ID: 12)
    re.compile(r"\[\s*ID\s*[: ]*\s*(\d+)\s*\]"),  # [ID: 12]
    re.compile(r"【\s*ID\s*[: ]*\s*(\d+)\s*】"),  # 【ID: 12】
    re.compile(r"ref\s*(\d+)", flags=re.IGNORECASE),  # ref12、REF 12
]
CITATION_MARKER_PATTERN = re.compile(r"\[(?:ID:)?([0-9\u0660-\u0669\u06F0-\u06F9]+)\]")


def repair_bad_citation_formats(answer: str, kbinfos: dict, idx: set):
    max_index = len(kbinfos["chunks"])
    normalized_answer = normalize_arabic_digits(answer) or ""

    def safe_add(i):
        if 0 <= i < max_index:
            idx.add(i)
            return True
        return False

    def find_and_replace(pattern, group_index=1, repl=lambda digits: f"ID:{digits}"):
        nonlocal answer
        nonlocal normalized_answer

        matches = list(pattern.finditer(normalized_answer))
        if not matches:
            return

        parts = []
        last_idx = 0
        for match in matches:
            parts.append(answer[last_idx : match.start()])
            try:
                i = int(match.group(group_index))
            except Exception:
                parts.append(answer[match.start() : match.end()])
                last_idx = match.end()
                continue

            if safe_add(i):
                digit_start, digit_end = match.span(group_index)
                digits_original = answer[digit_start:digit_end]
                parts.append(f"[{repl(digits_original)}]")
            else:
                parts.append(answer[match.start() : match.end()])
            last_idx = match.end()

        parts.append(answer[last_idx:])
        answer = "".join(parts)
        normalized_answer = normalize_arabic_digits(answer) or ""

    for pattern in BAD_CITATION_PATTERNS:
        find_and_replace(pattern)

    return answer, idx


def _chat_usage_details(input_tokens: int, output_tokens: int, messages: list[dict[str, Any]], answer: str) -> dict[str, int] | None:
    # The shared token helper returns zero on encoding failure. Do not present
    # that sentinel as measured zero usage for nonempty text.
    has_input_text = False
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            has_input_text = has_input_text or bool(content)
        elif isinstance(content, list):
            has_input_text = has_input_text or any(isinstance(part, dict) and bool(part.get("text")) for part in content)
    if (input_tokens == 0 and has_input_text) or (output_tokens == 0 and answer):
        logging.warning("Langfuse chat token estimate unavailable; omitting usage")
        return None
    return {"input": input_tokens, "output": output_tokens, "total": input_tokens + output_tokens}


def _end_chat_observation(generation: LangfuseGeneration | None) -> None:
    if generation is not None:
        try:
            generation.end()
        except Exception:
            # Tracing failures must neither replace the answer nor expose credentials.
            logging.warning("Langfuse chat observation end failed; continuing without tracing")


async def _trace_chat_query(call: Awaitable[str], *, tenant_id: str, trace_context: dict[str, str], session_id: str | None, user_id: str | None) -> str:
    """Own auxiliary model resources and inherit only this authorized chat trace."""
    async with llm_bundle_scope():
        with bundle_trace_scope(tenant_id, trace_context, session_id, user_id):
            return await call


def _bind_chat_trace(bundles: tuple[Any, ...], trace_context: dict[str, Any], tenant_id: str, session_id: str | None, user_id: str | None) -> None:
    for bundle in bundles:
        if not isinstance(bundle, LLMBundle):
            continue
        # Credentials and billing stay with the authorized model owner. Grouping
        # uses the requesting tenant's namespace, including for shared KB models.
        bundle.trace_context = dict(trace_context)
        bundle.langfuse_trace_tenant_id = tenant_id
        bundle.langfuse_session_id = session_id
        bundle.langfuse_user_id = user_id


def _empty_response_applies(knowledges: list[str], text_attachments_content: str, image_attachments: list[str], image_files: list[bytes]) -> bool:
    """Use the canned answer only when retrieval and user attachments both lack context."""
    return not knowledges and not text_attachments_content and not image_attachments and not image_files


def chat(
    dialog: Any,
    messages: list[dict[str, Any]],
    db: Session,
    stream: bool = True,
    **kwargs: Any,
) -> Generator[dict[str, Any], None, dict[str, Any] | None]:
    # 确保最后一条消息是用户的消息
    assert messages[-1]["role"] == "user", "The last content of this conversation is not from user."
    use_web_search = _should_use_web_search(dialog.prompt_config, kwargs.get("internet"))
    has_retrieval_source = bool(dialog.kb_ids) or use_web_search
    depth = _research_depth(dialog.prompt_config.get("reasoning"), kwargs.get("reasoning"))
    sources = _research_sources(db, dialog, depth) if depth else {}
    report_prompt = ""
    logging.debug(
        "web_search kb=%s tavily=%s internet=%r enabled=%s",
        bool(dialog.kb_ids),
        bool(_web_search_key(dialog.prompt_config)),
        kwargs.get("internet"),
        use_web_search,
    )
    # Keep no-KB chats in the local main pipeline so prompt parameters and bound tools
    # are preserved; the upstream solo fallback does not apply to this architecture.
    chat_start_ts = timer()

    llm_model_config = _resolve_dialog_primary_model_config(db, dialog)
    llm_type = _chat_capability([llm_model_config["mdl_type"]])

    factory = llm_model_config.get("llm_factory", "") if llm_model_config else ""
    max_tokens = llm_model_config.get("max_tokens") or 8192

    check_llm_ts = timer()

    langfuse_tracer = None
    langfuse_generation: LangfuseGeneration | None = None
    trace_context = {}
    langfuse_keys = TenantLangfuseService.filter_by_tenant(db, tenant_id=dialog.tenant_id)
    if langfuse_keys:
        # 零 preflight：auth_check 是阻塞 HTTP（默认 5s 超时），凭据有效性在配置写入期
        # 校验（langfuse_api_service）；此处 fail-open，构造失败不阻塞聊天，导出错误由 SDK 后台记录。
        try:
            langfuse_tracer = Langfuse(public_key=langfuse_keys.public_key, secret_key=langfuse_keys.secret_key, host=langfuse_keys.host)
            trace_context = {"trace_id": langfuse_tracer.create_trace_id()}
        except Exception:
            logging.warning("Langfuse tracer init failed; tracing disabled for this request")
            langfuse_tracer = None
            trace_context = {}

    session_id = kwargs.pop("session_id", None)
    trace_user_id = kwargs.pop("trace_user_id", None)
    check_langfuse_tracer_ts = timer()
    kbs, embd_mdl, rerank_mdl, chat_mdl, tts_mdl = get_models(db, dialog)
    _bind_chat_trace((embd_mdl, rerank_mdl, chat_mdl, tts_mdl), trace_context, dialog.tenant_id, session_id, trace_user_id)
    trace_query = partial(_trace_chat_query, tenant_id=dialog.tenant_id, trace_context=trace_context, session_id=session_id, user_id=trace_user_id)
    toolcall_session, tools = kwargs.get("toolcall_session"), kwargs.get("tools")
    if toolcall_session and tools:
        chat_mdl.bind_tools(toolcall_session, tools)
    bind_models_ts = timer()

    kb_names = [kb.name for kb in kbs]
    kb_tenant_ids = [kb.tenant_id for kb in kbs]  # 1:1 with kb_names, for correct collection lookup
    print("正在检索的知识库 --> ", kb_names)

    retriever = settings.retriever
    questions = [m["content"] for m in messages if m["role"] == "user"][-3:]
    filter_exp = kwargs["filter_condition"] if "filter_condition" in kwargs else ""
    attachments = _document_scope(kwargs, messages[-1])
    attachments_ = ""
    image_attachments: list[str] = []
    image_files: list[bytes] = []
    if "files" in messages[-1]:
        if llm_type == "chat":
            text_attachments, image_attachments = split_file_attachments(messages[-1]["files"])
        else:
            text_attachments, image_files = split_file_attachments(messages[-1]["files"], raw=True)
        attachments_ = "\n\n".join(text_attachments)

    prompt_config = deepcopy(dialog.prompt_config)
    metadata_preferences = resolve_reference_metadata_preferences(kwargs, prompt_config)
    field_map = KnowledgebaseService.get_field_map(db, dialog.kb_ids)
    if dialog.meta_data_filter:

        async def load_metadata() -> dict[str, Any]:
            return DocMetadataService.get_flatted_meta_by_kbs(db, dialog.kb_ids)

        async def filter_metadata(conditions: list[dict[str, Any]], logic: str) -> list[str] | None:
            return DocMetadataService.filter_doc_ids_by_meta_pushdown(db, dialog.kb_ids, conditions, logic)

        attachments = asyncio.run(apply_meta_data_filter(dialog.meta_data_filter, None, questions[-1], chat_mdl, attachments, metas_loader=load_metadata, metadata_filterer=filter_metadata))

    # TOC and graph retrieval have no document predicate.
    scoped_documents = attachments is not None or bool(filter_exp)
    if field_map and not depth and not filter_exp and attachments not in ([], ["-999"]):
        logging.debug(f"Use SQL to retrieval:{questions[-1]}")
        ans = asyncio.run(use_sql(questions[-1], field_map, kb_tenant_ids, kb_names, chat_mdl, prompt_config.get("quote", True) and kwargs.get("quote", True), dialog.kb_ids, doc_ids=attachments))
        if ans:
            enrich_reference_metadata(db, ans.get("reference", {}).get("chunks", []), metadata_preferences)
            ans["final"] = True
            yield ans
            return

    # Bind only the template variable. Substituted knowledge, attachments and caller text are literal.
    kwargs["date"] = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    param_keys = [p["key"] for p in prompt_config.get("parameters", [])]
    # 防御性兜底：配了知识库且 system prompt 含 {knowledge}，但 parameters 缺 knowledge 时自动补回，
    # 避免因 prompt_config 规范化遗漏（如导入应用、历史数据）导致知识检索被静默跳过。
    if dialog.kb_ids and "knowledge" not in param_keys and "{knowledge}" in prompt_config.get("system", ""):
        logging.warning("prompt_config['parameters'] is missing 'knowledge' entry despite kb_ids being set; auto-fixing.")
        prompt_config.setdefault("parameters", []).append({"key": "knowledge", "optional": False})
        param_keys.append("knowledge")

    # 处理提示配置中的参数，确保必要的参数存在
    # 遍历配置文件中定义的参数，为每个参数检查是否提供了相应的值
    for p in prompt_config.get("parameters", []):
        # 跳过名为"knowledge"的参数，因为它在这个上下文中不被处理
        if p["key"] == "knowledge":
            continue
        # 如果参数不是可选的，并且没有在kwargs中找到对应的值，抛出KeyError
        if p["key"] not in kwargs and not p["optional"]:
            raise KeyError("Miss parameter: " + p["key"])
        # 如果参数是可选的，并且没有提供值，将配置中的占位符替换为空格
        if p["key"] not in kwargs:
            prompt_config["system"] = prompt_config["system"].replace("{%s}" % p["key"], " ")

    if len(questions) > 1 and prompt_config.get("refine_multiturn"):
        questions = [asyncio.run(trace_query(full_question(tenant_id=dialog.tenant_id, llm_id=dialog.llm_id, messages=messages)))]
    else:
        questions = questions[-1:]

    if prompt_config.get("cross_languages"):
        questions = [asyncio.run(trace_query(cross_languages(dialog.tenant_id, dialog.llm_id, questions[0], prompt_config["cross_languages"])))]

    if prompt_config.get("keyword", False):
        questions[-1] = questions[-1] + "," + asyncio.run(keyword_extraction(chat_mdl, questions[-1]))

    refine_question_ts = timer()

    thought = ""
    retrieval_trace = ""
    kbinfos: dict[str, Any] = {"total": 0, "chunks": [], "doc_aggs": []}
    knowledges: list[str] = []

    # 检查prompt_config中是否包含"knowledge"参数，以决定是否进行知识检索
    if "knowledge" in param_keys and has_retrieval_source:
        tenant_ids = list({kb.tenant_id for kb in kbs})
        knowledges = []
        if depth:
            rank_feature = label_question(db, " ".join(questions), kbs) if kbs else None
            reasoner = _research_tools(dialog, messages, chat_mdl, retriever, kbs, embd_mdl, rerank_mdl, field_map, filter_exp, attachments, rank_feature, sources, use_web_search)
            research_events = sync_async_generator(_deep_research_events(reasoner, kbinfos, questions[-1], depth=depth))
            try:
                for message in research_events:
                    if stream:
                        payload = _deep_research_event_payload(message)
                        retrieval_trace += payload["answer"]
                        yield payload
            finally:
                research_events.close()
            enrich_reference_metadata(db, kbinfos["chunks"], metadata_preferences)
            knowledges = _research_knowledge(kbinfos, max_tokens)
            report_prompt = reasoner.report_prompt()
        else:
            if kbs:
                kbinfos = asyncio.run(
                    retriever.retrieval(
                        " ".join(questions),
                        filter_exp,
                        embd_mdl,
                        kb_tenant_ids,
                        kb_names,
                        1,
                        dialog.top_n,
                        dialog.similarity_threshold,
                        dialog.vector_similarity_weight,
                        doc_ids=attachments,
                        top=_retrieval_top_k(dialog),
                        aggs=True,
                        rerank_mdl=rerank_mdl,
                        rank_feature=label_question(db, " ".join(questions), kbs),
                        search_mode=_retrieval_search_mode(dialog) if embd_mdl is not None else {"sparse": {}},
                        kb_ids=[kb.id for kb in kbs],
                    )
                )
                if prompt_config.get("toc_enhance") and not scoped_documents:
                    cks = asyncio.run(retriever.retrieval_by_toc(" ".join(questions), kbinfos["chunks"], tenant_ids, kb_names, chat_mdl, dialog.top_n))
                    if cks:
                        kbinfos["chunks"] = cks
                kbinfos["chunks"] = retriever.retrieval_by_children(kbinfos["chunks"], tenant_ids)
            if use_web_search:
                tav = Tavily(_web_search_key(prompt_config))
                tav_res = tav.retrieve_chunks(" ".join(questions))
                kbinfos["chunks"].extend(tav_res["chunks"])
                kbinfos["doc_aggs"].extend(tav_res["doc_aggs"])
            if prompt_config.get("use_kg") and not scoped_documents:
                kg_chat_model_config = get_tenant_default_model_by_type(db, dialog.tenant_id, LLMType.CHAT)
                ck = asyncio.run(
                    settings.kg_retriever.retrieval(
                        " ".join(questions),
                        tenant_ids,
                        dialog.kb_ids,
                        embd_mdl,
                        LLMBundle(db, dialog.tenant_id, kg_chat_model_config, trace_context=trace_context, langfuse_session_id=session_id, langfuse_user_id=trace_user_id),
                    )
                )
                if ck["content_with_weight"]:
                    kbinfos["chunks"].insert(0, ck)

            enrich_reference_metadata(db, kbinfos["chunks"], metadata_preferences)
            knowledges = kb_prompt(kbinfos, max_tokens)

    logging.debug("{}->{}".format(" ".join(questions), "\n->".join(knowledges)))

    retrieval_ts = timer()
    if has_retrieval_source and _empty_response_applies(knowledges, attachments_, image_attachments, image_files) and prompt_config.get("empty_response"):
        empty_res = prompt_config["empty_response"]
        snapshot = retrieval_trace + empty_res
        if stream:
            yield {"answer": snapshot, "reference": {}, "final": False}
        yield {"answer": snapshot, "reference": kbinfos, "prompt": "\n\n### Query:\n%s" % " ".join(questions), "audio_binary": tts(tts_mdl, empty_res), "final": True}
        return {"answer": empty_res, "reference": kbinfos}

    knowledge_text = "\n\n------\n\n".join(knowledges)
    if knowledge_text:
        kwargs["knowledge"] = "\n------\n" + knowledge_text
    else:
        kwargs.setdefault("knowledge", "")
    gen_conf = dict(dialog.llm_setting or {})  # chats saved by PUT before it normalized null

    system_content = prompt_config["system"].format(**kwargs) + attachments_
    if knowledge_text and "{knowledge}" not in prompt_config["system"]:
        system_content += kwargs["knowledge"]
    if report_prompt:
        system_content += "\n" + report_prompt
    msg = [{"role": "system", "content": system_content}]
    prompt4citation = ""
    if knowledges and (prompt_config.get("quote", True) and kwargs.get("quote", True)):
        prompt4citation = citation_prompt()
    if report_prompt:
        msg.extend(reasoner.history)
        msg.append({"role": "user", "content": reasoner.user_question})
    else:
        msg.extend([{"role": m["role"], "content": re.sub(r"##\d+\$\$", "", m["content"])} for m in messages if m["role"] != "system"])
    used_token_count, msg = message_fit_in(msg, int(max_tokens * 0.95))
    if llm_type == "chat" and image_attachments:
        convert_last_user_msg_to_multimodal(msg, image_attachments, factory)

    # 检查消息列表的长度是否至少为2
    assert len(msg) >= 2, f"message_fit_in has bug: {msg}"
    prompt = msg[0]["content"]

    # 调整生成配置中的最大token数
    if "max_tokens" in gen_conf:
        gen_conf["max_tokens"] = min(gen_conf["max_tokens"], max_tokens - used_token_count)

    def decorate_answer(answer: str) -> dict[str, Any]:
        nonlocal embd_mdl, prompt_config, knowledges, kwargs, kbinfos, prompt, retrieval_ts, questions, langfuse_generation

        if report_prompt:
            _require_search_answer(answer)
            if answer.rsplit("</think>", 1)[-1].lstrip().startswith("**ERROR**"):
                raise RuntimeError("Research answer generation failed")
        refs: list[Any] | dict[str, Any] = []
        ans = answer.split("</think>")
        think = ""
        if len(ans) == 2:
            think = ans[0] + "</think>"
            answer = ans[1]

        if knowledges and (prompt_config.get("quote", True) and kwargs.get("quote", True)):
            idx = set()
            normalized_answer = normalize_arabic_digits(answer) or ""
            if embd_mdl and not CITATION_MARKER_PATTERN.search(normalized_answer) and all(c.get("vector") for c in kbinfos["chunks"]):
                asyncio.run(_hydrate_chunk_vectors(retriever, kbinfos["chunks"], kbs))
                answer, idx = retriever.insert_citations(
                    answer,
                    [ck["content_ltks"] for ck in kbinfos["chunks"]],
                    [ck["vector"] for ck in kbinfos["chunks"]],
                    embd_mdl,
                    tkweight=1 - dialog.vector_similarity_weight,
                    vtweight=dialog.vector_similarity_weight,
                )
            else:
                for match in CITATION_MARKER_PATTERN.finditer(normalized_answer):
                    i = int(match.group(1))
                    if i < len(kbinfos["chunks"]):
                        idx.add(i)

            answer, idx = repair_bad_citation_formats(answer, kbinfos, idx)

            idx = {kbinfos["chunks"][int(i)]["doc_id"] for i in idx}
            recall_docs = [d for d in kbinfos["doc_aggs"] if d["doc_id"] in idx]
            if not recall_docs:
                recall_docs = kbinfos["doc_aggs"]
            kbinfos["doc_aggs"] = recall_docs

            # 删除引用文献中的向量信息
            refs = deepcopy(kbinfos)
            for c in refs["chunks"]:
                c.pop("vector", None)
                c.pop("_citation_vector_chunk_id", None)

        # 如果回答中包含无效API key的提示，添加设置API key的提示
        if answer.lower().find("invalid key") >= 0 or answer.lower().find("invalid api") >= 0:
            answer += " Please set LLM API-Key in 'User Setting -> Model providers -> API-Key'"
        finish_chat_ts = timer()

        total_time_cost = (finish_chat_ts - chat_start_ts) * 1000
        check_llm_time_cost = (check_llm_ts - chat_start_ts) * 1000
        check_langfuse_tracer_cost = (check_langfuse_tracer_ts - check_llm_ts) * 1000
        bind_embedding_time_cost = (bind_models_ts - check_langfuse_tracer_ts) * 1000
        refine_question_time_cost = (refine_question_ts - bind_models_ts) * 1000
        retrieval_time_cost = (retrieval_ts - refine_question_ts) * 1000
        generate_result_time_cost = (finish_chat_ts - retrieval_ts) * 1000

        tk_num = num_tokens_from_string(think + answer)
        prompt += "\n\n### Query:\n%s" % " ".join(questions)
        prompt = (
            f"{prompt}\n\n"
            "## Time elapsed:\n"
            f"  - Total: {total_time_cost:.1f}ms\n"
            f"  - Check LLM: {check_llm_time_cost:.1f}ms\n"
            f"  - Check Langfuse tracer: {check_langfuse_tracer_cost:.1f}ms\n"
            f"  - Bind models: {bind_embedding_time_cost:.1f}ms\n"
            f"  - Query refinement(LLM): {refine_question_time_cost:.1f}ms\n"
            f"  - Retrieval: {retrieval_time_cost:.1f}ms\n"
            f"  - Generate answer: {generate_result_time_cost:.1f}ms\n\n"
            "## Token usage:\n"
            f"  - Generated tokens(approximately): {tk_num}\n"
            f"  - Token speed: {int(tk_num / (generate_result_time_cost / 1000.0))}/s"
        )

        if langfuse_generation is not None:
            langfuse_output = "\n" + re.sub(r"^.*?(### Query:.*)", r"\1", prompt, flags=re.DOTALL)
            langfuse_output = {"time_elapsed:": re.sub(r"\n", "  \n", langfuse_output), "created_at": time.time()}
            generation, langfuse_generation = langfuse_generation, None
            try:
                # Local text estimates, not provider-reported billing usage.
                generation.update(
                    output=langfuse_output,
                    usage_details=_chat_usage_details(used_token_count, tk_num, msg, think + answer),
                )
            except Exception:
                logging.warning("Langfuse chat observation update failed; continuing without tracing")
            finally:
                _end_chat_observation(generation)

        return {"answer": think + answer, "reference": refs, "prompt": re.sub(r"\n", "  \n", prompt), "created_at": time.time()}

    if langfuse_tracer is not None:
        try:
            langfuse_generation = start_langfuse_observation(
                langfuse_tracer,
                tenant_id=dialog.tenant_id,
                session_id=session_id,
                user_id=trace_user_id,
                as_type="generation",
                trace_context=trace_context,
                name="chat",
                model=llm_model_config["llm_name"],
                input={"prompt": prompt, "prompt4citation": prompt4citation, "messages": msg},
            )
        except Exception:
            logging.warning("Langfuse chat observation start failed; continuing without tracing")

    try:
        if stream:
            last_ans = ""
            answer = ""
            received_answer = False
            if llm_type == "chat":
                stream_gen = chat_mdl.chat_streamly(prompt + prompt4citation, msg[1:], gen_conf)
            else:
                stream_gen = chat_mdl.chat_streamly(prompt + prompt4citation, msg[1:], gen_conf, images=image_files)
            for ans in stream_gen:
                received_answer = True
                if thought:
                    ans = re.sub(r"^.*</think>", "", ans, flags=re.DOTALL)
                answer = ans
                delta_ans = ans[len(last_ans) :]
                if num_tokens_from_string(delta_ans) < 16:
                    continue
                last_ans = answer
                yield {"answer": retrieval_trace + thought + answer, "reference": {}, "audio_binary": tts(tts_mdl, delta_ans)}
            delta_ans = answer[len(last_ans) :]
            if delta_ans:
                yield {"answer": retrieval_trace + thought + answer, "reference": {}, "audio_binary": tts(tts_mdl, delta_ans)}
            if not received_answer:
                # Preserve the sync empty-answer response without inventing usage
                # when the model stream did not produce even one item.
                _end_chat_observation(langfuse_generation)
                langfuse_generation = None
            final = decorate_answer(thought + answer)
            final["answer"] = retrieval_trace + final["answer"]
            yield final
        else:
            if llm_type == "chat":
                answer = chat_mdl.chat(prompt + prompt4citation, msg[1:], gen_conf)
            else:
                answer = chat_mdl.chat(prompt + prompt4citation, msg[1:], gen_conf, images=image_files)
            user_content = msg[-1].get("content", "[content not available]")
            logging.debug(f"User: {user_content}|Assistant: {answer}")
            res = decorate_answer(answer)
            res["audio_binary"] = tts(tts_mdl, answer)
            yield res
    finally:
        _end_chat_observation(langfuse_generation)

    return None


async def async_chat(
    dialog: Any,
    messages: list[dict[str, Any]],
    db: AsyncSession,
    stream: bool = True,
    run_context: RunContext | None = None,
    **kwargs: Any,
) -> AsyncGenerator[dict[str, Any], None]:
    """异步版本的 chat(AsyncSession 全链路;遗留同步 service 经 run_sync 桥接)"""
    logging.debug("Begin async_chat")
    if run_context is not None and run_context.tenant_id != dialog.tenant_id:
        raise PermissionError("run identity context is inconsistent")
    # 确保最后一条消息是用户的消息
    assert messages[-1]["role"] == "user", "The last content of this conversation is not from user."
    use_web_search = _should_use_web_search(dialog.prompt_config, kwargs.get("internet"))
    has_retrieval_source = bool(dialog.kb_ids) or use_web_search
    depth = _research_depth(dialog.prompt_config.get("reasoning"), kwargs.get("reasoning"))
    sources = await db.run_sync(_research_sources, dialog, depth) if depth else {}  # TODO(async-phase4)
    reasoner = None
    report_prompt = ""
    logging.debug(
        "web_search kb=%s tavily=%s internet=%r enabled=%s",
        bool(dialog.kb_ids),
        bool(_web_search_key(dialog.prompt_config)),
        kwargs.get("internet"),
        use_web_search,
    )
    # Keep no-KB chats in the local main pipeline so prompt parameters and bound tools
    # are preserved; the upstream solo fallback does not apply to this architecture.
    chat_start_ts = timer()

    # TODO(async-phase4): 遗留同步 service 经 run_sync 桥接
    llm_model_config = await db.run_sync(lambda s: _resolve_dialog_primary_model_config(s, dialog))
    llm_type = _chat_capability([llm_model_config["mdl_type"]])

    factory = llm_model_config.get("llm_factory", "") if llm_model_config else ""
    max_tokens = llm_model_config.get("max_tokens") or 8192

    check_llm_ts = timer()

    langfuse_tracer = None
    langfuse_generation: LangfuseGeneration | None = None
    trace_context = {}
    langfuse_keys = await db.run_sync(lambda s: TenantLangfuseService.filter_by_tenant(s, tenant_id=dialog.tenant_id))  # TODO(async-phase4)
    if langfuse_keys:
        # 零 preflight：auth_check 是阻塞 HTTP（默认 5s 超时，会冻结事件循环），凭据有效性
        # 在配置写入期校验（langfuse_api_service）；此处 fail-open，构造失败不阻塞聊天，导出错误由 SDK 后台记录。
        try:
            langfuse_tracer = Langfuse(public_key=langfuse_keys.public_key, secret_key=langfuse_keys.secret_key, host=langfuse_keys.host)
            trace_context = {"trace_id": langfuse_tracer.create_trace_id()}
        except Exception:
            logging.warning("Langfuse tracer init failed; tracing disabled for this request")
            langfuse_tracer = None
            trace_context = {}

    session_id = kwargs.pop("session_id", None)
    trace_user_id = kwargs.pop("trace_user_id", None)
    if run_context is not None:
        trace_user_id = run_context.platform_user_id
    check_langfuse_tracer_ts = timer()
    kbs, embd_mdl, rerank_mdl, chat_mdl, tts_mdl = await db.run_sync(lambda s: get_detached_models(s, dialog))  # TODO(async-phase4)
    _bind_chat_trace((embd_mdl, rerank_mdl, chat_mdl, tts_mdl), trace_context, dialog.tenant_id, session_id, trace_user_id)
    trace_query = partial(_trace_chat_query, tenant_id=dialog.tenant_id, trace_context=trace_context, session_id=session_id, user_id=trace_user_id)
    toolcall_session, tools = kwargs.get("toolcall_session"), kwargs.get("tools")
    if toolcall_session and tools:
        chat_mdl.bind_tools(toolcall_session, tools)
    bind_models_ts = timer()

    kb_names = [kb.name for kb in kbs]
    kb_tenant_ids = [kb.tenant_id for kb in kbs]  # 1:1 with kb_names, for correct collection lookup
    print("正在检索的知识库 --> ", kb_names)

    retriever = settings.retriever
    questions = [m["content"] for m in messages if m["role"] == "user"][-3:]
    filter_exp = kwargs["filter_condition"] if "filter_condition" in kwargs else ""
    attachments = _document_scope(kwargs, messages[-1])
    attachments_ = ""
    image_attachments: list[str] = []
    image_files: list[bytes] = []
    if "files" in messages[-1]:
        if llm_type == "chat":
            text_attachments, image_attachments = split_file_attachments(messages[-1]["files"])
        else:
            text_attachments, image_files = split_file_attachments(messages[-1]["files"], raw=True)
        attachments_ = "\n\n".join(text_attachments)

    prompt_config = deepcopy(dialog.prompt_config)
    metadata_preferences = resolve_reference_metadata_preferences(kwargs, prompt_config)
    field_map = await db.run_sync(lambda s: KnowledgebaseService.get_field_map(s, dialog.kb_ids))  # TODO(async-phase4)
    logging.debug(f"field_map retrieved: {field_map}")
    if dialog.meta_data_filter:

        async def load_metadata() -> dict[str, Any]:
            return await db.run_sync(lambda s: DocMetadataService.get_flatted_meta_by_kbs(s, dialog.kb_ids))  # TODO(async-phase4)

        attachments = await apply_meta_data_filter(
            dialog.meta_data_filter,
            None,
            questions[-1],
            chat_mdl,
            attachments,
            metas_loader=load_metadata,
            metadata_filterer=lambda conditions, logic: DocMetadataService.filter_doc_ids_by_meta_pushdown_async(db, dialog.kb_ids, conditions, logic),
        )

    # TOC and graph retrieval have no document predicate.
    scoped_documents = attachments is not None or bool(filter_exp)
    if field_map and not depth and not filter_exp and attachments not in ([], ["-999"]):
        logging.debug(f"Use SQL to retrieval:{questions[-1]}")
        ans = await use_sql(questions[-1], field_map, kb_tenant_ids, kb_names, chat_mdl, prompt_config.get("quote", True) and kwargs.get("quote", True), dialog.kb_ids, doc_ids=attachments)
        # For aggregate queries (COUNT, SUM, etc.), chunks may be empty but answer is still valid
        if ans and (ans.get("reference", {}).get("chunks") or ans.get("answer")):
            await enrich_reference_metadata_async(db, ans.get("reference", {}).get("chunks", []), metadata_preferences)
            ans["final"] = True
            yield ans
            return
        else:
            logging.debug("SQL failed or returned no results, falling back to vector search")

    # Bind only the template variable. Substituted knowledge, attachments and caller text are literal.
    kwargs["date"] = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    param_keys = [p["key"] for p in prompt_config.get("parameters", [])]
    # 防御性兜底：配了知识库且 system prompt 含 {knowledge}，但 parameters 缺 knowledge 时自动补回，
    # 避免因 prompt_config 规范化遗漏（如导入应用、历史数据）导致知识检索被静默跳过。
    if dialog.kb_ids and "knowledge" not in param_keys and "{knowledge}" in prompt_config.get("system", ""):
        logging.warning("prompt_config['parameters'] is missing 'knowledge' entry despite kb_ids being set; auto-fixing.")
        prompt_config.setdefault("parameters", []).append({"key": "knowledge", "optional": False})
        param_keys.append("knowledge")
    logging.debug(f"attachments={attachments}, param_keys={param_keys}, embd_mdl={embd_mdl}")

    # 处理提示配置中的参数，确保必要的参数存在
    for p in prompt_config.get("parameters", []):
        if p["key"] == "knowledge":
            continue
        if p["key"] not in kwargs and not p["optional"]:
            raise KeyError("Miss parameter: " + p["key"])
        if p["key"] not in kwargs:
            prompt_config["system"] = prompt_config["system"].replace("{%s}" % p["key"], " ")

    if len(questions) > 1 and prompt_config.get("refine_multiturn"):
        questions = [await trace_query(full_question(tenant_id=dialog.tenant_id, llm_id=dialog.llm_id, messages=messages))]
    else:
        questions = questions[-1:]

    if prompt_config.get("cross_languages"):
        questions = [await trace_query(cross_languages(dialog.tenant_id, dialog.llm_id, questions[0], prompt_config["cross_languages"]))]

    if prompt_config.get("keyword", False):
        questions[-1] = questions[-1] + "," + await keyword_extraction(chat_mdl, questions[-1])

    refine_question_ts = timer()

    thought = ""
    retrieval_trace = ""
    kbinfos: dict[str, Any] = {"total": 0, "chunks": [], "doc_aggs": []}
    knowledges: list[str] = []

    # 检查prompt_config中是否包含"knowledge"参数，以决定是否进行知识检索
    if "knowledge" in param_keys and has_retrieval_source:
        logging.debug("Proceeding with retrieval")
        tenant_ids = list({kb.tenant_id for kb in kbs})
        knowledges = []
        if depth:
            rank_feature = await db.run_sync(lambda s: label_question(s, " ".join(questions), kbs)) if kbs else None  # TODO(async-phase4)
            reasoner = _research_tools(dialog, messages, chat_mdl, retriever, kbs, embd_mdl, rerank_mdl, field_map, filter_exp, attachments, rank_feature, sources, use_web_search)
            async with aclosing(_deep_research_events(reasoner, kbinfos, questions[-1], depth=depth)) as research_events:
                async for message in research_events:
                    if stream:
                        payload = _deep_research_event_payload(message)
                        retrieval_trace += payload["answer"]
                        yield payload

        else:
            if kbs:
                rank_feature = await db.run_sync(lambda s: label_question(s, " ".join(questions), kbs))  # TODO(async-phase4)
                kbinfos = await retriever.retrieval(
                    " ".join(questions),
                    filter_exp,
                    embd_mdl,
                    kb_tenant_ids,
                    kb_names,
                    1,
                    dialog.top_n,
                    dialog.similarity_threshold,
                    dialog.vector_similarity_weight,
                    doc_ids=attachments,
                    top=_retrieval_top_k(dialog),
                    aggs=True,
                    rerank_mdl=rerank_mdl,
                    rank_feature=rank_feature,
                    search_mode=_retrieval_search_mode(dialog) if embd_mdl is not None else {"sparse": {}},
                    kb_ids=[kb.id for kb in kbs],
                )
                if prompt_config.get("toc_enhance") and not scoped_documents:
                    cks = await retriever.retrieval_by_toc(" ".join(questions), kbinfos["chunks"], tenant_ids, kb_names, chat_mdl, dialog.top_n)
                    if cks:
                        kbinfos["chunks"] = cks
                kbinfos["chunks"] = retriever.retrieval_by_children(kbinfos["chunks"], tenant_ids)
            if use_web_search:
                tav = Tavily(_web_search_key(prompt_config))
                tav_res = tav.retrieve_chunks(" ".join(questions))
                kbinfos["chunks"].extend(tav_res["chunks"])
                kbinfos["doc_aggs"].extend(tav_res["doc_aggs"])
            if prompt_config.get("use_kg") and not scoped_documents:
                # TODO(async-phase4): 遗留同步 service 经 run_sync 桥接
                kg_chat_mdl = await db.run_sync(
                    lambda s: detached_bundle(
                        s,
                        dialog.tenant_id,
                        get_tenant_default_model_by_type(s, dialog.tenant_id, LLMType.CHAT),
                        trace_context=trace_context,
                        langfuse_session_id=session_id,
                        langfuse_user_id=trace_user_id,
                    )
                )
                ck = await settings.kg_retriever.retrieval(" ".join(questions), tenant_ids, dialog.kb_ids, embd_mdl, kg_chat_mdl)
                if ck["content_with_weight"]:
                    kbinfos["chunks"].insert(0, ck)

    await enrich_reference_metadata_async(db, kbinfos["chunks"], metadata_preferences)
    if reasoner is not None:
        knowledges = _research_knowledge(kbinfos, max_tokens)
        report_prompt = reasoner.report_prompt()
    else:
        knowledges = kb_prompt(kbinfos, max_tokens)

    logging.debug("{}->{}".format(" ".join(questions), "\n->".join(knowledges)))

    retrieval_ts = timer()
    if has_retrieval_source and _empty_response_applies(knowledges, attachments_, image_attachments, image_files) and prompt_config.get("empty_response"):
        empty_res = prompt_config["empty_response"]
        snapshot = retrieval_trace + empty_res
        if stream:
            yield {"answer": empty_res, "reference": {}, "final": False}
        yield {"answer": snapshot, "reference": kbinfos, "prompt": "\n\n### Query:\n%s" % " ".join(questions), "audio_binary": await read_aloud(tts_mdl, empty_res), "final": True}
        return

    knowledge_text = "\n\n------\n\n".join(knowledges)
    if knowledge_text:
        kwargs["knowledge"] = "\n------\n" + knowledge_text
    else:
        kwargs.setdefault("knowledge", "")
    gen_conf = dict(dialog.llm_setting or {})  # chats saved by PUT before it normalized null

    system_content = prompt_config["system"].format(**kwargs) + attachments_
    if knowledge_text and "{knowledge}" not in prompt_config["system"]:
        system_content += kwargs["knowledge"]
    if report_prompt:
        system_content += "\n" + report_prompt
    msg = [{"role": "system", "content": system_content}]
    prompt4citation = ""
    if knowledges and (prompt_config.get("quote", True) and kwargs.get("quote", True)):
        prompt4citation = citation_prompt()
    if reasoner is not None:
        msg.extend(reasoner.history)
        msg.append({"role": "user", "content": reasoner.user_question})
    else:
        msg.extend([{"role": m["role"], "content": re.sub(r"##\d+\$\$", "", m["content"])} for m in messages if m["role"] != "system"])
    used_token_count, msg = message_fit_in(msg, int(max_tokens * 0.95))
    if llm_type == "chat" and image_attachments:
        convert_last_user_msg_to_multimodal(msg, image_attachments, factory)

    assert len(msg) >= 2, f"message_fit_in has bug: {msg}"
    prompt = msg[0]["content"]

    if "max_tokens" in gen_conf:
        gen_conf["max_tokens"] = min(gen_conf["max_tokens"], max_tokens - used_token_count)

    async def decorate_answer(answer: str) -> dict[str, Any]:
        nonlocal embd_mdl, prompt_config, knowledges, kwargs, kbinfos, prompt, retrieval_ts, questions, langfuse_generation

        if report_prompt:
            _require_search_answer(answer)
            if answer.rsplit("</think>", 1)[-1].lstrip().startswith("**ERROR**"):
                raise RuntimeError("Research answer generation failed")
        refs: list[Any] | dict[str, Any] = []
        ans = answer.split("</think>")
        think = ""
        if len(ans) == 2:
            think = ans[0] + "</think>"
            answer = ans[1]

        if knowledges and (prompt_config.get("quote", True) and kwargs.get("quote", True)):
            idx = set()
            normalized_answer = normalize_arabic_digits(answer) or ""
            if embd_mdl and not CITATION_MARKER_PATTERN.search(normalized_answer) and all(c.get("vector") for c in kbinfos["chunks"]):
                await _hydrate_chunk_vectors(retriever, kbinfos["chunks"], kbs)
                answer, idx = retriever.insert_citations(
                    answer,
                    [ck["content_ltks"] for ck in kbinfos["chunks"]],
                    [ck["vector"] for ck in kbinfos["chunks"]],
                    embd_mdl,
                    tkweight=1 - dialog.vector_similarity_weight,
                    vtweight=dialog.vector_similarity_weight,
                )
            else:
                for match in CITATION_MARKER_PATTERN.finditer(normalized_answer):
                    i = int(match.group(1))
                    if i < len(kbinfos["chunks"]):
                        idx.add(i)

            answer, idx = repair_bad_citation_formats(answer, kbinfos, idx)

            idx = {kbinfos["chunks"][int(i)]["doc_id"] for i in idx}
            recall_docs = [d for d in kbinfos["doc_aggs"] if d["doc_id"] in idx]
            if not recall_docs:
                recall_docs = kbinfos["doc_aggs"]
            kbinfos["doc_aggs"] = recall_docs

            refs = deepcopy(kbinfos)
            for c in refs["chunks"]:
                c.pop("vector", None)
                c.pop("_citation_vector_chunk_id", None)

        if answer.lower().find("invalid key") >= 0 or answer.lower().find("invalid api") >= 0:
            answer += " Please set LLM API-Key in 'User Setting -> Model providers -> API-Key'"
        finish_chat_ts = timer()

        total_time_cost = (finish_chat_ts - chat_start_ts) * 1000
        check_llm_time_cost = (check_llm_ts - chat_start_ts) * 1000
        check_langfuse_tracer_cost = (check_langfuse_tracer_ts - check_llm_ts) * 1000
        bind_embedding_time_cost = (bind_models_ts - check_langfuse_tracer_ts) * 1000
        refine_question_time_cost = (refine_question_ts - bind_models_ts) * 1000
        retrieval_time_cost = (retrieval_ts - refine_question_ts) * 1000
        generate_result_time_cost = (finish_chat_ts - retrieval_ts) * 1000

        tk_num = num_tokens_from_string(think + answer)
        prompt += "\n\n### Query:\n%s" % " ".join(questions)
        prompt = (
            f"{prompt}\n\n"
            "## Time elapsed:\n"
            f"  - Total: {total_time_cost:.1f}ms\n"
            f"  - Check LLM: {check_llm_time_cost:.1f}ms\n"
            f"  - Check Langfuse tracer: {check_langfuse_tracer_cost:.1f}ms\n"
            f"  - Bind models: {bind_embedding_time_cost:.1f}ms\n"
            f"  - Query refinement(LLM): {refine_question_time_cost:.1f}ms\n"
            f"  - Retrieval: {retrieval_time_cost:.1f}ms\n"
            f"  - Generate answer: {generate_result_time_cost:.1f}ms\n\n"
            "## Token usage:\n"
            f"  - Generated tokens(approximately): {tk_num}\n"
            f"  - Token speed: {int(tk_num / (generate_result_time_cost / 1000.0))}/s"
        )

        if langfuse_generation is not None:
            langfuse_output = "\n" + re.sub(r"^.*?(### Query:.*)", r"\1", prompt, flags=re.DOTALL)
            langfuse_output = {"time_elapsed:": re.sub(r"\n", "  \n", langfuse_output), "created_at": time.time()}
            generation, langfuse_generation = langfuse_generation, None
            try:
                # Local text estimates, not provider-reported billing usage.
                generation.update(
                    output=langfuse_output,
                    usage_details=_chat_usage_details(used_token_count, tk_num, msg, think + answer),
                )
            except Exception:
                logging.warning("Langfuse chat observation update failed; continuing without tracing")
            finally:
                _end_chat_observation(generation)

        return {"answer": think + answer, "reference": refs, "prompt": re.sub(r"\n", "  \n", prompt), "created_at": time.time()}

    if langfuse_tracer is not None:
        try:
            langfuse_generation = start_langfuse_observation(
                langfuse_tracer,
                tenant_id=dialog.tenant_id,
                session_id=session_id,
                user_id=trace_user_id,
                as_type="generation",
                trace_context=trace_context,
                name="chat",
                model=llm_model_config["llm_name"],
                input={"prompt": prompt, "prompt4citation": prompt4citation, "messages": msg},
            )
        except Exception:
            logging.warning("Langfuse chat observation start failed; continuing without tracing")

    try:
        if stream:
            if llm_type == "chat":
                stream_iter = chat_mdl.async_chat_streamly_delta(prompt + prompt4citation, msg[1:], gen_conf)
            else:
                stream_iter = chat_mdl.async_chat_streamly_delta(prompt + prompt4citation, msg[1:], gen_conf, images=image_files)
            last_state = None
            speech = SpeechText(tts_mdl)
            async with Voice(tts_mdl) as voice:
                async for kind, value, state in _stream_with_think_delta(stream_iter):
                    last_state = state
                    if kind == "marker":
                        speech.take_in(value)
                        flags = {"start_to_think": True} if value == "<think>" else {"end_to_think": True}
                        yield {"answer": "", "reference": {}, "audio_binary": None, "final": False, **flags}
                        continue
                    yield {"answer": value, "reference": {}, "audio_binary": None, "final": False}
                    voice.read(speech.due(value))
                    for sound in voice.ready():
                        yield {"answer": "", "reference": {}, "audio_binary": sound, "final": False}
                voice.read(speech.rest())
                full_answer = last_state.full_text if last_state else ""
                if full_answer or report_prompt:
                    final = await decorate_answer(_extract_visible_answer(thought + full_answer))
                    # Keep retrieval outside model reasoning and retain it in persisted history.
                    final["answer"] = retrieval_trace + final["answer"]
                    final["final"] = True
                    final["audio_binary"] = None
                    async for sound in voice.rest():
                        yield {"answer": "", "reference": {}, "audio_binary": sound, "final": False}
                    yield final
        else:
            if llm_type == "chat":
                answer = await chat_mdl.async_chat(prompt + prompt4citation, msg[1:], gen_conf)
            else:
                answer = await chat_mdl.async_chat(prompt + prompt4citation, msg[1:], gen_conf, images=image_files)
            user_content = msg[-1].get("content", "[content not available]")
            logging.debug(f"User: {user_content}|Assistant: {answer}")
            res = await decorate_answer(answer)
            res["audio_binary"] = await read_aloud(tts_mdl, answer)
            yield res
    finally:
        _end_chat_observation(langfuse_generation)

    return


def _sql_reference_chunk(columns: list[dict[str, Any]], row: list[Any], kb_ids: list[str] | None) -> dict[str, Any]:
    values = {column["name"].lower(): value for column, value in zip(columns, row, strict=False)}
    chunk = {"doc_id": values.get("doc_id"), "docnm_kwd": values.get("docnm_kwd", values.get("docnm"))}
    source_kb = values.get("kb_id", values.get("kb_id_kwd"))
    kb_id = reference_dataset_id(source_kb)
    if source_kb is None and len(kb_ids or []) == 1:
        kb_id = kb_ids[0]
    if kb_id and kb_id in (kb_ids or []):
        chunk["kb_id"] = kb_id
    return chunk


async def use_sql(
    question: str,
    field_map: dict[str, str],
    tenant_id: str | list[str],
    kb_names: list[str],
    chat_mdl: Any,
    quote: bool = True,
    kb_ids: list[str] | None = None,
    *,
    doc_ids: list[str] | str | None = None,
    research: bool = False,
) -> dict[str, Any] | None:
    # Snapshot and validate the entire scope before prompts, SQL interpolation or
    # model calls. Keep the stored ID representation (including compact hex).
    if kb_ids is not None:
        kb_ids = list(kb_ids)
        for kb_id in kb_ids:
            try:
                UUID(kb_id)
            except (ValueError, AttributeError, TypeError):
                raise ValueError("Invalid kb_id format: expected a UUID string") from None

    if isinstance(doc_ids, str):
        doc_ids = [item for item in doc_ids.split(",") if item]
    if doc_ids is not None:
        doc_ids = list(dict.fromkeys(doc_ids))
        if not doc_ids or "-999" in doc_ids:
            return None
        for doc_id in doc_ids:
            try:
                UUID(doc_id)
            except (ValueError, AttributeError, TypeError):
                raise ValueError("Invalid doc_id format: expected a UUID string") from None

    doc_engine = settings.DOC_ENGINE.lower()
    base_table = index_name(tenant_id, kb_names)
    if isinstance(base_table, list):
        # A single SQL answer must never silently select one of multiple physical stores.
        names = list(dict.fromkeys(base_table))
        if len(names) != 1:
            return None
        table_name = names[0]
    else:
        table_name = base_table
    if doc_engine == "infinity":
        if len(kb_ids or []) != 1:
            return None
        table_name = f"{table_name}_{kb_ids[0]}"
    if doc_engine == "serenedb" and not kb_ids:
        return None

    expected_doc_name_column = "docnm" if doc_engine == "infinity" else "docnm_kwd"

    def has_source_columns(columns: list[dict[str, Any]]) -> bool:
        normalized_names = {str(col.get("name", "")).lower() for col in columns}
        return "doc_id" in normalized_names and bool({"docnm_kwd", "docnm"} & normalized_names) and (len(kb_ids or []) <= 1 or bool({"kb_id", "kb_id_kwd"} & normalized_names))

    def is_aggregate_sql(sql_text: str) -> bool:
        return bool(re.search(r"(count|sum|avg|max|min|distinct)\s*\(", (sql_text or "").lower()))

    def normalize_sql(sql: str) -> str:
        # Remove think blocks if present (format: </think>...)
        sql = re.sub(r"</think>\n.*?\n\s*", "", sql, flags=re.DOTALL)
        sql = re.sub(r"思考\n.*?\n", "", sql, flags=re.DOTALL)
        # Remove markdown code blocks (```sql ... ```)
        sql = re.sub(r"```(?:sql)?\s*", "", sql, flags=re.IGNORECASE)
        sql = re.sub(r"```\s*$", "", sql, flags=re.IGNORECASE)
        # Remove trailing semicolon that ES SQL parser doesn't like
        return sql.rstrip().rstrip(";").strip()

    def retrieve_table(query: str) -> dict[str, Any] | None:
        if doc_engine == "serenedb":
            return settings.retriever.sql_retrieval(query, format="json", table_name=table_name, kb_ids=kb_ids)
        return settings.retriever.sql_retrieval(query, format="json")

    def is_row_count_question(q: str) -> bool:
        q = (q or "").lower()
        if not re.search(r"\bhow many rows\b|\bnumber of rows\b|\brow count\b|多少行|多少条|总数", q):
            return False
        return bool(re.search(r"\bdataset\b|\btable\b|\bspreadsheet\b|\bexcel\b|数据|表格|记录", q))

    # Engine-specific SQL prompts and user_prompt
    json_field_names = list(field_map.keys())
    uses_chunk_data = doc_engine in ("infinity", "milvus", "oceanbase", "serenedb")

    if doc_engine == "serenedb":
        row_count_override = f"SELECT COUNT(*) AS rows FROM {table_name}" if is_row_count_question(question) else None
        sys_prompt = """Write one read-only SELECT on the supplied SereneDB table.
Extract JSON with json_extract_string(chunk_data, 'FieldName') using a literal key without a $. prefix.
Use CAST(json_extract_string(chunk_data, 'FieldName') AS INTEGER) for numeric comparisons.
Include doc_id and docnm_kwd for data rows, and alias each extracted field. Return SQL only."""
        user_prompt = f"Table: {table_name}\nJSON fields (exact case): {', '.join(json_field_names)}\nQuestion: {question}"
    elif doc_engine == "infinity":
        row_count_override = f"SELECT COUNT(*) AS rows FROM {table_name}" if is_row_count_question(question) else None
        sys_prompt = """You are a Database Administrator. Write SQL for a table with JSON 'chunk_data' column.

JSON Extraction: json_extract_string(chunk_data, '$.FieldName')
Numeric Cast: CAST(json_extract_string(chunk_data, '$.FieldName') AS INTEGER/FLOAT)
NULL Check: json_extract_isnull(chunk_data, '$.FieldName') == false

RULES:
1. Use EXACT field names (case-sensitive) from the list below
2. For SELECT: include doc_id, docnm, and json_extract_string() for requested fields
3. For COUNT: use COUNT(*) or COUNT(DISTINCT json_extract_string(...))
4. Add AS alias for extracted field names
5. DO NOT select 'content' field
6. Only add NULL check (json_extract_isnull() == false) in WHERE clause when:
   - Question asks to "show me" or "display" specific columns
   - Question mentions "not null" or "excluding null"
   - Add NULL check for count specific column
   - DO NOT add NULL check for COUNT(*) queries
7. json_extract_string() returns JSON-quoted strings ("value"), so WHERE comparisons MUST wrap values in double-quotes inside single-quotes (no spaces between quotes): '"value"' (e.g. WHERE json_extract_string(chunk_data, '$.name') = '"Alice"')
8. For partial text search, use LIKE with wildcards: '"%value%"' (e.g. WHERE json_extract_string(chunk_data, '$.name') LIKE '"%Alice%"')
9. Output ONLY the SQL, no explanations"""
        user_prompt = """Table: {}
Fields (EXACT case): {}
{}
Question: {}
Write SQL using json_extract_string() with exact field names. Include doc_id, docnm for data queries. Only SQL.""".format(
            table_name, ", ".join(json_field_names), "\n".join([f"  - {field}" for field in json_field_names]), question
        )
    elif doc_engine == "oceanbase":
        row_count_override = f"SELECT COUNT(*) AS rows FROM {table_name}" if is_row_count_question(question) else None
        sys_prompt = """You are a Database Administrator. Write SQL for a table with JSON 'chunk_data' column.

JSON Extraction: json_extract_string(chunk_data, '$.FieldName')
Numeric Cast: CAST(json_extract_string(chunk_data, '$.FieldName') AS INTEGER/FLOAT)
NULL Check: json_extract_isnull(chunk_data, '$.FieldName') == false

RULES:
1. Use EXACT field names (case-sensitive) from the list below
2. For SELECT: include doc_id, docnm_kwd, and json_extract_string() for requested fields
3. For COUNT: use COUNT(*) or COUNT(DISTINCT json_extract_string(...))
4. Add AS alias for extracted field names
5. DO NOT select 'content' field
6. Only add NULL check (json_extract_isnull() == false) in WHERE clause when:
   - Question asks to "show me" or "display" specific columns
   - Question mentions "not null" or "excluding null"
   - Add NULL check for count specific column
   - DO NOT add NULL check for COUNT(*) queries (COUNT(*) counts all rows including nulls)
7. Output ONLY the SQL, no explanations"""
        user_prompt = """Table: {}
Fields (EXACT case): {}
{}
Question: {}
Write SQL using json_extract_string() with exact field names. Include doc_id, docnm_kwd for data queries. Only SQL.""".format(
            table_name, ", ".join(json_field_names), "\n".join([f"  - {field}" for field in json_field_names]), question
        )
    elif doc_engine == "milvus":
        row_count_override = f"SELECT COUNT(*) AS rows FROM {table_name}" if is_row_count_question(question) else None
        sys_prompt = """You are a Database Administrator. Write SQL for a Milvus collection with JSON 'chunk_data' column.

Field Access: chunk_data["FieldName"]
String comparison: chunk_data["FieldName"] == 'value'
Numeric comparison: chunk_data["FieldName"] > 100

RULES:
1. Use EXACT field names (case-sensitive) from the list below
2. For SELECT: include doc_id, docnm_kwd, and chunk_data["field"] for requested fields
3. For COUNT: use COUNT(*) or COUNT(DISTINCT chunk_data["field"])
4. For SUM/AVG/MIN/MAX: use SUM(chunk_data["field"]) etc.
5. Add AS alias for chunk_data fields
6. DO NOT select 'content_with_weight' field
7. In WHERE clause use: chunk_data["field"] == 'value' or chunk_data["field"] > 100
8. Output ONLY the SQL, no explanations"""
        user_prompt = """Table: {}
Fields (EXACT case): {}
{}
Question: {}
Write SQL using chunk_data["field"] with exact field names. Include doc_id, docnm_kwd for data queries. Only SQL.""".format(
            table_name, ", ".join(json_field_names), "\n".join([f"  - {field}" for field in json_field_names]), question
        )
    else:
        row_count_override = None
        sys_prompt = """You are a Database Administrator. Write SQL queries.

RULES:
1. Use EXACT field names from the schema below (e.g., product_tks, not product)
2. Quote field names starting with digit: "123_field"
3. Add IS NOT NULL in WHERE clause when:
   - Question asks to "show me" or "display" specific columns
4. Include doc_id/docnm_kwd in non-aggregate statement
5. Output ONLY the SQL, no explanations"""
        user_prompt = """Table: {}
Available fields:
{}
Question: {}
Write SQL using exact field names above. Include doc_id, docnm_kwd for data queries. Only SQL.""".format(table_name, "\n".join([f"  - {k} ({v})" for k, v in field_map.items()]), question)

    tried_times = 0

    if len(kb_ids or []) > 1:
        sys_prompt += "\nFor non-aggregate queries, include kb_id in SELECT to identify each source dataset."

    async def get_table(custom_user_prompt: str | None = None) -> tuple[dict[str, Any] | None, str]:
        nonlocal sys_prompt, user_prompt, question, tried_times, row_count_override
        if row_count_override and custom_user_prompt is None:
            sql = row_count_override
        else:
            prompt = custom_user_prompt if custom_user_prompt is not None else user_prompt
            sql = await chat_mdl.async_chat(sys_prompt, [{"role": "user", "content": prompt}], {"temperature": 0.06}, **({"allow_tools": False} if research else {}))
        sql = normalize_sql(sql)
        sql = scoped_select(sql, table_name, [] if doc_engine == "infinity" else kb_ids or [], doc_ids, milvus=doc_engine == "milvus")
        tried_times += 1
        tbl = retrieve_table(sql)
        if tbl is None:
            logging.debug("use_sql: SQL retrieval failed (returned None)")
            return None, sql
        logging.debug("use_sql: SQL execution succeeded and returned %d rows", len(tbl.get("rows", [])))
        return tbl, sql

    async def repair_table_for_missing_source_columns(previous_sql: str) -> tuple[dict[str, Any] | None, str]:
        if doc_engine == "serenedb":
            repair_prompt = f"{user_prompt}\nPrevious SQL: {previous_sql}\nInclude doc_id and docnm_kwd. Keep the JSON keys unchanged."
        elif doc_engine in ("infinity", "oceanbase"):
            json_field_names = list(field_map.keys())
            repair_prompt = """Table name: {};
JSON fields available in 'chunk_data' column (use exact names):
{}

Question: {}
Previous SQL:
{}

The previous SQL result is missing required source columns for citations.
Rewrite SQL to keep the same query intent and include doc_id and {} in the SELECT list.
For extracted JSON fields, use json_extract_string(chunk_data, '$.field_name').
Return ONLY SQL.""".format(table_name, "\n".join([f"  - {field}" for field in json_field_names]), question, previous_sql, expected_doc_name_column)
        elif doc_engine == "milvus":
            json_field_names = list(field_map.keys())
            repair_prompt = """Table name: {};
JSON fields available in 'chunk_data' column (use exact names):
{}

Question: {}
Previous SQL:
{}

The previous SQL result is missing required source columns for citations.
Rewrite SQL to keep the same query intent and include doc_id and docnm_kwd in the SELECT list.
For extracted JSON fields, use chunk_data["field_name"] syntax.
Return ONLY SQL.""".format(table_name, "\n".join([f"  - {field}" for field in json_field_names]), question, previous_sql)
        else:
            repair_prompt = """Table name: {}
Available fields:
{}

Question: {}
Previous SQL:
{}

The previous SQL result is missing required source columns for citations.
Rewrite SQL to keep the same query intent and include doc_id and docnm_kwd in the SELECT list.
Return ONLY SQL.""".format(table_name, "\n".join([f"  - {k} ({v})" for k, v in field_map.items()]), question, previous_sql)
        if len(kb_ids or []) > 1:
            repair_prompt += "\nAlso include kb_id in SELECT to identify each source dataset."
        return await get_table(custom_user_prompt=repair_prompt)

    try:
        tbl, sql = await get_table()
        logging.debug("use_sql: Initial SQL execution SUCCESS")
    except Exception as e:
        logging.warning("use_sql: initial SQL execution failed (%s)", type(e).__name__)
        # Build engine-specific retry prompt
        if uses_chunk_data:
            if doc_engine == "serenedb":
                syntax_hint = "json_extract_string(chunk_data, 'field_name')"
            elif doc_engine in ("infinity", "oceanbase"):
                syntax_hint = "json_extract_string(chunk_data, '$.field_name')"
            else:
                syntax_hint = 'chunk_data["field_name"]'
            user_prompt = """
Table name: {};
JSON fields available in 'chunk_data' column (use these exact names in {}):
{}

Question: {}
Please write the SQL using {} with the field names from the list above. Only SQL, no explanations.

The SQL error you provided last time is as follows:
{}

Please correct the error and write SQL again using {} syntax with the correct field names. Only SQL, no explanations.
""".format(table_name, syntax_hint, "\n".join([f"  - {field}" for field in json_field_names]), question, syntax_hint, e, syntax_hint)
        else:
            user_prompt = """
Table name: {};
Table of database fields are as follows (use the field names directly in SQL):
{}

Question are as follows:
{}
Please write the SQL using the exact field names above, only SQL, without any other explanations or text.

The SQL error you provided last time is as follows:
{}

Please correct the error and write SQL again using the exact field names above, only SQL, without any other explanations or text.
""".format(table_name, "\n".join([f"{k} ({v})" for k, v in field_map.items()]), question, e)
        try:
            tbl, sql = await get_table()
            logging.debug("use_sql: Retry SQL execution SUCCESS")
        except Exception:
            logging.error("use_sql: Retry SQL execution also FAILED, returning None")
            return

    if tbl is None or "error" in tbl or "rows" not in tbl or len(tbl["rows"]) == 0:
        logging.warning("use_sql: No valid rows returned, returning None")
        return None

    if quote and not is_aggregate_sql(sql) and not has_source_columns(tbl.get("columns", [])):
        logging.warning("use_sql: requesting missing source columns")
        try:
            repaired_tbl, repaired_sql = await repair_table_for_missing_source_columns(sql)
            if repaired_tbl and len(repaired_tbl.get("rows", [])) > 0 and has_source_columns(repaired_tbl.get("columns", [])):
                tbl, sql = repaired_tbl, repaired_sql
                logging.info("use_sql: source-column repair succeeded")
            else:
                logging.warning("use_sql: repair did not provide all source columns")
        except Exception as e:
            logging.warning(f"use_sql: Source-column SQL repair failed, returning best-effort answer. Error: {e}")

    logging.debug(f"use_sql: Proceeding with {len(tbl['rows'])} rows to build answer")

    # Case-insensitive column index matching (aligned with ragflow)
    docid_idx = {ii for ii, c in enumerate(tbl["columns"]) if c["name"].lower() == "doc_id"}
    doc_name_idx = {ii for ii, c in enumerate(tbl["columns"]) if c["name"].lower() in ["docnm_kwd", "docnm"]}

    logging.debug(f"use_sql: All columns: {[(i, c['name']) for i, c in enumerate(tbl['columns'])]}")
    logging.debug(f"use_sql: docid_idx={docid_idx}, doc_name_idx={doc_name_idx}")

    kb_id_idx = {ii for ii, c in enumerate(tbl["columns"]) if c["name"].lower() in {"kb_id", "kb_id_kwd"}}
    column_idx = [ii for ii in range(len(tbl["columns"])) if ii not in (docid_idx | doc_name_idx | kb_id_idx)]

    # Helper: map column names to display names
    def map_column_name(col_name):
        if col_name.lower() == "count(star)":
            return "COUNT(*)"
        as_match = re.search(r"\s+AS\s+([^\s,)]+)", col_name, re.IGNORECASE)
        if as_match:
            alias = as_match.group(1).strip("\"'")
            if alias in field_map:
                return re.sub(r"(/.*|（[^（）]+）)", "", field_map[alias])
            for field_key, display_value in field_map.items():
                if field_key.lower() == alias.lower():
                    return re.sub(r"(/.*|（[^（）]+）)", "", display_value)
            return alias
        if col_name in field_map:
            return re.sub(r"(/.*|（[^（）]+）)", "", field_map[col_name])
        col_lower = col_name.lower()
        for field_key, display_value in field_map.items():
            if field_key.lower() == col_lower:
                return re.sub(r"(/.*|（[^（）]+）)", "", display_value)
        result = col_name
        for field_name, display_name in field_map.items():
            result = result.replace(field_name, display_name)
        result = re.sub(r"(/.*|（[^（）]+）)", "", result)
        return result

    show_source = bool(quote and docid_idx and doc_name_idx)
    columns = "|" + "|".join([map_column_name(tbl["columns"][i]["name"]) for i in column_idx]) + ("|Source|" if show_source else "|")
    line = "|" + "|".join(["------" for _ in range(len(column_idx))]) + ("|------|" if show_source else "|")

    # Build rows using dict-based access (robust against column order)
    rows = []
    for row_idx, r in enumerate(tbl["rows"]):
        row_dict = {tbl["columns"][i]["name"]: r[i] for i in range(len(tbl["columns"])) if i < len(r)}
        row_values = []
        for col_idx in column_idx:
            col_name = tbl["columns"][col_idx]["name"]
            value = row_dict.get(col_name, " ")
            row_values.append(remove_redundant_spaces(str(value)).replace("None", " "))
        if show_source:
            row_values.append(f" ##{row_idx}$$")
        row_str = "|" + "|".join(row_values) + "|"
        if re.sub(r"[ |]+", "", row_str):
            rows.append(row_str)
    rows = "\n".join(rows)
    rows = re.sub(r"T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+Z)?\|", "|", rows)

    if not quote:
        return {"answer": "\n".join([columns, line, rows]), "reference": {"chunks": [], "doc_aggs": []}, "prompt": sys_prompt}

    if not docid_idx or not doc_name_idx:
        logging.debug("use_sql: source columns unavailable")
        # For aggregate queries, fetch doc_id/docnm separately to provide source chunks
        if is_aggregate_sql(sql):
            answer = "\n".join([columns, line, rows])
            try:
                chunks_sql = source_select(sql, table_name, expected_doc_name_column, len(kb_ids or []) > 1, milvus=doc_engine == "milvus")
                chunks_tbl = retrieve_table(chunks_sql)
                if chunks_tbl and chunks_tbl.get("rows") and len(chunks_tbl["rows"]) > 0:
                    chunks_did_idx = next((i for i, c in enumerate(chunks_tbl["columns"]) if c["name"].lower() == "doc_id"), None)
                    chunks_dn_idx = next((i for i, c in enumerate(chunks_tbl["columns"]) if c["name"].lower() in ["docnm_kwd", "docnm"]), None)
                    if chunks_did_idx is not None and chunks_dn_idx is not None:
                        chunks = [_sql_reference_chunk(chunks_tbl["columns"], r, kb_ids) for r in chunks_tbl["rows"]]
                        doc_aggs = {}
                        for r in chunks_tbl["rows"]:
                            did, dn = r[chunks_did_idx], r[chunks_dn_idx]
                            if did not in doc_aggs:
                                doc_aggs[did] = {"doc_name": dn, "count": 0}
                            doc_aggs[did]["count"] += 1
                        doc_aggs_list = [{"doc_id": did, "doc_name": d["doc_name"], "count": d["count"]} for did, d in doc_aggs.items()]
                        logging.debug(f"use_sql: Returning aggregate answer with {len(chunks)} chunks from {len(doc_aggs)} documents")
                        return {"answer": answer, "reference": {"chunks": chunks, "doc_aggs": doc_aggs_list}, "prompt": sys_prompt}
            except Exception as e:
                logging.warning(f"use_sql: Failed to fetch chunks: {e}")
            return {"answer": answer, "reference": {"chunks": [], "doc_aggs": []}, "prompt": sys_prompt}
        return {"answer": "\n".join([columns, line, rows]), "reference": {"chunks": [], "doc_aggs": []}, "prompt": sys_prompt}

    docid_idx = next(iter(docid_idx))
    doc_name_idx = next(iter(doc_name_idx))
    doc_aggs = {}
    for r in tbl["rows"]:
        if r[docid_idx] not in doc_aggs:
            doc_aggs[r[docid_idx]] = {"doc_name": r[doc_name_idx], "count": 0}
        doc_aggs[r[docid_idx]]["count"] += 1

    result = {
        "answer": "\n".join([columns, line, rows]),
        "reference": {
            "chunks": [_sql_reference_chunk(tbl["columns"], r, kb_ids) for r in tbl["rows"]],
            "doc_aggs": [{"doc_id": did, "doc_name": d["doc_name"], "count": d["count"]} for did, d in doc_aggs.items()],
        },
        "prompt": sys_prompt,
    }
    logging.debug(f"use_sql: Returning answer with {len(result['reference']['chunks'])} chunks from {len(doc_aggs)} documents")
    return result


def tts(tts_mdl: TTSModel | None, text: str) -> str | None:
    if not tts_mdl or not text:
        return None
    text = clean_tts_text(text)
    if not text:
        return None
    return synthesize_with_cache(tts_mdl, text)


class _ThinkStreamState:
    def __init__(self) -> None:
        self.full_text = ""
        self.last_model_full = ""
        self.in_think = False
        self.close_pending = False
        self.pending_after_close = ""
        self.answer_buffer = ""
        self.marker_pending = ""


def _extract_visible_answer(text: str) -> str:
    """把流式累积的全文归一成最多一对 think 标签。

    模型可能吐出重复或未闭合的 ``<think>``/``</think>``；最终答案按最后一个
    ``</think>`` 切分，思考段与正文各自剥净标签后重组，思考段为空则只留正文。
    """
    text = text or ""
    if "</think>" not in text:
        return re.sub(r"</?think>", "", text)

    thought, answer = text.rsplit("</think>", 1)
    thought = re.sub(r"</?think>", "", thought).strip()
    answer = re.sub(r"</?think>", "", answer)
    if not thought:
        return answer
    return f"<think>{thought}</think>{answer}"


_THINK_MARKERS = ("<think>", "</think>")
_ThinkToken = tuple[Literal["text", "marker"], str]


def _partial_think_marker_suffix(value: str) -> int:
    lowered = value.lower()
    return max(
        (length for marker in _THINK_MARKERS for length in range(1, min(len(lowered), len(marker) - 1) + 1) if marker.startswith(lowered[-length:])),
        default=0,
    )


def _remove_think_markers(value: str) -> str:
    return re.sub(r"</?think>", "", value, flags=re.IGNORECASE)


def _emit_think_text(
    state: _ThinkStreamState,
    section: Literal["think", "answer"],
    value: str,
    *,
    min_tokens: int,
) -> str | None:
    if not value:
        return None
    # Reasoning is emitted immediately so a thinking UI remains responsive;
    # only user-visible answer text is coalesced.
    if section == "think":
        return value
    state.answer_buffer += value
    if num_tokens_from_string(state.answer_buffer) < min_tokens:
        return None
    output = state.answer_buffer
    state.answer_buffer = ""
    return output


def _flush_answer_buffer(state: _ThinkStreamState) -> str | None:
    if not state.answer_buffer:
        return None
    output = state.answer_buffer
    state.answer_buffer = ""
    return output


def _parse_think_chunk(
    state: _ThinkStreamState,
    pending: str,
    *,
    min_tokens: int,
) -> Iterator[_ThinkToken]:
    """Parse one logical model delta while preserving repeated close markers.

    Some reasoning providers append ``</think>`` to every reasoning delta and
    only reveal that the previous close was final when the next delta contains
    ordinary answer text. Delaying a close that lands at a delta boundary is
    therefore required to distinguish those synthetic closes from the real
    transition to the answer.
    """

    if state.close_pending and "</think>" not in pending.lower():
        state.close_pending = False
        state.in_think = False
        yield ("marker", "</think>")
        if state.pending_after_close:
            output = _emit_think_text(
                state,
                "answer",
                state.pending_after_close,
                min_tokens=min_tokens,
            )
            state.pending_after_close = ""
            if output is not None:
                yield ("text", output)
        answer_piece = _remove_think_markers(pending)
        if answer_piece:
            output = _emit_think_text(
                state,
                "answer",
                answer_piece,
                min_tokens=min_tokens,
            )
            if output is not None:
                yield ("text", output)
        return

    while pending:
        lowered = pending.lower()
        open_at = lowered.find("<think>")
        close_at = lowered.find("</think>")

        if open_at < 0 and close_at < 0:
            piece = _remove_think_markers(pending)
            if piece:
                section: Literal["think", "answer"] = "think" if state.in_think else "answer"
                output = _emit_think_text(
                    state,
                    section,
                    piece,
                    min_tokens=min_tokens,
                )
                if output is not None:
                    yield ("text", output)
            return

        if open_at >= 0 and (close_at < 0 or open_at < close_at):
            before = pending[:open_at]
            if before:
                section = "think" if state.in_think else "answer"
                output = _emit_think_text(
                    state,
                    section,
                    _remove_think_markers(before),
                    min_tokens=min_tokens,
                )
                if output is not None:
                    yield ("text", output)
            pending = pending[open_at + len("<think>") :]
            if not state.in_think:
                answer_piece = _flush_answer_buffer(state)
                if answer_piece is not None:
                    yield ("text", answer_piece)
                state.in_think = True
                yield ("marker", "<think>")
            continue

        before = pending[:close_at]
        after = pending[close_at + len("</think>") :]
        if before:
            section = "think" if state.in_think else "answer"
            output = _emit_think_text(
                state,
                section,
                _remove_think_markers(before),
                min_tokens=min_tokens,
            )
            if output is not None:
                yield ("text", output)
        after_visible = _remove_think_markers(after)
        if after_visible.strip():
            state.close_pending = False
            state.in_think = False
            yield ("marker", "</think>")
            pending = state.pending_after_close + after_visible
            state.pending_after_close = ""
            continue

        state.close_pending = True
        if after_visible:
            state.pending_after_close += after_visible
        break


async def _stream_with_think_delta(
    stream_iter: AsyncIterator[str],
    min_tokens: int = 16,
) -> AsyncIterator[tuple[Literal["text", "marker"], str, _ThinkStreamState]]:
    """Normalize cumulative or delta model chunks into ordered stream events.

    This is the typed local port of RAGFlow's June 2026 think-stream fixes,
    with marker-boundary buffering retained for providers that split XML tags.
    Dialog and Canvas/Agent must use this single parser so the two surfaces do
    not drift back to different reasoning semantics.
    """

    if min_tokens < 0:
        raise ValueError("min_tokens must be non-negative")

    state = _ThinkStreamState()
    async for chunk in stream_iter:
        if not chunk:
            continue
        if chunk.startswith(state.last_model_full):
            new_part = chunk[len(state.last_model_full) :]
            state.last_model_full = chunk
        else:
            new_part = chunk
            state.last_model_full += chunk
        if not new_part:
            continue
        state.full_text += new_part
        state.marker_pending += new_part
        if _partial_think_marker_suffix(state.marker_pending):
            continue
        pending = state.marker_pending
        state.marker_pending = ""
        for kind, value in _parse_think_chunk(
            state,
            pending,
            min_tokens=min_tokens,
        ):
            yield (kind, value, state)

    if state.marker_pending:
        for kind, value in _parse_think_chunk(
            state,
            state.marker_pending,
            min_tokens=min_tokens,
        ):
            yield (kind, value, state)
        state.marker_pending = ""

    if state.close_pending:
        state.close_pending = False
        state.in_think = False
        yield ("marker", "</think>", state)
    answer_piece = _flush_answer_buffer(state)
    if answer_piece is not None:
        yield ("text", answer_piece, state)
    if state.pending_after_close:
        yield ("text", state.pending_after_close, state)
        state.pending_after_close = ""


def _search_chat_model_reference(search_config: dict[str, Any], fallback: str | None) -> str | None:
    reference = search_config.get("chat_id", fallback)
    if reference is not None and not isinstance(reference, str):
        raise ValueError("Search chat model must be a string reference")
    return reference


def _require_search_answer(text: str) -> None:
    """Do not finalize or cite an empty or reasoning-only model response."""
    visible = text.rsplit("</think>", 1)[-1].split("<think>", 1)[0]
    if not visible.strip():
        raise RuntimeError("Search model returned no visible answer")


def ask(db: Session, question: str, kb_ids: list[str], tenant_id: str, chat_llm_name: str | None = None, search_config: dict[str, Any] | None = None) -> Generator[dict[str, Any], None, None]:
    if search_config is None:
        search_config = {}
    gen_conf = search_generation(search_config, summary=True)
    metadata_preferences = resolve_reference_metadata_preferences(None, search_config)
    doc_ids = search_config.get("doc_ids")
    rerank_mdl = None
    kb_ids = search_config.get("kb_ids", kb_ids)
    chat_llm_name = _search_chat_model_reference(search_config, chat_llm_name)
    rerank_id = search_config.get("rerank_id", "")
    meta_data_filter = search_config.get("meta_data_filter")

    kbs = KnowledgebaseService.get_by_ids(db, kb_ids)
    KnowledgebaseService.ensure_same_embedding_model(kbs, db=db)

    # all(空)=True 会把空 KB 误判成 KG，必须先确认非空
    is_knowledge_graph = bool(kbs) and all(kb.parser_id == ParserType.KG for kb in kbs)
    retriever = settings.retriever if not is_knowledge_graph else settings.kg_retriever

    embd_mdl = _dataset_embedding(db, kbs)
    chat_model_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.CHAT.value, chat_llm_name) if chat_llm_name else get_tenant_default_model_by_type(db, tenant_id, LLMType.CHAT)
    chat_mdl = LLMBundle(db, tenant_id, chat_model_config)
    if rerank_id:
        rerank_model_config = get_model_config_by_type_and_name(db, tenant_id, LLMType.RERANK.value, rerank_id)
        rerank_mdl = LLMBundle(db, tenant_id, rerank_model_config)
    max_tokens = chat_mdl.max_length
    tenant_ids = [kb.tenant_id for kb in kbs]

    if meta_data_filter:

        async def load_metadata() -> dict[str, Any]:
            return DocMetadataService.get_flatted_meta_by_kbs(db, kb_ids)

        async def filter_metadata(conditions: list[dict[str, Any]], logic: str) -> list[str] | None:
            return DocMetadataService.filter_doc_ids_by_meta_pushdown(db, kb_ids, conditions, logic)

        doc_ids = asyncio.run(apply_meta_data_filter(meta_data_filter, None, question, chat_mdl, doc_ids, metas_loader=load_metadata, metadata_filterer=filter_metadata))

    filter_exp = ""  # todo 暂时不提供权限过滤的查询，如果需要这边需要完善
    kb_names = [kb.name for kb in kbs]
    if is_knowledge_graph:
        # KGSearch.retrieval 与 Dealer.retrieval 签名不同，按全库统一约定位置传参
        ck = asyncio.run(settings.kg_retriever.retrieval(question, tenant_ids, kb_ids, embd_mdl, chat_mdl))
        kbinfos = {"chunks": [ck] if ck.get("content_with_weight") else [], "doc_aggs": []}
    else:
        kbinfos = asyncio.run(
            retriever.retrieval(
                question=question,
                filter_exp=filter_exp,
                embd_mdl=embd_mdl,
                tenant_id=tenant_ids,
                kb_names=kb_names,
                page=1,
                page_size=12,
                similarity_threshold=search_config.get("similarity_threshold", 0.1),
                vector_similarity_weight=search_config.get("vector_similarity_weight", 0.3),
                top=search_config.get("top_k", 1024),
                doc_ids=doc_ids,
                aggs=True,
                rerank_mdl=rerank_mdl,
                rank_feature=label_question(db, question, kbs),
                kb_ids=[kb.id for kb in kbs],
                search_mode=None,  # todo 无法传递应用里的配置，所以只能使用一种默认检索模式
            )
        )
    enrich_reference_metadata(db, kbinfos["chunks"], metadata_preferences)
    knowledges = kb_prompt(kbinfos, max_tokens)
    sys_prompt = PROMPT_JINJA_ENV.from_string(ASK_SUMMARY).render(knowledge="\n".join(knowledges))

    msg = [{"role": "user", "content": question}]

    def decorate_answer(answer: str) -> dict[str, Any]:
        nonlocal knowledges, kbinfos, sys_prompt
        idx = set()
        if embd_mdl is not None:
            asyncio.run(_hydrate_chunk_vectors(retriever, kbinfos["chunks"], kbs))
            answer, idx = retriever.insert_citations(answer, [ck["content_ltks"] for ck in kbinfos["chunks"]], [ck["vector"] for ck in kbinfos["chunks"]], embd_mdl, tkweight=0.7, vtweight=0.3)
        idx = {kbinfos["chunks"][int(i)]["doc_id"] for i in idx}
        recall_docs = [d for d in kbinfos["doc_aggs"] if d["doc_id"] in idx]
        if not recall_docs:
            recall_docs = kbinfos["doc_aggs"]
        kbinfos["doc_aggs"] = recall_docs
        refs = deepcopy(kbinfos)
        for c in refs["chunks"]:
            if c.get("vector"):
                del c["vector"]

        if answer.lower().find("invalid key") >= 0 or answer.lower().find("invalid api") >= 0:
            answer += " Please set LLM API-Key in 'User Setting -> Model providers -> API-Key'"
        refs["chunks"] = chunks_format(refs)
        return {"answer": answer, "reference": refs}

    answer = ""
    for ans in chat_mdl.chat_streamly(sys_prompt, msg, gen_conf):
        answer = ans
        yield {"answer": answer, "reference": {}}
    _require_search_answer(answer)
    yield decorate_answer(answer)


async def async_ask(
    db: AsyncSession, question: str, kb_ids: list[str], tenant_id: str, chat_llm_name: str | None = None, search_config: dict[str, Any] | None = None
) -> AsyncGenerator[dict[str, Any], None]:
    """异步版本的 ask（AsyncSession；遗留同步 service 经 run_sync 桥接）"""
    if search_config is None:
        search_config = {}
    search_config = validate_search_config(search_config)
    gen_conf = search_generation(search_config, summary=True)
    metadata_preferences = resolve_reference_metadata_preferences(None, search_config)
    doc_ids = search_config.get("doc_ids")
    rerank_mdl = None
    kb_ids = search_config.get("kb_ids", kb_ids)
    chat_llm_name = _search_chat_model_reference(search_config, chat_llm_name)
    rerank_id = search_config.get("rerank_id", "")
    meta_data_filter = search_config.get("meta_data_filter")

    for selected_id in kb_ids:
        if not await db.run_sync(lambda s, identifier=selected_id: KnowledgebaseService.accessible(s, identifier, tenant_id)):  # TODO(async-phase4)
            raise PermissionError("No authorization for the selected dataset.")

    kbs = await db.run_sync(lambda s: KnowledgebaseService.get_by_ids(s, kb_ids))  # TODO(async-phase4)
    if not kbs:
        error = "No KB selected" if not kb_ids else "The selected KB is not valid"
        yield {"answer": "**ERROR**: " + error, "reference": {}, "final": True}
        return
    await db.run_sync(lambda s: KnowledgebaseService.ensure_same_embedding_model(kbs, db=s))  # TODO(async-phase4)

    is_knowledge_graph = all(kb.parser_id == ParserType.KG for kb in kbs)
    retriever = settings.retriever if not is_knowledge_graph else settings.kg_retriever

    embd_mdl = await db.run_sync(lambda s: _dataset_embedding(s, kbs, detached=True))  # TODO(async-phase4)
    chat_model_config = await db.run_sync(  # TODO(async-phase4)
        lambda s: get_model_config_by_type_and_name(s, tenant_id, LLMType.CHAT.value, chat_llm_name) if chat_llm_name else get_tenant_default_model_by_type(s, tenant_id, LLMType.CHAT)
    )
    chat_mdl = await db.run_sync(lambda s: detached_bundle(s, tenant_id, chat_model_config))  # TODO(async-phase4)
    if rerank_id:
        rerank_model_config = await db.run_sync(lambda s: get_model_config_by_type_and_name(s, tenant_id, LLMType.RERANK.value, rerank_id))  # TODO(async-phase4)
        rerank_mdl = await db.run_sync(lambda s: detached_bundle(s, tenant_id, rerank_model_config))  # TODO(async-phase4)
    max_tokens = chat_mdl.max_length
    tenant_ids = [kb.tenant_id for kb in kbs]

    if meta_data_filter:

        async def load_metadata() -> dict[str, Any]:
            return await db.run_sync(lambda s: DocMetadataService.get_flatted_meta_by_kbs(s, kb_ids))  # TODO(async-phase4)

        doc_ids = await apply_meta_data_filter(
            meta_data_filter,
            None,
            question,
            chat_mdl,
            doc_ids,
            metas_loader=load_metadata,
            metadata_filterer=lambda conditions, logic: DocMetadataService.filter_doc_ids_by_meta_pushdown_async(db, kb_ids, conditions, logic),
        )

    filter_exp = ""
    kb_names = [kb.name for kb in kbs]
    if is_knowledge_graph:
        # KGSearch.retrieval 与 Dealer.retrieval 签名不同，按全库统一约定位置传参
        ck = await settings.kg_retriever.retrieval(question, tenant_ids, kb_ids, embd_mdl, chat_mdl)
        kbinfos = {"chunks": [ck] if ck.get("content_with_weight") else [], "doc_aggs": []}
    else:
        rank_feature = await db.run_sync(lambda s: label_question(s, question, kbs))  # TODO(async-phase4)
        kbinfos = await retriever.retrieval(
            question=question,
            filter_exp=filter_exp,
            embd_mdl=embd_mdl,
            tenant_id=tenant_ids,
            kb_names=kb_names,
            page=1,
            page_size=12,
            similarity_threshold=search_config.get("similarity_threshold", 0.1),
            vector_similarity_weight=search_config.get("vector_similarity_weight", 0.3),
            top=search_config.get("top_k", 1024),
            doc_ids=doc_ids,
            aggs=True,
            rerank_mdl=rerank_mdl,
            rank_feature=rank_feature,
            kb_ids=[kb.id for kb in kbs],
            search_mode=saved_search_mode(search_config) if embd_mdl is not None else {"sparse": {}},
        )

    await enrich_reference_metadata_async(db, kbinfos["chunks"], metadata_preferences)
    knowledges = kb_prompt(kbinfos, max_tokens)
    sys_prompt = PROMPT_JINJA_ENV.from_string(ASK_SUMMARY).render(knowledge="\n".join(knowledges))

    msg = [{"role": "user", "content": question}]

    def decorate_answer(answer: str) -> dict[str, Any]:
        nonlocal knowledges, kbinfos, sys_prompt
        idx = set()
        if embd_mdl is not None:
            answer, idx = retriever.insert_citations(
                answer,
                [ck["content_ltks"] for ck in kbinfos["chunks"]],
                [ck["vector"] for ck in kbinfos["chunks"]],
                embd_mdl,
                tkweight=1 - search_config.get("vector_similarity_weight", 0.3),
                vtweight=search_config.get("vector_similarity_weight", 0.3),
            )
        idx = {kbinfos["chunks"][int(i)]["doc_id"] for i in idx}
        recall_docs = [d for d in kbinfos["doc_aggs"] if d["doc_id"] in idx]
        if not recall_docs:
            recall_docs = kbinfos["doc_aggs"]
        kbinfos["doc_aggs"] = recall_docs
        refs = deepcopy(kbinfos)
        for c in refs["chunks"]:
            if c.get("vector"):
                del c["vector"]

        if answer.lower().find("invalid key") >= 0 or answer.lower().find("invalid api") >= 0:
            answer += " Please set LLM API-Key in 'User Setting -> Model providers -> API-Key'"
        refs["chunks"] = chunks_format(refs)
        return {"answer": answer, "reference": refs}

    stream_iter = chat_mdl.async_chat_streamly_delta(sys_prompt, msg, gen_conf)
    last_state = None
    async for kind, value, state in _stream_with_think_delta(stream_iter):
        last_state = state
        if kind == "marker":
            flags = {"start_to_think": True} if value == "<think>" else {"end_to_think": True}
            yield {"answer": "", "reference": {}, "final": False, **flags}
            continue
        yield {"answer": value, "reference": {}, "final": False}
    full_answer = last_state.full_text if last_state else ""
    _require_search_answer(full_answer)
    # citation finalize：同步 embedding HTTP + 自开连接记账，不持有请求 Session
    # （bundles 已剥离 facade），整段外移工作线程，避免阻塞事件循环
    if embd_mdl is not None:
        await _hydrate_chunk_vectors(retriever, kbinfos["chunks"], kbs)
    final = await asyncio.to_thread(decorate_answer, _extract_visible_answer(full_answer))
    final["final"] = True
    yield final


async def gen_mindmap(db: AsyncSession, question: str, kb_ids: list[str], tenant_id: str, search_config: dict[str, Any] | None = None) -> dict[str, Any]:
    if search_config is None:
        search_config = {}
    meta_data_filter = search_config.get("meta_data_filter", {})
    doc_ids = search_config.get("doc_ids")
    rerank_id = search_config.get("rerank_id", "")
    rerank_mdl = None
    kbs = await db.run_sync(lambda s: KnowledgebaseService.get_by_ids(s, kb_ids))  # TODO(async-phase4)
    if not kbs:
        return {"error": "No KB selected"}
    await db.run_sync(lambda s: KnowledgebaseService.ensure_same_embedding_model(kbs, db=s))  # TODO(async-phase4)
    tenant_ids = [kb.tenant_id for kb in kbs]
    kb_names = [kb.name for kb in kbs]

    embd_mdl = await db.run_sync(lambda s: _dataset_embedding(s, kbs, detached=True))  # TODO(async-phase4)
    chat_id = search_config.get("chat_id", "")
    if chat_id != "":
        from api.db.db_models import TenantModel
        from api.db.model_contract import parse_model_id

        if parse_model_id(chat_id) is None:
            raise ValueError("Invalid search model reference.")
        # Only a deleted registration may select the owner's default. A
        # tenant-scoped lookup can also miss foreign or inactive bindings.
        if await db.scalar(select(TenantModel.id).where(TenantModel.id == chat_id)) is None:
            chat_id = ""
    if chat_id:
        chat_model_config = await db.run_sync(lambda s: get_model_config_by_type_and_name(s, tenant_id, LLMType.CHAT.value, chat_id))  # TODO(async-phase4)
    else:
        chat_model_config = await db.run_sync(lambda s: get_tenant_default_model_by_type(s, tenant_id, LLMType.CHAT))  # TODO(async-phase4)
    chat_mdl = await db.run_sync(lambda s: detached_bundle(s, tenant_id, chat_model_config))  # TODO(async-phase4)
    if rerank_id:
        rerank_model_config = await db.run_sync(lambda s: get_model_config_by_type_and_name(s, tenant_id, LLMType.RERANK.value, rerank_id))  # TODO(async-phase4)
        rerank_mdl = await db.run_sync(lambda s: detached_bundle(s, tenant_id, rerank_model_config))  # TODO(async-phase4)

    if meta_data_filter:

        async def load_metadata() -> dict[str, Any]:
            return await db.run_sync(lambda s: DocMetadataService.get_flatted_meta_by_kbs(s, kb_ids))  # TODO(async-phase4)

        doc_ids = await apply_meta_data_filter(
            meta_data_filter,
            None,
            question,
            chat_mdl,
            doc_ids,
            metas_loader=load_metadata,
            metadata_filterer=lambda conditions, logic: DocMetadataService.filter_doc_ids_by_meta_pushdown_async(db, kb_ids, conditions, logic),
        )

    rank_feature = await db.run_sync(lambda s: label_question(s, question, kbs))  # TODO(async-phase4)
    ranks = await settings.retriever.retrieval(
        question=question,
        filter_exp="",
        embd_mdl=embd_mdl,
        tenant_id=tenant_ids,
        kb_names=kb_names,
        page=1,
        page_size=12,
        similarity_threshold=search_config.get("similarity_threshold", 0.2),
        vector_similarity_weight=search_config.get("vector_similarity_weight", 0.3),
        top=search_config.get("top_k", 1024),
        doc_ids=doc_ids,
        aggs=False,
        rerank_mdl=rerank_mdl,
        rank_feature=rank_feature,
        kb_ids=[kb.id for kb in kbs],
    )
    mindmap = MindMapExtractor(chat_mdl)
    contents = [c.get("content_with_weight") or c.get("text") for c in ranks["chunks"]]
    contents = [c for c in contents if isinstance(c, str) and c]
    mind_map = await mindmap(contents)
    return mind_map.output
