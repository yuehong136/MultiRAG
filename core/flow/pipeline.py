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
import asyncio
import datetime
import json
import logging
from copy import deepcopy
from timeit import default_timer as timer
from typing import Any

from agent.canvas import Graph
from api.db.db_models import db_connection
from api.db.services.document_service import DocumentService
from api.db.services.task_service import CANVAS_DEBUG_DOC_ID, TaskService, has_canceled
from api.utils.document_pipeline_validation import global_parser_keys, pipeline_with_parameters
from common.metadata_utils import build_metadata_config
from common.pipeline_output import remove_embedding_vectors
from core.flow.checkpoint import FlowCheckpoint
from core.flow.parser.utils import is_tcadp_method
from core.utils.redis_conn import REDIS_CONN
from core.utils.table_metadata import aggregate_table_doc_metadata
from core.utils.task_runtime import require_runtime_finish


def _local_sheet(node: dict[str, Any]) -> dict[str, Any] | None:
    obj = node.get("obj", {})
    if obj.get("component_name") != "Parser":
        return None
    params = obj.get("params", {})
    sheet = params.get("spreadsheet")
    if "spreadsheet" not in params and isinstance(params.get("setups"), dict):
        sheet = params["setups"].get("spreadsheet")
    if not isinstance(sheet, dict) or is_tcadp_method(sheet.get("parse_method")):
        return None
    return sheet


def _structured_sheet(node: dict[str, Any]) -> dict[str, Any] | None:
    sheet = _local_sheet(node)
    if sheet is not None and sheet.get("output_format") == "json" and sheet.get("column_mode") in ("auto", "manual"):
        return sheet
    return None


def _table_chunker_only(node: dict[str, Any], components: dict[str, Any]) -> bool:
    downstream = node.get("downstream")
    if not isinstance(downstream, list) or len(downstream) != 1 or not isinstance(downstream[0], str):
        return False
    return components.get(downstream[0], {}).get("obj", {}).get("component_name") == "TableChunker"


def document_pipeline_dsl(dsl: str | dict[str, Any], parser_config: dict[str, Any] | None, model_id: str | None) -> dict[str, Any]:
    """Apply the bound document snapshot before creating the graph or its checkpoint."""
    source = json.loads(dsl) if isinstance(dsl, str) else dsl
    canvas = source.get("dsl", source)
    if not canvas.get("components"):
        # A historical empty graph has no configurable nodes.
        return deepcopy(canvas)
    config = parser_config or {}
    definition = pipeline_with_parameters(canvas, config)
    if config:
        unknown_count = len(config.keys() - definition["components"].keys() - global_parser_keys())
        if unknown_count:
            # Keys and nested values can contain user text or credentials.
            logging.warning("Ignoring %d parser configuration keys absent from the pipeline", unknown_count)
    for node in definition["components"].values():
        obj = node["obj"]
        params = obj["params"]
        if obj["component_name"] == "Extractor":
            if model_id and not params.get("llm_id"):
                params["llm_id"] = model_id
            if config.get("enable_metadata") and not params.get("enable_metadata"):
                # The worker binds file_name/update_time itself. Never expose
                # those facts to an LLM or allow the model to override them.
                builtins = config.get("built_in_metadata")
                known = (
                    {item.get("key") or item.get("name") for item in builtins if isinstance(item, dict) and (item.get("key") or item.get("name")) in ("file_name", "update_time")}
                    if isinstance(builtins, list)
                    else set()
                )
                fields = build_metadata_config(config)
                if isinstance(fields, list):
                    fields = [field for field in fields if isinstance(field, dict) and (field.get("key") or field.get("name")) and (field.get("key") or field.get("name")) not in known]
                else:
                    for key in known:
                        fields["properties"].pop(key, None)
                    if isinstance(fields.get("required"), list):
                        fields["required"] = [key for key in fields["required"] if key not in known]
                if fields and (isinstance(fields, list) or fields.get("properties")):
                    params.update(enable_metadata=1, metadata=fields)
        sheet = _local_sheet(node)
        if sheet is None:
            continue
        keys = ("column_mode", "column_names", "column_roles")
        explicit = any("table_" + key in config for key in keys)
        # Older table templates requested HTML. Project before rendering so
        # metadata-only cells cannot enter the text through that HTML.
        if _table_chunker_only(node, definition["components"]) and (explicit or sheet.get("column_mode") in ("auto", "manual")):
            sheet["output_format"] = "json"
        elif _structured_sheet(node) is None:
            continue
        # The flat per-document selector takes precedence over the template as a unit.
        if explicit:
            for key in keys:
                sheet.pop(key, None)
                if "table_" + key in config:
                    sheet[key] = deepcopy(config["table_" + key])
            sheet.setdefault("column_mode", "auto")
    return definition


def pipeline_table_metadata(dsl: dict[str, Any], filename: str, chunks: list[dict[str, Any]]) -> dict[str, list[Any]] | None:
    """Only structured spreadsheet runs own a table contribution, even when it becomes empty."""
    if not filename.lower().endswith((".csv", ".tsv", ".xlsx")):
        return None
    sheets = [sheet for node in dsl.get("components", {}).values() if (sheet := _structured_sheet(node)) is not None]
    if len(sheets) != 1:
        return None
    sheet = sheets[0]
    names = sheet.get("column_names")
    if sheet["column_mode"] == "auto" and not names:
        names = list(dict.fromkeys(key for chunk in chunks if isinstance(chunk, dict) and isinstance(row := chunk.get("chunk_data"), dict) for key in row))
    return aggregate_table_doc_metadata(chunks, {"table_column_mode": sheet["column_mode"], "table_column_names": names, "table_column_roles": sheet.get("column_roles")})


class Pipeline(Graph):
    def __init__(
        self,
        dsl: str | dict,
        tenant_id: str | None = None,
        doc_id: str | None = None,
        task_id: str | None = None,
        flow_id: str | None = None,
        language: str | None = None,
        *,
        require_resume: bool = False,
        checkpoint_binding: str | None = None,
    ) -> None:
        if isinstance(dsl, dict):
            dsl = json.dumps(dsl, ensure_ascii=False)
        # Graph only declares globals. Ingestion nodes inherit the prompt
        # helpers and must never see the state of another document or canvas.
        self.globals = {}
        super().__init__(dsl, tenant_id, task_id)
        self._debug = doc_id == CANVAS_DEBUG_DOC_ID
        if self._debug:
            doc_id = None
        self.compilation_templates: dict[str, dict[str, Any]] = {}
        self._source_document_id = doc_id
        self._doc_id = doc_id
        self._flow_id = flow_id
        self._language = language
        self._kb_id = None
        if self._doc_id:
            with db_connection() as db:
                self._kb_id = DocumentService.get_knowledgebase_id(db, doc_id)
            if not self._kb_id:
                self._doc_id = None

        self._indices = {name: i for i, name in enumerate(sorted(self.components))}
        self._progress: dict[str, float] = {}
        self._checkpoint = None
        if self._doc_id and task_id and tenant_id and flow_id and not self.path:
            scope = [tenant_id, self._kb_id, doc_id, flow_id, task_id, language, json.loads(dsl)]
            if checkpoint_binding is not None:
                scope.append(checkpoint_binding)
            self._checkpoint = FlowCheckpoint(task_id, scope, require_resume)
        elif require_resume:
            raise ValueError("Resume requires a document task with an empty execution path.")

    def callback(self, component_name: str, progress: float | int | None = None, message: str = "") -> None:
        from common.exceptions import TaskCanceledException

        log_key = f"{self._flow_id}-{self.task_id}-logs"
        timestamp = timer()
        # Parser/model exceptions can quote the file content. Only an
        # authorized short-lived preview should include the full diagnostic.
        if not self._debug and progress is not None and progress < 0:
            message = f"{component_name} failed."
        if has_canceled(self.task_id):
            progress = -1
            message += "[CANCEL]"
        phase = "progress"
        if progress is not None:
            phase = "error" if progress < 0 else "enter" if progress == 0 else "exit" if progress >= 1 else "progress"
        now = datetime.datetime.now().strftime("%H:%M:%S")
        record = bool((message or "").strip())
        if component_name != "END" and self._doc_id and self.task_id:
            # Count each component once, including those restored from Redis.
            # Indexing and the SQL ledger own the final 20 percent.
            if component_name in self._indices:
                self._progress[component_name] = max(self._progress.get(component_name, 0.0), min(1.0, float(progress or 0)))
            value = -1.0 if phase == "error" else 0.8 * sum(self._progress.values()) / max(1, len(self.components))
            update: dict[str, Any] = {"progress": value}
            if record:
                name = self.get_component_name(component_name) or component_name
                update["progress_msg"] = f"{now} [{name}] {message}"
            with db_connection() as db:
                TaskService.update_progress(db, self.task_id, update)
                db.commit()
        if record or (component_name == "END" and self._debug):
            obj = self.fetch_logs()
            if not obj or obj[-1]["component_id"] != component_name:
                obj.append({"component_id": component_name, "component_index": getattr(self, "_indices", {}).get(component_name), "trace": []})
            trace = obj[-1]["trace"]
            trace.append({"progress": progress, "phase": phase, "message": message, "datetime": now, "timestamp": timestamp, "elapsed_time": timestamp - trace[-1]["timestamp"] if trace else 0})
            if component_name == "END" and self._debug:
                snapshot = json.loads(str(self))
                remove_embedding_vectors(snapshot, preview=True)
                trace[-1]["dsl"] = snapshot
            if not REDIS_CONN.set_obj(log_key, obj, 60 * 30) and self._debug:
                raise ConnectionError("Dataflow preview could not be stored.")
        if has_canceled(self.task_id):
            raise TaskCanceledException(message)

    def fetch_logs(self) -> list[dict[str, Any]]:
        log_key = f"{self._flow_id}-{self.task_id}-logs"
        try:
            bin = REDIS_CONN.get(log_key)
            if bin:
                return json.loads(bin)
        except Exception as e:
            logging.exception(e)
        return []

    async def run(self, *, setups: dict[str, dict[str, Any]] | None = None, **kwargs: Any) -> dict[str, Any]:
        original: dict[str, Any] = {}
        checkpoint = self._checkpoint
        active_checkpoint = checkpoint
        try:
            if setups:
                if self.path:
                    raise ValueError("Cannot override setups on a partially executed pipeline")
                if checkpoint:
                    active_checkpoint = FlowCheckpoint(self.task_id, [checkpoint.scope, setups], checkpoint.required)
                    self._checkpoint = active_checkpoint
                for name, override in setups.items():
                    if name not in self.components or not isinstance(override, dict):
                        raise ValueError("Invalid pipeline setup override")
                    param = self.get_component_obj(name)._param
                    if not isinstance(getattr(param, "setups", None), dict):
                        raise ValueError("Component does not accept setup overrides")
                    original[name] = param.setups
                    param.setups = deepcopy({**param.setups, **override})
                    param.check()
            result = await self._execute(**kwargs)
        except (Exception, asyncio.CancelledError):
            if active_checkpoint:
                active_checkpoint.clear()
            raise
        finally:
            for name, previous in original.items():
                self.get_component_obj(name)._param.setups = previous
            self._checkpoint = checkpoint
        if active_checkpoint:
            active_checkpoint.clear()
        return result

    async def _execute(self, **kwargs: Any) -> dict[str, Any]:
        from common.exceptions import TaskCanceledException

        self.error = ""
        self._progress.clear()
        REDIS_CONN.set_obj(f"{self._flow_id}-{self.task_id}-logs", [], 60 * 10)
        if has_canceled(self.task_id):
            raise TaskCanceledException("Dataflow cancelled.")
        if self._debug and not kwargs.get("file"):
            self.error = "[ERROR]A file is required for Dataflow preview."
            self.callback("File", -1, self.error)
        if any(self.get_component_type(name).lower() == "userfillup" for name in self.components):
            raise ValueError("Document pipelines cannot resume interactive components.")

        # Follow the existing queue order. Only a complete prefix of this SQL
        # definition may be restored, never edges supplied by a checkpoint.
        queue = list(self.path) or ["File"]
        if self.path:
            queue.extend(self.get_component_obj(self.path[-1]).get_downstream())
        seen = set(self.path)
        cursor = len(self.path)
        while cursor < len(queue):
            name = queue[cursor]
            cursor += 1
            if name in seen:
                raise ValueError("Repeated component in document pipeline.")
            seen.add(name)
            queue.extend(self.get_component_obj(name).get_downstream())
        outputs: list[dict[str, Any]] = []
        checkpoint = self._checkpoint if not kwargs and not self.path else None
        if checkpoint:
            outputs, self.compilation_templates = checkpoint.load(queue)
            for name, values in zip(queue, outputs, strict=False):
                self.path.append(name)
                for key, value in values.items():
                    self.get_component_obj(name).set_output(key, value)
                self.callback(name, 1, "Restored from checkpoint.")

        output = self.get_component_obj(self.path[-1]).output() if self.path else kwargs
        for name in queue[len(self.path) :]:
            if self.error:
                break
            self.path.append(name)
            component = self.get_component_obj(name)
            self.callback(name, 0, "Started.")
            await component.invoke(**output)
            output = component.output()
            if component.error():
                self.error = "[ERROR]" + component.error()
                self.callback(name, -1, self.error)
                break
            if checkpoint and len(self.path) < len(queue):
                outputs.append(output)
                checkpoint.save(self.path, outputs, self.compilation_templates)

        message = ""
        if self._debug:
            # Resolve cancellation and commit the task before advertising success.
            if self.error:
                message = self.error
            else:
                preview = self.redact_sensitive_data(output)
                remove_embedding_vectors(preview, preview=True)
                message = json.dumps(preview, ensure_ascii=False)
            await asyncio.to_thread(require_runtime_finish, self.task_id)
            if not self.error:
                with db_connection() as db:
                    TaskService.update_progress(db, self.task_id, {"progress": 1, "progress_msg": "Dataflow preview complete."})
                    db.commit()
        self.callback("END", 1 if not self.error else -1, message)

        if not self.error:
            return output
        if self._debug:
            raise RuntimeError("Dataflow preview failed.")
        with db_connection() as db:
            TaskService.update_progress(db, self.task_id, {"progress": -1, "progress_msg": "[ERROR] Dataflow component failed."})
            db.commit()

        return {}
