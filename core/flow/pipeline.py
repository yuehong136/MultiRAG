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
import random
from timeit import default_timer as timer
from typing import Any

from agent.canvas import Graph
from api.db.db_models import db_connection
from api.db.services.document_service import DocumentService
from api.db.services.task_service import CANVAS_DEBUG_DOC_ID, TaskService, has_canceled
from core.utils.redis_conn import REDIS_CONN
from core.utils.task_runtime import require_runtime_finish


class Pipeline(Graph):
    def __init__(self, dsl: str | dict, tenant_id: str | None = None, doc_id: str | None = None, task_id: str | None = None, flow_id: str | None = None, language: str | None = None) -> None:
        if isinstance(dsl, dict):
            dsl = json.dumps(dsl, ensure_ascii=False)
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
        try:
            bin = REDIS_CONN.get(log_key)
            obj = json.loads(bin) if bin else []
            if obj:
                if obj[-1]["component_id"] == component_name:
                    obj[-1]["trace"].append(
                        {
                            "progress": progress,
                            "message": message,
                            "datetime": datetime.datetime.now().strftime("%H:%M:%S"),
                            "timestamp": timestamp,
                            "elapsed_time": timestamp - obj[-1]["trace"][-1]["timestamp"],
                        }
                    )
                else:
                    obj.append(
                        {
                            "component_id": component_name,
                            "trace": [{"progress": progress, "message": message, "datetime": datetime.datetime.now().strftime("%H:%M:%S"), "timestamp": timestamp, "elapsed_time": 0}],
                        }
                    )
            else:
                obj = [
                    {
                        "component_id": component_name,
                        "trace": [{"progress": progress, "message": message, "datetime": datetime.datetime.now().strftime("%H:%M:%S"), "timestamp": timestamp, "elapsed_time": 0}],
                    }
                ]
            if component_name != "END" and self._doc_id and self.task_id:
                percentage = 1.0 / len(self.components.items())
                finished = 0.0
                for o in obj:
                    for t in o["trace"]:
                        if t["progress"] < 0:
                            finished = -1
                            break
                    if finished < 0:
                        break
                    finished += o["trace"][-1]["progress"] * percentage

                msg = ""
                if len(obj[-1]["trace"]) == 1:
                    msg += f"\n-------------------------------------\n[{self.get_component_name(o['component_id'])}]:\n"
                t = obj[-1]["trace"][-1]
                msg += "%s: %s\n" % (t["datetime"], t["message"])
                with db_connection() as db:
                    # Component completion precedes indexing and SQL ledger
                    # commit. Only the worker's final indexing step is terminal.
                    indexing_progress = finished * 0.8 if finished >= 0 else finished
                    TaskService.update_progress(db, self.task_id, {"progress": indexing_progress, "progress_msg": msg})
                    db.commit()
            elif component_name == "END" and self._debug:
                obj[-1]["trace"][-1]["dsl"] = json.loads(str(self))
            if not REDIS_CONN.set_obj(log_key, obj, 60 * 30) and self._debug:
                raise ConnectionError("Dataflow preview could not be stored.")

        except Exception as e:
            if self._debug:
                raise
            logging.exception(e)

        if has_canceled(self.task_id):
            raise TaskCanceledException(message)

    def fetch_logs(self):
        log_key = f"{self._flow_id}-{self.task_id}-logs"
        try:
            bin = REDIS_CONN.get(log_key)
            if bin:
                return json.loads(bin.encode("utf-8"))
        except Exception as e:
            logging.exception(e)
        return []

    async def run(self, **kwargs: Any) -> dict[str, Any]:
        log_key = f"{self._flow_id}-{self.task_id}-logs"
        try:
            REDIS_CONN.set_obj(log_key, [], 60 * 10)
        except Exception as e:
            logging.exception(e)
        self.error = ""
        if not self.path:
            self.path.append("File")
            cpn_obj = self.get_component_obj(self.path[0])
            if self._debug and not kwargs.get("file"):
                cpn_obj.set_output("_ERROR", "A file is required for Dataflow preview.")
            else:
                await cpn_obj.invoke(**kwargs)
            if cpn_obj.error():
                self.error = "[ERROR]" + cpn_obj.error()
                self.callback(cpn_obj.component_name, -1, self.error)

        if self._doc_id:
            with db_connection() as db:
                TaskService.update_progress(
                    db, self.task_id, {"progress": random.randint(0, 5) / 100.0, "progress_msg": "Start the pipeline...", "begin_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
                )
                db.commit()

        idx = len(self.path) - 1
        cpn_obj = self.get_component_obj(self.path[idx])
        idx += 1
        self.path.extend(cpn_obj.get_downstream())

        while idx < len(self.path) and not self.error:
            last_cpn = self.get_component_obj(self.path[idx - 1])
            cpn_obj = self.get_component_obj(self.path[idx])

            async def invoke() -> None:
                nonlocal last_cpn, cpn_obj
                await cpn_obj.invoke(**last_cpn.output())
                # if inspect.iscoroutinefunction(cpn_obj.invoke):
                #    await cpn_obj.invoke(**last_cpn.output())
                # else:
                #    cpn_obj.invoke(**last_cpn.output())

            tasks = []
            tasks.append(asyncio.create_task(invoke()))
            await asyncio.gather(*tasks)

            if cpn_obj.error():
                self.error = "[ERROR]" + cpn_obj.error()
                self.callback(cpn_obj._id, -1, self.error)
                break
            idx += 1
            self.path.extend(cpn_obj.get_downstream())

        output = self.get_component_obj(self.path[-1]).output()
        message = ""
        if self._debug:
            # Resolve cancellation and commit the task before advertising success.
            message = self.error or json.dumps(self.redact_sensitive_data(output), ensure_ascii=False)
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
