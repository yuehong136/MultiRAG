#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import asc, func, select
from sqlalchemy import desc as sa_desc
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from agent.persondata_input import redact_persondata_inputs
from api.db.db_models import Knowledgebase, PipelineOperationLog
from api.db.services.canvas_service import UserCanvasService
from api.db.services.common_service import CommonService
from api.db.services.document_service import DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.task_service import GRAPH_RAPTOR_FAKE_DOC_ID, TaskService
from common.constants import STRUCTURE_TASKS, VALID_PIPELINE_TASK_TYPES, PipelineTaskType, TaskStatus
from common.misc_utils import get_uuid
from common.time_utils import current_timestamp, datetime_format


class PipelineOperationLogService(CommonService):
    model = PipelineOperationLog

    @staticmethod
    def definition(dsl: Any) -> dict[str, Any]:
        """Project historical and new operation logs without touching the execution snapshot."""
        if isinstance(dsl, str):
            try:
                dsl = json.loads(dsl)
            except ValueError:
                return {}
        if not isinstance(dsl, dict):
            return {}
        if "components" not in dsl and isinstance(dsl.get("dsl"), dict):
            dsl = dsl["dsl"]

        # Executions can leave the same outputs in obj.params and in a graph
        # node's form. Never feed those copies to a history reader or writer.
        runtime = {"outputs", "inputs", "debug_inputs", "custom_header", "file", "files", "blob", "state", "chunks"}
        transient = {"answer", "history", "messages", "memory", "retrieval", "reference", "trace", "result", "text", "html", "markdown", "json"}

        # Only these containers are execution records. A variable or a
        # parser's user-defined field can legitimately be named "file".
        definition = redact_persondata_inputs({key: value for key, value in dsl.items() if key not in transient})

        def clean(value: Any) -> dict[str, Any]:
            if not isinstance(value, dict):
                return {}
            for key in list(value):
                if key in runtime or key.startswith("sys."):
                    del value[key]
            return value

        clean(definition)
        clean(definition.get("globals"))
        components = definition.get("components")
        if isinstance(components, dict):
            for component in components.values():
                record = clean(component)
                clean(record.get("params"))
                clean(clean(record.get("obj")).get("params"))
        nodes = clean(definition.get("graph")).get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                data = clean(clean(node).get("data"))
                clean(data.get("form"))
        return definition

    @classmethod
    def dataset_scope(cls, kb_id: str) -> ColumnElement[bool]:
        owner = select(Knowledgebase.tenant_id).where(Knowledgebase.id == kb_id).scalar_subquery()
        return (cls.model.kb_id == kb_id) & (cls.model.tenant_id == owner)

    @classmethod
    def get_file_logs_fields(cls):
        return [
            cls.model.id,
            cls.model.document_id,
            cls.model.tenant_id,
            cls.model.kb_id,
            cls.model.pipeline_id,
            cls.model.pipeline_title,
            cls.model.parser_id,
            cls.model.document_name,
            cls.model.document_suffix,
            cls.model.document_type,
            cls.model.source_from,
            cls.model.progress,
            cls.model.progress_msg,
            cls.model.process_begin_at,
            cls.model.process_duration,
            cls.model.dsl,
            cls.model.task_type,
            cls.model.operation_status,
            cls.model.avatar,
            cls.model.status,
            cls.model.create_time,
            cls.model.create_date,
            cls.model.update_time,
            cls.model.update_date,
        ]

    @classmethod
    def get_dataset_logs_fields(cls):
        return [
            cls.model.id,
            cls.model.tenant_id,
            cls.model.kb_id,
            cls.model.progress,
            cls.model.progress_msg,
            cls.model.process_begin_at,
            cls.model.process_duration,
            cls.model.task_type,
            cls.model.operation_status,
            cls.model.avatar,
            cls.model.status,
            cls.model.create_time,
            cls.model.create_date,
            cls.model.update_time,
            cls.model.update_date,
        ]

    @classmethod
    def save(cls, db: Session, **kwargs):
        """
        Wrap this function in a transaction
        """
        sample_obj = cls.model(**kwargs)
        db.add(sample_obj)
        db.flush()  # Get the ID without committing
        return sample_obj

    @classmethod
    def create(
        cls,
        db: Session,
        document_id: str,
        pipeline_id: str,
        task_type: PipelineTaskType,
        task_id: str | None = None,
        referred_document_id: str | None = None,
        dsl: str = "{}",
    ) -> PipelineOperationLog | None:
        if document_id != GRAPH_RAPTOR_FAKE_DOC_ID:
            referred_document_id = document_id

        special_task_types = {
            *STRUCTURE_TASKS.values(),
            PipelineTaskType.GRAPH_RAG,
            PipelineTaskType.RAPTOR,
            PipelineTaskType.MINDMAP,
            PipelineTaskType.ARTIFACT,
            PipelineTaskType.SKILL,
        }
        if task_type not in special_task_types:
            document = DocumentService.get_by_id(db, referred_document_id)
            if not document:
                logging.warning(f"Document for referred_document_id {referred_document_id} not found")
                return None
            DocumentService.update_progress_immediately(db, [document.to_dict()])

        document = DocumentService.get_by_id(db, referred_document_id)
        if not document:
            logging.warning(f"Document for referred_document_id {referred_document_id} not found")
            return None

        title = document.parser_id
        avatar = document.thumbnail
        document_name = document.name
        operation_status = document.run
        progress = document.progress
        progress_msg = document.progress_msg
        process_begin_at = document.process_begin_at
        process_duration = document.process_duration

        kb_info = KnowledgebaseService.get_by_id(db, document.kb_id)
        if not kb_info:
            raise RuntimeError(f"Cannot find dataset {document.kb_id} for referred_document {referred_document_id}")
        tenant_id = kb_info.tenant_id
        if pipeline_id:
            user_pipeline = UserCanvasService.get_by_id(db, pipeline_id)
            if not user_pipeline:
                raise RuntimeError(f"Pipeline {pipeline_id} not found")
            title = user_pipeline.title
            avatar = user_pipeline.avatar
        if task_type not in VALID_PIPELINE_TASK_TYPES:
            raise ValueError(f"Invalid task type: {task_type}")

        if task_type in special_task_types:
            task = TaskService.get_by_id(db, task_id)
            if not task:
                raise RuntimeError(f"Task not found for dataset {document.kb_id}")
            title = task_type
            document_name = task_type
            operation_status = TaskStatus.DONE if task.progress == 1 else TaskStatus.FAIL
            progress = task.progress
            progress_msg = task.progress_msg
            process_begin_at = task.begin_at
            process_duration = task.process_duration

            finish_at = process_begin_at + timedelta(seconds=process_duration)
            if task_type == PipelineTaskType.GRAPH_RAG:
                KnowledgebaseService.update_by_id(
                    db,
                    document.kb_id,
                    {"graphrag_task_finish_at": finish_at},
                )
            elif task_type == PipelineTaskType.RAPTOR:
                KnowledgebaseService.update_by_id(
                    db,
                    document.kb_id,
                    {"raptor_task_finish_at": finish_at},
                )
            elif task_type == PipelineTaskType.MINDMAP:
                KnowledgebaseService.update_by_id(
                    db,
                    document.kb_id,
                    {"mindmap_task_finish_at": finish_at},
                )

        log = {
            "id": get_uuid(),
            "document_id": document_id,  # GRAPH_RAPTOR_FAKE_DOC_ID or real document_id
            "tenant_id": tenant_id,
            "kb_id": document.kb_id,
            "pipeline_id": pipeline_id,
            "pipeline_title": title,
            "parser_id": document.parser_id,
            "document_name": document_name,
            "document_suffix": document.suffix,
            "document_type": document.type,
            "source_from": document.source_type.split("/")[0] if document.source_type else "",
            "progress": progress,
            "progress_msg": progress_msg,
            "process_begin_at": process_begin_at,
            "process_duration": process_duration,
            "dsl": cls.definition(dsl),
            "task_type": task_type,
            "operation_status": operation_status,
            "avatar": avatar,
        }
        timestamp = current_timestamp()
        datetime_now = datetime_format(datetime.now())
        log["create_time"] = timestamp
        log["create_date"] = datetime_now
        log["update_time"] = timestamp
        log["update_date"] = datetime_now

        # SQLAlchemy transaction
        try:
            obj = cls.save(db, **log)

            limit = int(os.getenv("PIPELINE_OPERATION_LOG_LIMIT", 1000))
            total = db.query(func.count(cls.model.id)).filter(cls.dataset_scope(document.kb_id)).scalar()

            if total > limit:
                # Get IDs to keep
                keep_ids_query = db.query(cls.model.id).filter(cls.dataset_scope(document.kb_id)).order_by(sa_desc(cls.model.create_time)).limit(limit)
                keep_ids = [row.id for row in keep_ids_query.all()]

                # Delete old logs
                deleted = db.query(cls.model).filter(cls.dataset_scope(document.kb_id), cls.model.id.notin_(keep_ids)).delete(synchronize_session=False)
                logging.info(f"[PipelineOperationLogService] Cleaned {deleted} old logs, kept latest {limit} for {document.kb_id}")

            db.commit()
        except Exception as e:
            db.rollback()
            logging.exception(f"Failed to create pipeline operation log: {e}")
            raise

        return obj

    @classmethod
    def record_pipeline_operation(
        cls,
        db: Session,
        document_id: str,
        pipeline_id: str,
        task_type: PipelineTaskType,
        task_id: str | None = None,
        referred_document_id: str | None = None,
    ) -> PipelineOperationLog | None:
        return cls.create(
            db=db,
            document_id=document_id,
            pipeline_id=pipeline_id,
            task_type=task_type,
            task_id=task_id,
            referred_document_id=referred_document_id,
        )

    @classmethod
    def get_file_logs_by_kb_id(
        cls,
        db: Session,
        kb_id: str,
        page_number: int,
        items_per_page: int,
        orderby: str,
        is_desc: bool,
        keywords: str,
        operation_status: list[str],
        types: list[str],
        suffix: list[str],
        create_date_from: str | None = None,
        create_date_to: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        fields = cls.get_file_logs_fields()

        # Build query
        query = db.query(*fields)

        # Apply filters
        if keywords:
            query = query.filter(cls.dataset_scope(kb_id), func.lower(cls.model.document_name).contains(keywords.lower()))
        else:
            query = query.filter(cls.dataset_scope(kb_id))

        query = query.filter(cls.model.document_id != GRAPH_RAPTOR_FAKE_DOC_ID)

        if operation_status:
            query = query.filter(cls.model.operation_status.in_(operation_status))
        if types:
            query = query.filter(cls.model.document_type.in_(types))
        if suffix:
            query = query.filter(cls.model.document_suffix.in_(suffix))
        if create_date_from:
            query = query.filter(cls.model.create_date >= create_date_from)
        if create_date_to:
            query = query.filter(cls.model.create_date <= create_date_to)

        # Get count before pagination
        count = query.count()

        # Apply ordering
        order_column = {field.key: field for field in fields}[orderby]
        if is_desc:
            query = query.order_by(sa_desc(order_column))
        else:
            query = query.order_by(asc(order_column))

        # Apply pagination
        if page_number and items_per_page:
            offset = (page_number - 1) * items_per_page
            query = query.offset(offset).limit(items_per_page)

        # Execute and return results
        return [{**row._mapping, "dsl": cls.definition(row.dsl)} for row in query.all()], count

    @classmethod
    def get_dataset_logs_by_kb_id(
        cls,
        db: Session,
        kb_id: str,
        page_number: int,
        items_per_page: int,
        orderby: str,
        is_desc: bool,
        operation_status: list[str],
        create_date_from: str | None = None,
        create_date_to: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        fields = cls.get_dataset_logs_fields()

        # Build query
        query = db.query(*fields).filter(cls.dataset_scope(kb_id), cls.model.document_id == GRAPH_RAPTOR_FAKE_DOC_ID)

        # Apply filters
        if operation_status:
            query = query.filter(cls.model.operation_status.in_(operation_status))
        if create_date_from:
            query = query.filter(cls.model.create_date >= create_date_from)
        if create_date_to:
            query = query.filter(cls.model.create_date <= create_date_to)

        # Get count before pagination
        count = query.count()

        # Apply ordering
        order_column = {field.key: field for field in fields}[orderby]
        if is_desc:
            query = query.order_by(sa_desc(order_column))
        else:
            query = query.order_by(asc(order_column))

        # Apply pagination
        if page_number and items_per_page:
            offset = (page_number - 1) * items_per_page
            query = query.offset(offset).limit(items_per_page)

        # Execute and return results
        results = query.all()
        # Map results to dictionaries
        field_names = [field.name for field in fields]
        return [dict(zip(field_names, row)) for row in results], count
