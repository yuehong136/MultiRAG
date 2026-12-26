"""
@project: multirag
@Author：龙
@file： task_service.py
@date：2024/7/22 15:10
@desc:
"""

import copy
import logging
import os
import random
from datetime import datetime
from typing import Any

import xxhash
from sqlalchemy import asc, delete, desc, func, or_, select, update
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from api.db import FileType
from api.db.db_models import Document, File, File2Document, Knowledgebase, Task, Tenant
from api.db.model_contract import parse_model_id
from api.db.services.common_service import CommonService
from api.db.services.document_service import DocumentService
from api.db.services.document_task_service import accounted_tokens, base_task_digest, token_digest
from api.utils.db_utils import bulk_insert_into_db
from api.utils.document_parser_mode import media_parser, resolve_pipeline_id
from common import settings
from common.constants import MAXIMUM_PAGE_NUMBER, MAXIMUM_TASK_PAGE_NUMBER, StatusEnum, TaskStatus
from common.misc_utils import get_uuid
from common.time_utils import current_timestamp, get_format_time
from core.nlp import search
from core.utils.redis_conn import REDIS_CONN
from core.utils.task_runtime import TASK_CANCEL_MARKER, discard_checkpoints, read_binding
from deepdoc.parser import PdfParser
from deepdoc.parser.excel_parser import RAGFlowExcelParser

CANVAS_DEBUG_DOC_ID = "dataflow_x"
GRAPH_RAPTOR_FAKE_DOC_ID = "graph_raptor_x"


# Keep room below MySQL TEXT's 65535-byte limit for terminal/status markers.
TASK_LOG_MAX_BYTES = 60 * 1024


def _configured_task_log_length(value: str | None) -> int:
    try:
        length = int(value) if value is not None else 3000
        if length <= 0:
            raise ValueError
    except (TypeError, ValueError):
        logging.warning("Invalid TASK_MAX_LOG_LENGTH; using 3000 characters")
        return 3000
    if length > TASK_LOG_MAX_BYTES:
        logging.warning("TASK_MAX_LOG_LENGTH exceeds the portable log budget; clamping")
    return min(length, TASK_LOG_MAX_BYTES)


TASK_MAX_LOG_LENGTH = _configured_task_log_length(os.environ.get("TASK_MAX_LOG_LENGTH"))


def trim_header_by_lines(text: str, max_length: int) -> str:
    """Keep a bounded UTF-8 tail, preserving whole lines when they fit."""
    if max_length <= 0:
        raise ValueError("Task log length must be positive")
    result = text[-max_length:]
    encoded = result.encode("utf-8")
    if len(encoded) > TASK_LOG_MAX_BYTES:
        result = encoded[-TASK_LOG_MAX_BYTES:].decode("utf-8", errors="ignore")
    start = len(text) - len(result)
    if start > 0 and text[start - 1] != "\n":
        newline = result.find("\n")
        if 0 <= newline < len(result) - 1:
            result = result[newline + 1 :]
    return result


def _task_queue_payload(task: dict) -> dict:
    payload = task.copy()
    begin_at = payload.get("begin_at")
    if isinstance(begin_at, datetime):
        payload["begin_at"] = begin_at.strftime("%Y-%m-%d %H:%M:%S")
    return payload


class TaskService(CommonService):
    """Service class for managing document processing tasks.

    This class extends CommonService to provide specialized functionality for document
    processing task management, including task creation, progress tracking, and chunk
    management. It handles various document types (PDF, Excel, etc.) and manages their
    processing lifecycle.

    The class implements a robust task queue system with retry mechanisms and progress
    tracking, supporting both synchronous and asynchronous task execution.

    Attributes:
        model: The Task model class for database operations.
    """

    model = Task

    @staticmethod
    def _coerce_begin_at(value) -> datetime | None:
        if value is None or isinstance(value, datetime):
            return value
        if isinstance(value, str):
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                try:
                    return datetime.strptime(value, fmt)
                except ValueError:
                    continue
            try:
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone().replace(tzinfo=None)
                return parsed
            except ValueError:
                logging.warning("Invalid task begin_at value: %s", value)
                return None
        logging.warning("Unsupported task begin_at type: %s", type(value).__name__)
        return None

    @classmethod
    def mark_started(cls, db: Session, id: str) -> int:
        return cls.update_by_id(db, id, {"begin_at": datetime.now()})

    @classmethod
    def get_task(cls, db: Session, task_id: str, doc_ids: list[str] | None = None) -> dict[str, Any] | None:
        # 先获取任务的doc_id，判断是否需要使用doc_ids[0]
        stmt = select(cls.model.doc_id).where(cls.model.id == task_id)
        task_record = db.execute(stmt).scalar_one_or_none()
        if not task_record:
            return None

        # 根据任务的doc_id决定用哪个ID去JOIN Document表
        task_doc_id = task_record
        use_first_doc = task_doc_id in [CANVAS_DEBUG_DOC_ID, GRAPH_RAPTOR_FAKE_DOC_ID] and doc_ids

        # 定义查询字段
        fields = [
            cls.model.id,
            cls.model.doc_id,
            cls.model.from_page,
            cls.model.to_page,
            cls.model.retry_count,
            Document.kb_id,
            Document.pipeline_id,
            Knowledgebase.pipeline_id.label("dataset_pipeline_id"),
            Document.parser_id,
            Document.parser_config,
            Document.name,
            Document.type,
            Document.location,
            Document.size,
            Document.auth,
            Knowledgebase.tenant_id,
            Knowledgebase.language,
            Knowledgebase.embd_id,
            Knowledgebase.tenant_embd_id,
            Knowledgebase.pagerank,
            Knowledgebase.parser_config.label("kb_parser_config"),
            Tenant.img2txt_id,
            Tenant.asr_id,
            Tenant.llm_id,
            Tenant.tenant_llm_id,
            cls.model.update_time,
        ]

        # 根据条件选择不同的 JOIN 方式
        if use_first_doc:
            # 对于fake_doc_id任务，使用doc_ids[0]去获取Document配置
            stmt = (
                select(*fields)
                .select_from(cls.model)
                .join(Document, Document.id == doc_ids[0])
                .join(Knowledgebase, Document.kb_id == Knowledgebase.id)
                .join(Tenant, Knowledgebase.tenant_id == Tenant.id)
                .where(cls.model.id == task_id)
            )
        else:
            # 普通任务，使用Task.doc_id去JOIN
            stmt = (
                select(*fields)
                .select_from(cls.model)
                .join(Document, cls.model.doc_id == Document.id)
                .join(Knowledgebase, Document.kb_id == Knowledgebase.id)
                .join(Tenant, Knowledgebase.tenant_id == Tenant.id)
                .where(cls.model.id == task_id)
            )

        result = db.execute(stmt).mappings().first()
        if not result:
            return None

        task = dict(result)
        task["pipeline_id"] = resolve_pipeline_id(task.get("pipeline_id"), task.pop("dataset_pipeline_id", None))

        msg = f"\n{datetime.now().strftime('%H:%M:%S')} Task has been received."
        prog = random.random() / 10.0
        if task["retry_count"] >= 3:
            msg = "\nERROR: Task is abandoned after 3 times attempts."
            prog = -1

        # 更新进度消息和进度
        # task["progress_msg"] = task["progress_msg"] + "\n" + msg
        # task["progress"] = prog

        # Serialize with progress writers until this transaction commits.
        locked_task = db.scalar(select(cls.model).where(cls.model.id == task["id"]).with_for_update().execution_options(populate_existing=True))
        if locked_task is None:
            return None
        if locked_task.task_type in ("", "dataflow", "dataflow_rerun") and locked_task.progress >= 1:
            # Completion may have committed after collect() checked the message.
            db.commit()
            return None
        if locked_task.task_type in ("", "dataflow", "dataflow_rerun") and prog >= 0:
            prog = max(prog, locked_task.progress or 0)
        progress_msg = trim_header_by_lines((locked_task.progress_msg or "") + msg, TASK_MAX_LOG_LENGTH)
        stmt = update(cls.model).where(cls.model.id == task["id"], ~func.coalesce(cls.model.progress_msg, "").contains(TASK_CANCEL_MARKER)).values(progress_msg=progress_msg, progress=prog)
        written = db.execute(stmt).rowcount
        if written and prog == -1:
            db.execute(
                update(Document)
                .where(Document.id == locked_task.doc_id, or_(Document.run.is_(None), Document.run.not_in((TaskStatus.CANCEL.value, TaskStatus.DONE.value))))
                .values(progress=-1, run=TaskStatus.FAIL.value, progress_msg=progress_msg, update_time=current_timestamp(), update_date=get_format_time())
            )

        db.commit()

        if not written or task["retry_count"] >= 3:
            return None

        return task

    @classmethod
    def get_tasks(cls, db: Session, doc_id: str):
        fields = [
            cls.model.id,
            cls.model.from_page,
            cls.model.progress,
            cls.model.digest,
            cls.model.chunk_ids,
        ]
        stmt = select(*fields).where(cls.model.doc_id == doc_id).order_by(asc(cls.model.from_page), desc(cls.model.create_time))
        tasks = db.execute(stmt).mappings().all()
        if not tasks:
            return None
        return [dict(task) for task in tasks]

    @classmethod
    def update_chunk_ids(cls, db: Session, id: str, chunk_ids: str) -> None:
        stmt = update(cls.model).where(cls.model.id == id).values(chunk_ids=chunk_ids)
        if db.execute(stmt).rowcount != 1:
            db.rollback()
            raise NoResultFound("Document task has been replaced.")
        db.commit()

    @classmethod
    def get_ongoing_doc_name(cls, db: Session):
        with db.begin():
            stmt = (
                select(Document.id, Document.kb_id, Document.location, File.parent_id)
                .join(File2Document, File2Document.document_id == Document.id, isouter=True)
                .join(File, File2Document.file_id == File.id, isouter=True)
                .where(
                    Document.status == StatusEnum.VALID.value,
                    Document.run == TaskStatus.RUNNING.value,
                    Document.type != FileType.VIRTUAL.value,
                    cls.model.progress < 1,
                    cls.model.create_time >= current_timestamp() - 1000 * 600,
                )
            )
            docs = db.execute(stmt).all()
            # Assuming docs = list(docs.dicts())
            if docs:
                kb_config = docs[0]["kb_parser_config"]  # Dict from Knowledgebase.parser_config
                mineru_method = kb_config.get("mineru_parse_method", "auto")
                mineru_formula = kb_config.get("mineru_formula_enable", True)
                mineru_table = kb_config.get("mineru_table_enable", True)
                print(mineru_method, mineru_formula, mineru_table)
            if not docs:
                return []

            return list({(d.parent_id if d.parent_id else d.kb_id, d.location) for d in docs})

    @classmethod
    def do_cancel(cls, db: Session, task_id):
        # 使用 get_by_id 方法获取任务
        task = cls.get_by_id(db, task_id)
        # 获取与任务关联的文档
        doc = DocumentService.get_by_id(db, task.doc_id)
        # 判断文档是否满足取消条件
        return doc.run == TaskStatus.CANCEL.value or doc.progress < 0

    # # ------------------ 私有拼 values ------------------
    # @classmethod
    # def _do_update(cls, session, id_: str, info: dict):
    #     values = {}
    #     if info.get("progress_msg"):
    #         task = session.get(cls.model, id_)
    #         values["progress_msg"] = trim_header_by_lines(
    #             (task.progress_msg or "") + "\n" + info["progress_msg"], 3000
    #         )
    #     if "progress" in info:
    #         values["progress"] = info["progress"]
    #
    #     if values:
    #         session.execute(
    #             update(cls.model)
    #             .where(cls.model.id == id_)
    #             .values(**values)
    #         )
    #
    # # ------------------ 同步核心（终版） -----------------
    # @classmethod
    # def _update_progress_sync(cls, id_: str, info: dict) -> None:
    #     """
    #     使用独立 AUTOCOMMIT 连接做 advisory-lock，
    #     再开启普通 Session 执行 UPDATE，避免事务状态冲突。
    #     """
    #     lock_key = f"update_progress_{id_}"
    #
    #     # ① 先拿一条 AUTOCOMMIT 连接来加/解锁
    #     with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock_conn:
    #         lock_conn.execute(
    #             text("SELECT pg_advisory_lock(hashtext(:k))"), {"k": lock_key}
    #         )
    #         try:
    #             # ② 再用常规 Session 完成数据更新
    #             with db_connection() as db:
    #                 cls._do_update(db, id_, info)
    #                 db.commit()
    #         finally:
    #             # ③ 立即释放锁
    #             lock_conn.execute(
    #                 text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": lock_key}
    #             )
    #
    # # ------------------ Trio 线程池壳 -------------------
    # @classmethod
    # async def update_progress(cls, id_: str, info: dict) -> None:
    #     await trio.to_thread.run_sync(
    #         cls._update_progress_sync, id_, info, cancellable=True
    #     )

    @classmethod
    def update_progress(cls, db: Session, id: str, info: dict[str, Any]) -> None:
        """Update the progress information for a task.

        This method updates both the progress message and completion percentage of a task.
        Transaction row locks serialize log appends on every platform. The caller
        retains control of commit/rollback; no intermediate lock release loses a log.

        Update Rules:
            - A persisted cancellation marker prevents all later worker writes.
            - progress_msg: Appends within TASK_MAX_LOG_LENGTH characters and the UTF-8 byte budget.
            - progress: Updates when (a) new progress >= 1 (allows recovery from -1), or
                        (b) current progress != -1 AND (new progress is -1 OR greater than existing).

        Args:
            id (str): The unique identifier of the task to update.
            info (dict): Dictionary containing progress information with keys:
                        - progress_msg (str, optional): Progress message to append
                        - progress (float, optional): Progress percentage (0.0 to 1.0)
        """

        def do_update() -> None:
            task = db.scalar(select(cls.model).where(cls.model.id == id).with_for_update().execution_options(populate_existing=True))
            if not task:
                logging.warning("Update_progress error: task not found")
                return

            if task.task_type in ("", "dataflow", "dataflow_rerun") and task.doc_id != CANVAS_DEBUG_DOC_ID and task.progress >= 1 and info.get("progress") == -1:
                # A late failure must not undo the winning worker's completion. A preview has no
                # rival worker: it fails after completion only when its result could not be stored,
                # and redelivery repairs it only if the task records that failure.
                return
            filters = [cls.model.id == id, ~func.coalesce(cls.model.progress_msg, "").contains(TASK_CANCEL_MARKER)]

            if info.get("progress_msg"):
                progress_msg = trim_header_by_lines((task.progress_msg or "") + "\n" + str(info["progress_msg"]), TASK_MAX_LOG_LENGTH)
                db.execute(update(cls.model).where(*filters).values(progress_msg=progress_msg))

            if "progress" in info:
                prog = info["progress"]
                progress_filters = list(filters)
                if prog < 1:
                    progress_filters.append(cls.model.progress != -1)
                    if prog != -1:
                        progress_filters.append(cls.model.progress < prog)
                written = db.execute(update(cls.model).where(*progress_filters).values(progress=prog)).rowcount
                if written and 0 < prog < 1 and task.task_type in ("dataflow", "dataflow_rerun"):
                    db.execute(
                        update(Document)
                        .where(Document.id == task.doc_id, or_(Document.run.is_(None), Document.run == TaskStatus.RUNNING.value), Document.progress < prog)
                        .values(progress=prog, progress_msg=task.progress_msg, update_time=current_timestamp(), update_date=get_format_time())
                    )
                if written and prog == -1:
                    # Project only a failure accepted by the task cancellation guard.
                    failure: dict[str, Any] = {"progress": -1, "run": TaskStatus.FAIL.value, "update_time": current_timestamp(), "update_date": get_format_time()}
                    if info.get("progress_msg"):
                        failure["progress_msg"] = progress_msg
                    db.execute(update(Document).where(Document.id == task.doc_id, or_(Document.run.is_(None), Document.run.not_in((TaskStatus.CANCEL.value, TaskStatus.DONE.value)))).values(**failure))

            # Update process_duration after progress updates.
            begin_at = cls._coerce_begin_at(task.begin_at)
            if begin_at:
                process_duration = (datetime.now() - begin_at).total_seconds()
                db.execute(update(cls.model).where(*filters).values(process_duration=process_duration))

        do_update()

        # Note: 不在此处 commit，由调用者控制事务边界

    @classmethod
    def get_tasks_progress_by_doc_ids(cls, db: Session, doc_ids: list[str]):
        """Retrieve all tasks associated with specific documents.

        This method fetches all processing tasks for given document ids, ordered by
        creation time. It includes task progress and chunk information.

        Args:
            db: Database session.
            doc_ids: The unique identifiers of the documents.

        Returns:
            list[dict]: List of task dictionaries containing task details.
                       Returns None if no tasks are found.
        """
        fields = [
            cls.model.id,
            cls.model.doc_id,
            cls.model.from_page,
            cls.model.progress,
            cls.model.progress_msg,
            cls.model.digest,
            cls.model.chunk_ids,
            cls.model.create_time,
        ]
        stmt = select(*fields).where(cls.model.doc_id.in_(doc_ids)).order_by(desc(cls.model.create_time))
        tasks = db.execute(stmt).mappings().all()
        if not tasks:
            return None
        return [dict(task) for task in tasks]

    @classmethod
    def delete_by_doc_ids(cls, db: Session, doc_ids: list[str]) -> int:
        """根据文档ID列表删除相关的任务记录"""
        try:
            stmt = delete(cls.model).where(cls.model.doc_id.in_(doc_ids))
            result = db.execute(stmt)
            db.commit()
            return result.rowcount
        except Exception as e:
            db.rollback()
            logging.exception(f"Failed to delete tasks for doc_ids={doc_ids}")
            raise e


def prepare_parse_tasks(db: Session, doc: dict[str, Any], bucket: str, name: str, priority: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Create and queue document processing tasks.

    This function creates processing tasks for a document based on its type and configuration.
    It handles different document types (PDF, Excel, etc.) differently and manages task
    chunking and configuration. It also implements task reuse optimization by checking
    for previously completed tasks.

    Args:
        db: SQLAlchemy Session.
        doc (dict): Document dictionary containing metadata and configuration.
        bucket (str): Storage bucket name where the document is stored.
        name (str): File name of the document.
        priority (int, optional): Priority level for task queueing (default is 0).

    Note:
        - For PDF documents, tasks are created per page range based on configuration
        - For Excel documents, tasks are created per row range
        - Task digests are calculated for optimization and reuse
        - Previous task chunks may be reused if available
    """

    def new_task() -> dict[str, Any]:
        return {
            "id": get_uuid(),
            "doc_id": doc["id"],
            "progress": 0.0,
            "from_page": 0,
            "to_page": MAXIMUM_TASK_PAGE_NUMBER,
            "begin_at": datetime.now(),
        }

    parse_task_array = []
    chunking_config = copy.deepcopy(DocumentService.get_chunking_config(db, doc["id"]))
    if not chunking_config:
        raise ValueError("Document chunking configuration unavailable.")
    is_mineru = False
    parser_id = media_parser(doc["type"] or "", doc.get("name") or "") or doc["parser_id"]

    if doc["type"] == FileType.PDF.value:
        file_bin = settings.STORAGE_IMPL.get(bucket, name)
        parser_config = doc["parser_config"]
        pages = PdfParser.total_page_number(doc["name"], file_bin)
        # A failed count must still reach the parser, which can either
        # recover the file or report a real parsing error to the user.
        if pages is None or pages <= 0:
            pages = MAXIMUM_TASK_PAGE_NUMBER
        unknown = pages == MAXIMUM_TASK_PAGE_NUMBER
        page_size = parser_config.get("task_page_size") or (22 if parser_id == "paper" else 12)
        if parser_id in {"general", "naive", "paper", "presentation", "book", "laws", "manual", "one", "knowledge_graph"}:
            layout_recognizer = parser_config.get("layout_recognize", "DeepDOC")
            if parse_model_id(layout_recognizer) is not None:
                from api.db.joint_services.tenant_model_service import resolve_parser_reference

                try:
                    layout_recognizer, _ = resolve_parser_reference(db, chunking_config["tenant_id"], layout_recognizer)
                except LookupError:
                    pass  # The worker reports unavailable models through its normal error path.
            is_mineru = isinstance(layout_recognizer, str) and layout_recognizer.strip().lower() == "mineru"

        if unknown or parser_id in {"one", "knowledge_graph", "resume"} or parser_config.get("toc_extraction", False) or is_mineru:
            page_size = MAXIMUM_TASK_PAGE_NUMBER
        end_page = pages + 1 if unknown else MAXIMUM_PAGE_NUMBER
        page_ranges = parser_config.get("pages") or [(1, end_page)]
        if parser_id == "resume":
            # Resume extraction reads the whole file regardless of the task range.
            page_ranges = [(1, end_page)]
        if is_mineru and len(page_ranges) > 1:
            # Upload the PDF once. MinerU filters blocks in the gaps after parsing.
            page_ranges = [(min(start for start, _ in page_ranges), max(end for _, end in page_ranges))]
        for s, e in page_ranges:
            s -= 1
            s = max(0, s)
            e = min(e - 1, pages)
            for p in range(s, e, page_size):
                task = new_task()
                task["from_page"] = p
                task["to_page"] = min(p + page_size, e)
                parse_task_array.append(task)

    elif parser_id == "table":
        file_bin = settings.STORAGE_IMPL.get(bucket, name)
        rn = RAGFlowExcelParser.row_number(doc["name"], file_bin)
        if rn:
            for i in range(0, rn, 3000):
                task = new_task()
                task["from_page"] = i
                task["to_page"] = min(i + 3000, rn)
                parse_task_array.append(task)
        else:
            # 如果无法获取行数（不支持的文件类型或空文件），创建默认任务
            parse_task_array.append(new_task())
    else:
        parse_task_array.append(new_task())

    if parser_id == "table":
        from core.utils.table_metadata import merge_table_parser_config_from_kb

        chunking_config["parser_config"] = merge_table_parser_config_from_kb(chunking_config)
        chunking_config["parser_config"].pop("table_column_names", None)
    # Dataset settings unrelated to parsing must not invalidate reusable row tasks.
    chunking_config.pop("kb_parser_config", None)
    for task in parse_task_array:
        hasher = xxhash.xxh64()
        for field in sorted(chunking_config.keys()):
            if field == "parser_config":
                for k in ["raptor", "graphrag"]:
                    if k in chunking_config[field]:
                        del chunking_config[field][k]
            hasher.update(str(chunking_config[field]).encode("utf-8"))
        for field in ["doc_id", "from_page", "to_page"]:
            hasher.update(str(task.get(field, "")).encode("utf-8"))
        if is_mineru:
            # Existing tasks can have identical page bounds but different table output.
            hasher.update(b"mineru-table-sections")
        task_digest = hasher.hexdigest()
        task["digest"] = task_digest
        task["progress"] = 0.0
        task["priority"] = priority

    return parse_task_array, chunking_config


def queue_tasks(db: Session, doc: dict[str, Any], bucket: str, name: str, priority: int) -> None:
    """Legacy caller: prepare tasks before replacing previous reusable history."""
    parse_task_array, chunking_config = prepare_parse_tasks(db, doc, bucket, name, priority)
    prev_tasks = TaskService.get_tasks(db, doc["id"])
    ck_num = 0
    if prev_tasks:
        for task in parse_task_array:
            ck_num += reuse_prev_task_chunks(task, prev_tasks, chunking_config)
        TaskService.filter_delete(db, [Task.doc_id == doc["id"]])
        pre_chunk_ids = []
        for pre_task in prev_tasks:
            if pre_task["chunk_ids"]:
                pre_chunk_ids.extend(pre_task["chunk_ids"].split())
        if pre_chunk_ids:
            settings.docStoreConn.delete({"id": pre_chunk_ids}, search.index_name_one(chunking_config["tenant_id"], chunking_config["name"]), chunking_config["kb_id"])
    DocumentService.update_by_id(db, doc["id"], {"chunk_num": ck_num})

    bulk_insert_into_db(db, Task, parse_task_array, True)
    DocumentService.begin2parse(db, doc["id"])

    unfinished_task_array = [task for task in parse_task_array if task["progress"] < 1.0]
    for unfinished_task in unfinished_task_array:
        assert REDIS_CONN.queue_product(settings.get_svr_queue_name(priority), message=_task_queue_payload(unfinished_task)), "Can't access Redis. Please check the Redis' status."


def reuse_prev_task_chunks(task: dict[str, Any], prev_tasks: list[dict[str, Any]], chunking_config: dict[str, Any]) -> int:
    idx = 0
    while idx < len(prev_tasks):
        prev_task = prev_tasks[idx]
        if prev_task.get("from_page", 0) == task.get("from_page", 0) and base_task_digest(prev_task.get("digest")) == base_task_digest(task.get("digest")):
            break
        idx += 1

    if idx >= len(prev_tasks):
        return 0
    prev_task = prev_tasks[idx]
    if prev_task["progress"] < 1.0 or not prev_task["chunk_ids"]:
        return 0
    task["chunk_ids"] = prev_task["chunk_ids"]
    task["progress"] = 1.0
    tokens = accounted_tokens(prev_task.get("digest"))
    if tokens is not None:
        task["digest"] = token_digest(task.get("digest"), tokens)
    if "from_page" in task and "to_page" in task and (int(task["to_page"]) - int(task["from_page"]) >= 10**6 or int(task["from_page"]) == int(task["to_page"]) == MAXIMUM_TASK_PAGE_NUMBER):
        task["progress_msg"] = f"Page({task['from_page']}~{task['to_page']}): "
    else:
        task["progress_msg"] = ""
    task["progress_msg"] = " ".join([datetime.now().strftime("%H:%M:%S"), task["progress_msg"], "Reused previous task's chunks."])
    prev_task["chunk_ids"] = ""

    return len(task["chunk_ids"].split())


def cancel_all_task_of(db: Session, doc_id: str, *, task_ids: tuple[str, ...] | None = None) -> None:
    """Signal tasks even when their DB rows were atomically removed first."""
    if task_ids is None:
        task_ids = tuple(t.id for t in TaskService.query(db, doc_id=doc_id))
    for task_id in task_ids:
        try:
            REDIS_CONN.set(f"{task_id}-cancel", "x")
        except Exception as e:
            logging.exception(e)

    discard_checkpoints(list(task_ids))


def has_canceled(task_id: str) -> bool:
    try:
        if REDIS_CONN.get(f"{task_id}-cancel"):
            logging.info(f"Task: {task_id} has been canceled")
            return True
    except Exception as e:
        logging.exception(e)
    return False


def queue_dataflow(db: Session, tenant_id: str, flow_id: str, task_id: str, doc_id: str = CANVAS_DEBUG_DOC_ID, file: list[dict] | None = None, priority: int = 0) -> tuple[bool, str]:
    """
    Returns a tuple (success: bool, error_message: str).
    """

    task = {
        "id": task_id,
        "doc_id": doc_id,
        "from_page": 0,
        "to_page": MAXIMUM_TASK_PAGE_NUMBER,
        "task_type": "dataflow",
        "priority": priority,
        "begin_at": datetime.now(),
    }

    if doc_id == CANVAS_DEBUG_DOC_ID:
        runtime = read_binding(task_id)
        if runtime is None or runtime[1]["kind"] != "dataflow" or runtime[1]["resource_id"] != flow_id or runtime[1]["tenant_id"] != tenant_id:
            raise PermissionError("Dataflow task requires trusted runtime ownership before enqueue.")

    if doc_id not in [CANVAS_DEBUG_DOC_ID, GRAPH_RAPTOR_FAKE_DOC_ID]:
        TaskService.filter_delete(db, [Task.doc_id == doc_id])
        DocumentService.begin2parse(db, doc_id)
    bulk_insert_into_db(db, model=Task, data_source=[task], replace_on_conflict=True)

    task["kb_id"] = DocumentService.get_knowledgebase_id(db, doc_id)
    task["tenant_id"] = tenant_id
    task["dataflow_id"] = flow_id
    task["file"] = file

    if not REDIS_CONN.queue_product(settings.get_svr_queue_name(priority), message=_task_queue_payload(task)):
        # bulk_insert_into_db committed before the publish. Do not leave a
        # permanently queued debug task when the broker rejected the request.
        if doc_id == CANVAS_DEBUG_DOC_ID:
            TaskService.update_progress(db, task_id, {"progress": -1, "progress_msg": "Dataflow enqueue failed."})
            db.commit()
        return False, "Can't access Redis. Please check the Redis' status."

    return True, ""
