import os
import time

# Set this before the earliest parser/LLM import; preserve an explicit operator choice.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
start_ts = time.time()

import asyncio
import concurrent.futures
import copy
import faulthandler
import json
import logging
import random
import re
import signal
import socket
import sys
import threading
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from datetime import datetime
from functools import partial
from multiprocessing.context import TimeoutError as ProcessTimeoutError
from timeit import default_timer as timer
from typing import Any, Protocol, runtime_checkable

import numpy as np
import xxhash
from pymilvus import DataType
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import NoResultFound

from api.db.db_models import Memory, Task, db_connection
from api.db.joint_services.memory_message_service import handle_save_to_memory_task, memory_for_task
from api.db.joint_services.memory_write_runtime import MemoryTaskPending, handle_coordinated_task, supports_coordinated_writes
from api.db.joint_services.tenant_model_service import get_model_config_by_id, get_model_config_by_type_and_name, get_tenant_default_model_by_type, rebind_model_config
from api.db.memory_writer_models import MemoryWriterAdmission
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.document_service import DocumentService
from api.db.services.document_status_service import SourceChunkWriteError, finish_status_write, insert_source_chunks
from api.db.services.document_task_service import (
    SupersededDocumentTask,
    discard_task_chunks,
    increment_task_document,
    put_task_image,
    record_task_pipeline,
    write_task_metadata,
    write_task_table_metadata,
)
from api.db.services.file2document_service import File2DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.llm_service import LLMBundle, llm_bundle_scope
from api.db.services.pipeline_operation_log_service import PipelineOperationLogService
from api.db.services.task_service import CANVAS_DEBUG_DOC_ID, GRAPH_RAPTOR_FAKE_DOC_ID, TaskService, has_canceled
from common import settings
from common.asyncio_utils import finish_owned_work
from common.config_utils import show_configs
from common.connection_utils import timeout
from common.constants import (
    MAXIMUM_TASK_PAGE_NUMBER,
    PAGERANK_FLD,
    PIPELINE_SPECIAL_PROGRESS_FREEZE_TASK_TYPES,
    STRUCTURE_TASKS,
    SVR_CONSUMER_GROUP_NAME,
    TAG_FLD,
    LLMType,
    ParserType,
    PipelineTaskType,
)
from common.doc_store.doc_store_base import OrderByExpr
from common.exceptions import TaskCanceledException
from common.file_utils import get_project_base_directory
from common.graphrag_config import GraphRAGExecutionConfig
from common.log_ctx import bind_log_context, clear_log_context
from common.log_utils import init_root_logger
from common.metadata_utils import build_metadata_config, turn2jsonschema, update_metadata_to
from common.misc_utils import thread_pool_exec
from common.raptor_config import ParserRaptorSettings, RaptorSettings
from common.signal_utils import start_tracemalloc_and_snapshot, stop_tracemalloc
from common.string_utils import split_and_sanitize_terms, truncate_utf8_bytes
from common.token_utils import embedding_token_count, num_tokens_from_string, truncate_for_embedding
from common.versions import get_multirag_version
from core.app import audio, book, email, laws, manual, naive, one, paper, picture, presentation, qa, resume, table, tag
from core.flow.parser.pdf_chunk_metadata import finalize_pdf_chunk
from core.graphrag.utils import chat_limiter, get_llm_cache, get_tags_from_cache, set_llm_cache, set_tags_to_cache
from core.nlp import concat_img, rag_tokenizer, search
from core.prompts.generator import content_tagging, gen_metadata, keyword_extraction, question_proposal, run_toc_from_text
from core.svr import executor_metrics
from core.svr.task_executor_limiter import chunk_limiter, embed_limiter, kg_limiter, minio_limiter, task_limiter
from core.svr.worker_cli import parse_worker_args
from core.utils.base64_image import image2id
from core.utils.raptor_migration import replace_raptor_summaries, summary_rows
from core.utils.raptor_utils import (
    RAPTOR_TREE_BUILDER,
    WATERSHED_METHOD,
    _as_extra_dict,
    collect_raptor_methods,
    get_skip_reason,
    make_raptor_summary_chunk_id,
    should_skip_raptor,
)
from core.utils.redis_conn import REDIS_CONN, RedisDistributedLock
from core.utils.table_metadata import TABLE_ROW_KEY, collect_table_metadata, merge_table_parser_config_from_kb
from core.utils.task_runtime import finish_runtime
from deepdoc.parser.utils import extract_pdf_outlines

BATCH_SIZE = 64


def delete_chunks_by_doc_id(collection_name: str, doc_id: str, kb_id: str = "") -> int:
    """
    兼容不同数据库的删除操作辅助函数

    Args:
        collection_name: 集合/索引名称
        doc_id: 文档ID
        kb_id: 知识库ID (ES/OpenSearch 需要)

    Returns:
        删除的记录数
    """
    db_type = settings.docStoreConn.db_type()
    try:
        if db_type == "milvus":
            # Milvus 使用 filter 参数
            return settings.docStoreConn.delete(condition={"doc_id": doc_id}, index_name=collection_name, dataset_id=kb_id)
        else:
            # ES/OpenSearch/Infinity 使用 condition, index_name, knowledgebase_id 参数
            return settings.docStoreConn.delete({"doc_id": doc_id}, collection_name, kb_id)
    except Exception as e:
        logging.warning(f"delete_chunks_by_doc_id failed for {db_type}: {e}")
        return 0


def doc_store_exists(collection_name: str, kb_id: str = "") -> bool:
    """
    统一判断 doc store 中集合/索引是否存在。

    - Milvus: 使用 has_collection
    - 其他存储: 使用 index_exist(index_name, kb_id)
    """
    db_type = settings.docStoreConn.db_type()
    if db_type == "milvus":
        return bool(settings.docStoreConn.has_collection(collection_name))
    return bool(settings.docStoreConn.index_exist(collection_name, kb_id))


def _pipeline_payload(output: dict[str, Any]) -> tuple[str, Any]:
    # Saved parser forms can declare empty slots for every output format.
    # Prefer the selected format, then fall back to legacy field priority.
    formats = ("chunks", "json", "markdown", "text", "html")
    selected = output.get("output_format")
    if selected not in formats:
        selected = next((key for key in formats if key in output), "")
    return selected, output.get(selected)


def _normalize_pipeline_output_chunks(output: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    embedding_token_consumption = output.get("embedding_token_consumption", 0)
    selected, payload = _pipeline_payload(output)
    if selected in ("chunks", "json"):
        chunks = payload
    else:
        chunks = [{"text": payload}] if selected and payload else []

    if not chunks or not isinstance(chunks, list):
        return [], embedding_token_consumption
    normalized = copy.deepcopy(chunks)
    for chunk in normalized:
        if not isinstance(chunk, dict):
            continue
        # Optional canvas outputs can explicitly contain null. Treat these
        # aliases as absent, so validation still requires a real text body.
        for key in ("text", "content_with_weight"):
            if chunk.get(key) is None:
                chunk.pop(key, None)
        if chunk.get("toc_kwd") == "toc" and chunk.get("toc") == chunk.get("content_with_weight"):
            # The extractor exposes `toc` to pipeline consumers. Indexes use `content_with_weight`.
            chunk.pop("toc", None)
    return normalized, embedding_token_consumption


FACTORY = {
    "general": naive,
    ParserType.NAIVE.value: naive,
    ParserType.PAPER.value: paper,
    ParserType.BOOK.value: book,
    ParserType.PRESENTATION.value: presentation,
    ParserType.MANUAL.value: manual,
    ParserType.LAWS.value: laws,
    ParserType.QA.value: qa,
    ParserType.TABLE.value: table,
    ParserType.RESUME.value: resume,
    ParserType.PICTURE.value: picture,
    ParserType.ONE.value: one,
    ParserType.AUDIO.value: audio,
    ParserType.EMAIL.value: email,
    ParserType.KG.value: naive,
    ParserType.TAG.value: tag,
}

TASK_TYPE_TO_PIPELINE_TASK_TYPE = {
    "dataflow": PipelineTaskType.PARSE,
    "raptor": PipelineTaskType.RAPTOR,
    "graphrag": PipelineTaskType.GRAPH_RAG,
    "mindmap": PipelineTaskType.MINDMAP,
    **STRUCTURE_TASKS,
    "skill": PipelineTaskType.SKILL,
    "wiki": PipelineTaskType.ARTIFACT,
    "memory": PipelineTaskType.MEMORY,
    # analyze_v2 不需要记录 pipeline 操作日志（直传文件，无 Document 记录）
}

UNACKED_ITERATOR = None
_MEMORY_RETRY_PENDING = False


class _MemoryTaskTimer(executor_metrics.TaskTimer):
    """Pending memory publication is neither completed nor failed work."""

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: object) -> None:
        if exc_type is not None and issubclass(exc_type, MemoryTaskPending):
            return
        super().__exit__(exc_type, exc, tb)


CONSUMER_NO = "0"
CONSUMER_NAME = "task_executor_" + CONSUMER_NO
BOOT_AT = datetime.now().astimezone().isoformat(timespec="milliseconds")
PENDING_TASKS = 0
LAG_TASKS = 0
DONE_TASKS = 0
FAILED_TASKS = 0

CURRENT_TASKS = {}

WORKER_HEARTBEAT_TIMEOUT = int(os.environ.get("WORKER_HEARTBEAT_TIMEOUT", "120"))
stop_event = threading.Event()


def signal_handler(sig, frame):
    logging.info("Received interrupt signal, shutting down...")
    stop_event.set()
    time.sleep(1)
    sys.exit(0)


def set_progress(db: Session, task_id, from_page=0, to_page=-1, prog=None, msg="Processing...", enable_sse=False):
    """
    更新任务进度（支持双写模式）

    Args:
        db: 数据库会话
        task_id: 任务ID
        from_page: 起始页
        to_page: 结束页
        prog: 进度值（0-1，-1表示失败）
        msg: 进度消息
        enable_sse: 是否同时发送 SSE 事件到 Redis Stream（默认 False，保持向后兼容）
    """
    try:
        if prog is not None and prog < 0:
            msg = "[ERROR]" + msg
        cancel = has_canceled(task_id)

        if cancel:
            msg += " [Canceled]"
            prog = -1

        if to_page > 0:
            if msg:
                if from_page < to_page:
                    msg = f"Page({from_page + 1}~{to_page + 1}): " + msg
        if msg:
            msg = datetime.now().strftime("%H:%M:%S") + " " + msg
        d = {"progress_msg": msg}
        if prog is not None:
            d["progress"] = prog

        # 1. 更新数据库（必须，供轮询查询）
        TaskService.update_progress(db, task_id, d)
        db.commit()

        # 2. 发送 SSE 事件到 Redis（可选，供实时推送）
        if enable_sse and prog is not None:
            try:
                # 确定事件类型
                if prog == 1.0:
                    event_type = "complete"
                elif prog < 0:
                    event_type = "error"
                else:
                    event_type = "progress"

                # 提取纯消息（去掉时间戳前缀）
                clean_msg = msg.split(" ", 1)[1] if " " in msg else msg

                # 构建事件数据
                event_data = {"progress": prog, "message": clean_msg}

                # 如果是完成事件，包含完整结果
                if event_type == "complete":
                    try:
                        # 从数据库读取完整结果
                        task = TaskService.get_by_id(db, task_id)
                        if task and task.chunk_ids:
                            task_data = json.loads(task.chunk_ids)
                            result = task_data.get("result")
                            if result:
                                event_data["result"] = result
                                logging.info(f"SSE complete event includes result for task {task_id}")
                    except Exception as e:
                        logging.warning(f"Failed to include result in SSE complete event: {e}")

                # 发送到 Redis Stream
                REDIS_CONN.xadd_sse_event(
                    task_id=task_id,
                    event_type=event_type,
                    data=event_data,  # 使用包含 result 的完整数据
                )
            except Exception as e:
                # SSE 发送失败不影响主流程
                logging.warning(f"Failed to send SSE event: {e}")

        db.close()
        if cancel:
            raise TaskCanceledException(msg)
        logging.info(f"set_progress({task_id}), progress: {prog}, progress_msg: {msg}, enable_sse: {enable_sse}")
    except TaskCanceledException:
        raise
    except NoResultFound:
        logging.warning("set_progress(%s): 记录不存在，无法更新进度", task_id)
    except Exception as e:
        logging.exception(f"set_progress({task_id}), progress: {prog}, progress_msg: {msg}, got exception: {e}")


def _fail_dataflow_preview(task: dict[str, Any], *, cancelled: bool) -> None:
    """Publish a terminal even for failures before the first component runs."""
    key = f"{task['dataflow_id']}-{task['id']}-logs"
    traces = json.loads(REDIS_CONN.get(key) or "[]")
    if traces and traces[-1]["component_id"] == "END":
        return
    message = "[CANCEL] Dataflow cancelled." if cancelled else "[ERROR] Dataflow preview failed."
    trace = {"progress": -1, "message": message, "datetime": datetime.now().strftime("%H:%M:%S"), "timestamp": timer(), "elapsed_time": 0}
    traces.append({"component_id": "END", "trace": [trace]})
    if not REDIS_CONN.set_obj(key, traces, 60 * 30):
        raise ConnectionError("Dataflow failure could not be stored.")


class _DocumentClaim(ExitStack):
    task_id: str | None = None

    def acquire(self, db: Session, task_id: str) -> bool:
        guard = self.enter_context(Session(db.get_bind().engine))
        if not guard.scalar(sql_text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"document-delivery:{task_id}"}):
            return False
        self.task_id = task_id
        return True


async def collect(db: Session, *, claims: _DocumentClaim | None = None) -> tuple[Any, Any]:
    global CONSUMER_NAME, DONE_TASKS, FAILED_TASKS
    global UNACKED_ITERATOR, _MEMORY_RETRY_PENDING

    # Revisit deferred work only after other admitted tasks leave this worker.
    # Rescanning while a document task is active could execute it a second time.
    if _MEMORY_RETRY_PENDING and not CURRENT_TASKS:
        UNACKED_ITERATOR = None
        _MEMORY_RETRY_PENDING = False

    svr_queue_names = settings.get_svr_queue_names()
    redis_msg = None
    try:
        if not UNACKED_ITERATOR:
            UNACKED_ITERATOR = REDIS_CONN.get_unacked_iterator(svr_queue_names, SVR_CONSUMER_GROUP_NAME, CONSUMER_NAME)
        try:
            redis_msg = next(UNACKED_ITERATOR)
        except StopIteration:
            for svr_queue_name in svr_queue_names:
                redis_msg = REDIS_CONN.queue_consumer(svr_queue_name, SVR_CONSUMER_GROUP_NAME, CONSUMER_NAME)
                if redis_msg:
                    break
    except Exception as e:
        logging.exception(f"collect got exception: {e}")
        return None, None

    if not redis_msg:
        return None, None
    msg = redis_msg.get_message()
    if not msg:
        logging.error(f"collect got empty message of {redis_msg.get_msg_id()}")
        redis_msg.ack()
        return None, None

    canceled = False
    task_type = msg.get("task_type", "")

    structure_task = None
    if task_type in STRUCTURE_TASKS:
        from api.db.services.dataset_structure_service import admit_structure

        structure_task = admit_structure(db, msg)
        db.commit()
        if not structure_task:
            redis_msg.ack()
            return None, None
    elif task_type in {"skill", "wiki"}:
        from api.db.services.compilation_task_service import admit_compilation

        admitted = admit_compilation(db, msg)
        db.commit()
        if not admitted:
            redis_msg.ack()
            return None, None

    if dataset_id := msg.get("dataset_commit_id"):
        # The producer publishes while holding this dataset row FOR UPDATE.
        # Wait for its commit before admitting the task (or ACK its rollback).
        from api.db.db_models import Document, Knowledgebase

        db.execute(select(Knowledgebase.id).where(Knowledgebase.id == dataset_id).with_for_update(read=True)).first()
        belongs = db.scalar(select(Task.id).join(Document, Task.doc_id == Document.id).where(Task.id == msg["id"], Document.kb_id == dataset_id))
        db.commit()
        if belongs is None:
            redis_msg.ack()
            return None, None

    # A delivery can be reclaimed while its worker is still writing. Keep
    # ownership across all of get_task's and the pipeline's independent
    # commits. PostgreSQL releases the guard if the worker disconnects.
    document_job = task_type in ("", "dataflow", "dataflow_rerun") and msg.get("doc_id") not in (GRAPH_RAPTOR_FAKE_DOC_ID, CANVAS_DEBUG_DOC_ID)
    if (document_job or structure_task) and claims is not None:
        if not claims.acquire(db, msg["id"]):
            # It may be the same stream entry. Never ACK another worker's
            # attempt. Revisit after the active task has committed.
            _MEMORY_RETRY_PENDING = True
            return None, None

    # A worker can die after committing its result but before XACK. Reading a
    # completed document task through get_task() would reset progress and run
    # parsing/index writes again. Preserve the committed result on redelivery.
    if task_type not in {"analyze_v2", PipelineTaskType.MEMORY.lower()}:
        completed = TaskService.get_by_id(db, msg["id"])
        if task_type == "dataflow" and completed is not None and completed.doc_id == CANVAS_DEBUG_DOC_ID and completed.progress < 0:
            _fail_dataflow_preview(msg, cancelled=has_canceled(msg["id"]))
            redis_msg.ack()
            FAILED_TASKS += 1
            return None, None
        if document_job and completed is not None and completed.progress < 0:
            redis_msg.ack()
            FAILED_TASKS += 1
            return None, None
        if completed is not None and completed.progress >= 1:
            redis_msg.ack()
            DONE_TASKS += 1
            return None, None

    if structure_task:
        task = structure_task
    elif msg.get("doc_id", "") in [GRAPH_RAPTOR_FAKE_DOC_ID, CANVAS_DEBUG_DOC_ID]:
        # Redis消息已包含fake_doc_id和doc_ids，先使用它
        task = msg

        if task.get("task_type") in PIPELINE_SPECIAL_PROGRESS_FREEZE_TASK_TYPES:
            # 尝试从数据库获取完整配置（tenant_id, parser_config等）
            db_task = TaskService.get_task(db, msg["id"], msg.get("doc_ids", []))

            if db_task:
                # 成功获取数据库配置，合并数据
                task = db_task
                if task:
                    task["doc_id"] = msg["doc_id"]
                    task["doc_ids"] = msg.get("doc_ids", []) or []
                # Redis消息中的这两个字段需要覆盖数据库的
                task["doc_id"] = msg["doc_id"]  # 保持使用fake_doc_id
                task["doc_ids"] = msg.get("doc_ids", []) or []  # 文档列表
                logging.info(f"Task {msg['id']}: merged DB config with Redis message (doc_id={task['doc_id']}, doc_ids count={len(task['doc_ids'])})")
            elif dataset_id or task_type in {"skill", "wiki"}:
                redis_msg.ack()
                return None, None
            else:
                # 数据库获取失败，使用Redis消息（已包含必要字段）
                logging.warning(f"Task {msg['id']}: failed to get from DB, using Redis message data")
                # 确保doc_ids字段存在
                if "doc_ids" not in task:
                    task["doc_ids"] = []
    elif task_type == "analyze_v2":
        # analyze_v2 任务特殊处理：直接从 Task 表获取，不 JOIN Document
        # 因为可能是直传文件，没有对应的 Document 记录
        from api.db.db_models import Task as TaskModel

        task_record = db.query(TaskModel).filter(TaskModel.id == msg["id"]).first()

        if task_record:
            # 解析 chunk_ids 获取配置信息
            task_data = json.loads(task_record.chunk_ids) if task_record.chunk_ids else {}
            config = task_data.get("config", {})
            kb_id = task_data.get("kb_id")
            user_id = task_data.get("user_id")

            # 构建 task 字典
            task = {
                "id": task_record.id,
                "doc_id": task_record.doc_id,
                "from_page": task_record.from_page,
                "to_page": task_record.to_page,
                "retry_count": task_record.retry_count,
                "task_type": task_type,
                "chunk_ids": task_record.chunk_ids,
            }

            # 如果有 kb_id，尝试获取相关配置
            if kb_id:
                try:
                    from api.db.db_models import Knowledgebase, Tenant

                    kb_record = db.query(Knowledgebase, Tenant).join(Tenant, Knowledgebase.tenant_id == Tenant.id).filter(Knowledgebase.id == kb_id).first()

                    if kb_record:
                        kb, tenant = kb_record
                        task["kb_id"] = kb.id
                        task["tenant_id"] = tenant.id
                        task["language"] = kb.language
                        task["embd_id"] = kb.tenant_embd_id or kb.embd_id
                        task["llm_id"] = tenant.tenant_llm_id or tenant.llm_id
                        task["parser_id"] = kb.parser_id
                        task["parser_config"] = kb.parser_config
                        logging.info(f"Task {msg['id']}: loaded kb config (kb_id={kb_id}, tenant_id={tenant.id})")
                except Exception as e:
                    logging.warning(f"Task {msg['id']}: failed to load kb config: {e}")

            # 如果没有 kb_id 或获取失败，使用用户的默认配置
            if "tenant_id" not in task and user_id:
                try:
                    from api.db.db_models import Tenant, UserTenant

                    # User 没有 tenant_id，需要通过 UserTenant 关联表查询
                    user_tenant = (
                        db.query(UserTenant, Tenant)
                        .join(Tenant, UserTenant.tenant_id == Tenant.id)
                        .filter(
                            UserTenant.user_id == user_id,
                            UserTenant.status == "1",  # 有效状态
                        )
                        .first()
                    )

                    if user_tenant:
                        ut, tenant = user_tenant
                        task["tenant_id"] = tenant.id
                        task["language"] = "Chinese"  # 默认中文
                        task["llm_id"] = tenant.tenant_llm_id or tenant.llm_id
                        task["embd_id"] = tenant.tenant_embd_id or tenant.embd_id
                        logging.info(f"Task {msg['id']}: loaded user config (user_id={user_id}, tenant_id={tenant.id})")
                except Exception as e:
                    logging.warning(f"Task {msg['id']}: failed to load user config: {e}")

            # 如果还是没有 tenant_id，任务无法执行
            if "tenant_id" not in task:
                logging.error(f"Task {msg['id']}: Missing tenant_id. Please provide kb_id or valid user_id.")
                task = None
        else:
            task = None
    elif task_type == PipelineTaskType.MEMORY.lower():
        # memory 任务特殊处理：直接从 Task 表获取
        task_obj = TaskService.get_by_id(db, msg["id"])
        memory = memory_for_task(db, task_obj, msg) if task_obj else None
        task = task_obj.to_dict() if memory is not None else None
        if task is not None:
            # Validate the persisted owner before acknowledging a redelivery.
            # Memory tasks have no Document/KB row to provide this guard.
            if task_obj.progress >= 1 or task_obj.progress < 0:
                redis_msg.ack()
                if task_obj.progress >= 1:
                    DONE_TASKS += 1
                else:
                    FAILED_TASKS += 1
                return None, None
            coordinated = supports_coordinated_writes() and _memory_task_has_writer_admission(db, task_obj, memory, msg["source_id"])
            if not coordinated and await asyncio.to_thread(_memory_task_has_extracted_messages, memory.tenant_id, memory.id, msg["source_id"]):
                # Message storage and SQL are not one transaction. An older
                # attempt may have saved some/all derived messages before its
                # SQL commit failed. Do not extract again or call it complete.
                TaskService.update_progress(
                    db,
                    task_obj.id,
                    {"progress": -1, "progress_msg": "Existing extracted memory requires reconciliation; automatic replay stopped to avoid duplicate derived messages."},
                )
                db.commit()
                redis_msg.ack()
                FAILED_TASKS += 1
                return None, None
            task["tenant_id"] = memory.tenant_id
    else:
        # 普通任务，从数据库获取
        task = TaskService.get_task(db, msg["id"])

    if task:
        canceled = has_canceled(task["id"])
    if not task or canceled:
        if canceled and task and task_type == "dataflow" and task.get("doc_id") == CANVAS_DEBUG_DOC_ID:
            _fail_dataflow_preview(task, cancelled=True)
        state = "is unknown" if not task else "has been cancelled"
        FAILED_TASKS += 1
        logging.warning(f"collect task {msg['id']} {state}")
        redis_msg.ack()
        return None, None

    task["task_type"] = task_type
    if task_type[:8] == "dataflow":
        # A document task is bound by SQL. Never let a queued copy redirect
        # reads or writes into a different tenant, document or dataset.
        if task.get("doc_id") != CANVAS_DEBUG_DOC_ID:
            mismatch = any(msg.get(key) and msg[key] != task[key] for key in ("tenant_id", "kb_id", "doc_id"))
            if mismatch or (task_type == "dataflow" and (not task.get("pipeline_id") or task["pipeline_id"] != msg.get("dataflow_id"))):
                set_progress(db, task["id"], prog=-1, msg="Dataflow task scope changed.")
                redis_msg.ack()
                return None, None
        task["dataflow_id"] = msg["dataflow_id"]
        task.setdefault("kb_id", "")
    if task_type == PipelineTaskType.MEMORY.lower():
        task["memory_id"] = msg["memory_id"]
        task["source_id"] = msg["source_id"]
        task["message_dict"] = msg["message_dict"]
    return redis_msg, task


def _memory_task_has_writer_admission(db: Session, task: Task, memory: Memory, source_id: int) -> bool:
    """Only the persisted extraction identity may replay its fixed publication plan."""
    with db.no_autoflush:
        row = db.scalar(
            select(MemoryWriterAdmission).where(
                MemoryWriterAdmission.memory_id == memory.id,
                MemoryWriterAdmission.tenant_id == memory.tenant_id,
                MemoryWriterAdmission.task_id == task.id,
                MemoryWriterAdmission.operation_id == task.id,
                MemoryWriterAdmission.kind == "extract",
                MemoryWriterAdmission.source_message_id == source_id,
            )
        )
    return (
        isinstance(row, MemoryWriterAdmission)
        and row.kind == "extract"
        and row.task_id == row.operation_id == task.id
        and row.memory_id == memory.id
        and row.tenant_id == memory.tenant_id
        and row.source_message_id == source_id
    )


def _memory_task_has_extracted_messages(tenant_id: str, memory_id: str, source_id: int) -> bool:
    """Detect an uncertain earlier storage write, including inactive results."""
    _, count = settings.msgStoreConn.search(
        select_fields=["message_id"],
        highlight_fields=[],
        condition={"source_id": source_id},
        match_expressions=[],
        order_by=OrderByExpr(),
        offset=0,
        limit=1,
        index_names=f"memory_{tenant_id}",
        memory_ids=[memory_id],
        agg_fields=[],
        hide_forgotten=False,
    )
    return count > 0


async def get_storage_binary(bucket: str, name: str) -> bytes:
    try:
        binary = await thread_pool_exec(settings.STORAGE_IMPL.get_bytes, bucket, name)
    except (TimeoutError, ProcessTimeoutError):
        raise TimeoutError("Object storage read timed out.") from None
    except Exception:
        raise RuntimeError("Object storage read failed.") from None
    if binary is None:
        raise FileNotFoundError("Source file not found: storage returned no content.")
    return binary


def _persist_pdf_outline_metadata(db: Session, doc_id: str, outline: list[dict[str, Any]]) -> bool:
    try:
        existing_meta = DocMetadataService.get_document_metadata(db, doc_id)
        existing_meta = existing_meta if isinstance(existing_meta, dict) else {}
        if DocMetadataService.update_document_metadata(db, doc_id, {**existing_meta, "outline": outline}):
            logging.info("Persisted PDF outline (%d entries) for doc %s", len(outline), doc_id)
            return True
        logging.warning("Failed to persist PDF outline for doc %s", doc_id)
    except Exception:
        logging.exception("Failed to persist PDF outline for doc %s", doc_id)
    return False


async def _persist_pdf_outline_from_storage(db: Session, doc_id: str, filename: str, task_id: str | None = None, dataset_id: str | None = None) -> bool:
    if not filename.lower().endswith(".pdf"):
        return False
    try:
        bucket, name = File2DocumentService.get_storage_address(db, doc_id=doc_id)
        binary = await get_storage_binary(bucket, name)
        raw_outline = await asyncio.to_thread(extract_pdf_outlines, binary)
    except Exception:
        logging.exception("Failed to extract PDF outline for doc %s", doc_id)
        return False
    if not raw_outline:
        return False
    outline = [{"title": title, "depth": depth} for title, depth, *_ in raw_outline]
    if task_id is not None and dataset_id is not None:
        return await finish_status_write(asyncio.to_thread(_persist_task_pdf_outline, db.get_bind(), task_id, doc_id, dataset_id, outline))
    return _persist_pdf_outline_metadata(db, doc_id, outline)


def _persist_task_pdf_outline(bind: Engine | Connection, task_id: str, document_id: str, dataset_id: str, outline: list[dict[str, Any]]) -> bool:
    try:
        write_task_metadata(bind, task_id, document_id, dataset_id, {"outline": outline})
        logging.info("Persisted PDF outline (%d entries) for doc %s", len(outline), document_id)
        return True
    except SupersededDocumentTask:
        raise
    except Exception:
        logging.exception("Failed to persist PDF outline for doc %s", document_id)
        return False


def apply_built_in_metadata(task: dict[str, Any]) -> dict[str, str]:
    """Return authoritative document fields for the fenced metadata merge."""
    config = task.get("parser_config") or {}
    fields = config.get("built_in_metadata")
    if not config.get("enable_metadata") or not isinstance(fields, list):
        return {}
    values: dict[str, str] = {}
    for item in fields:
        if not isinstance(item, dict):
            continue
        key = item.get("key", item.get("name"))
        if key == "file_name":
            values[key] = task["name"]
        elif key == "update_time":
            values[key] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return values


@timeout(60 * 80, 1)
@llm_bundle_scope()
async def build_chunks(task: dict[str, Any], progress_callback: Callable[..., Any], db: Session) -> list[dict[str, Any]]:
    task_language = task.get("language") if task.get("language") is not None else "Chinese"
    if task["size"] > settings.DOC_MAXIMUM_SIZE:
        set_progress(db, task["id"], prog=-1, msg="File size exceeds( <= %dMb )" % (int(settings.DOC_MAXIMUM_SIZE / 1024 / 1024)))
        return []

    chunker = FACTORY[task["parser_id"].lower()]
    try:
        st = timer()
        bucket, name = File2DocumentService.get_storage_address(db, doc_id=task["doc_id"])
        binary = await get_storage_binary(bucket, name)
        if binary is None:
            raise FileNotFoundError("Source file not found: storage returned no content.")
        logging.info("From minio({}) {}/{}".format(timer() - st, task["location"], task["name"]))
    except TaskCanceledException:
        raise
    except FileNotFoundError:
        progress_callback(-1, "Source file not found: storage returned no content. Please upload the file again.")
        logging.warning("Source file missing for document %s", task["doc_id"])
        raise
    except (TimeoutError, ProcessTimeoutError):
        progress_callback(-1, "Internal server error: Fetch file from minio timeout. Could you try it again.")
        logging.exception("Minio {}/{} got timeout: Fetch file from minio timeout.".format(task["location"], task["name"]))
        raise
    except Exception as e:
        if re.search("(No such file|not found)", str(e)):
            progress_callback(-1, "Can not find file <%s> from minio. Could you try it again?" % task["name"])
        else:
            progress_callback(-1, "Get file from minio: %s" % str(e).replace("'", ""))
        logging.exception("Chunking {}/{} got exception".format(task["location"], task["name"]))
        # traceback.print_exc()
        raise

    def parse_progress(prog: float | int | None = None, msg: str = "Processing...") -> None:
        # Parsers can report 100% for their own stage. The task must remain
        # writable while storing previews and indexing the resulting chunks.
        progress_callback(prog=min(prog, 0.7) if prog is not None else None, msg=msg)

    discovery: dict[str, Any] = {}
    try:
        async with chunk_limiter:
            cks = await thread_pool_exec(
                chunker.chunk,
                task["name"],
                binary=binary,
                from_page=task["from_page"],
                to_page=task["to_page"],
                lang=task_language,
                callback=parse_progress,
                kb_id=task["kb_id"],
                parser_config=merge_table_parser_config_from_kb(task),
                tenant_id=task["tenant_id"],
                table_metadata_carrier=task["parser_id"].lower() == "table",
                **({"table_discovery": discovery} if task["parser_id"].lower() == "table" else {}),
            )
        logging.info("Chunking({}) {}/{}".format(timer() - st, task["location"], task["name"]))
    except TaskCanceledException:
        raise
    except Exception as e:
        progress_callback(-1, "Internal server error while chunking: %s" % str(e).replace("'", ""))
        logging.exception("Chunking {}/{} got exception".format(task["location"], task["name"]))
        raise

    if task["parser_id"].lower() == "table":
        task["table_metadata"] = collect_table_metadata(cks)
        task["table_discovery"] = discovery
    outline = cks[0].pop("__outline__", None) if cks else None
    for ck in cks[1:]:
        ck.pop("__outline__", None)
    if not outline and task["name"].lower().endswith(".pdf"):
        outline = [{"title": title, "depth": depth} for title, depth, *_ in await asyncio.to_thread(extract_pdf_outlines, binary)]

    docs = []
    doc = {"doc_id": task["doc_id"], "kb_id": [str(task["kb_id"])]}

    if task.get("auth"):
        doc["auth"] = task["auth"]
    if task.get("pagerank"):
        doc[PAGERANK_FLD] = int(task["pagerank"])
    st = timer()

    @timeout(60)
    async def upload_to_minio(document, chunk):
        try:
            d = copy.deepcopy(document)
            d.update(chunk)
            row_key = d.pop(TABLE_ROW_KEY, "")
            chunk_hash = xxhash.xxh64((chunk["content_with_weight"] + row_key + str(d["doc_id"])).encode("utf-8", "surrogatepass")).hexdigest()
            d["pk"] = chunk_hash
            d["id"] = chunk_hash  # 同时设置 id 以兼容 ES 和 build_TOC 等函数
            d["create_time"] = str(datetime.now()).replace("T", " ")[:19]
            d["create_timestamp_flt"] = datetime.now().timestamp()
            d["page_num_int"] = d.get("page_num_int", [])
            d["position_int"] = d.get("position_int", [])
            d["top_int"] = d.get("top_int", [])
            if not d.get("image"):
                _ = d.pop("image", None)
                d["img_id"] = ""
                docs.append(d)
                return
            await finish_status_write(image2id(d, partial(put_task_image, task["id"], task["doc_id"], task["kb_id"], task["tenant_id"]), d["pk"], task["kb_id"]))
            docs.append(d)
        except Exception:
            logging.exception("Saving image of chunk {}/{}/{} got exception".format(task["location"], task["name"], d["pk"]))
            raise

    tasks = []
    for chunk_order, ck in enumerate(cks):
        ck["chunk_order_int"] = chunk_order
        tasks.append(asyncio.create_task(upload_to_minio(doc, ck)))
    try:
        await asyncio.gather(*tasks, return_exceptions=False)
    except Exception as e:
        logging.error(f"MINIO PUT({task['name']}) got exception: {e}")
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise

    el = timer() - st
    logging.info("MINIO PUT({}) cost {:.3f} s".format(task["name"], el))

    if task["parser_config"].get("auto_keywords", 0):
        st = timer()
        progress_callback(msg="Start to generate keywords for every chunk ...")
        model_config = get_model_config_by_type_and_name(db, task["tenant_id"], LLMType.CHAT.value, task["llm_id"])
        chat_mdl = LLMBundle(db, task["tenant_id"], model_config, lang=task_language)

        async def doc_keyword_extraction(chat_mdl, d, topn):
            cached = get_llm_cache(chat_mdl.llm_name, d["content_with_weight"], "keywords", {"topn": topn})
            if not cached:
                if has_canceled(task["id"]):
                    progress_callback(-1, msg="Task has been canceled.")
                    return
                async with chat_limiter:
                    cached = await keyword_extraction(chat_mdl, d["content_with_weight"], topn)
                set_llm_cache(chat_mdl.llm_name, d["content_with_weight"], cached, "keywords", {"topn": topn})
            if cached:
                d["important_kwd"] = split_and_sanitize_terms(
                    cached,
                    split_pattern=r"[,，;；、\n\r|]+",
                    max_term_bytes=256,
                    max_terms=4096,
                )
                d["important_tks"] = rag_tokenizer.for_language(task_language).tokenize(" ".join(d["important_kwd"]))
            return

        tasks = []
        for d in docs:
            tasks.append(asyncio.create_task(doc_keyword_extraction(chat_mdl, d, task["parser_config"]["auto_keywords"])))
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error(f"Error in doc_keyword_extraction: {e}")
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        progress_callback(msg=f"Keywords generation {len(docs)} chunks completed in {timer() - st:.2f}s")

    if task["parser_config"].get("auto_questions", 0):
        st = timer()
        progress_callback(msg="Start to generate questions for every chunk ...")
        model_config = get_model_config_by_type_and_name(db, task["tenant_id"], LLMType.CHAT.value, task["llm_id"])
        chat_mdl = LLMBundle(db, task["tenant_id"], model_config, lang=task_language)

        async def doc_question_proposal(chat_mdl, d, topn):
            cached = get_llm_cache(chat_mdl.llm_name, d["content_with_weight"], "question", {"topn": topn})
            if not cached:
                if has_canceled(task["id"]):
                    progress_callback(-1, msg="Task has been canceled.")
                    return
                async with chat_limiter:
                    cached = await question_proposal(chat_mdl, d["content_with_weight"], topn)
                set_llm_cache(chat_mdl.llm_name, d["content_with_weight"], cached, "question", {"topn": topn})
            if cached:
                d["question_kwd"] = cached.split("\n")
                d["question_tks"] = rag_tokenizer.for_language(task_language).tokenize("\n".join(d["question_kwd"]))

        tasks = []
        for d in docs:
            tasks.append(asyncio.create_task(doc_question_proposal(chat_mdl, d, task["parser_config"]["auto_questions"])))
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error("Error in doc_question_proposal", exc_info=e)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        progress_callback(msg=f"Question generation {len(docs)} chunks completed in {timer() - st:.2f}s")

    metadata_conf = build_metadata_config(task["parser_config"]) if task["parser_config"].get("enable_metadata", False) else []
    built_in = apply_built_in_metadata(task)
    # Keep custom fields (including legacy "source") in the model schema.
    # Document facts must not be inferred, cached or overwritten by the model.
    if built_in:
        if isinstance(metadata_conf, list):
            metadata_conf = [item for item in metadata_conf if isinstance(item, dict) and item.get("key", item.get("name")) not in built_in]
        else:
            for key in built_in:
                metadata_conf["properties"].pop(key, None)
            if isinstance(metadata_conf.get("required"), list):
                metadata_conf["required"] = [key for key in metadata_conf["required"] if key not in built_in]
    metadata_schema = turn2jsonschema(metadata_conf)
    metadata: dict[str, Any] = {}
    if metadata_schema.get("properties"):
        st = timer()
        progress_callback(msg="Start to generate meta-data for every chunk ...")
        model_config = get_model_config_by_type_and_name(db, task["tenant_id"], LLMType.CHAT.value, task["llm_id"])
        chat_mdl = LLMBundle(db, task["tenant_id"], model_config, lang=task_language)

        async def gen_metadata_task(chat_mdl: Any, d: dict[str, Any]) -> None:
            cached = get_llm_cache(chat_mdl.llm_name, d["content_with_weight"], "metadata", metadata_conf)
            if not cached:
                if has_canceled(task["id"]):
                    progress_callback(-1, msg="Task has been canceled.")
                    return
                async with chat_limiter:
                    cached = await gen_metadata(chat_mdl, metadata_schema, d["content_with_weight"])
                if cached:
                    set_llm_cache(chat_mdl.llm_name, d["content_with_weight"], cached, "metadata", metadata_conf)
            if cached:
                d["metadata_obj"] = cached

        tasks = []
        for d in docs:
            tasks.append(asyncio.create_task(gen_metadata_task(chat_mdl, d)))
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error("Error in gen_metadata", exc_info=e)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        for doc in docs:
            metadata = update_metadata_to(metadata, doc.pop("metadata_obj", None))
    if metadata or built_in:
        if has_canceled(task["id"]):
            raise TaskCanceledException("Task has been canceled.")
        await finish_status_write(asyncio.to_thread(write_task_metadata, db.get_bind(), task["id"], task["doc_id"], task["kb_id"], metadata, built_in=built_in))
    if metadata_schema.get("properties"):
        progress_callback(msg=f"Metadata generation {len(docs)} chunks completed in {timer() - st:.2f}s")

    if task["kb_parser_config"].get("tag_kb_ids", []):
        progress_callback(msg="Start to tag for every chunk ...")
        kb_ids = task["kb_parser_config"]["tag_kb_ids"]
        tenant_id = task["tenant_id"]
        topn_tags = task["kb_parser_config"].get("topn_tags", 3)
        S = 1000
        st = timer()
        examples = []
        all_tags = get_tags_from_cache(kb_ids)
        if not all_tags:
            all_tags = settings.retriever.all_tags_in_portion(tenant_id, kb_ids, S)
            set_tags_to_cache(kb_ids, all_tags)
        else:
            all_tags = json.loads(all_tags)

        model_config = get_model_config_by_type_and_name(db, task["tenant_id"], LLMType.CHAT.value, task["llm_id"])
        chat_mdl = LLMBundle(db, task["tenant_id"], model_config, lang=task_language)

        docs_to_tag = []
        for d in docs:
            task_canceled = has_canceled(task["id"])
            if task_canceled:
                progress_callback(-1, msg="Task has been canceled.")
                return None
            if settings.retriever.tag_content(tenant_id, kb_ids, d, all_tags, topn_tags=topn_tags, S=S) and len(d[TAG_FLD]) > 0:
                examples.append({"content": d["content_with_weight"], TAG_FLD: d[TAG_FLD]})
            else:
                docs_to_tag.append(d)

        async def doc_content_tagging(chat_mdl, d, topn_tags):
            cached = get_llm_cache(chat_mdl.llm_name, d["content_with_weight"], all_tags, {"topn": topn_tags})
            if not cached:
                if has_canceled(task["id"]):
                    progress_callback(-1, msg="Task has been canceled.")
                    return
                picked_examples = random.choices(examples, k=2) if len(examples) > 2 else examples
                if not picked_examples:
                    picked_examples.append({"content": "This is an example", TAG_FLD: {"example": 1}})
                async with chat_limiter:
                    cached = await content_tagging(
                        chat_mdl,
                        d["content_with_weight"],
                        all_tags,
                        picked_examples,
                        topn_tags,
                    )
                if cached:
                    cached = json.dumps(cached)
            if cached:
                set_llm_cache(chat_mdl.llm_name, d["content_with_weight"], cached, all_tags, {"topn": topn_tags})
                d[TAG_FLD] = json.loads(cached)

        tasks = []
        for d in docs_to_tag:
            tasks.append(asyncio.create_task(doc_content_tagging(chat_mdl, d, topn_tags)))
        try:
            await asyncio.gather(*tasks, return_exceptions=False)
        except Exception as e:
            logging.error(f"Error tagging docs: {e}")
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        progress_callback(msg=f"Tagging {len(docs)} chunks completed in {timer() - st:.2f}s")

    if outline:
        await finish_status_write(asyncio.to_thread(_persist_task_pdf_outline, db.get_bind(), task["id"], task["doc_id"], task["kb_id"], outline))

    return docs


def _owned_task_progress(task_id: str, from_page: int, to_page: int, prog: float | int | None = None, msg: str = "Processing...") -> None:
    """Callbacks from the owned TOC thread never borrow the worker's Session."""
    with db_connection() as callback_db:
        set_progress(callback_db, task_id, from_page, to_page, prog=prog, msg=msg)


def build_TOC(task: dict[str, Any], docs: list[dict[str, Any]], progress_callback: Callable[..., Any]) -> dict[str, Any] | None:
    progress_callback(msg="Start to generate table of content ...")

    def coordinate(value: Any) -> int:
        if isinstance(value, list):
            value = value[0] if value else 0
        return int(value or 0)

    # Text chunks commonly have empty page/position lists. Image uploads can
    # finish out of order, so retain the parser's order for equal positions.
    docs = sorted(docs, key=lambda d: (coordinate(d.get("page_num_int")), coordinate(d.get("top_int")), coordinate(d.get("chunk_order_int"))))

    @llm_bundle_scope()
    async def generate() -> list[dict[str, Any]]:
        with db_connection() as db:
            model_config = get_model_config_by_type_and_name(db, task["tenant_id"], LLMType.CHAT.value, task["llm_id"])
            chat_mdl = LLMBundle(db, task["tenant_id"], model_config, lang=task["language"])
        return await run_toc_from_text([d["content_with_weight"] for d in docs], chat_mdl, progress_callback)

    toc = asyncio.run(generate())
    logging.info("------------ T O C -------------\n" + json.dumps(toc, ensure_ascii=False, indent="  "))

    def get_chunk_id(doc: dict[str, Any]) -> str:
        return doc.get("pk") or doc["id"]

    for ii, item in enumerate(toc):
        try:
            chunk_val = item.pop("chunk_id", None)
            if chunk_val is None or str(chunk_val).strip() == "":
                logging.warning(f"Index {ii}: chunk_id is missing or empty. Skipping.")
                continue
            curr_idx = int(chunk_val)
            if not 0 <= curr_idx < len(docs):
                logging.error(f"Index {ii}: chunk_id {curr_idx} exceeds docs length {len(docs)}.")
                continue
            item["ids"] = [get_chunk_id(docs[curr_idx])]
            if ii + 1 < len(toc):
                next_chunk_val = toc[ii + 1].get("chunk_id", "")
                if str(next_chunk_val).strip() != "":
                    next_idx = int(next_chunk_val)
                    for jj in range(curr_idx + 1, min(next_idx + 1, len(docs))):
                        item["ids"].append(get_chunk_id(docs[jj]))
                else:
                    logging.warning(f"Index {ii + 1}: next chunk_id is empty, range fill skipped.")
        except (ValueError, TypeError) as e:
            logging.error(f"Index {ii}: Data conversion error - {e}")
        except Exception as e:
            logging.exception(f"Index {ii}: Unexpected error - {e}")

    if toc:
        d = copy.deepcopy(docs[-1])
        d["content_with_weight"] = json.dumps(toc, ensure_ascii=False)
        for name in ("mom", "mom_with_weight", "mom_id", "ingest_tokens_int", "img_id"):
            d.pop(name, None)
        d["toc_kwd"] = "toc"
        d["available_int"] = 0
        d["page_num_int"] = [100000000]
        toc_hash = xxhash.xxh64((d["content_with_weight"] + str(d["doc_id"])).encode("utf-8", "surrogatepass")).hexdigest()
        d["pk"] = toc_hash
        d["id"] = toc_hash  # 同时设置 id 以兼容 ES
        return d
    return None


async def init_kb(row: dict[str, Any], kb_name: str, vector_size: int) -> None:
    """
    初始化知识库，创建集合/索引。

    所有数据库的 createIdx / create_collection_with_mapping 内部都已实现幂等检查：
    - ES/OpenSearch: if self.indexExist(): return True
    - Infinity: ConflictType.Ignore
    - OceanBase: _try_with_lock()
    - Milvus: if self.has_collection(): return

    Args:
        row: 任务数据行
        kb_name: 知识库名称
        vector_size: 已由当前任务绑定模型成功探测的向量维度
    """
    if type(vector_size) is not int or vector_size <= 0:
        raise ValueError("Embedding dimension must be a positive integer")
    idxnm = search.index_name_one(row["tenant_id"], kb_name)
    kb_id = row.get("kb_id", "")
    db_type = settings.docStoreConn.db_type()

    # 快速检查：集合/索引已存在则直接返回（避免不必要的 embedding 调用）
    if db_type == "milvus":
        if await thread_pool_exec(settings.docStoreConn.has_collection, idxnm):
            await thread_pool_exec(settings.docStoreConn.ensure_collection_loaded, idxnm)
            return
    else:
        if await thread_pool_exec(settings.docStoreConn.index_exist, idxnm, kb_id):
            return

    # 创建集合/索引（底层已有幂等保护）
    parser_id = row.get("parser_id", None)
    if db_type == "milvus":
        await _create_milvus_collection(idxnm, vector_size)
    else:
        await thread_pool_exec(settings.docStoreConn.create_idx, idxnm, kb_id, vector_size, parser_id)


async def _create_milvus_collection(collection_name: str, vector_dim: int):
    """创建 Milvus 集合（内部已有幂等检查）"""
    mapping_path = os.path.join(get_project_base_directory(), "configs", "mapping.json")

    def load_mapping():
        with open(mapping_path) as f:
            return json.load(f)

    mapping = await thread_pool_exec(load_mapping)

    # 更新 mapping 中的向量维度
    for template in mapping["mappings"]["dynamic_templates"]:
        if "standard_vector_template" in template:
            template["standard_vector_template"]["mapping"]["dims"] = vector_dim

    # 构建自动维度字典
    auto_dimensions = {"vector": vector_dim, f"q_{vector_dim}_vec": vector_dim}

    # 创建集合（内部会检查集合是否已存在）
    await thread_pool_exec(settings.docStoreConn.create_collection_with_mapping, collection_name, mapping, auto_dimensions)


def convert_data_types(data: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    """
    转换数据类型以匹配向量数据库模式，确保所有必要字段都有值

    对于 Milvus: 根据 schema 进行严格的类型转换
    对于 ES/OpenSearch: schema 为空，直接返回原数据

    Args:
        data: 文档数据字典
        schema: 集合模式 (ES 返回 {"fields": []})

    Returns:
        转换后的数据字典
    """
    # 创建数据的副本以避免修改原始数据
    result = data.copy()

    # 处理schema中所有定义的字段
    schema_fields = {}
    for field in schema["fields"]:
        schema_fields[field["name"]] = field

    # 确保所有必要字段都有值
    for field_name, field_info in schema_fields.items():
        # Only the compiler writes these fields. A source row must keep
        # compile_kwd NULL for filtered search, history and SQL accounting.
        if field_name in {"compile_kwd", "compile_tenant", "compile_payload"}:
            result.pop(field_name, None)
            continue
        if field_info.get("nullable") and field_info["type"] == DataType.FLOAT_VECTOR and result.get(field_name) is None:
            result.pop(field_name, None)
            continue
        # 如果字段不在数据中，添加默认值
        if field_name not in result:
            field_type = field_info["type"]

            # 根据字段类型设置默认值
            if field_type == DataType.FLOAT_VECTOR:
                result[field_name] = [0.0] * field_info["params"]["dim"]
            elif field_type == DataType.VARCHAR:
                if field_name == "tag_feas":
                    # 特别处理 available_int 字段，设置默认值为 1
                    result[field_name] = "{}"
                else:
                    result[field_name] = ""
            elif field_type == DataType.FLOAT:
                result[field_name] = 0.0
            elif field_type == DataType.INT64:
                if field_name == "available_int":
                    # 特别处理 available_int 字段，设置默认值为 1
                    result[field_name] = 1
                else:
                    result[field_name] = 0
            elif field_type == DataType.JSON:
                result[field_name] = "{}"
            elif field_type == DataType.ARRAY:
                result[field_name] = []
        else:
            # 转换现有数据的类型
            field_type = field_info["type"]
            if field_type == DataType.FLOAT_VECTOR:
                if not isinstance(result[field_name], list):
                    result[field_name] = list(result[field_name])
            elif field_type == DataType.VARCHAR:
                # The Milvus adapter encodes tag lists and weights as JSON.
                # Joining or stringifying them here loses the original types.
                if (field_name == "tag_kwd" and isinstance(result[field_name], list)) or (field_name == TAG_FLD and isinstance(result[field_name], dict)):
                    continue
                if isinstance(result[field_name], list):
                    if field_name in ["question_kwd", "important_kwd", "entities_kwd"]:
                        result[field_name] = "\n".join(map(str, result[field_name]))
                    else:
                        result[field_name] = ",".join(map(str, result[field_name]))
                else:
                    result[field_name] = str(result[field_name])
            elif field_type == DataType.FLOAT:
                result[field_name] = float(result[field_name])
            elif field_type == DataType.INT64:
                result[field_name] = int(result[field_name])
            elif field_type == DataType.JSON:
                if isinstance(result[field_name], list) or isinstance(result[field_name], dict):
                    result[field_name] = json.dumps(result[field_name])
                elif not isinstance(result[field_name], str):
                    result[field_name] = str(result[field_name])
            elif field_type == DataType.ARRAY:
                if not isinstance(result[field_name], list):
                    if isinstance(result[field_name], str):
                        result[field_name] = result[field_name].split(",")
                    else:
                        result[field_name] = [result[field_name]]
                max_length = field_info.get("params", {}).get("max_length")
                result[field_name] = [str(v) for v in result[field_name]]
                if isinstance(max_length, int) and max_length > 0:
                    result[field_name] = [truncate_utf8_bytes(v, max_length) for v in result[field_name] if v is not None]
                    result[field_name] = [v for v in result[field_name] if v]
                max_capacity = field_info.get("params", {}).get("max_capacity", 4096)
                if len(result[field_name]) > max_capacity:
                    logging.warning(f"Array field '{field_name}' has {len(result[field_name])} elements, truncating to {max_capacity}")
                    result[field_name] = result[field_name][:max_capacity]

    # 处理动态向量字段 (q_*_vec) - 仅用于 Milvus，ES 使用动态 mapping 自动处理
    vector_fields = [k for k in result.keys() if re.match(r"q_\d+_vec", k)]
    for vector_field in vector_fields:
        if vector_field not in schema_fields:
            # 如果这是一个新的向量字段，记录一下但保留它（使用 debug 级别避免重复日志）
            logging.debug(f"发现新的向量字段 {vector_field}，保留在数据中")

    return result


async def get_schema(collection_name):
    schema = await thread_pool_exec(settings.docStoreConn.describe_collection, collection_name)
    return schema


async def embedding(docs: list[dict[str, Any]], mdl: Any, parser_config: dict[str, Any] | None = None, callback: Callable[..., Any] | None = None) -> int:
    """
    为文档生成向量嵌入，并同时存储到标准vector字段和维度特定字段中

    Args:
        docs: 文档列表
        mdl: 嵌入模型对象
        parser_config: 解析器配置
        callback: 进度回调函数

    Returns:
        token_count: 处理的token数量
    """
    if not docs:
        return 0
    if parser_config is None:
        parser_config = {}
    tts, cnts = [], []
    for d in docs:
        tts.append(d.get("docnm_kwd", "Title"))
        c = "\n".join(d.get("question_kwd", []))
        if not c:
            c = d["content_with_weight"]
        c = re.sub(r"</?(table|td|caption|tr|th)( [^<>]{0,12})?>", " ", c)
        if not c.strip():
            logging.debug("embedding(): normalized whitespace-only chunk to placeholder 'None' (len=%d)", len(c))
            c = "None"
        cnts.append(c)

    tk_count = 0
    if len(tts) == len(cnts):
        async with embed_limiter:
            vts, c = await finish_owned_work(thread_pool_exec(mdl.encode, [truncate_for_embedding(tts[0], mdl.max_length)]))
        tts = np.tile(vts[0], (len(cnts), 1))
        tk_count += c

    @timeout(60)
    def batch_encode(txts: list[str]) -> tuple[np.ndarray, int]:
        nonlocal mdl
        return mdl.encode([truncate_for_embedding(c, mdl.max_length) for c in txts])

    cnts_batches = []
    for i in range(0, len(cnts), settings.EMBEDDING_BATCH_SIZE):
        async with embed_limiter:
            vts, c = await thread_pool_exec(batch_encode, cnts[i : i + settings.EMBEDDING_BATCH_SIZE])
        cnts_batches.append(vts)
        tk_count += c
        callback(prog=0.7 + 0.2 * (i + 1) / len(cnts), msg="")
    cnts = np.concatenate(cnts_batches, axis=0) if len(cnts_batches) > 1 else cnts_batches[0]

    filename_embd_weight = parser_config.get("filename_embd_weight", 0.1)  # due to the db support none value
    if filename_embd_weight is None:
        filename_embd_weight = 0.1
    title_w = float(filename_embd_weight)
    if tts.ndim == 2 and cnts.ndim == 2 and tts.shape == cnts.shape:
        vects = title_w * tts + (1 - title_w) * cnts
    else:
        vects = cnts

    assert len(vects) == len(docs)

    # 获取向量维度
    vector_dim = len(vects[0]) if len(vects) > 0 else 0

    for i, d in enumerate(docs):
        v = vects[i].tolist()
        # 始终保存到标准vector字段
        d["vector"] = v
        # 同时保存到维度特定字段
        d[f"q_{vector_dim}_vec"] = v

    return tk_count


def _worker_embedding_config(db: Session, tenant_id: str, registered_id: str | None, reference: str | None, *, allow_default: bool = True) -> dict[str, Any]:
    """A registered binding is authoritative. Missing or disabled IDs must never redirect work."""
    if registered_id:
        return get_model_config_by_id(db, registered_id, tenant_id=tenant_id, model_type=LLMType.EMBEDDING.value)
    if reference:
        return get_model_config_by_type_and_name(db, tenant_id, LLMType.EMBEDDING.value, reference)
    if not allow_default:
        raise ValueError("Missing embedding model for analysis")
    return get_tenant_default_model_by_type(db, tenant_id, LLMType.EMBEDDING.value)


@runtime_checkable
class _PipelineEncoder(Protocol):
    max_length: int

    def encode(self, texts: list[str]) -> tuple[Any, int]: ...


@llm_bundle_scope()
async def run_dataflow(db: Session, task: dict[str, Any], *, encoder: _PipelineEncoder | None = None, expected_dim: int | None = None) -> Any:
    from api.db.db_models import Document, Knowledgebase
    from api.db.services.canvas_service import UserCanvasService
    from api.db.services.document_task_service import base_task_digest
    from api.utils.document_parser_mode import document_pipeline_digest, resolve_pipeline_id
    from core.flow.pipeline import Pipeline, document_pipeline_dsl, pipeline_table_metadata
    from core.flow.tokenizer.tokenizer import Tokenizer, finalize_index_terms

    task_start_ts = timer()
    dataflow_id = task["dataflow_id"]
    doc_id = task["doc_id"]
    task_id = task["id"]
    task_dataset_id = task["kb_id"]
    checkpoint_binding: str | None = None

    if task["task_type"] == "dataflow":
        cvs = UserCanvasService.get_by_id(db, dataflow_id)
        if doc_id == CANVAS_DEBUG_DOC_ID:
            allowed = cvs and (cvs.user_id == task["tenant_id"] or UserCanvasService.accessible(db, dataflow_id, task["tenant_id"]))
        else:
            allowed = cvs and cvs.user_id == task["tenant_id"] and cvs.canvas_category == "dataflow_canvas" and task.get("pipeline_id") == dataflow_id
        if not allowed:
            raise LookupError("User pipeline not found.")
        dsl = cvs.dsl
        if doc_id != CANVAS_DEBUG_DOC_ID:
            binding = db.execute(
                select(Task.digest, Document.pipeline_id, Knowledgebase.pipeline_id.label("default_flow"), Document.parser_config, Document.name)
                .join(Document, Document.id == Task.doc_id)
                .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
                .where(Task.id == task_id, Document.id == doc_id, Knowledgebase.id == task_dataset_id, Knowledgebase.tenant_id == task["tenant_id"])
            ).one_or_none()
            if binding is None or resolve_pipeline_id(binding.pipeline_id, binding.default_flow) != dataflow_id:
                raise LookupError("Document pipeline binding changed.")
            # Bind recovery to the source definition even when a document
            # override masks the changed default in the effective graph.
            checkpoint_binding = document_pipeline_digest(dataflow_id, dsl, binding.parser_config, binding.name)
            if binding.digest and base_task_digest(binding.digest) != checkpoint_binding:
                raise LookupError("Document pipeline definition changed.")
            dsl = document_pipeline_dsl(dsl, binding.parser_config, task.get("tenant_llm_id") or task.get("llm_id"))
    else:
        pipeline_log = PipelineOperationLogService.get_by_id(db, dataflow_id)
        if not pipeline_log or (pipeline_log.tenant_id, pipeline_log.kb_id, pipeline_log.document_id) != (task["tenant_id"], task_dataset_id, doc_id):
            raise LookupError("Pipeline log not found.")
        dsl = pipeline_log.dsl
        dataflow_id = pipeline_log.pipeline_id
    pipeline = Pipeline(dsl, tenant_id=task["tenant_id"], doc_id=doc_id, task_id=task_id, flow_id=dataflow_id, language=task.get("language"), checkpoint_binding=checkpoint_binding)
    output = await pipeline.run(file=task["file"]) if task.get("file") else await pipeline.run()
    if doc_id == CANVAS_DEBUG_DOC_ID:
        return

    # Record the static canvas, never the component objects mutated by run().
    # Old queued reruns still consume the original snapshot before projection.
    definition = PipelineOperationLogService.definition(dsl)
    if definition:
        definition.update(path=pipeline.path, task_id=task_id)
    log_dsl = json.dumps(definition, ensure_ascii=False)
    selected, payload = _pipeline_payload(output)
    chunks, embedding_token_consumption = _normalize_pipeline_output_chunks(output)
    try:
        embedding_token_consumption = embedding_token_count(embedding_token_consumption)
    except ValueError:
        set_progress(db, task_id, prog=-1, msg="Invalid embedding token consumption.")
        await finish_status_write(asyncio.to_thread(record_task_pipeline, db.get_bind(), task_id, doc_id, task_dataset_id, dataflow_id, log_dsl))
        return

    if not chunks:
        # Empty parser results are valid. A failed component returns {} and
        # must not be promoted to success by a final progress update.
        empty_result = payload == [] if selected in ("chunks", "json") else bool(selected) and payload == ""
        if empty_result:
            if pipeline_table_metadata(definition, task.get("name") or "", []) is not None:
                await finish_status_write(asyncio.to_thread(write_task_table_metadata, db.get_bind(), task_id, doc_id, task_dataset_id, {}))
            await _compile_document(db, task)
            set_progress(db, task_id, prog=1, msg="Dataflow finished with zero chunks.")
        else:
            set_progress(db, task_id, prog=-1, msg="Dataflow produced no usable output.")
        await finish_status_write(asyncio.to_thread(record_task_pipeline, db.get_bind(), task_id, doc_id, task_dataset_id, dataflow_id, log_dsl))
        return

    try:
        pending: list[dict[str, Any]] = []
        dimensions: set[int] = set()
        for chunk in chunks:
            if not isinstance(chunk, dict):
                raise ValueError("Invalid pipeline chunk")
            if "text" not in chunk and isinstance(chunk.get("content_with_weight"), str):
                chunk["text"] = chunk["content_with_weight"]
            if not isinstance(chunk.get("text"), str) or not chunk["text"].strip():
                raise ValueError("Missing pipeline text")
            fields = [key for key in chunk if re.fullmatch(r"q_[0-9]+_vec", key)]
            if len(fields) > 1:
                raise ValueError("Multiple pipeline embedding dimensions")
            field = fields[0] if fields else "vector"
            value = chunk.get(field)
            if value is None or (isinstance(value, list) and not value):
                chunk.pop(field, None)
                pending.append(chunk)
                continue
            vector = np.asarray(value)
            if vector.ndim != 1 or not vector.size or not np.isfinite(vector).all() or (fields and int(field[2:-4]) != vector.size):
                raise ValueError("Invalid pipeline embedding")
            dimensions.add(len(vector))
            chunk["vector"] = chunk[f"q_{len(vector)}_vec"] = vector.tolist()
        if pending:
            set_progress(db, task_id, prog=0.82, msg="\n-------------------------------------\nStart to embedding...")
            if encoder is None:
                kb = KnowledgebaseService.get_by_id(db, task_dataset_id)
                if not kb or kb.tenant_id != task["tenant_id"]:
                    raise LookupError("Dataset not available for this task")
                model_config = _worker_embedding_config(db, task["tenant_id"], kb.tenant_embd_id, kb.embd_id)
                embedding_model: _PipelineEncoder = LLMBundle(db, task["tenant_id"], model_config)
            else:
                embedding_model = encoder

            @timeout(60)
            def batch_encode(txts: list[str]) -> tuple[np.ndarray, int]:
                nonlocal embedding_model
                return embedding_model.encode([truncate_for_embedding(c, embedding_model.max_length) for c in txts])

            vects_batches = []
            texts = [o.get("questions") or o.get("summary") or o["text"] for o in pending]
            delta = 0.20 / (len(texts) // settings.EMBEDDING_BATCH_SIZE + 1)
            prog = 0.8
            for i in range(0, len(texts), settings.EMBEDDING_BATCH_SIZE):
                batch = texts[i : i + settings.EMBEDDING_BATCH_SIZE]
                async with embed_limiter:
                    vts, c = await thread_pool_exec(batch_encode, batch)
                vts = np.asarray(vts)
                if vts.ndim != 2 or len(vts) != len(batch) or not vts.size or not np.isfinite(vts).all():
                    raise ValueError("Invalid pipeline embedding batch")
                vects_batches.append(vts)
                embedding_token_consumption = embedding_token_count(c, embedding_token_consumption)
                prog += delta
                if i % (len(texts) // settings.EMBEDDING_BATCH_SIZE / 100 + 1) == 1:
                    set_progress(db, task_id, prog=prog, msg=f"{i + 1} / {len(texts) // settings.EMBEDDING_BATCH_SIZE}")

            vects = np.concatenate(vects_batches, axis=0) if len(vects_batches) > 1 else vects_batches[0]

            if len(vects) != len(pending):
                raise ValueError("Incomplete pipeline embedding response")
            for ck, encoded in zip(pending, vects, strict=True):
                v = np.asarray(encoded)
                if v.ndim != 1 or not v.size or not np.isfinite(v).all():
                    raise ValueError("Invalid embedding response")
                dimensions.add(len(v))
                ck["vector"] = ck[f"q_{len(v)}_vec"] = v.tolist()
        if len(dimensions) != 1 or (expected_dim is not None and expected_dim not in dimensions):
            raise ValueError("Inconsistent pipeline embedding dimensions")
    except TaskCanceledException:
        raise
    except Exception as e:
        set_progress(db, task_id, prog=-1, msg=f"Embedding failed ({type(e).__name__}).")
        await finish_status_write(asyncio.to_thread(record_task_pipeline, db.get_bind(), task_id, doc_id, task_dataset_id, dataflow_id, log_dsl))
        return

    table_metadata = pipeline_table_metadata(definition, task["name"], chunks)
    path = getattr(pipeline, "path", [])
    tokenizer_ran = bool(path) and isinstance(pipeline.get_component_obj(path[-1]), Tokenizer)
    metadata = {}
    for ck in chunks:
        ck["doc_id"] = doc_id
        ck["kb_id"] = [str(task["kb_id"])]
        ck["docnm_kwd"] = task["name"]
        ck["create_time"] = str(datetime.now()).replace("T", " ")[:19]
        ck["create_timestamp_flt"] = datetime.now().timestamp()
        row_key = ck.pop(TABLE_ROW_KEY, None)
        if table_metadata is not None and row_key is not None:
            # Equal text can carry different metadata or occur on two sheets.
            identity = f"\x00table:{row_key}\x00{ck['text']}{doc_id}"
            ck["id"] = xxhash.xxh64(identity.encode("utf-8")).hexdigest()
        elif not ck.get("id"):
            ck["id"] = xxhash.xxh64((ck["text"] + str(ck["doc_id"])).encode("utf-8")).hexdigest()
        finalize_index_terms(ck, tokenizer_ran=tokenizer_ran, language=task.get("language"))
        if "metadata" in ck:
            metadata = update_metadata_to(metadata, ck["metadata"])
            del ck["metadata"]
        if "content_with_weight" not in ck:
            ck["content_with_weight"] = ck["text"]
        del ck["text"]
        if "positions" in ck or "_pdf_positions" in ck:
            # Pipeline boxes are already one-based; legacy add_positions expects page indices.
            finalize_pdf_chunk(ck)
            ck.pop("positions", None)

    built_in = apply_built_in_metadata(task)
    if metadata or built_in:
        await finish_status_write(asyncio.to_thread(write_task_metadata, db.get_bind(), task_id, doc_id, task_dataset_id, metadata, built_in=built_in))

    await _persist_pdf_outline_from_storage(db, doc_id, task["name"], task_id, task_dataset_id)

    start_ts = timer()
    set_progress(db, task_id, prog=0.82, msg="[DOC Engine]:\nStart to index...")
    # 获取知识库名称和集合信息
    kb = KnowledgebaseService.get_by_id(db, task_dataset_id)
    kb_name = kb.name if kb else "default"
    collection_name = search.index_name_one(task["tenant_id"], kb_name)
    schema = await get_schema(collection_name)

    vector_size = next(iter(dimensions))
    chunks[0]["ingest_tokens_int"] = embedding_token_consumption
    e = await insert_chunks(db, task_id, task["tenant_id"], task["kb_id"], chunks, partial(set_progress, db, task_id, 0, MAXIMUM_TASK_PAGE_NUMBER), collection_name, schema)
    if not e:
        await finish_status_write(asyncio.to_thread(record_task_pipeline, db.get_bind(), task_id, doc_id, task_dataset_id, dataflow_id, log_dsl))
        return

    if table_metadata is not None:
        contribution = {key: values for key, values in table_metadata.items() if key not in metadata and key not in built_in}
        await finish_status_write(asyncio.to_thread(write_task_table_metadata, db.get_bind(), task_id, doc_id, task_dataset_id, contribution))

    time_cost = timer() - start_ts
    task_time_cost = timer() - task_start_ts
    await finish_status_write(asyncio.to_thread(increment_task_document, db.get_bind(), task_id, doc_id, task_dataset_id, embedding_token_consumption, len(chunks), task_time_cost))
    templates = getattr(pipeline, "compilation_templates", None)
    await _compile_document(db, task, collection_name, schema, vector_size, list(templates.values()) if isinstance(templates, dict) else [])
    set_progress(db, task_id, prog=1.0, msg=f"Indexing done ({time_cost:.2f}s). Task done ({task_time_cost:.2f}s)")
    logging.info(f"[Done], chunks({len(chunks)}), token({embedding_token_consumption}), elapsed:{task_time_cost:.2f}")
    await finish_status_write(asyncio.to_thread(record_task_pipeline, db.get_bind(), task_id, doc_id, task_dataset_id, dataflow_id, log_dsl))


async def _raptor_history(doc_id: str, tenant_id: str, kb_id: str) -> list[dict[str, Any]]:
    from common.doc_store.document_history import document_history

    def read() -> list[dict[str, Any]]:
        with db_connection() as reader:
            kb = KnowledgebaseService.get_by_id(reader, kb_id)
            if kb is None or kb.tenant_id != tenant_id:
                raise ValueError("RAPTOR dataset binding unavailable")
            index = search.index_name_one(tenant_id, kb.name)
        return document_history(settings.docStoreConn, index, kb_id, doc_id)

    return await thread_pool_exec(read)


async def get_raptor_chunk_field_map(doc_id: str, tenant_id: str, kb_id: str) -> dict[str, dict[str, Any]]:
    return summary_rows(await _raptor_history(doc_id, tenant_id, kb_id))


async def has_raptor_chunks(doc_id: str, tenant_id: str, kb_id: str) -> bool:
    return RAPTOR_TREE_BUILDER in collect_raptor_methods(await get_raptor_chunk_field_map(doc_id, tenant_id, kb_id))


def _raptor_signature(config: ParserRaptorSettings, chat: Any, embedding: Any, dimension: int, sources: dict[str, list[tuple[str, np.ndarray, str]]]) -> str:
    """Bind a checkpoint to the actual model registrations and ordered source snapshot."""

    def identity(model: Any) -> tuple[str, str]:
        info = getattr(model, "model_config", None)
        cfg = info if isinstance(info, dict) else {}
        return str(cfg.get("id") or ""), str(cfg.get("llm_name") or getattr(model, "llm_name", ""))

    digest = xxhash.xxh128()
    header = (WATERSHED_METHOD, config.model_dump(), identity(chat), identity(embedding), dimension)
    digest.update(json.dumps(header, sort_keys=True))
    for doc, items in sources.items():
        digest.update(json.dumps((doc, len(items))))
        for text, vector, key in items:
            if vector.shape != (dimension,) or not np.isfinite(vector).all():
                raise ValueError("Invalid RAPTOR source vector")
            digest.update(json.dumps((key, text), ensure_ascii=False))
            digest.update(np.asarray(vector, dtype="<f8").tobytes())
    return digest.hexdigest()


@timeout(3600)
async def run_raptor_for_kb(
    row: dict[str, Any],
    kb_parser_config: dict[str, Any],
    chat_mdl: Any,
    embd_mdl: Any,
    vector_size: int,
    callback: Callable[..., Any] | None = None,
    doc_ids: list[str] | None = None,
    db: Session | None = None,
    *,
    automatic: bool = False,
    schema: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int, dict[str, dict[str, dict[str, Any]]]]:
    from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor

    controls = ParserRaptorSettings.from_stored(kb_parser_config.get("raptor", {}))
    config = controls.model_dump()
    vector_field = "vector" if vector_size == 768 and not settings.DOC_ENGINE_INFINITY else f"q_{vector_size}_vec"
    doc_ids = list(dict.fromkeys(doc_ids or []))
    info = {}
    if db is not None and doc_ids:
        info = {doc.id: {"name": doc.name, "type": doc.type, "parser_id": doc.parser_id, "parser_config": doc.parser_config or {}} for doc in DocumentService.get_by_ids(db, doc_ids)}
        # LLM/embedding work must not keep a business transaction open.
        db.commit()
    snapshots = {doc: await _raptor_history(doc, row["tenant_id"], row["kb_id"]) for doc in [*doc_ids, GRAPH_RAPTOR_FAKE_DOC_ID]}
    summaries = {doc: summary_rows(rows) for doc, rows in snapshots.items()}
    previous: dict[str, dict[str, dict[str, Any]]] = {}
    results: list[dict[str, Any]] = []
    tokens = 0

    def report(**kwargs: Any) -> None:
        if callback:
            callback(**kwargs)

    # A Milvus 768 collection can have both the citation vector and a
    # separate indexed vector. Older summaries may only have the former.
    dual_vectors = vector_field == "vector" and any(field["name"] == "q_768_vec" for field in (schema or {}).get("fields", []))

    def source_vector(value: dict[str, Any]) -> Any:
        if dual_vectors and value.get("q_768_vec") is not None:
            return value["q_768_vec"]
        return value.get(vector_field)

    def complete_target(doc: str) -> bool:
        fields = summaries[doc]
        if not fields:
            return False
        positions = set()
        for value in fields.values():
            vector = source_vector(value)
            if value.get("available_int", 1) == 0 or vector is None or np.shape(vector) != (vector_size,) or not np.isfinite(vector).all():
                return False
            if dual_vectors and (value.get("q_768_vec") is None or not np.array_equal(value["q_768_vec"], value.get("vector"))):
                return False
            extra = _as_extra_dict(value.get("extra"))
            if extra.get("raptor_method") != RAPTOR_TREE_BUILDER or extra.get("raptor_clustering_method") != WATERSHED_METHOD:
                return False
            if extra.get("raptor_sources") != signatures[doc] or extra.get("raptor_summary_count") != len(fields):
                return False
            ordinal = extra.get("raptor_summary_index")
            if type(ordinal) is not int or ordinal < 0 or ordinal >= len(fields):
                return False
            positions.add(ordinal)
        return len(positions) == len(fields)

    sources: dict[str, list[tuple[str, np.ndarray, str]]] = {}
    for doc in doc_ids:
        details = info.get(doc, row)
        if should_skip_raptor(details.get("type"), details.get("parser_id", ""), details.get("parser_config", {}), config):
            report(msg=f"[RAPTOR] doc:{doc} skipped: {get_skip_reason(details.get('type'), details.get('parser_id', ''), details.get('parser_config', {}))}")
            continue
        # Manually added chunks may have a nullable order even when the
        # field exists. Keep those sources usable beside ordinary worker rows.
        rows = sorted(snapshots[doc], key=lambda value: (value.get("chunk_order_int") or 0, str(value.get("id") or value.get("pk") or "")))
        sources[doc] = [
            (value.get("content_with_weight", value.get("content")), np.asarray(source_vector(value)), str(value.get("id") or value.get("pk") or ""))
            for value in rows
            if str(value.get("id", value.get("pk"))) not in summaries[doc]
            and value.get("content_with_weight", value.get("content"))
            and source_vector(value) is not None
            and value.get("available_int", 1) != 0
            and not any(value.get(key) for key in ("knowledge_graph_kwd", "compile_kwd", "toc_kwd"))
        ]

    if controls.scope == "dataset":
        signatures = {GRAPH_RAPTOR_FAKE_DOC_ID: _raptor_signature(controls, chat_mdl, embd_mdl, vector_size, sources)}
    else:
        signatures = {doc: _raptor_signature(controls, chat_mdl, embd_mdl, vector_size, {doc: items}) for doc, items in sources.items()}

    async def generate(inputs: list[tuple[str, np.ndarray, str]], doc: str) -> bool:
        nonlocal tokens
        if len(inputs) <= 1:
            return False
        raptor = Raptor(
            chat_mdl,
            embd_mdl,
            controls.prompt,
            controls.max_token,
            clustering_threshold=controls.clustering_threshold,
            clustering_ratio=controls.clustering_ratio,
            max_errors=int(os.environ.get("RAPTOR_MAX_ERRORS", 3)),
        )
        built, layers = await raptor(inputs, callback=callback, task_id=row["id"])
        generated = built[len(inputs) :]
        if not generated:
            return False
        previous[doc] = summaries[doc]
        name = row["name"] if doc == GRAPH_RAPTOR_FAKE_DOC_ID else info.get(doc, {}).get("name") or row["name"]
        layer_map = {idx: level for level, (start, end) in enumerate(layers) for idx in range(start, end)}
        for idx, (content, vector, *metadata) in enumerate(generated, start=len(inputs)):
            if np.shape(vector) != (vector_size,) or not np.isfinite(vector).all():
                raise ValueError("Invalid RAPTOR summary vector")
            chunk = {
                "doc_id": doc,
                "kb_id": [str(row["kb_id"])],
                "docnm_kwd": name,
                "title_tks": rag_tokenizer.for_language(row.get("language")).tokenize(name),
                "raptor_kwd": "raptor",
                "extra": {
                    "raptor_method": RAPTOR_TREE_BUILDER,
                    "raptor_clustering_method": WATERSHED_METHOD,
                    "source_chunk_ids": metadata[0] if metadata else [],
                    "raptor_sources": signatures[doc],
                    "raptor_summary_index": idx - len(inputs),
                    "raptor_summary_count": len(generated),
                },
                "pk": make_raptor_summary_chunk_id(content, f"{doc}:{signatures[doc]}:{idx}:{row['id']}"),
                "create_time": str(datetime.now())[:19],
                "create_timestamp_flt": datetime.now().timestamp(),
                vector_field: vector.tolist(),
                "content_with_weight": content,
                "content_ltks": rag_tokenizer.for_language(row.get("language")).tokenize(content),
                "raptor_layer_int": layer_map[idx],
            }
            chunk["id"] = chunk["pk"]
            chunk["content_sm_ltks"] = rag_tokenizer.for_language(row.get("language")).fine_grained_tokenize(chunk["content_ltks"])
            if row.get("pagerank"):
                chunk[PAGERANK_FLD] = int(row["pagerank"])
            results.append(chunk)
            tokens += num_tokens_from_string(content)
        return True

    if config.get("scope", "file") == "file":
        all_available = bool(sources)
        for doc, inputs in sources.items():
            available = complete_target(doc)
            if available:
                report(msg=f"[RAPTOR] doc:{doc} checkpoint: matching summaries already available; skipping generation")
            else:
                available = await generate(inputs, doc)
            all_available = all_available and available
        # Do not remove a dataset tree if any eligible file failed to produce a tree.
        if not automatic and all_available and summaries[GRAPH_RAPTOR_FAKE_DOC_ID]:
            previous[GRAPH_RAPTOR_FAKE_DOC_ID] = summaries[GRAPH_RAPTOR_FAKE_DOC_ID]
    else:
        target = GRAPH_RAPTOR_FAKE_DOC_ID
        available = complete_target(target)
        if available:
            report(msg="[RAPTOR] dataset checkpoint: matching summaries already available; skipping generation")
        else:
            available = await generate([item for chunks in sources.values() for item in chunks], target)
        if available:
            for doc in sources:
                if summaries[doc] and (not automatic or doc == row["doc_id"]):
                    previous[doc] = summaries[doc]
    return results, tokens, previous


def _prepare_raptor_chunks(chunks: list[dict[str, Any]], schema: dict[str, Any]) -> list[dict[str, Any]]:
    """Preserve summary identity and JSON metadata through legacy conversion."""
    # A summary has no source positions, tags or page metadata. Keep absent
    # fields absent so the connector can use its native defaults instead of
    # comparing synthesized JSON strings with decoded database values.
    fields = {field["name"]: field for field in schema["fields"]}
    converted = []
    for source in chunks:
        chunk = convert_data_types(source, {"fields": [fields[name] for name in source if name in fields]})
        # The 768-dimensional Milvus schema reads citations from vector but
        # dense retrieval searches q_768_vec. Store the same embedding in both.
        if "vector" in chunk and "q_768_vec" in fields:
            indexed = fields["q_768_vec"]
            if indexed["type"] != DataType.FLOAT_VECTOR or int(indexed["params"]["dim"]) != 768 or len(chunk["vector"]) != 768:
                raise ValueError("RAPTOR summary embedding does not match the indexed 768-dimensional field")
            chunk["q_768_vec"] = chunk["vector"]
        # Match single precision columns exactly without reducing the precision
        # of dynamic fields or DOUBLE columns during independent verification.
        for name in fields.keys() & chunk.keys():
            if fields[name]["type"] == DataType.FLOAT:
                chunk[name] = float(np.float32(chunk[name]))
        chunk["id"] = chunk["pk"] = source["pk"]
        chunk["extra"] = copy.deepcopy(source["extra"])
        chunk["available_int"] = 1
        converted.append(chunk)
    return converted


def _commit_raptor_summaries(
    bind: Engine | Connection,
    task_id: str,
    tenant: str,
    dataset: str,
    index: str,
    chunks: list[dict[str, Any]],
    previous: dict[str, dict[str, dict[str, Any]]],
    cancellation: threading.Event | None = None,
    document_id: str | None = None,
) -> None:
    from sqlalchemy import select

    from api.db.db_models import Document, Knowledgebase, Task
    from common.doc_store.document_history import document_history, restore_document_history

    def owned_task(session: Session) -> Task:
        if document_id is not None:
            doc = session.scalar(select(Document).where(Document.kb_id == dataset, Document.id == document_id, Document.status == "1").with_for_update())
            if doc is None or not set(previous) <= {document_id, GRAPH_RAPTOR_FAKE_DOC_ID}:
                raise TaskCanceledException("RAPTOR document binding unavailable")
        kb = session.scalar(select(Knowledgebase).where(Knowledgebase.id == dataset, Knowledgebase.tenant_id == tenant).with_for_update())
        if kb is None or index != search.index_name_one(tenant, kb.name):
            raise ValueError("RAPTOR task/dataset binding unavailable")
        if document_id is None and kb.raptor_task_id != task_id:
            raise ValueError("RAPTOR task/dataset binding unavailable")
        task = session.scalar(select(Task).where(Task.id == task_id).with_for_update())
        if task is None or task.doc_id != (document_id or GRAPH_RAPTOR_FAKE_DOC_ID) or task.progress < 0:
            raise TaskCanceledException("RAPTOR task no longer active")
        return task

    native_complete = False
    native_snapshot: dict[str, dict[str, dict[str, Any]]] = {}
    original_chunk_ids = ""
    try:
        with Session(bind) as writer:
            task = owned_task(writer)
            original_chunk_ids = task.chunk_ids or ""
            native_snapshot = replace_raptor_summaries(
                settings.docStoreConn, index, dataset, chunks, previous, lambda: bool(cancellation and cancellation.is_set()) or has_canceled(task_id), settings.DOC_BULK_SIZE
            )
            native_complete = True
            # The ingestion task already owns source chunks. A dataset RAPTOR job owns only summaries.
            kept = [key for key in original_chunk_ids.split() if key not in previous.get(document_id, {})] if document_id is not None else []
            added = [str(chunk.get("id", chunk.get("pk"))) for chunk in chunks if document_id is None or chunk["doc_id"] == document_id]
            task.chunk_ids = " ".join([*kept, *added])
            writer.commit()
    except BaseException:
        if native_complete:
            # A failed/lost SQL commit is recovered only while the same task still
            # owns the dataset and its native tree has not changed since our write.
            with Session(bind) as recovery:
                task = owned_task(recovery)
                current = {doc: summary_rows(document_history(settings.docStoreConn, index, dataset, doc)) for doc in previous}
                if current != native_snapshot:
                    raise RuntimeError("RAPTOR SQL recovery conflict: native payload changed") from None
                # Validate every affected document before restoring any of them.
                for doc, old in previous.items():
                    identifiers = set(native_snapshot[doc])
                    restore_document_history(settings.docStoreConn, index, dataset, doc, list(old.values()), ids=list(set(old) | identifiers))
                task.chunk_ids = original_chunk_ids
                recovery.commit()
        raise


async def _write_raptor_summaries(
    bind: Engine | Connection, task_id: str, tenant: str, dataset: str, index: str, chunks: list[dict[str, Any]], previous: dict[str, dict[str, dict[str, Any]]], *, document_id: str | None = None
) -> None:
    cancellation = threading.Event()
    owned = asyncio.create_task(asyncio.to_thread(_commit_raptor_summaries, bind, task_id, tenant, dataset, index, chunks, previous, cancellation, document_id))
    try:
        await asyncio.shield(owned)
    except asyncio.CancelledError:
        cancellation.set()
        try:
            await finish_status_write(owned)
        except TaskCanceledException:
            pass
        raise

    # Graphs can be regenerated from summaries. Never roll back a committed summary on a graph failure.
    from api.db.services.raptor_graph_service import refresh_raptor_graph

    for target in previous:
        try:
            await finish_status_write(asyncio.to_thread(refresh_raptor_graph, bind, tenant, dataset, index, target))
        except TaskCanceledException:
            raise
        except Exception:
            logging.exception("Unable to refresh RAPTOR graph for %s/%s", dataset, target)


async def _detect_hierarchical_structure(chunks, title_chunker_config):
    """
    检测文档是否有层次结构

    参考 core/flow 的设计理念：
    - 不单独实现检测逻辑，而是直接调用 TitleChunker facade
    - 通过返回的 chapters 数量判断是否有结构

    Args:
        chunks: chunk 列表
        title_chunker_config: TitleChunker 配置

    Returns:
        bool: 是否有层次结构（chapters > 1 表示有结构）
    """
    from core.flow.utils import hierarchical_merge

    # 调用 hierarchical_merge 尝试识别结构
    result = await hierarchical_merge(
        chunks=chunks,
        levels=title_chunker_config.get("levels") if title_chunker_config else None,
        hierarchy=title_chunker_config.get("hierarchy", 1) if title_chunker_config else 1,
        callback=None,
        method=title_chunker_config.get("method", "hierarchy") if title_chunker_config else "hierarchy",
        include_heading_content=title_chunker_config.get("include_heading_content", False) if title_chunker_config else False,
    )

    chapters = result.get("chapters", [])

    # 如果识别出多个章节，说明有层次结构
    has_structure = len(chapters) > 1

    logging.info(f"Structure detection: {len(chapters)} chapters identified, has_structure={has_structure}")

    return has_structure


def _get_chunk_positions(chunk):
    positions = chunk.get("positions") or chunk.get("position_int") or []
    return [list(pos[:5]) for pos in positions if isinstance(pos, (list, tuple)) and len(pos) >= 5]


async def _hierarchical_merge(chunks, config, tenant_id=None, db=None):
    """
    层次化合并

    使用 core/flow/utils 的 hierarchical_merge 实现，并增强：
    - 位置信息合并
    - 图片合并（仅用于展示，不进行 OCR/VLM 处理）

    Args:
        chunks: chunk 列表
        config: 层次化配置，支持以下字段：
            - levels: 标题层级正则表达式
            - hierarchy: 合并到第几层
        tenant_id: 租户ID（保留参数，未使用）
        db: 数据库session（保留参数，未使用）

    注意：
        图片处理应该在 Parser 阶段配置（parse_method），而不是在这里。
        章节级的图片是合并后的巨图，不适合进行 OCR/VLM 处理。
    """
    from core.flow.utils import hierarchical_merge

    # 默认配置
    if not config:
        config = {"levels": [["^#\\s+", "^第[一二三四五六七八九十百]+章"], ["^##\\s+", "^\\d+\\.\\s+"]], "hierarchy": 1}

    levels = config.get("levels")
    hierarchy_level = config.get("hierarchy", 1)
    method = config.get("method", "hierarchy")
    include_heading_content = config.get("include_heading_content", False)

    # ⭐ 调用 core/flow/utils 的层次化合并
    result = await hierarchical_merge(chunks=chunks, levels=levels, hierarchy=hierarchy_level, callback=None, method=method, include_heading_content=include_heading_content)

    chapters = result.get("chapters", [])

    # ✨ 增强：为每个章节添加位置信息、图片合并
    for chapter in chapters:
        chapter_chunks = chapter.get("chunks", [])

        # 合并位置信息
        chapter_positions = _get_chunk_positions(chapter)
        for chunk in chapter_chunks:
            chapter_positions.extend(_get_chunk_positions(chunk))

        # 合并图片（内存中处理，不上传 MinIO）
        chapter_image = None
        for chunk in chapter_chunks:
            if chunk.get("image"):
                chapter_image = concat_img(chapter_image, chunk["image"])
        if chapter_image is None and chapter.get("image"):
            chapter_image = chapter.get("image")

        # 计算页码范围
        page_range = None
        if chapter_positions:
            pages = [p[0] for p in chapter_positions]
            page_range = [min(pages), max(pages)]

        # 添加到章节信息
        chapter["positions"] = chapter_positions
        chapter["position_int"] = [tuple(pos[:5]) for pos in chapter_positions]
        chapter["page_num_int"] = [int(pos[0]) for pos in chapter_positions]
        chapter["top_int"] = [int(pos[3]) for pos in chapter_positions]
        chapter["image"] = chapter_image
        chapter["page_range"] = page_range

    # ⚠️ 注意：不在章节级别处理合并后的图片
    #
    # 原因分析：
    # 1. Parser 阶段已经对每张原始图片进行了 OCR/VLM 处理
    # 2. 图片内容已经转化为文本，存储在 chunk 的 content_with_weight 中
    # 3. 章节级的图片是合并后的巨图（可能超过 65500 像素），VLM/OCR 无法处理
    # 4. 所有其他地方（parser/picture/parser_utils）都是处理单张原始图片
    # 5. 合并后的巨图在视觉上没有连贯性（只是垂直拼接），VLM 识别效果差
    #
    # 正确的流程：
    # - 用户配置 parse_method="qwen-vl-plus" → 在 Parser 阶段对每张图片进行 VLM
    # - TitleChunker 只负责合并文本（文本中已包含图片描述）
    # - 合并后的图片仅用于展示，不再进行 OCR/VLM 处理
    #
    # 参考：core/flow/parser/parser.py 第 346-375 行 - 只处理单张原始图片

    if config.get("image_model"):
        logging.info(
            f"Note: image_model ('{config.get('image_model')}') should be configured in parse_method, "
            f"not in hierarchical_config. Images are processed during parsing stage, "
            f"not during hierarchical merge. Each original image has already been processed individually."
        )

    # 构建结构信息
    structure = {
        "chapters": [
            {
                "title": ch["title"],
                "level": 0,
                "chunk_range": [ch["chunk_indices"][0], ch["chunk_indices"][-1]] if ch.get("chunk_indices") else [0, 0],
                "page_range": ch.get("page_range"),  # ✨ 页码范围
            }
            for ch in chapters
        ]
    }

    logging.info(f"TitleChunker: {len(chapters)} chapters identified")

    # 调试日志：打印每个章节的信息
    for idx, ch in enumerate(chapters):
        page_info = f", pages={ch['page_range']}" if ch.get("page_range") else ""
        logging.info(f"  Chapter {idx + 1}: title='{ch['title'][:30]}', chunks={len(ch.get('chunks', []))}, positions={len(ch.get('positions', []))}{page_info}")

    return {"chapters": chapters, "summaries": [ch["text"] for ch in chapters], "structure": structure}


def _get_default_metadata_fields():
    """
    获取默认元数据字段配置

    当用户未配置时，默认提取：摘要 + 语义标签
    """
    return [
        {
            "field_name": "document_summary",
            "prompt": """## 角色
你是一个文档摘要专家。

## 任务
为给定的文本内容生成简洁的摘要。

## 要求
- 摘要长度控制在 150-200 字。
- 准确捕捉主题和关键要点。
- 保持内容连贯、结构清晰。
- 聚焦最重要的信息。
- 摘要必须与给定文本内容使用相同的语言。
- 只输出摘要文本，不要输出其他内容。
""",
            "source": "global_summary",
            "call_mode": "single",
            "post_process": "none",
            "temperature": 0.3,
            "max_tokens": 400,
        },
        {
            "field_name": "semantic_tags",
            "prompt": """## 角色
你是一个文本分析专家。

## 任务
从给定的文本内容中提取最重要的关键词/短语。

## 要求
- 总结文本内容，提取最重要的 3-5 个关键词/短语。
- 关键词必须彼此独立，语义上不能有重叠。
- 缩写词与全称合并（优先使用全称）。
- 关键词必须与给定文本内容使用相同的语言。
- 关键词之间用英文逗号分隔。
- 只输出关键词，不要输出其他内容。
""",
            "source": "cluster_summaries",
            "call_mode": "batch",
            "post_process": "counter_top10",
            "temperature": 0.2,
            "max_tokens": 100,
        },
    ]


def _get_extraction_contents(source, summaries, chunks, cluster_results=None, original_length=0):
    """
    根据 source 参数选择数据源

    ✨ 新增：支持字典格式的 summaries（包含 text、positions）

    Args:
        source: 数据源类型
        summaries: 当前处理后的摘要列表（RAPTOR 聚类摘要或原始 chunks）
                   可以是 str 列表或 dict 列表（dict 包含 text、positions、image）
        chunks: 原始 chunks
        cluster_results: RAPTOR 完整结果（可选）
        original_length: 原始 chunk 数量

    Returns:
        list[str]: 用于提取的内容列表
    """

    # ✨ 辅助函数：提取文本（兼容字符串和字典）
    def extract_text(item):
        if isinstance(item, dict):
            return item.get("text", "")
        return item if isinstance(item, str) else ""

    if source == "global_summary":
        # 全局摘要：优先用 RAPTOR 最终摘要
        if cluster_results and len(cluster_results) > original_length:
            # RAPTOR 最后一个 = 全局摘要
            return [cluster_results[-1][0]]
        else:
            # 没用 RAPTOR，智能合并 chunks
            # 如果 summaries 为空，使用原始 chunks
            if not summaries:
                summaries = [c.get("content_with_weight", "") for c in chunks if c.get("content_with_weight")]

            if not summaries:
                # 仍然为空，返回空字符串（会被后续逻辑处理）
                return [""]

            # ✨ 提取文本（兼容新格式）
            texts = [extract_text(s) for s in summaries]

            # 根据 chunk 数量决定合并多少个
            if len(texts) <= 5:
                # 少量 chunk，全部合并
                combined = "\n\n".join(texts)
            elif len(texts) <= 20:
                # 中等数量，取前 10 个
                combined = "\n\n".join(texts[:10])
            else:
                # 大量 chunk，取前 20 个
                combined = "\n\n".join(texts[:20])

            return [combined]

    elif source == "cluster_summaries":
        # 聚类摘要：使用当前的 summaries（可能是 RAPTOR 摘要或原始 chunks）
        # 如果为空，使用原始 chunks
        if not summaries:
            summaries = [c.get("content_with_weight", "") for c in chunks if c.get("content_with_weight")]
        # ✨ 提取文本（兼容新格式）
        return [extract_text(s) for s in summaries]

    elif source == "original_chunks":
        # 原始 chunks
        return [c["content_with_weight"] for c in chunks]

    else:
        # 默认：global_summary
        return _get_extraction_contents("global_summary", summaries, chunks, cluster_results, original_length)


def _post_process_result(raw_output, post_process):
    """
    后处理 LLM 输出

    参考：
    - DocumentAnalysisService 第 759 行: semantic_tags = [t.strip() for t in result.split(",")]
    - keyword_extraction: 直接返回 LLM 原始输出

    Args:
        raw_output: LLM 输出（str 或 list[str]）
        post_process: 后处理策略

    Returns:
        处理后的结果
    """
    from collections import Counter

    if post_process == "none":
        # 原样返回（参考 core/flow/extractor）
        return raw_output

    elif post_process == "split_comma":
        # 简单按逗号分割（参考 DocumentAnalysisService 第 759 行）
        if isinstance(raw_output, list):
            all_items = []
            for r in raw_output:
                items = [t.strip() for t in r.split(",") if t.strip()]
                all_items.extend(items)
            return all_items
        else:
            return [t.strip() for t in raw_output.split(",") if t.strip()]

    elif post_process == "counter_top10":
        # 频次统计 top10（参考 DocumentAnalysisService._compute_frequency_tags）
        if isinstance(raw_output, list):
            all_items = []
            for r in raw_output:
                items = [t.strip() for t in r.split(",") if t.strip()]
                all_items.extend(items)
            counter = Counter(all_items)
            return [item for item, count in counter.most_common(10)]
        else:
            items = [t.strip() for t in raw_output.split(",") if t.strip()]
            return items

    elif post_process == "concat":
        # 拼接（batch 模式）
        if isinstance(raw_output, list):
            return "\n\n".join(raw_output)
        return raw_output

    else:
        # 未知策略，原样返回
        return raw_output


@timeout(3600)
@llm_bundle_scope()
async def run_analyze_v2_task(
    task: dict[str, Any],
    chat_mdl: Any,
    embd_mdl: Any,
    vector_size: int,
    db: Any,
    callback: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """
    执行 analyze_v2 文档分析任务

    ⭐ 完全基于 core/flow 组件实现，支持灵活配置

    功能特性：
    - Parser: 文档解析（支持 PDF/Word/Excel/PPT/图片/音视频等，支持 VLM 图片理解）
    - TitleChunker: 层次化章节合并
    - RAPTOR: 递归摘要聚类
    - Extractor: 元数据字段提取
    - 智能去重：smart/semantic/none

    Args:
        task: 任务信息，task["chunk_ids"] 中包含配置：
            config.processing_strategy: 处理策略 (auto/simple/hierarchical/raptor/hybrid)
            config.parse_method: 解析方法
                - "deepdoc": 深度解析（默认）
                - "plain_text": 纯文本解析
                - "mineru": MinerU 解析
                - "paddleocr": PaddleOCR 解析
                - "tcadp parser": 腾讯云 ADP 解析（支持 PDF/Excel/PPT）
                - "qwen-vl-plus": VLM 视觉理解（对每张原始图片）
                - "ocr": OCR 识别（对每张原始图片）
            config.table_result_type: TCADP 表格结果类型（默认 "1"）
            config.markdown_image_response_type: TCADP 图片响应类型（默认 "1"）
            config.parser_config: 完整解析器配置（优先级高于 parse_method）
                - pdf: {"parse_method": "deepdoc", "output_format": "json"}
                - excel: {"parse_method": "deepdoc", "output_format": "html"}
                - slides: {"parse_method": "deepdoc", "output_format": "json"}
                - image: {"parse_method": "ocr", "lang": "Chinese"}
                - word: {"output_format": "json"}
                - markdown: {"output_format": "json"}
                - email: {"output_format": "json", "fields": [...]}
                - video: {"vlm": {"llm_id": "..."}}
                - audio: {"vlm": {"llm_id": "..."}}
            config.hierarchical_config: 层次化配置
                - levels: 标题正则表达式列表
                - hierarchy: 层级（0=章节，1=章+节）
            config.raptor_config: RAPTOR 配置
                - clustering_threshold: 相邻余弦相似度分位数
                - clustering_ratio: 分组比例上限
                - max_token: 摘要目标长度
            config.metadata_fields: 元数据字段列表
                - field_name: 字段名
                - prompt: LLM 提示词
                - aggregate: 聚合策略
            config.dedup_strategy: 去重策略 (smart/semantic/none)
        chat_mdl: LLM 模型（用于摘要、提取）
        embd_mdl: Embedding 模型（用于 RAPTOR 聚类）
        vector_size: 向量维度
        db: 数据库 Session
        callback: 进度回调函数

    Returns:
        dict: {
            "metadata": {字段名: 提取的值},
            "processing_info": {处理统计信息},
            "structure": {文档结构信息（如有）}
        }

    示例配置 - 使用 TCADP 解析 Excel/PPT：
        {
            "parse_method": "tcadp parser",
            "table_result_type": "1",
            "markdown_image_response_type": "1"
        }

    示例配置 - 使用 VLM 处理图片：
        {
            "parse_method": "qwen-vl-plus",
            "image_system_prompt": "描述这张图片的关键信息",
            "lang": "Chinese"
        }
    """
    # 解析任务配置
    task_data = json.loads(task.get("chunk_ids", "{}"))
    config = task_data.get("config", {})

    task_id = task["id"]
    doc_id = config.get("doc_id")
    kb_id = config.get("kb_id") or task_data.get("kb_id")
    tenant_id = task.get("tenant_id")

    # 必须有 tenant_id
    if not tenant_id:
        error_msg = "analyze_v2 task missing tenant_id configuration"
        logging.error(f"Task {task_id}: {error_msg}")
        if callback:
            callback(prog=-1, msg=error_msg)
        raise ValueError(error_msg)

    # 进度回调
    if not callback:
        callback = lambda prog, msg: None

    try:
        raw_raptor = config.get("raptor_config")
        raptor_config = RaptorSettings.model_validate({} if raw_raptor is None else raw_raptor)

        # 1. 获取文档 chunks
        callback(prog=0.05, msg="读取文档内容...")

        chunks = []
        temp_file_path = task_data.get("temp_file_path")
        file_content_base64 = task_data.get("file_content_base64")
        filename = task_data.get("filename")

        # ⚠️ 优化：立即清理 file_content_base64（避免污染日志/数据库/Redis）
        # 提取后立即删除，不保存到任何地方
        has_base64 = file_content_base64 is not None
        file_size = task_data.get("file_size", 0)

        # 提前删除，避免后续 task_data 被打印/保存时包含大量 base64
        if has_base64:
            task_data["file_content_base64"] = f"<removed, {file_size} bytes>"  # 标记已删除

        # 情况1：直传文件，需要先解析
        if temp_file_path or file_content_base64:
            callback(prog=0.1, msg="解析文档...")

            # 读取文件内容
            if has_base64:
                import base64

                file_content = base64.b64decode(file_content_base64)
                logging.info(f"Task {task_id}: loaded file from base64 ({len(file_content)} bytes)")
                # base64 数据已在前面删除
            else:
                file_content = await get_storage_binary("multirag-temp", temp_file_path)
                logging.info(f"Task {task_id}: loaded file from MinIO ({len(file_content)} bytes)")

            # 解析文件（参考 PipelineAnalysisService._parse_uploaded_file）
            if not filename:
                filename = os.path.basename(temp_file_path) if temp_file_path else "document"

            callback(prog=0.15, msg="使用 core/flow 解析器...")

            # 使用 core/flow 逻辑解析（保留位置信息）
            from core.flow.utils import parse_file, split_chunks

            # 1. 解析文件（保留结构）
            # 支持两种配置方式（参考 core/flow/parser/parser.py 的 setups 结构）

            parser_config_dict = config.get("parser_config")  # 完整方式（优先）

            # TCADP parser 特有参数（腾讯云 ADP 解析）
            tcadp_table_result_type = config.get("table_result_type", "1")
            tcadp_markdown_image_response_type = config.get("markdown_image_response_type", "1")

            # 媒体上下文配置（为表格/图片添加周围文本）
            table_context_size = config.get("table_context_size", 0) or 0
            image_context_size = config.get("image_context_size", 0) or 0

            if parser_config_dict:
                # 方式 1：使用 parser_config 字典（用户一次性配置所有文件类型）
                pdf_config = parser_config_dict.get("pdf", {"parse_method": "deepdoc", "output_format": "json"})
                image_config = parser_config_dict.get("image", {"parse_method": "ocr", "lang": "Chinese"})
                excel_config = parser_config_dict.get("excel", {"parse_method": "deepdoc", "output_format": "html"})
                word_config = parser_config_dict.get("word", {"output_format": "json"})
                code_config = parser_config_dict.get("code", {"output_format": "text"})
                html_config = parser_config_dict.get("html", {"output_format": "text"})
                email_config = parser_config_dict.get("email", {"output_format": "json", "fields": None})
                video_config = parser_config_dict.get("video", {"vlm": {"llm_id": config.get("video_llm_name")}})
                audio_config = parser_config_dict.get("audio", {"vlm": {"llm_id": config.get("audio_llm_name")}})
                slides_config = parser_config_dict.get("slides", {"parse_method": "deepdoc", "output_format": "json"})
                markdown_config = parser_config_dict.get("markdown", {"output_format": "json"})
                epub_config = parser_config_dict.get("epub", {"output_format": "json"})
                logging.info("Using parser_config dictionary mode")
            else:
                # 方式 2：使用简化参数（自动应用到所有文件类型）
                parse_method = config.get("parse_method", "deepdoc")
                output_format = config.get("output_format", "json")

                # PDF 支持的 parse_method: deepdoc, plain_text, mineru, paddleocr, tcadp parser, 或 VLM 模型名
                pdf_parse_method = parse_method
                if parse_method in ["auto", "ocr", "vlm"]:
                    pdf_parse_method = "deepdoc"

                pdf_config = {
                    "parse_method": pdf_parse_method,
                    "output_format": output_format,
                    "lang": config.get("lang", "Chinese"),
                    # TCADP 参数（仅当 parse_method 为 tcadp parser 时生效）
                    "table_result_type": tcadp_table_result_type,
                    "markdown_image_response_type": tcadp_markdown_image_response_type,
                    "remove_toc": config.get("remove_toc", False),
                    # 媒体上下文
                    "table_context_size": table_context_size,
                    "image_context_size": image_context_size,
                }
                image_config = {
                    "parse_method": parse_method,  # ✅ 直接传递，支持任何 VLM 模型名
                    "llm_name": config.get("image_llm_name"),
                    "lang": config.get("lang", "Chinese"),
                    "system_prompt": config.get("image_system_prompt"),
                }
                # Excel 支持的 parse_method: deepdoc, tcadp parser
                excel_parse_method = "deepdoc"
                if parse_method.lower() == "tcadp parser":
                    excel_parse_method = "tcadp parser"
                excel_config = {
                    "parse_method": excel_parse_method,
                    "output_format": output_format if output_format in ["html", "json", "markdown"] else "html",
                    "table_result_type": tcadp_table_result_type,
                    "markdown_image_response_type": tcadp_markdown_image_response_type,
                    # 媒体上下文
                    "table_context_size": table_context_size,
                    "image_context_size": image_context_size,
                }
                word_config = {
                    "output_format": output_format,
                    "remove_toc": config.get("remove_toc", False),
                    "table_context_size": table_context_size,
                    "image_context_size": image_context_size,
                }
                code_config = {
                    "output_format": output_format if output_format in ["json", "text"] else "text",
                }
                html_config = {
                    "output_format": output_format if output_format in ["json", "text"] else "text",
                    "remove_toc": config.get("remove_toc", False),
                }
                email_config = {"output_format": output_format, "fields": config.get("email_fields")}
                video_llm_name = config.get("video_llm_name")
                if not video_llm_name:
                    candidate = config.get("parse_method")
                    if candidate and candidate not in ["deepdoc", "plain_text", "mineru", "paddleocr", "somark", "auto", "ocr", "vlm", "tcadp parser"]:
                        video_llm_name = candidate
                video_config = {"vlm": {"llm_id": video_llm_name}}
                # Audio 配置
                audio_llm_name = config.get("audio_llm_name")
                if not audio_llm_name:
                    candidate = config.get("parse_method")
                    if candidate and candidate not in ["deepdoc", "plain_text", "mineru", "paddleocr", "somark", "auto", "ocr", "vlm", "tcadp parser"]:
                        audio_llm_name = candidate
                audio_config = {"vlm": {"llm_id": audio_llm_name}}
                # PPT/Slides 支持的 parse_method: deepdoc, tcadp parser
                slides_parse_method = "deepdoc"
                if parse_method.lower() == "tcadp parser":
                    slides_parse_method = "tcadp parser"
                slides_config = {
                    "parse_method": slides_parse_method,
                    "output_format": "json",  # PPT 目前只支持 json
                    "table_result_type": tcadp_table_result_type,
                    "markdown_image_response_type": tcadp_markdown_image_response_type,
                    # 媒体上下文
                    "table_context_size": table_context_size,
                    "image_context_size": image_context_size,
                }
                markdown_config = {
                    "output_format": output_format if output_format in ["json", "text"] else "json",
                    "remove_toc": config.get("remove_toc", False),
                    "table_context_size": table_context_size,
                    "image_context_size": image_context_size,
                }
                epub_config = {
                    "output_format": output_format if output_format in ["json", "text"] else "json",
                }
                logging.info(f"Using simplified parse_method mode: {parse_method}")

            def _parser_callback(prog, msg=""):
                callback(prog=0.15 + prog * 0.05, msg=msg)

            parsed_result = await parse_file(
                filename=filename,
                binary=file_content,
                tenant_id=tenant_id,
                pdf_config=pdf_config,
                excel_config=excel_config,
                word_config=word_config,
                image_config=image_config,
                email_config=email_config,
                slides_config=slides_config,
                markdown_config=markdown_config,
                video_config=video_config,
                audio_config=audio_config,
                epub_config=epub_config,
                code_config=code_config,
                html_config=html_config,
                callback=_parser_callback,
            )

            logging.info(f"Task {task_id}: parsed with flow, format={parsed_result.get('output_format')}")

            # 2. 切分（支持重叠，保留位置，child-parent chunking）
            callback(prog=0.20, msg="智能切分中...")

            token_chunker_config = config.get("splitter_config") or {}
            chunk_token_size = token_chunker_config.get("chunk_token_size", 512)
            delimiters = token_chunker_config.get("delimiters")
            overlapped_percent = token_chunker_config.get("overlapped_percent", 0.1)  # 默认 10% 重叠
            children_delimiters = token_chunker_config.get("children_delimiters")  # child-parent chunking

            def _token_chunker_callback(prog, msg):
                callback(prog=0.20 + prog * 0.05, msg=msg)

            chunked_result = await split_chunks(
                parsed_result=parsed_result,
                chunk_token_size=chunk_token_size,
                delimiters=delimiters,
                overlapped_percent=overlapped_percent,
                children_delimiters=children_delimiters,
                table_context_size=table_context_size,
                image_context_size=image_context_size,
                callback=_token_chunker_callback,
            )

            # 3. 转换为 analyze_v2 格式
            chunks = []
            for c in chunked_result:
                chunk_dict = {"content_with_weight": c.get("text", ""), "embeddings": None}

                for field in ("doc_type_kwd", "position_int", "page_num_int", "top_int", "img_id"):
                    if field in c:
                        chunk_dict[field] = c[field]

                # 保留位置信息（如果有）
                if "positions" in c:
                    chunk_dict["positions"] = c["positions"]
                elif "position_int" in c:
                    chunk_dict["positions"] = c["position_int"]

                # 保留图片（如果有）
                if c.get("image"):
                    chunk_dict["image"] = c["image"]

                # 保留 mother chunk（child-parent chunking）
                if c.get("mom"):
                    chunk_dict["mom"] = c["mom"]

                chunks.append(chunk_dict)

            logging.info(f"Task {task_id}: flow parsing complete, {len(chunks)} chunks (overlap={overlapped_percent})")

        # 情况2：从 Milvus 获取已有文档
        elif doc_id and kb_id:
            callback(prog=0.1, msg="从向量库获取文档...")
            if vector_size != 768:
                vctr_nm = f"q_{vector_size}_vec"
            else:
                vctr_nm = "vector"

            for d in settings.retriever.chunk_list(doc_id, tenant_id, [kb_id], fields=["content_with_weight", vctr_nm], sort_by_position=True):
                chunks.append({"content_with_weight": d["content_with_weight"], "embeddings": np.array(d[vctr_nm]) if vctr_nm in d else None})

        if not chunks:
            callback(prog=-1, msg="未找到文档内容")
            return

        callback(prog=0.2, msg=f"文档已解析，共 {len(chunks)} 个片段")

        # 2. 根据策略处理（参考 PipelineAnalysisService._process_with_strategy）
        strategy = config.get("processing_strategy", "auto")
        title_chunker_config = config.get("hierarchical_config")

        # 2.1 自动选择策略（参考 PipelineAnalysisService._auto_select_strategy）
        if strategy == "auto":
            # 检测是否有层次结构（复用 core/flow/utils 的 hierarchical_merge）
            has_structure = await _detect_hierarchical_structure(chunks, title_chunker_config)
            is_long = len(chunks) > 50

            # ⚠️ 保护机制：如果没有检测到结构，不要使用 hierarchical 策略
            # 避免将所有 chunks 合并成一个超大章节
            if has_structure and is_long:
                strategy = "hybrid"
            elif has_structure:
                strategy = "hierarchical"
            elif len(chunks) > 10:
                strategy = "raptor"
            else:
                strategy = "simple"

            logging.info(f"Auto-selected strategy: {strategy} (has_structure={has_structure}, chunks={len(chunks)})")

        summaries = []
        cluster_count = 0
        cluster_results = None
        components_used = ["Parser"]
        structure_info = None

        # 2.2 根据策略处理
        if strategy == "simple":
            # 直接使用原始 chunks
            summaries = [c["content_with_weight"] for c in chunks]
            callback(prog=0.5, msg=f"使用简单策略，共 {len(summaries)} 个片段")

        elif strategy == "hierarchical":
            # 使用 TitleChunker（参考 core/flow/chunker/title_chunker）
            components_used.append("TitleChunker")
            callback(prog=0.3, msg="层次化合并处理...")

            # ✨ 传递 tenant_id 和 db 以支持 VLM 图片理解
            hierarchical_result = await _hierarchical_merge(chunks, title_chunker_config, tenant_id=tenant_id, db=db)
            summaries = hierarchical_result.get("summaries", [])
            structure_info = hierarchical_result.get("structure")

            # ⚠️ 保护机制：检查是否真的识别出了结构
            if len(summaries) == 1 and len(chunks) > 10:
                logging.warning(
                    f"TitleChunker only identified 1 chapter from {len(chunks)} chunks. "
                    f"This may indicate no matching title structure was found. "
                    f"Consider using 'auto' strategy or adjusting hierarchical_config."
                )

            callback(prog=0.7, msg=f"层次化合并完成，{len(summaries)} 个章节")

        elif strategy == "hybrid":
            # 混合：先 TitleChunker，再 RAPTOR
            components_used.extend(["TitleChunker", "RAPTOR"])
            callback(prog=0.3, msg="混合处理：层次化 + RAPTOR...")
            raptor_chat_config = rebind_model_config(db, chat_mdl, LLMType.CHAT.value)
            raptor_chat_mdl = LLMBundle(None, chat_mdl.tenant_id, raptor_chat_config)
            raptor_embd_config = rebind_model_config(db, embd_mdl, LLMType.EMBEDDING.value)
            raptor_embd_mdl = LLMBundle(None, embd_mdl.tenant_id, raptor_embd_config)

            # 先层次化
            # ✨ 传递 tenant_id 和 db 以支持 VLM 图片理解
            hierarchical_result = await _hierarchical_merge(chunks, title_chunker_config, tenant_id=tenant_id, db=db)
            chapters = hierarchical_result.get("chapters", [])
            structure_info = hierarchical_result.get("structure")

            # ⚠️ 保护机制：检查是否真的识别出了结构
            if len(chapters) == 1 and len(chunks) > 10:
                logging.warning(f"TitleChunker only identified 1 chapter from {len(chunks)} chunks in hybrid strategy. Falling back to RAPTOR-only processing to avoid creating a single huge chapter.")
                # 降级为纯 RAPTOR 策略：构造一个完整的 chapter 对象
                chapters = [
                    {
                        "chunks": chunks,
                        "title": "Full Document",
                        "text": "\n".join([c.get("content_with_weight", "") for c in chunks]),
                        "chunk_indices": list(range(len(chunks))),
                        "positions": [],
                        "image": None,
                        "page_range": None,
                    }
                ]

            # 对每个章节独立运行 RAPTOR
            all_summaries = []
            for idx, chapter in enumerate(chapters):
                chapter_chunks = chapter["chunks"]
                chapter_title = chapter.get("title", "")[:30]  # 前30个字符

                logging.info(f"Hybrid: processing chapter {idx + 1}/{len(chapters)}, title='{chapter_title}', chunks={len(chapter_chunks)}")

                if len(chapter_chunks) > 10:
                    # 章节较长，使用 RAPTOR
                    chapter_raptor_inputs = []
                    # ✨ 新增：保存元数据（位置和图片）以便 RAPTOR 后关联
                    chunk_metadata = []

                    for chunk in chapter_chunks:
                        text = chunk.get("content_with_weight", "")
                        embd_result, _ = await thread_pool_exec(raptor_embd_mdl.encode, [text])
                        embd = embd_result[0] if len(embd_result) > 0 else np.array([])
                        if len(embd) > 0:
                            chapter_raptor_inputs.append((text, embd, [str(len(chunk_metadata))]))
                            # ✨ 保存元数据
                            positions = _get_chunk_positions(chunk)
                            chunk_metadata.append({"positions": positions, "image": chunk.get("image"), "page_nums": sorted({p[0] for p in positions}) if positions else []})

                    from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor

                    raptor = Raptor(
                        raptor_chat_mdl,
                        raptor_embd_mdl,
                        **raptor_config.model_dump(),
                        max_errors=int(os.environ.get("RAPTOR_MAX_ERRORS", 3)),
                    )
                    chapter_results, _ = await raptor(chapter_raptor_inputs, callback=lambda msg: callback(prog=0.5, msg=f"RAPTOR ({chapter['title'][:20]}): {msg}"))

                    # ✨ 提取聚类摘要（RAPTOR 生成的新节点）
                    original_len = len(chapter_raptor_inputs)
                    if len(chapter_results) > original_len:
                        # RAPTOR 生成的摘要节点（索引 >= original_len）
                        for i in range(original_len, len(chapter_results)):
                            summary_text = chapter_results[i][0]

                            # The hierarchy carries original source IDs through every summary layer.
                            child_indices = [int(source) for source in chapter_results[i][2]]

                            # 合并子节点的位置
                            merged_positions = []
                            merged_image = None
                            for child_idx in child_indices:
                                if child_idx < len(chunk_metadata):
                                    meta = chunk_metadata[child_idx]
                                    if meta["positions"]:
                                        merged_positions.extend(meta["positions"])
                                    if meta["image"]:
                                        merged_image = concat_img(merged_image, meta["image"])

                            all_summaries.append(
                                {
                                    "text": summary_text,
                                    "positions": merged_positions,
                                    "image": merged_image,
                                    "is_cluster_summary": True,  # 标记为聚类摘要
                                }
                            )
                else:
                    # ✨ 章节较短，直接使用（保留位置信息）
                    for c in chapter_chunks:
                        positions = _get_chunk_positions(c)
                        all_summaries.append({"text": c.get("content_with_weight", ""), "positions": positions, "image": c.get("image")})

            summaries = all_summaries
            cluster_count = len(summaries)
            callback(prog=0.7, msg=f"混合处理完成，{len(chapters)} 个章节，{cluster_count} 个摘要")

        elif strategy == "raptor":
            # 使用 RAPTOR
            components_used.append("RAPTOR")
            callback(prog=0.3, msg="RAPTOR 聚类处理...")
            raptor_chat_config = rebind_model_config(db, chat_mdl, LLMType.CHAT.value)
            raptor_chat_mdl = LLMBundle(None, chat_mdl.tenant_id, raptor_chat_config)
            raptor_embd_config = rebind_model_config(db, embd_mdl, LLMType.EMBEDDING.value)
            raptor_embd_mdl = LLMBundle(None, embd_mdl.tenant_id, raptor_embd_config)

            # ⚠️ 降级保护：chunk 太少（< 3）时，RAPTOR 无法有效聚类
            if len(chunks) < 3:
                logging.info(f"RAPTOR: chunk count={len(chunks)} < 3, using simple strategy instead")
                summaries = [c["content_with_weight"] for c in chunks]
                cluster_count = 0
                cluster_results = None
                callback(prog=0.7, msg=f"文档过短（{len(chunks)} chunks），使用简单策略")
            else:
                # 正常 RAPTOR 流程
                raptor_inputs = []
                for chunk in chunks:
                    text = chunk.get("content_with_weight", "")
                    embd = chunk.get("embeddings")

                    if embd is None or (isinstance(embd, np.ndarray) and embd.size == 0):
                        embd_result, _ = await thread_pool_exec(raptor_embd_mdl.encode, [text])
                        embd = embd_result[0] if len(embd_result) > 0 else np.array([])

                    if len(embd) > 0:
                        raptor_inputs.append((text, embd))

                from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor

                raptor = Raptor(
                    raptor_chat_mdl,
                    raptor_embd_mdl,
                    **raptor_config.model_dump(),
                    max_errors=int(os.environ.get("RAPTOR_MAX_ERRORS", 3)),
                )

                cluster_results, _ = await raptor(raptor_inputs, callback=lambda msg: callback(prog=0.5, msg=f"RAPTOR: {msg}"))

                original_length = len(raptor_inputs)
                if len(cluster_results) > original_length:
                    # 有聚类摘要
                    summaries = [cluster_results[i][0] for i in range(original_length, len(cluster_results))]
                    cluster_count = len(summaries)
                else:
                    # 没有聚类摘要（chunk 太少），使用原始 chunks
                    summaries = [text for text, _ in cluster_results] if cluster_results else [c["content_with_weight"] for c in chunks]
                    cluster_count = 0

                callback(prog=0.7, msg=f"RAPTOR 生成了 {cluster_count} 个聚类摘要，共 {len(summaries)} 个片段")
        else:
            summaries = [c["content_with_weight"] for c in chunks]
            callback(prog=0.5, msg=f"使用简单策略，共 {len(summaries)} 个片段")

        # 3. 提取元数据（参考 keyword_extraction 和 DocumentAnalysisService 的标准模式）
        callback(prog=0.75, msg="提取文档元数据...")

        metadata = {}
        metadata_fields = config.get("metadata_fields")

        # 如果没有配置，使用默认（摘要 + 标签）
        if not metadata_fields:
            metadata_fields = _get_default_metadata_fields()

        # 保存 cluster_results 用于数据源选择
        cluster_results_for_source = cluster_results if cluster_count > 0 else None
        original_chunk_length = len(chunks)

        for field_config in metadata_fields:
            field_name = field_config.get("field_name")
            source = field_config.get("source", "global_summary")
            call_mode = field_config.get("call_mode", "single")
            post_process = field_config.get("post_process", "none")

            try:
                # 1. 获取数据源
                contents = _get_extraction_contents(source, summaries, chunks, cluster_results_for_source, original_chunk_length)

                # 2. 调用 LLM（参考 keyword_extraction 的标准模式）
                from core.prompts.generator import message_fit_in

                if call_mode == "single":
                    # 合并后一次调用
                    combined_content = "\n\n".join(contents) if isinstance(contents, list) else contents[0]

                    # 使用 message_fit_in（项目标准）
                    msg = [{"role": "system", "content": field_config.get("prompt")}, {"role": "user", "content": combined_content}]
                    _, msg = message_fit_in(msg, chat_mdl.max_length)

                    def do_chat_single():
                        return chat_mdl.chat(msg[0]["content"], msg[1:], {"temperature": field_config.get("temperature", 0.1), "max_tokens": field_config.get("max_tokens", 512)})

                    raw_output = await thread_pool_exec(do_chat_single)

                    # 清理输出（参考 keyword_extraction）
                    raw_output = re.sub(r"^.*</think>", "", raw_output, flags=re.DOTALL).strip()
                    if raw_output.find("**ERROR**") >= 0:
                        raw_output = ""

                elif call_mode == "batch":
                    # 每个内容调用一次（需要频次统计的场景）
                    raw_outputs = []
                    for content in contents:
                        msg = [{"role": "system", "content": field_config.get("prompt")}, {"role": "user", "content": content}]
                        _, msg = message_fit_in(msg, chat_mdl.max_length)

                        def do_chat_batch(m):
                            return chat_mdl.chat(m[0]["content"], m[1:], {"temperature": field_config.get("temperature", 0.1), "max_tokens": field_config.get("max_tokens", 512)})

                        result = await thread_pool_exec(do_chat_batch, msg)

                        result = re.sub(r"^.*</think>", "", result, flags=re.DOTALL).strip()
                        if result.find("**ERROR**") < 0:
                            raw_outputs.append(result)

                    raw_output = raw_outputs

                # 3. 后处理
                metadata[field_name] = _post_process_result(raw_output, post_process)

                logging.info(f"Extracted {field_name}: {metadata[field_name]}")

            except TaskCanceledException:
                raise
            except Exception as e:
                logging.exception(f"Failed to extract {field_name}: {e}")
                metadata[field_name] = None

        # 4. 构建结果（与 PipelineAnalysisService 保持一致）
        result = {
            "metadata": metadata,
            "processing_info": {"strategy_used": strategy, "chunk_count": len(chunks), "dedup_strategy": config.get("dedup_strategy", "smart"), "components_used": components_used},
        }

        # 添加结构信息（如果使用了 TitleChunker）
        if structure_info:
            result["structure"] = structure_info

        # 添加聚类信息（如果使用了 RAPTOR）
        if cluster_count > 0:
            result["processing_info"]["cluster_count"] = cluster_count

        # 5. 保存结果
        callback(prog=0.95, msg="保存分析结果...")

        task_data["result"] = result

        from api.db.db_models import Task as TaskModel
        from api.db.db_models import db_connection

        with db_connection() as new_db:
            task_record = new_db.query(TaskModel).filter(TaskModel.id == task_id).first()
            if task_record:
                task_record.chunk_ids = json.dumps(task_data, ensure_ascii=False)
                new_db.commit()
                logging.info(f"Task {task_id}: saved result to database")

        callback(prog=1.0, msg="分析完成")

        logging.info(f"analyze_v2 task {task_id} completed: {len(chunks)} chunks, {len(summaries)} summaries, {len(metadata)} metadata fields")

        return result

    except TaskCanceledException:
        raise
    except Exception as e:
        logging.exception(f"analyze_v2 task {task_id} failed: {e}")
        if callback:
            callback(prog=-1, msg=f"任务失败: {e!s}")
        raise


async def delete_image(kb_id, chunk_id):
    try:
        async with minio_limiter:
            settings.STORAGE_IMPL.delete(kb_id, chunk_id)
    except Exception:
        logging.exception(f"Deleting image of chunk {chunk_id} got exception")
        raise


async def _fail_chunk_insertion(
    db: Session, task_id: str, task_dataset_id: str, chunks: list[dict[str, Any]], written_ids: list[str], progress_callback: Callable[..., Any], collection_name: str, error: Exception
) -> None:
    """Remove this run's chunks while the task still owns the document, then report the failed step."""
    step = "Writing chunks to the vector store failed" if isinstance(error, SourceChunkWriteError) else "Saving the chunk records failed"
    outcome = "Chunks written by this run were removed; parse the document again."
    document_id = chunks[0].get("doc_id")
    if isinstance(error, SupersededDocumentTask):
        # The document now belongs to a stop request or a newer task.
        progress_callback(-1, msg="The task was canceled or replaced before all chunks were written.")
        return
    if document_id and document_id != GRAPH_RAPTOR_FAKE_DOC_ID:
        try:
            if not await finish_status_write(asyncio.to_thread(discard_task_chunks, db.get_bind(), task_id, document_id, task_dataset_id, collection_name, written_ids)):
                outcome = "The task was canceled or replaced, so nothing was removed."
        except Exception:
            logging.exception("Chunks of failed task %s could not be removed", task_id)
            outcome = "Some chunks could not be removed; clear the existing chunks when you parse the document again."
    else:
        outcome = "Run the task again."
    # Failing the task ends its ownership, so this must follow the cleanup.
    progress_callback(-1, msg=f"{step} ({type(error.__cause__ or error).__name__}). {outcome}")


async def insert_chunks(
    db: Session, task_id: str, task_tenant_id: str, task_dataset_id: str, chunks: list[dict[str, Any]], progress_callback: Callable[..., Any], collection_name: str, schema: dict[str, Any]
) -> bool:
    """
    将chunks批量插入向量数据库（支持 Milvus/ES/OpenSearch/Infinity），包含类型转换和错误处理

    Args:
        db: 数据库Session
        task_id: 任务ID
        task_tenant_id: 租户ID
        task_dataset_id: 数据集ID (ES 中作为 knowledgebaseId)
        chunks: 要插入的chunk列表
        progress_callback: 进度回调函数
        collection_name: 集合/索引名称
        schema: 集合 schema，用于数据类型转换 (ES 返回空 schema)

    Returns:
        成功返回True，失败返回False
    """
    for chunk_order, ck in enumerate(chunks):
        ck.setdefault("chunk_order_int", chunk_order)
        # Pipeline chunks carry id; Milvus conversion otherwise supplies an
        # empty primary key and silently overwrites unrelated pipeline rows.
        if not ck.get("pk") and ck.get("id"):
            ck["pk"] = ck["id"]

    # 处理 mother chunks (用于 child-parent chunking)
    mothers = []
    mother_ids = set()
    for ck in chunks:
        mom = ck.get("mom") or ck.get("mom_with_weight") or ""
        if not mom:
            continue
        mom_id = xxhash.xxh64(mom.encode("utf-8")).hexdigest()
        ck["mom_id"] = mom_id
        if mom_id in mother_ids:
            continue
        mother_ids.add(mom_id)
        mom_ck = copy.deepcopy(ck)
        mom_ck["pk"] = mom_id  # 同时设置 pk 字段，确保 Milvus 主键正确
        mom_ck["id"] = mom_id
        mom_ck["content_with_weight"] = mom
        mom_ck["available_int"] = 0
        flds = list(mom_ck.keys())
        for fld in flds:
            # pk 是 Milvus 主键，必须保留
            if fld not in [
                "id",
                "pk",
                "mom_id",
                "content_with_weight",
                "doc_id",
                "docnm_kwd",
                "kb_id",
                "available_int",
                "position_int",
                "create_timestamp_flt",
                "page_num_int",
                "top_int",
                "chunk_order_int",
            ]:
                del mom_ck[fld]
        mothers.append(mom_ck)

    # IDs this run has tried to write, including a batch whose outcome is unknown.
    written_ids: list[str] = []

    # 先插入 mother chunks
    for b in range(0, len(mothers), settings.DOC_BULK_SIZE):
        mother_batch = mothers[b : b + settings.DOC_BULK_SIZE]
        converted_batch = [convert_data_types(m, schema) for m in mother_batch]
        written_ids.extend(str(m["id"]) for m in mother_batch)
        try:
            await finish_status_write(asyncio.create_task(asyncio.to_thread(insert_source_chunks, db.get_bind(), converted_batch, collection_name, task_dataset_id, task_id)))
        except TaskCanceledException:
            raise
        except Exception as error:
            logging.exception("Insert mother chunks failed")
            await _fail_chunk_insertion(db, task_id, task_dataset_id, chunks, written_ids, progress_callback, collection_name, error)
            return False

        task_canceled = has_canceled(task_id)
        if task_canceled:
            progress_callback(-1, msg="Task has been canceled.")
            return False

    successful_inserts = []

    # 循环分批插入
    for b in range(0, len(chunks), settings.DOC_BULK_SIZE):
        # 取出本批次要插入的chunks
        chunk_batch = chunks[b : b + settings.DOC_BULK_SIZE]

        # 将本批次内的数据先做类型转换
        converted_batch = []
        for chunk in chunk_batch:
            converted_chunk = convert_data_types(chunk, schema)
            converted_batch.append(converted_chunk)

        try:
            for chunk in converted_batch:
                if "id" not in chunk and "pk" in chunk:
                    chunk["id"] = chunk["pk"]
            written_ids.extend(str(chunk["id"]) for chunk in converted_batch)
            await finish_status_write(asyncio.create_task(asyncio.to_thread(insert_source_chunks, db.get_bind(), converted_batch, collection_name, task_dataset_id, task_id)))
            successful_inserts.append({"insert_count": len(converted_batch)})

        except TaskCanceledException:
            raise
        except Exception as error:
            logging.exception("Insert chunks failed: ids=%s", written_ids[-len(converted_batch) :])
            await _fail_chunk_insertion(db, task_id, task_dataset_id, chunks, written_ids, progress_callback, collection_name, error)
            return False  # 出错后返回False

        # 检查任务是否被取消
        task_canceled = has_canceled(task_id)
        if task_canceled:
            progress_callback(-1, msg="Task has been canceled.")
            return False

        # 每插入一定批次，做一次进度回调
        if b % 128 == 0:
            progress = 0.8 + 0.1 * (b + 1) / len(chunks)
            progress_callback(prog=progress, msg="")

        # Ordinary source writes register cumulative chunk IDs and SQL counts
        # inside the same Doc -> Task lock as insertion. Special products retain
        # their separate task contract.
        if all(chunk.get("raptor_kwd") or chunk.get("knowledge_graph_kwd") or chunk.get("compile_kwd") or chunk.get("doc_id") == "graph_raptor_x" for chunk in chunk_batch):
            TaskService.update_chunk_ids(db, task_id, " ".join(str(chunk["pk"]) for chunk in chunk_batch))

    # 统计并记录插入结果
    if successful_inserts:
        total_insert_count = sum(item.get("insert_count", 0) for item in successful_inserts)
        db_type = settings.docStoreConn.db_type()
        logging.info(f"Successfully inserted {total_insert_count} chunks into {db_type} index '{collection_name}'")

    return True


async def _shutdown_toc_executor(executor: concurrent.futures.ThreadPoolExecutor, toc_future: Awaitable[Any] | None, result_observed: bool) -> None:
    """Join owned TOC work off-loop before the task releases its session."""
    executor.shutdown(wait=False, cancel_futures=True)

    async def drain() -> None:
        await asyncio.to_thread(executor.shutdown, wait=True, cancel_futures=True)
        if toc_future is not None:
            result = (await asyncio.gather(toc_future, return_exceptions=True))[0]
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError) and not result_observed:
                logging.error("TOC generation failed during task cleanup", exc_info=(type(result), result, result.__traceback__))

    await finish_status_write(asyncio.create_task(drain()))


async def _compile_document(
    db: Session,
    task: dict[str, Any],
    index: str = "",
    schema: dict[str, Any] | None = None,
    vector_size: int = 0,
    pipeline_templates: list[dict[str, Any]] | None = None,
) -> None:
    from api.db.services.compilation_task_service import claim_finalizer, last_shard
    from api.db.services.compilation_template_group_service import compilation_group_ids

    config = task.get("parser_config") or {}
    automatic = (config.get("raptor") or {}).get("do_raptor") is True
    compile_structure = bool(pipeline_templates or compilation_group_ids(config))
    if not (automatic or compile_structure) or not last_shard(db, task):
        return
    if not index:
        # An empty last page can still complete a document with nonempty earlier pages.
        populated = db.scalar(select(Task.id).where(Task.doc_id == task["doc_id"], Task.chunk_ids != "").limit(1))
        db.commit()
        if not populated:
            return

    bind = db.get_bind()

    async def summarize() -> None:
        if not automatic:
            return
        try:
            # Never share the structure compiler's transaction across coroutines.
            with Session(bind) as session:
                await _run_document_raptor(session, task, index, schema, vector_size)
        except TaskCanceledException:
            raise
        except Exception:
            logging.exception("Automatic RAPTOR failed for document %s, retaining indexed chunks", task["doc_id"])

    async def compile_templates() -> None:
        if compile_structure:
            from core.svr.knowledge_compilation import run_compilation

            await run_compilation(db, task, "structure", pipeline_templates=pipeline_templates, shard_ready=True, progress=lambda msg: set_progress(db, task["id"], msg=msg))

    with claim_finalizer(db, task):
        outcomes = await asyncio.gather(compile_templates(), summarize(), return_exceptions=True)
        if has_canceled(task["id"]):
            raise TaskCanceledException("Document finalization canceled")
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome


async def _run_document_raptor(db: Session, task: dict[str, Any], index: str, schema: dict[str, Any] | None, dim: int) -> None:
    from api.db.joint_services.tenant_model_service import build_default_bundle_async, build_named_bundle_async
    from api.db.services.compilation_task_service import prepare_document_raptor

    tenant, doc = task["tenant_id"], task["doc_id"]
    config, docs, kb_name, embedding_id = prepare_document_raptor(db, task)
    collection = search.index_name_one(tenant, kb_name)
    if index and index != collection:
        raise TaskCanceledException("RAPTOR dataset changed")
    if schema is None:
        schema = await get_schema(collection)
    if dim <= 0:
        dim = next((int(field["params"]["dim"]) for field in schema["fields"] if field["name"] == "vector" or re.fullmatch(r"q_\d+_vec", field["name"])), 0)
    if dim <= 0:
        rows = await _raptor_history(doc, tenant, task["kb_id"])
        dim = next((int(key[2:-4]) for row in rows for key in row if re.fullmatch(r"q_\d+_vec", key)), 0)
        if not dim:
            raise ValueError("Missing document vector dimension")

    async def bundle(kind: str, model_id: str | None) -> LLMBundle:
        lang = task.get("language") or "Chinese"
        if model_id:
            return await build_named_bundle_async(tenant, kind, model_id, lang=lang)
        return await build_default_bundle_async(tenant, kind, lang=lang)

    async with kg_limiter:
        chat = await bundle("chat", config.get("llm_id") or task.get("kb_llm_id"))
        embedding = await bundle("embedding", embedding_id or task.get("tenant_embd_id") or task.get("embd_id"))
        chunks, _, previous = await run_raptor_for_kb(task, config, chat, embedding, dim, doc_ids=docs, db=db, automatic=True, schema=schema)
    if previous:
        await _write_raptor_summaries(db.get_bind(), task["id"], tenant, task["kb_id"], collection, _prepare_raptor_chunks(chunks, schema), previous, document_id=doc)


@timeout(60 * 60 * 3, 1)
@llm_bundle_scope()
async def do_handle_task(db: Session, task: Any) -> None:
    # 将 Row 转换为字典，确保可以修改字段
    task = task._asdict() if hasattr(task, "_asdict") else dict(task)
    if task.get("language") is None:
        task["language"] = "Chinese"
        logging.warning("Task %s has no language set, falling back to Chinese", task.get("id"))

    # 预处理 auth 列，转换为列表，处理 None 值
    def convert_auth(auth_str: Any) -> Any:
        if auth_str is None:
            return []  # 如果 auth 为 None，转换为空列表
        try:
            return json.loads(auth_str) if isinstance(auth_str, str) else auth_str
        except json.JSONDecodeError:
            logging.exception(f"Failed to decode auth field: {auth_str}")
            return []  # 解析失败时，返回空列表

    task_type = task.get("task_type", "")

    if task_type in STRUCTURE_TASKS:
        # A dataset rebuild uses the published document manifests. It must
        # never borrow model settings or credentials from a sample document.
        from core.svr.dataset_structure import build_structure

        db.commit()
        await finish_status_write(asyncio.to_thread(build_structure, db.get_bind().engine, task))
        return

    if task_type == "memory":
        if supports_coordinated_writes():
            if db.new or db.dirty or db.deleted:
                raise RuntimeError("Coordinated memory work requires a session without pending changes")
            if db.in_transaction():
                db.rollback()
            if await handle_coordinated_task(task):
                return
        await handle_save_to_memory_task(db, task)
        return

    if task_type == "dataflow" and task.get("doc_id", "") == CANVAS_DEBUG_DOC_ID:
        await run_dataflow(db, task)
        return

    # analyze_v2 特殊处理：提前处理，避免访问不存在的字段
    if task_type == "analyze_v2":
        task_id = task["id"]
        task_tenant_id = task["tenant_id"]
        task_language = task["language"]
        task_data = json.loads(task.get("chunk_ids", "{}"))
        config = task_data.get("config", {}) or {}
        task_parser_config = task.get("parser_config") or config.get("parser_config") or {}
        task_llm_id = task_parser_config.get("llm_id") or config.get("llm_id") or task.get("tenant_llm_id") or task.get("llm_id")
        if not task_llm_id:
            raise ValueError(f"analyze_v2 task {task_id} missing llm_id configuration")

        enable_sse = task_data.get("enable_sse", config.get("enable_sse", False))

        # 创建进度回调
        progress_callback_sse = partial(set_progress, db, task_id, task.get("from_page", 0), task.get("to_page", MAXIMUM_TASK_PAGE_NUMBER), enable_sse=enable_sse)

        try:
            # 绑定 LLM 模型
            chat_model_config = get_model_config_by_type_and_name(db, task_tenant_id, LLMType.CHAT.value, task_llm_id)
            chat_model = LLMBundle(db, task_tenant_id, chat_model_config, lang=task_language)
            embd_model_config = _worker_embedding_config(db, task_tenant_id, task.get("tenant_embd_id"), task.get("embd_id"), allow_default=False)
            embedding_model = LLMBundle(db, task_tenant_id, embd_model_config, lang=task_language)

            # 获取向量维度
            vts, _ = embedding_model.encode(["test"])
            vector_size = len(vts[0])

            # 执行分析任务
            await run_analyze_v2_task(task, chat_model, embedding_model, vector_size, db, callback=progress_callback_sse)
        except TaskCanceledException:
            raise
        except Exception as e:
            logging.exception(f"analyze_v2 task {task_id} failed: {e}")
            progress_callback_sse(prog=-1, msg=f"任务失败: {e!s}")

        return

    # 处理 auth 列
    task["auth"] = convert_auth(task.get("auth"))

    task_id = task["id"]
    task_from_page = task["from_page"]
    task_to_page = task["to_page"]
    task_tenant_id = task["tenant_id"]
    task_language = task["language"]
    tenant_chat = task.get("tenant_llm_id") or task["llm_id"]
    doc_task_llm_id = (task.get("parser_config") or {}).get("llm_id") or tenant_chat
    kb_task_llm_id = (task.get("kb_parser_config") or {}).get("llm_id") or tenant_chat
    task["llm_id"] = kb_task_llm_id
    task["kb_llm_id"] = kb_task_llm_id
    task_dataset_id = task.get("kb_id")  # analyze_v2 之外的任务必须有 kb_id
    task_doc_id = task["doc_id"]
    task_document_name = task.get("name", "unknown")
    task_parser_config = task.get("parser_config", {})
    task_start_ts = timer()
    needs_toc = False

    # prepare the progress callback function
    progress_callback = partial(set_progress, db, task_id, task_from_page, task_to_page)

    task_canceled = has_canceled(task_id)
    if task_canceled:
        progress_callback(-1, msg="Task has been canceled.")
        return None

    # Read and parse ordinary sources before probing an embedding provider or
    # creating an index. Missing content must have no model/index side effects.
    chunks: list[dict[str, Any]] = []
    if task_type in {"wiki", "skill"}:
        from core.svr.knowledge_compilation import run_compilation

        progress_callback(prog=0.1, msg=f"Compiling {task_type}")
        await run_compilation(db, task, task_type)
        progress_callback(prog=1.0, msg=f"Compiled {task_type}")
        return

    if task_type not in {"raptor", "graphrag", "mindmap"} and not task_type.startswith("dataflow"):
        from api.utils.document_parser_mode import media_parser

        # Keep the saved builtin and its settings intact. The Python worker
        # dispatches media to a dedicated reader only for this execution.
        if reader := media_parser(task.get("type") or "", task.get("name") or ""):
            task["parser_id"] = reader
        task["llm_id"] = doc_task_llm_id
        start_ts = timer()
        chunks = await build_chunks(task, progress_callback, db)
        logging.info(f"Build document {task_document_name}: {timer() - start_ts:.2f}s")
        if not chunks:
            if task["parser_id"].lower() == "table":
                await finish_status_write(
                    asyncio.to_thread(write_task_table_metadata, db.get_bind(), task_id, task_doc_id, task_dataset_id, task.get("table_metadata", {}), discovery=task.get("table_discovery"))
                )
            await _compile_document(db, task)
            progress_callback(1.0, msg=f"No chunk built from {task_document_name}")
            return

    try:
        # bind embedding model
        embd_model_config = _worker_embedding_config(db, task_tenant_id, task.get("tenant_embd_id"), task.get("embd_id"))
        embedding_model = LLMBundle(db, task_tenant_id, embd_model_config, lang=task_language)
        vts, _ = embedding_model.encode(["ok"])
        vector_size = len(vts[0])
    except TaskCanceledException:
        raise
    except Exception as e:
        error_message = f"Fail to bind embedding model: {e!s}"
        progress_callback(-1, msg=error_message)
        logging.exception(error_message)
        raise

    kb_name = KnowledgebaseService.get_by_id(db, task_dataset_id).name
    await init_kb(task, kb_name, vector_size)

    if task_type[: len("dataflow")] == "dataflow":
        await run_dataflow(db, task, encoder=embedding_model, expected_dim=vector_size)
        return

    if task_type == "raptor":
        kb = KnowledgebaseService.get_by_id(db, task_dataset_id)
        if not kb:
            progress_callback(prog=-1.0, msg="Cannot found valid dataset for RAPTOR task")
            return

        from api.db.services.compilation_task_service import raptor_settings

        kb_parser_config = raptor_settings(kb.parser_config or {})
        if not ((kb.parser_config or {}).get("raptor") or {}).get("use_raptor"):
            if not KnowledgebaseService.update_by_id(db, kb.id, {"parser_config": kb_parser_config}):
                progress_callback(prog=-1.0, msg="Internal error: Invalid RAPTOR configuration")
                return

        # bind detached LLM bundles for RAPTOR to avoid sharing the business session
        # RAPTOR runs parallel async tasks that share LLMBundle; if self.db is set,
        # concurrent encode()/chat() calls would race on _release_db_before_long_io().
        raptor_chat_config = get_model_config_by_type_and_name(db, task_tenant_id, LLMType.CHAT.value, kb_task_llm_id)
        chat_model = LLMBundle(None, task_tenant_id, raptor_chat_config, lang=task_language)
        # Reopen the exact registration probed above, even if a default changed meanwhile.
        raptor_embd_config = _worker_embedding_config(db, task_tenant_id, embd_model_config.get("id") or task.get("tenant_embd_id"), task.get("embd_id"))
        raptor_embedding_model = LLMBundle(None, task_tenant_id, raptor_embd_config, lang=task_language)
        raptor_schema = await get_schema(search.index_name_one(task_tenant_id, kb_name))
        async with kg_limiter:
            chunks, token_count, raptor_previous = await run_raptor_for_kb(
                row=task,
                kb_parser_config=kb_parser_config,
                chat_mdl=chat_model,
                embd_mdl=raptor_embedding_model,
                vector_size=vector_size,
                callback=progress_callback,
                doc_ids=task.get("doc_ids", []),
                db=db,
                schema=raptor_schema,
            )
        if fake_doc_ids := task.get("doc_ids", []):
            task_doc_id = fake_doc_ids[0]  # use the first document ID to represent this task for logging purposes
    # Either using graphrag or Standard chunking methods
    elif task_type == "graphrag":
        kb = KnowledgebaseService.get_by_id(db, task_dataset_id)
        if not kb:
            progress_callback(prog=-1.0, msg="Cannot found valid dataset for GraphRAG task")
            return

        kb_parser_config = copy.deepcopy(kb.parser_config or {})
        if not (kb_parser_config.get("graphrag") or {}).get("use_graphrag", False):
            # A manually queued graph task enables GraphRAG, as RAPTOR does.
            # Preserve user settings when filling the required defaults.
            kb_parser_config["graphrag"] = {
                **GraphRAGExecutionConfig().model_dump(),
                "entity_types": ["organization", "person", "geo", "event", "category"],
                "method": "light",
                "batch_chunk_token_size": 4096,
                **(kb_parser_config.get("graphrag") or {}),
                "use_graphrag": True,
            }
            if not KnowledgebaseService.update_by_id(db, kb.id, {"parser_config": kb_parser_config}):
                progress_callback(prog=-1.0, msg="Internal error: Cannot save GraphRAG configuration")
                return

        graphrag_conf = kb_parser_config.get("graphrag", {})
        start_ts = timer()
        graphrag_chat_config = get_model_config_by_type_and_name(db, task_tenant_id, LLMType.CHAT.value, kb_task_llm_id)
        chat_model = LLMBundle(db, task_tenant_id, graphrag_chat_config, lang=task_language)
        with_resolution = graphrag_conf.get("resolution", False)
        with_community = graphrag_conf.get("community", False)
        async with kg_limiter:
            from core.graphrag.general.index import run_graphrag_for_kb

            result = await run_graphrag_for_kb(
                row=task,
                doc_ids=task.get("doc_ids", []),
                language=task_language,
                kb_parser_config=kb_parser_config,
                chat_model=chat_model,
                embedding_model=embedding_model,
                callback=progress_callback,
                with_resolution=with_resolution,
                with_community=with_community,
            )
            logging.info(f"GraphRAG task result for task {task}:\n{result}")
        progress_callback(prog=1.0, msg=f"Knowledge Graph done ({timer() - start_ts:.2f}s)")
        return
    elif task_type == "mindmap":
        progress_callback(1, "place holder")
        pass
        return
    else:
        progress_callback(msg=f"Generate {len(chunks)} chunks")
        start_ts = timer()
        try:
            token_count = await embedding(chunks, embedding_model, task_parser_config, progress_callback)
        except TaskCanceledException:
            raise
        except Exception as e:
            error_message = f"Generate embedding error:{e!s}"
            progress_callback(-1, error_message)
            logging.exception(error_message)
            token_count = 0
            raise
        progress_message = f"Embedding chunks ({timer() - start_ts:.2f}s)"
        logging.info(progress_message)
        progress_callback(msg=progress_message)
        needs_toc = task["parser_id"].lower() in {"naive", "general"} and task["parser_config"].get("toc_extraction", False)

    if task_type == "raptor":
        collection_name = search.index_name_one(task_tenant_id, kb_name)
        if raptor_previous:
            converted = _prepare_raptor_chunks(chunks, raptor_schema)
            await _write_raptor_summaries(db.get_bind(), task_id, task_tenant_id, task_dataset_id, collection_name, converted, raptor_previous)
        progress_callback(prog=1.0, msg=f"RAPTOR done: {len(chunks)} summaries")
        return

    executor: concurrent.futures.ThreadPoolExecutor | None = None
    toc_thread: asyncio.Future[Any] | None = None
    toc_result_observed = False
    collection_name = search.index_name_one(task_tenant_id, kb_name)
    try:
        if needs_toc:
            executor = concurrent.futures.ThreadPoolExecutor()
            toc_thread = asyncio.wrap_future(executor.submit(build_TOC, task, chunks, partial(_owned_task_progress, task_id, task_from_page, task_to_page)))

        chunk_count = len({chunk["pk"] for chunk in chunks})
        if task["doc_id"] != "graph_raptor_x":
            chunks[0]["ingest_tokens_int"] = token_count
        # 记录开始时间
        start_ts = timer()

        # 获取集合 schema，用于做数据类型转换
        schema = await get_schema(collection_name)

        async def _maybe_insert_chunks(_chunks: list[dict[str, Any]]) -> bool:
            if has_canceled(task_id):
                progress_callback(-1, msg="Task has been canceled.")
                return False
            insert_result = await insert_chunks(db, task_id, task_tenant_id, task_dataset_id, _chunks, progress_callback, collection_name, schema)
            return bool(insert_result)

        if not await _maybe_insert_chunks(chunks):
            return

        if task["parser_id"].lower() == "table":
            await finish_status_write(
                asyncio.to_thread(write_task_table_metadata, db.get_bind(), task_id, task_doc_id, task_dataset_id, task.get("table_metadata", {}), discovery=task.get("table_discovery"))
            )

        logging.info(f"Indexing doc({task_document_name}), page({task_from_page}-{task_to_page}), chunks({len(chunks)}), elapsed: {timer() - start_ts:.2f}")

        if task["doc_id"] == "graph_raptor_x":
            DocumentService.increment_chunk_num(db, task_doc_id, task_dataset_id, token_count, chunk_count, 0)
        else:
            await finish_status_write(asyncio.to_thread(increment_task_document, db.get_bind(), task_id, task_doc_id, task_dataset_id, token_count, chunk_count, 0))

        progress_callback(msg=f"Indexing done ({timer() - start_ts:.2f}s).")

        if toc_thread:
            try:
                d = await asyncio.shield(toc_thread)
            finally:
                toc_result_observed = toc_thread.done()
            if d:
                if not await _maybe_insert_chunks([d]):
                    return
                await finish_status_write(asyncio.to_thread(increment_task_document, db.get_bind(), task_id, task_doc_id, task_dataset_id, 0, 1, 0))

        if has_canceled(task_id):
            progress_callback(-1, msg="Task has been canceled.")
            return

        await _compile_document(db, task, collection_name, schema, vector_size)
        task_time_cost = timer() - task_start_ts
        progress_callback(prog=1.0, msg=f"Task done ({task_time_cost:.2f}s)")
        logging.info(f"Chunk doc({task_document_name}), page({task_from_page}-{task_to_page}), chunks({len(chunks)}), token({token_count}), elapsed:{task_time_cost:.2f}")

    finally:
        if executor is not None:
            await _shutdown_toc_executor(executor, toc_thread, toc_result_observed)
        # Cancellation retains partial history. A superseded task must never
        # perform document-wide cleanup after its owned TOC work drains.


async def handle_task() -> None:

    global DONE_TASKS, FAILED_TASKS, _MEMORY_RETRY_PENDING
    with db_connection() as db, _DocumentClaim() as claims:
        task_dict = None  # 确保变量初始化
        try:
            redis_msg, task = await collect(db, claims=claims)
            if not task:
                claims.close()
                await asyncio.sleep(5)
                return

            task_type = task["task_type"]
            pipeline_task_type = TASK_TYPE_TO_PIPELINE_TASK_TYPE.get(task_type, PipelineTaskType.PARSE) or PipelineTaskType.PARSE

            task_id = task["id"]
            acknowledge = True
            # 日志上下文（§8-3）：task_id 充当 request_id，本任务全部日志可按其聚合
            bind_log_context(request_id=str(task_id), tenant_id=str(task.get("tenant_id") or ""), doc_id=str(task.get("doc_id") or ""))
            try:
                # 转换为可序列化的字典
                if hasattr(task, "_asdict"):  # 检查是否为 RowProxy
                    task_dict = task._asdict()
                elif isinstance(task, dict):  # 如果已经是字典
                    task_dict = task
                else:
                    task_dict = {key: str(value) for key, value in vars(task).items()}  # 通用对象转换为字典

                # 清理 base64（避免日志膨胀）
                if "chunk_ids" in task_dict:
                    try:
                        chunk_ids_data = json.loads(task_dict["chunk_ids"])
                        if chunk_ids_data.get("file_content_base64"):
                            if not chunk_ids_data["file_content_base64"].startswith("<removed"):
                                file_size = chunk_ids_data.get("file_size", len(chunk_ids_data["file_content_base64"]))
                                chunk_ids_data["file_content_base64"] = f"<removed, {file_size} bytes>"
                                task_dict["chunk_ids"] = json.dumps(chunk_ids_data, ensure_ascii=False)
                    except:
                        pass

                if task_type.startswith("dataflow"):
                    task_dict = {key: task[key] for key in ("id", "doc_id", "task_type", "dataflow_id")}
                logging.info(f"handle_task begin for task {json.dumps(task_dict, default=str)}")

                # 保存到 CURRENT_TASKS 前清理 base64（避免心跳日志膨胀）
                task_for_tracking = copy.deepcopy(task_dict) if task_type.startswith("dataflow") else copy.deepcopy(task)
                if "chunk_ids" in task_for_tracking:
                    try:
                        chunk_ids_data = json.loads(task_for_tracking["chunk_ids"])
                        if "file_content_base64" in chunk_ids_data:
                            file_size = chunk_ids_data.get("file_size", 0)
                            chunk_ids_data["file_content_base64"] = f"<removed, {file_size} bytes>"
                            task_for_tracking["chunk_ids"] = json.dumps(chunk_ids_data, ensure_ascii=False)
                    except:
                        pass

                CURRENT_TASKS[task["id"]] = task_for_tracking
                with _MemoryTaskTimer(task_type, task.get("parser_id")):
                    await do_handle_task(db, task)
                DONE_TASKS += 1
                CURRENT_TASKS.pop(task_id, None)

                # "handle_task done" 日志也清理 base64
                task_done_dict = copy.deepcopy(task_dict)  # 复用之前清理过的 task_dict
                logging.info(f"handle_task done for task {json.dumps(task_done_dict, default=str)}")
            except TaskCanceledException as e:
                if task.get("doc_id") == CANVAS_DEBUG_DOC_ID:
                    _fail_dataflow_preview(task, cancelled=True)
                DONE_TASKS += 1
                CURRENT_TASKS.pop(task_id, None)
                logging.info(f"handle_task canceled for task {task_id}: {getattr(e, 'msg', str(e))}")
            except MemoryTaskPending as e:
                acknowledge = e.acknowledge
                _MEMORY_RETRY_PENDING = _MEMORY_RETRY_PENDING or not acknowledge
                logging.warning("Memory task %s remains pending at operation %s: %s (acknowledge=%s)", task_id, e.operation_id, e.code, acknowledge)
            except Exception as e:
                FAILED_TASKS += 1
                CURRENT_TASKS.pop(task_id, None)
                if task.get("doc_id") == CANVAS_DEBUG_DOC_ID:
                    # The success END may have failed after committing progress.
                    # Persist failure *before* another Redis write. If that also
                    # fails, leave the delivery pending for collect() to repair.
                    db.rollback()
                    TaskService.update_progress(db, task_id, {"progress": -1, "progress_msg": "Dataflow preview failed."})
                    db.commit()
                    _fail_dataflow_preview(task, cancelled=has_canceled(task_id))
                else:
                    try:
                        db.rollback()
                        err_msg = str(e)
                        # py3.11+ 内置 ExceptionGroup（exceptiongroup 回填包已随
                        # requires-python>=3.12 移除；回填包的同名类即内置别名，行为等价）
                        while isinstance(e, ExceptionGroup):
                            e = e.exceptions[0]
                            err_msg += " -- " + str(e)
                        set_progress(db, task_id, prog=-1, msg=f"[Exception]: {err_msg}")
                    except Exception as e:
                        logging.exception(f"[Exception]: {e!s}")
                        pass

                # 异常日志也清理 base64
                task_error_dict = copy.deepcopy(task_dict) if "task_dict" in locals() else {}
                logging.exception(f"handle_task got exception for task {json.dumps(task_error_dict, default=str)}")

            finally:
                CURRENT_TASKS.pop(task_id, None)
                # Expiring ownership is shared by Python and Go. Preserve a
                # cancel_requested state; only active attempts become terminal.
                await asyncio.to_thread(finish_runtime, task_id)
                # These tasks own no Document/KB; memory results and progress
                # must commit without entering document pipeline bookkeeping.
                if task_type not in {"analyze_v2", PipelineTaskType.MEMORY.lower()}:
                    if not task.get("dataflow_id", ""):
                        # record_task_pipeline takes fresh document/task locks.
                        # Release any progress row locks before opening it.
                        if claims.task_id is not None:
                            db.commit()
                        if task["doc_id"] == GRAPH_RAPTOR_FAKE_DOC_ID:
                            structure = task_type in STRUCTURE_TASKS
                            PipelineOperationLogService.record_pipeline_operation(
                                db,
                                document_id=task["doc_id"],
                                pipeline_id="",
                                task_type=pipeline_task_type,
                                task_id=task_id,
                                referred_document_id=task["doc_ids"][0] if not structure and task_type in PIPELINE_SPECIAL_PROGRESS_FREEZE_TASK_TYPES else None,
                                structure_scope=(task["tenant_id"], task["kb_id"]) if structure else None,
                            )
                        else:
                            await finish_status_write(asyncio.to_thread(record_task_pipeline, db.get_bind(), task_id, task["doc_id"], task["kb_id"], "", "{}", task_type=pipeline_task_type))
                clear_log_context()

            # Never acknowledge before SQL commits. Progress callbacks can
            # fail independently, so re-read the terminal state of page jobs.
            db.commit()
            if acknowledge and claims.task_id is not None:
                progress = db.scalar(select(Task.progress).where(Task.id == task_id))
                if progress is not None and 0 <= progress < 1:
                    raise RuntimeError("Document task has no durable result")
            if acknowledge and redis_msg.ack() is False:
                _MEMORY_RETRY_PENDING = True
        except asyncio.CancelledError:
            if claims.task_id is not None:
                _MEMORY_RETRY_PENDING = True
            raise
        except Exception:
            if claims.task_id is not None:
                _MEMORY_RETRY_PENDING = True
            logging.exception("Error in main loop")
            db.rollback()
            raise


async def get_server_ip() -> str:
    # get ip by udp
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception as e:
        logging.error(str(e))
        return "Unknown"


async def report_status():
    """
    Periodically reports the executor's heartbeat
    """
    global PENDING_TASKS, LAG_TASKS, DONE_TASKS, FAILED_TASKS

    ip_address = await get_server_ip()
    pid = os.getpid()

    # Register the executor in Redis
    REDIS_CONN.sadd("TASKEXE", CONSUMER_NAME)
    redis_lock = RedisDistributedLock("clean_task_executor", lock_value=CONSUMER_NAME, timeout=60)

    while True:
        now = datetime.now()
        now_ts = now.timestamp()

        group_info = REDIS_CONN.queue_info(settings.get_svr_queue_name(0), SVR_CONSUMER_GROUP_NAME) or {}
        PENDING_TASKS = int(group_info.get("pending", 0))
        LAG_TASKS = int(group_info.get("lag", 0))
        executor_metrics.set_queue_stats(PENDING_TASKS, LAG_TASKS)

        current = copy.deepcopy(CURRENT_TASKS)
        heartbeat = json.dumps(
            {
                "ip_address": ip_address,
                "pid": pid,
                "name": CONSUMER_NAME,
                "now": now.astimezone().isoformat(timespec="milliseconds"),
                "boot_at": BOOT_AT,
                "pending": PENDING_TASKS,
                "lag": LAG_TASKS,
                "done": DONE_TASKS,
                "failed": FAILED_TASKS,
                "current": current,
            }
        )

        # Report heartbeat to Redis
        try:
            REDIS_CONN.zadd(CONSUMER_NAME, heartbeat, now_ts)
        except Exception as e:
            logging.warning(f"Failed to report heartbeat: {e}")
        else:
            logging.info(f"{CONSUMER_NAME} reported heartbeat: {heartbeat}")

        # Clean up own expired heartbeat
        try:
            REDIS_CONN.zremrangebyscore(CONSUMER_NAME, 0, now_ts - 60 * 30)
        except Exception as e:
            logging.warning(f"Failed to clean heartbeat: {e}")

        # Clean other executors
        lock_acquired = False
        try:
            lock_acquired = redis_lock.acquire()
        except Exception as e:
            logging.warning(f"Failed to acquire Redis lock: {e}")
        if lock_acquired:
            try:
                task_executors = REDIS_CONN.smembers("TASKEXE") or set()
                for worker_name in task_executors:
                    if worker_name == CONSUMER_NAME:
                        continue
                    try:
                        last_heartbeat = REDIS_CONN.REDIS.zrevrange(worker_name, 0, 0, withscores=True)
                    except Exception as e:
                        logging.warning(f"Failed to read zset for {worker_name}: {e}")
                        continue

                    if not last_heartbeat or now_ts - last_heartbeat[0][1] > WORKER_HEARTBEAT_TIMEOUT:
                        logging.info(f"{worker_name} expired, removed")
                        REDIS_CONN.srem("TASKEXE", worker_name)
                        REDIS_CONN.delete(worker_name)
            except Exception as e:
                logging.warning(f"Failed to clean other executors: {e}")
            finally:
                redis_lock.release()
        await asyncio.sleep(30)


async def task_manager():
    try:
        await handle_task()
    finally:
        task_limiter.release()


async def main():
    # Stagger executor startup to prevent connection storm to Infinity
    # Extract worker number from CONSUMER_NAME (e.g., "task_executor_abc123_5" -> 5)
    try:
        worker_num = int(CONSUMER_NAME.rsplit("_", 1)[-1])
        # Add random delay: base delay + worker_num * 2.0s + random jitter
        # This spreads out connection attempts over several seconds
        startup_delay = worker_num * 2.0 + random.uniform(0, 0.5)
        if startup_delay > 0:
            logging.info(f"Staggering startup by {startup_delay:.2f}s to prevent connection storm")
            await asyncio.sleep(startup_delay)
    except (ValueError, IndexError):
        pass  # Non-standard consumer name, skip delay

    # 装饰性 banner 走 stdout（多行 ASCII art 进 JSON 日志不可读）
    print(r"""
======================================================================
    ____                      __  _
   /  _/___  ____ ____  _____/ /_(_)___  ____     ________  ______   _____  _____
   / // __ \/ __ `/ _ \/ ___/ __/ / __ \/ __ \   / ___/ _ \/ ___/ | / / _ \/ ___/
 _/ // / / / /_/ /  __(__  ) /_/ / /_/ / / / /  (__  )  __/ /   | |/ /  __/ /
/___/_/ /_/\__, /\___/____/\__/_/\____/_/ /_/  /____/\___/_/    |___/\___/_/
          /____/
======================================================================
    """)
    logging.info(f"MultiRAG ingestion version: {get_multirag_version()}")
    show_configs()
    settings.init_settings()
    executor_metrics.start_metrics_server(CONSUMER_NO)
    settings.check_and_install_torch()
    logging.info(f"settings.EMBEDDING_CFG: {settings.EMBEDDING_CFG}")
    settings.print_rag_settings()
    if sys.platform != "win32":
        signal.signal(signal.SIGUSR1, start_tracemalloc_and_snapshot)
        signal.signal(signal.SIGUSR2, stop_tracemalloc)
    TRACE_MALLOC_ENABLED = int(os.environ.get("TRACE_MALLOC_ENABLED", "0"))
    if TRACE_MALLOC_ENABLED:
        start_tracemalloc_and_snapshot(None, None)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    report_task = asyncio.create_task(report_status())
    tasks = []

    logging.info(f"MultiRAG ingestion is ready after {time.time() - start_ts}s initialization.")
    try:
        while not stop_event.is_set():
            await task_limiter.acquire()
            t = asyncio.create_task(task_manager())
            tasks.append(t)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        report_task.cancel()
        await asyncio.gather(report_task, return_exceptions=True)
    logging.error("BUG!!! You should not reach here!!!")


def run_task_executor(argv: list[str] | None = None) -> None:
    global CONSUMER_NO, CONSUMER_NAME
    args = parse_worker_args(argv)
    CONSUMER_NO = args.index
    CONSUMER_NAME = "task_executor_" + CONSUMER_NO
    faulthandler.enable()
    init_root_logger(CONSUMER_NAME)
    try:
        if sys.platform == "win32":
            # Windows 上 asyncio.run() 默认 ProactorEventLoop，psycopg 异步模式拒绝运行（InterfaceError），
            # 记忆写入等 AsyncSession 路径每次回滚。与 api/multirag_server.py 一致改用 SelectorEventLoop。
            # 用 Runner 而不是 asyncio.run(loop_factory=...)：agent 组件导入时 nest_asyncio.apply() 会把
            # asyncio.run 换成不接受 loop_factory 的版本。
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
                runner.run(main())
        else:
            asyncio.run(main())
    except Exception:
        logging.exception("Task executor terminated unexpectedly")
        sys.exit(1)


if __name__ == "__main__":
    run_task_executor()
