#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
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
from __future__ import annotations

import asyncio
import base64
import datetime
import inspect
import json
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import aclosing, asynccontextmanager, nullcontext
from contextvars import copy_context
from copy import deepcopy
from functools import partial
from typing import TYPE_CHECKING, Any

from anyio import CancelScope

from agent.a2ui import A2UI_EVENT
from agent.component import component_class
from agent.component.assignment_state import _VariableWrites, assignment_root, publish_assignments, stage_assignment
from agent.component.base import ComponentBase
from agent.component.variable_assigner import VariableAssigner, check_assignment_conflicts
from agent.dsl_migration import normalize_chunker_dsl
from agent.harness import CanvasRecorder
from agent.multibranch import MultiBranch
from agent.persondata_input import redact_persondata_inputs
from agent.progress import ProgressError, TurnProgress, raise_failure
from api.db.joint_services.tenant_model_service import build_default_bundle_async
from api.db.services.file_service import FileService
from api.db.services.task_service import has_canceled
from api.utils.agent_completion import message_downloads
from common.asyncio_utils import finish_owned_work
from common.constants import LLMType
from common.exceptions import TaskCanceledException
from common.llm_request_context import reset_llm_request_context, set_llm_request_context
from common.misc_utils import get_uuid, hash_str2int
from common.token_utils import AgentRunUsage, agent_run_usage
from common.variable_utils import get_variable_param_value, normalize_variable_ref
from core.prompts.generator import chunks_format
from core.utils.answer_speech import SpeechText, Voice
from core.utils.redis_conn import REDIS_CONN

if TYPE_CHECKING:
    from api.identity.run_context import RunContext
    from common.mcp_tool_call_conn import MCPToolCallSession


_logger = logging.getLogger(__name__)


class Graph:
    """
    dsl = {
        "components": {
            "begin": {
                "obj":{
                    "component_name": "Begin",
                    "params": {},
                },
                "downstream": ["answer_0"],
                "upstream": [],
            },
            "retrieval_0": {
                "obj": {
                    "component_name": "Retrieval",
                    "params": {}
                },
                "downstream": ["generate_0"],
                "upstream": ["answer_0"],
            },
            "generate_0": {
                "obj": {
                    "component_name": "Generate",
                    "params": {}
                },
                "downstream": ["answer_0"],
                "upstream": ["retrieval_0"],
            }
        },
        "history": [],
        "path": ["begin"],
        "retrieval": {"chunks": [], "doc_aggs": []},
        "globals": {
            "sys.query": "",
            "sys.user_id": tenant_id,
            "sys.conversation_turns": 0,
            "sys.files": []
        }
    }
    """

    globals: dict[str, Any]

    # The loop of the run in progress, and what its nodes raise through ``emit_run_event``.
    _completed_in_route: set[str] | None = None
    _loop: asyncio.AbstractEventLoop | None = None
    _run_events: asyncio.Queue[tuple[Any, Any]] | None = None

    def __init__(
        self,
        dsl: str,
        tenant_id: str | None = None,
        task_id: str | None = None,
        custom_header: Any = None,
        run_context: RunContext | None = None,
    ) -> None:
        self.path = []
        self.components = {}
        self.error = ""
        self.dsl = normalize_chunker_dsl(json.loads(dsl))
        self._tenant_id = tenant_id
        if run_context is not None and run_context.tenant_id != tenant_id:
            raise ValueError("run identity context is inconsistent")
        self._run_context = run_context
        self.task_id = task_id if task_id else get_uuid()
        self.artifact_owner_id = run_context.principal.platform_user_id if run_context is not None and run_context.principal is not None else tenant_id
        self.artifact_session_id: str | None = None
        # Only a document actually written in this run may become a shared download.
        self.generated_attachment_ids: set[str] = set()
        # The files tools made for the run's user in this run, as ``keep_run_file`` notes them.
        self.run_files: list[dict[str, Any]] = []
        self.custom_header = custom_header
        self._thread_pool = ThreadPoolExecutor(max_workers=5)
        self.load()

    def load(self):
        self.components = self.dsl["components"]
        cpn_nms = set()
        for k, cpn in self.components.items():
            cpn_nms.add(cpn["obj"]["component_name"])
            param = component_class(cpn["obj"]["component_name"] + "Param")()
            cpn["obj"]["params"]["custom_header"] = self.custom_header
            param.update(cpn["obj"]["params"])
            try:
                param.check()
            except Exception as e:
                raise ValueError(self.get_component_name(k) + f": {e}")

            cpn["obj"] = component_class(cpn["obj"]["component_name"])(self, k, param)

        self.path = self.dsl.get("path", [])

    def __str__(self) -> str:
        def snapshot(value: Any) -> Any:
            try:
                return deepcopy(value)
            except Exception:
                # Deferred stream handles can retain locks. Redaction builds a fresh tree.
                logging.debug("Cannot copy canvas field of type %s", type(value).__name__)
                return value

        def _serialize_default(value: Any) -> str | None:
            if callable(value):
                return None
            return str(value)

        self.dsl["path"] = self.path
        self.dsl["task_id"] = self.task_id
        dsl: dict[str, Any] = {"components": {}}
        for k in self.dsl.keys():
            if k in ["components"]:
                continue
            dsl[k] = snapshot(self.dsl[k])

        for k, cpn in self.components.items():
            if k not in dsl["components"]:
                dsl["components"][k] = {}
            for c in cpn.keys():
                if c == "obj":
                    dsl["components"][k][c] = json.loads(str(cpn["obj"]))
                    continue
                dsl["components"][k][c] = snapshot(cpn[c])
        return json.dumps(self.redact_sensitive_data(dsl), ensure_ascii=False, default=_serialize_default)

    def reset(self):
        self.path = []
        for k, cpn in self.components.items():
            self.components[k]["obj"].reset()
        try:
            REDIS_CONN.delete(f"{self.task_id}-logs")
            REDIS_CONN.delete(f"{self.task_id}-cancel")
        except Exception as e:
            logging.error("Canvas runtime operation failed kind=%s", type(e).__name__)

    def get_component_name(self, cid):
        for n in self.dsl.get("graph", {}).get("nodes", []):
            if cid == n["id"]:
                return n["data"]["name"]
        return ""

    async def run(self, **kwargs):
        raise NotImplementedError()

    def get_component(self, cpn_id) -> dict[str, Any] | None:
        return self.components.get(cpn_id)

    def get_component_obj(self, cpn_id) -> ComponentBase:
        return self.components.get(cpn_id)["obj"]

    def get_component_type(self, cpn_id) -> str:
        return self.components.get(cpn_id)["obj"].component_name

    def get_component_input_form(self, cpn_id) -> dict:
        return self.components.get(cpn_id)["obj"].get_input_form()

    def get_tenant_id(self) -> str | None:
        return self._tenant_id

    def get_run_context(self) -> RunContext | None:
        """Return the process-local context without copying it into the DSL."""

        return self._run_context

    @staticmethod
    def redact_sensitive_data(value: Any) -> Any:
        return redact_persondata_inputs(value)

    def keep_run_file(self, file: dict[str, Any]) -> None:
        """Note a runtime file a tool made in this run, so the session that shows it is also what removes it.

        The session stores the note with the run's answer. Which files a session owns is recorded here, when
        they are written, and never read back out of an answer's text.
        """
        self.run_files.append({"id": file["id"], "name": file.get("name"), "mime_type": file.get("mime_type"), "size": file.get("size"), "created_by": self.artifact_owner_id})

    def run_file_origin(self) -> dict[str, Any] | None:
        """The run a tool's file is made in, as the file's own descriptor records it; None outside a saved session.

        A viewer of a shared Agent is let read a file by this record alone. ``has_principal`` tells a run
        somebody was signed in to from one made with the owner's credential only, as a share link's are.
        """
        agent_id, session_id = getattr(self, "_id", None), self.artifact_session_id
        if not agent_id or not session_id:
            return None
        return {"agent_id": agent_id, "session_id": session_id, "has_principal": self._run_context is not None and self._run_context.principal is not None}

    def emit_run_event(self, event: str, data: dict[str, Any]) -> None:
        """Put an event of a node that is running into this run's stream, in the order it is raised.

        A tool reports its call here while the Agent node that called it is still at work; ``run`` sends what
        arrives while it waits for a node or for the next piece of an answer. Outside a run nothing listens.
        """
        queue, loop = self._run_events, self._loop
        if queue is None or loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            queue.put_nowait((event, data))
            return
        try:
            # A synchronous tool call runs on a worker thread, with a loop of its own.
            loop.call_soon_threadsafe(queue.put_nowait, (event, data))
        except RuntimeError:
            # The run's loop is closed: the stream this event was for has ended.
            pass

    def get_value_with_variable(self, value: str) -> Any:
        pat = ComponentBase.variable_ref_patt_re
        out_parts = []
        last = 0

        for m in pat.finditer(value):
            out_parts.append(value[last : m.start()])
            key = m.group(1)
            v = self.get_variable_value(key)
            if v is None:
                rep = ""
            elif isinstance(v, partial):
                buf = []
                for chunk in v():
                    buf.append(chunk)
                rep = "".join(buf)
            elif isinstance(v, str):
                rep = v
            else:
                rep = json.dumps(v, ensure_ascii=False)

            out_parts.append(rep)
            last = m.end()

        out_parts.append(value[last:])
        return "".join(out_parts)

    def variable_available(self, exp: str) -> bool:
        owner, separator, _ = normalize_variable_ref(exp).partition("@")
        return not separator or self._completed_in_route is None or owner in self._completed_in_route

    def get_variable_value(self, exp: str) -> Any:
        # Some expressions are conditional, e.g. a short-circuited Switch.
        # Check them only when the component actually evaluates the selector.
        if self._completed_in_route is not None and not self.variable_available(exp):
            raise ValueError("Workflow input dependency has not completed")
        exp = normalize_variable_ref(exp)
        if exp.find("@") < 0:
            return assignment_root(self, exp, self.globals[exp])
        cpn_id, var_nm = exp.split("@", 1)
        cpn = self.get_component(cpn_id)
        if not cpn:
            raise Exception(f"Can't find variable: '{cpn_id}@{var_nm}'")
        parts = var_nm.split(".", 1)
        root_key = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
        root_val = assignment_root(self, f"{cpn_id}@{root_key}", cpn["obj"].output(root_key))

        if not rest:
            return root_val
        return self.get_variable_param_value(root_val, rest)

    def get_variable_param_value(self, obj: Any, path: str) -> Any:
        return get_variable_param_value(obj, path)

    def set_variable_value(self, exp: str, value: Any) -> None:
        if stage_assignment(self, exp, value):
            return
        exp = normalize_variable_ref(exp)
        if exp.find("@") < 0:
            self.globals[exp] = value
            return
        cpn_id, var_nm = exp.split("@", 1)
        cpn = self.get_component(cpn_id)
        if not cpn:
            raise Exception(f"Can't find variable: '{cpn_id}@{var_nm}'")
        parts = var_nm.split(".", 1)
        root_key = parts[0]
        rest = parts[1] if len(parts) > 1 else ""
        if not rest:
            cpn["obj"].set_output(root_key, value)
            return
        root_val = cpn["obj"].output(root_key)
        if not root_val:
            root_val = {}
        cpn["obj"].set_output(root_key, self.set_variable_param_value(root_val, rest, value))

    def set_variable_param_value(self, obj: Any, path: str, value: Any) -> Any:
        cur = obj
        keys = path.split(".")
        if not path:
            return value
        for key in keys[:-1]:
            if key not in cur or not isinstance(cur[key], dict):
                cur[key] = {}
            cur = cur[key]
        cur[keys[-1]] = value
        return obj

    def is_canceled(self) -> bool:
        return has_canceled(self.task_id)

    def cancel_task(self) -> bool:
        try:
            # Attempt IDs are unique. Preserve an API cancellation nonce and
            # its TTL rather than replacing it during runtime cleanup.
            key = f"{self.task_id}-cancel"
            return REDIS_CONN.set_if_absent(key, "x") or bool(REDIS_CONN.exist(key))
        except Exception as e:
            logging.error("Canvas runtime operation failed kind=%s", type(e).__name__)
            return False


class Canvas(Graph):
    model_failure: str | None = None

    @property
    def public_error(self) -> str:
        # Forward all completed siblings before surfacing the terminal error.
        # The original model diagnostic in error stays with the run owner.
        return (self.model_failure or self.error) if self.error else ""

    def __init__(
        self,
        dsl: str,
        tenant_id: str | None = None,
        task_id: str | None = None,
        canvas_id: str | None = None,
        custom_header: Any = None,
        run_context: RunContext | None = None,
        *,
        event_recorder: CanvasRecorder | None = None,
        progress: TurnProgress | None = None,
    ) -> None:
        self.globals = {
            "sys.query": "",
            "sys.user_id": tenant_id,
            "sys.conversation_turns": 0,
            "sys.files": [],
            "sys.file_refs": [],
            "sys.history": [],
            "sys.date": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S"),
        }
        self.variables = {}
        super().__init__(
            dsl,
            tenant_id,
            task_id,
            custom_header=custom_header,
            run_context=run_context,
        )
        self._id = canvas_id
        # Request-local capability. Never restore it from variables or a saved DSL.
        self.memory_read_only = False
        self._event_recorder = event_recorder
        self._progress = progress

    def is_canceled(self) -> bool:
        # With saved progress the host owns the lease and knows when to stop.
        # A slow cache must not hold up the loop that has to notice it.
        return self._progress.stopped() if self._progress is not None else super().is_canceled()

    @staticmethod
    def _content_readers(components: dict[str, Any]) -> dict[str, set[str]]:
        """Index possible readers outside execution edges without resolving their inputs."""
        readers: dict[str, set[str]] = {}
        # A sibling's business successor may copy an output by its bare
        # variable name. It must never receive the Message's stream handle.
        pattern = re.compile(r"([\w:-]+)@content\b")

        def references(value: Any) -> Iterator[str]:
            if isinstance(value, str):
                if "@content" in value:
                    yield from pattern.findall(value)
            elif isinstance(value, dict):
                for key, item in value.items():
                    if is_assigner and key == "parameter" and value.get("operator") == "set" and isinstance(item, str):
                        # VariableAssigner.set only reads braced substitutions.
                        # A bare component name is stored literally.
                        for match in ComponentBase.variable_ref_patt_re.finditer(item):
                            yield from references(match.group(1))
                    else:
                        yield from references(item)
            elif isinstance(value, list):
                for item in value:
                    yield from references(item)

        for node, component in components.items():
            is_assigner = component["obj"]["component_name"].lower() == "variableassigner"
            for key, value in component["obj"]["params"].items():
                # Saved results are not declarations of another consumer.
                if key in {"outputs", "debug_inputs", "custom_header"}:
                    continue
                for source in references(value):
                    if source in components:
                        readers.setdefault(source, set()).add(node)
        return readers

    _interruptible_route = False

    def can_defer_to_reader(self, source: str, message: str) -> bool:
        # A step can only be saved with every value read, so it never hands out a stream.
        return self._progress is None and not self._interruptible_route and not any(reader != message and reader in self._active_nodes for reader in self._readers.get(source, ()))

    def load(self) -> None:
        self._readers = self._content_readers(self.dsl["components"])
        self._active_nodes = set(self.dsl["components"])
        self._mcp_openers: list[Callable[[list[MCPToolCallSession]], None]] = []
        # Only components built from this DSL are owned by Canvas.run.
        self._loading_components = True
        try:
            super().load()
        finally:
            self._loading_components = False
        self.history = self.dsl.get("history", [])
        if "globals" in self.dsl:
            self.globals = self.dsl["globals"]
            self.globals.setdefault("sys.file_refs", [])
            if "sys.history" not in self.globals:
                self.globals["sys.history"] = []
            if not str(self.globals.get("sys.date") or "").strip():
                self.globals["sys.date"] = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")
        else:
            self.globals = {
                "sys.query": "",
                "sys.user_id": "",
                "sys.conversation_turns": 0,
                "sys.files": [],
                "sys.file_refs": [],
                "sys.history": [],
                "sys.date": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S"),
            }
        if "variables" in self.dsl:
            self.variables = self.dsl["variables"]
        else:
            self.variables = {}
        # Legacy templates use [] for no definitions; keep that stored DSL
        # shape while exposing an empty mapping to the variable runtime.
        if self.variables == []:
            self.variables = {}

        self.retrieval = self.dsl["retrieval"]
        self.memory = self.dsl.get("memory", [])

    def __str__(self) -> str:
        self.dsl["history"] = self.history
        self.dsl["retrieval"] = self.retrieval
        self.dsl["memory"] = self.memory
        self.dsl["globals"] = self.globals
        return super().__str__()

    def reset(self, mem: bool = False) -> None:
        super().reset()
        if not mem:
            self.history = []
            self.retrieval = []
            self.memory = []
        for k in self.globals.keys():
            if k.startswith("sys."):
                if isinstance(self.globals[k], str):
                    self.globals[k] = ""
                elif isinstance(self.globals[k], int):
                    self.globals[k] = 0
                elif isinstance(self.globals[k], float):
                    self.globals[k] = 0
                elif isinstance(self.globals[k], list):
                    self.globals[k] = []
                elif isinstance(self.globals[k], dict):
                    self.globals[k] = {}
                else:
                    self.globals[k] = None
        self.globals["sys.chat_template_kwargs"] = None
        variable_keys = {key[4:] for key in self.globals if key.startswith("env.")} | self.variables.keys()
        for key in variable_keys:
            variable = self.variables.get(key, {})
            variable_type = variable.get("type", "")
            if variable.get("value") is not None:
                value = deepcopy(variable["value"])
            elif variable_type == "number":
                value = 0
            elif variable_type == "boolean":
                value = False
            elif variable_type == "object":
                value = {}
            elif isinstance(variable_type, str) and variable_type.startswith("array"):
                value = []
            else:
                value = ""
            self.globals[f"env.{key}"] = value

    @asynccontextmanager
    async def mcp_sessions(self) -> AsyncIterator[None]:
        """One session per configured server per turn, including nested agents."""
        sessions: list[MCPToolCallSession] = []

        def open_sessions() -> None:
            for opener in self._mcp_openers:
                opener(sessions)
            for session in sessions:
                if self._progress is not None:
                    # A replayed call cannot show its images again, so the model only reads that there was one.
                    session.image_sink = None
                if not session.wait_ready(timeout=20):
                    _logger.warning("MCP session failed to initialize")

        async def close_session(session: MCPToolCallSession) -> None:
            try:
                await session.close()
            except Exception:
                _logger.error("MCP session cleanup failed")

        try:
            if self._mcp_openers:
                # A cancelled worker can still acquire sessions. Drain it before cleanup.
                with CancelScope(shield=True):
                    await finish_owned_work(asyncio.to_thread(open_sessions))
            yield
        finally:
            if sessions:
                with CancelScope(shield=True):
                    await finish_owned_work(asyncio.gather(*(close_session(session) for session in sessions)))

    async def run(self, **kwargs: Any) -> AsyncGenerator[dict[str, Any], None]:
        usage = AgentRunUsage(self._tenant_id, self.artifact_session_id or self._id or self.task_id, self.artifact_owner_id)
        recorder = self._event_recorder
        observation = recorder.turn(self._tenant_id, self.artifact_owner_id) if recorder is not None else nullcontext()
        try:
            async with observation as record, self.mcp_sessions(), aclosing(self._run_impl(**kwargs)) as events:
                while True:
                    # Do not expose this turn's context to the consumer between yields.
                    token = agent_run_usage.set(usage)
                    # Only the server-bound session/owner is trustworthy. Caller
                    # inputs (including legacy user_id) are ordinary workflow data.
                    request_token = set_llm_request_context(self.artifact_session_id, self.artifact_owner_id)
                    try:
                        event = await anext(events, None)
                    finally:
                        reset_llm_request_context(request_token)
                        agent_run_usage.reset(token)
                    if event is None:
                        break
                    if event.get("event") == "workflow_finished":
                        event["data"]["usage"] = usage.snapshot()
                    if record is not None:
                        record(event)
                    yield event
        except BaseException:
            # The client can leave at any yield, even before Message opens
            # the first producer. No callable belongs in a persisted run.
            self._discard_unconsumed()
            raise
        finally:
            self._completed_in_route = None
            self._interruptible_route = False

    def _discard_unconsumed(self) -> None:
        for node in self.path:
            component = self.get_component(node)
            if component is None:
                continue
            obj = component["obj"]
            if obj.component_name.lower() in {"llm", "agent", "message"} and isinstance(obj.output("content"), partial):
                obj.set_output("content", None)
                obj.set_output("_ERROR", obj.error() or "Stream was not consumed.")

    def _prepare_next_tasks_dag(self) -> Iterator[list[str]] | None:
        """Plan batches after Begin for an unconditional run. Dynamic routes choose their own successors."""
        # Only execution edges from Begin are active. The editor also saves
        # disconnected roots, including drafts with edges into a live join.
        incoming = {"begin": 0}
        pending = ["begin"]
        while pending:
            node = pending.pop()
            component = self.components.get(node)
            if component is None:
                raise ValueError("Workflow has a missing component")
            obj = component["obj"]
            if component.get("parent_id") or obj.component_name.lower() in {"switch", "categorize", "loop", "loopitem", "exitloop", "iteration", "iterationitem", "userfillup"}:
                return None
            handler = obj.exception_handler()
            if handler and handler["goto"]:
                return None
            targets = component.get("downstream")
            if not isinstance(targets, list):
                raise ValueError("Workflow component is missing its downstream list")
            for target in targets:
                if not isinstance(target, str) or not target:
                    raise ValueError("Workflow edge has a missing destination")
                if target not in incoming:
                    incoming[target] = 0
                    pending.append(target)
                incoming[target] += 1

        # Like Pregel AllPredecessor, release a node only at its last incoming
        # edge. Preserve edge order within each batch: path[-1] owns the answer.
        batches: list[list[str]] = []
        ready = ["begin"] if incoming["begin"] == 0 else []
        scheduled = 0
        while ready:
            scheduled += len(ready)
            following: list[str] = []
            for node in ready:
                for target in self.components[node]["downstream"]:
                    incoming[target] -= 1
                    if incoming[target] == 0:
                        following.append(target)
            if following:
                batches.append(following)
            ready = following
        if scheduled != len(incoming):
            raise ValueError("Workflow contains a cycle in its execution edges")
        self._active_nodes = set(incoming)
        return iter(batches)

    def _resuming_form(self) -> bool:
        return bool(
            self.path
            and isinstance(self.path[0], str)
            and self.path[0] in self.components
            and self.get_component_type(self.path[0]).lower() == "userfillup"
            and (not self.history or self.history[-1][0] != "assistant")
        )

    def prepare_form_attempt(self, *, failed_attempt: bool) -> bool:
        """Distinguish a suspended queue from the path retained after a failed submission.

        Only an invocation sets _created_time. A pending sibling can still
        carry a previous iteration's value. Drop that stale start before the
        attempt, even if it fails before _run_impl can reset pending nodes.
        Keep loop indices, elapsed markers and all data outputs intact.
        """
        if not self._resuming_form():
            return True
        for node in self.path:
            if not isinstance(node, str) or node not in self.components:
                continue  # _run_impl rejects invalid pending nodes.
            obj = self.get_component_obj(node)
            if obj.output("_created_time") in (None, ""):
                continue
            if failed_attempt and obj.component_name.lower() != "userfillup":
                return False
            obj.set_output("_created_time", None)
        return True

    async def _begin_turn(self, kwargs: dict[str, Any]) -> bool:
        """Take this turn's input exactly once. True when it answers a paused v1 form."""
        chat_template_kwargs = kwargs.get("chat_template_kwargs")
        if chat_template_kwargs is not None and not isinstance(chat_template_kwargs, dict):
            raise ValueError("chat_template_kwargs must be a JSON object or null.")
        # Request-scoped overrides must not survive a restored DSL or next turn.
        self.globals["sys.chat_template_kwargs"] = deepcopy(chat_template_kwargs)
        self.globals["sys.date"] = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")
        # Raw IDs are a per-turn reference, never authority. File consumers
        # restore server descriptors in the authenticated artifact owner's scope.
        self.globals["sys.file_refs"] = [{"id": file["id"]} for file in kwargs.get("files") or []]
        self.message_id = get_uuid()
        # A pause stores only pending nodes, with all forms at the front.
        # A completed resume can have the same prefix but ends in an answer.
        # A bad pending path must not silently re-run completed, side-effecting nodes.
        durable = self._progress is not None
        if not durable and self.path and self.history and self.history[-1][0] != "assistant" and any(not isinstance(node, str) or node not in self.components for node in self.path):
            raise ValueError("Cannot resume workflow with a missing pending component")
        self.path = [node for node in self.path if isinstance(node, str) and self.components.get(node) is not None]
        # Saved progress continues without this method. Its first step is always a new turn.
        resuming = not durable and self._resuming_form()
        if not resuming:
            # A fresh turn must not resend uploads from a restored snapshot.
            self.globals["sys.files"] = []
            self.globals["sys.query"] = kwargs.get("query") if kwargs.get("query") is not None else ""
        self.add_user_input(kwargs.get("query"))
        # A pause replaces path with the pending nodes; completed outputs are
        # still needed by references when that path resumes.
        path_set = set(self.path)
        for k, cpn in self.components.items():
            if k in path_set:
                kind = cpn["obj"].component_name.lower()
                if resuming and kind in {"loopitem", "iterationitem"}:
                    # A parallel form can catch the marker on its way back
                    # from a completed body. It still owns the saved index.
                    continue
                cpn["obj"].reset(only_output=kind == "begin")

        if kwargs.get("webhook_payload"):
            for k, cpn in self.components.items():
                if self.components[k]["obj"].component_name.lower() == "begin" and self.components[k]["obj"]._param.mode == "Webhook":
                    payload = kwargs.get("webhook_payload", {})
                    if "input" in payload:
                        self.components[k]["obj"].set_input_value("request", payload["input"])
                    for kk, vv in payload.items():
                        if kk == "input":
                            continue
                        self.components[k]["obj"].set_output(kk, vv)

        layout_recognize = None
        for cpn in self.components.values():
            if cpn["obj"].component_name.lower() == "begin":
                layout_recognize = getattr(cpn["obj"]._param, "layout_recognize", None)
                break

        for k in kwargs.keys():
            if k in ["query", "user_id", "files"] and kwargs[k]:
                if k == "files":
                    self.globals[f"sys.{k}"] = await self.get_files_async(kwargs[k], layout_recognize)
                else:
                    self.globals[f"sys.{k}"] = kwargs[k]
        if not self.globals["sys.conversation_turns"]:
            self.globals["sys.conversation_turns"] = 0
        self.globals["sys.conversation_turns"] += 1
        if not resuming:
            self.path = ["begin"]
            self.retrieval.append({"chunks": [], "doc_aggs": []})
        return resuming

    def _record_answer(self) -> None:
        self.history.append(("assistant", self.get_component_obj(self.path[-1]).output()))
        self.globals["sys.history"].append(f"{self.history[-1][0]}: {self.history[-1][1]}")

    async def _run_impl(self, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        self.error = ""
        self.model_failure = None
        text_only = kwargs.get("audio_output") == "none"
        progress = self._progress
        st = time.perf_counter()
        created_at = int(time.time())
        self._loop = asyncio.get_running_loop()
        # Continuing never repeats the start of the turn.
        place = progress.restore(self) if progress is not None else None
        resuming = await self._begin_turn(kwargs) if place is None else False
        idx = 0
        if place is not None:
            self.path = [node for node in (place.last,) if node is not None] + place.pending
            idx = len(self.path) - len(place.pending)

        def decorate(event, dt):
            nonlocal created_at
            if progress is not None and event == "message":
                progress.say(dt)
            return {
                "event": event,
                # "conversation_id": "f3cc152b-24b0-4258-a1a1-7d5e9fc8a115",
                "message_id": self.message_id,
                "created_at": created_at,
                "task_id": self.task_id,
                "data": dt,
            }

        if self.is_canceled():
            msg = f"Task {self.task_id} has been canceled before starting."
            logging.info(msg)
            raise TaskCanceledException(msg)

        _logger.debug("Workflow started: nodes=%d resuming=%s attachments=%d", len(self.components), resuming, len(self.globals["sys.file_refs"]))
        if place is None:
            yield decorate("workflow_started", {"inputs": self.redact_sensitive_data(kwargs.get("inputs"))})
            self.retrieval.append({"chunks": {}, "doc_aggs": {}})

        # What the running nodes raise and the pieces of a streamed answer share one queue, so the stream keeps
        # the order in which they happened.
        run_events: asyncio.Queue[tuple[Any, Any]] = asyncio.Queue()
        self._run_events = run_events
        task_done = object()
        answer_piece = object()

        async def _arrivals_while(task: asyncio.Future[Any]) -> AsyncIterator[tuple[Any, Any]]:
            """Yield what the queue receives until ``task`` ends; the caller then takes the task's result."""
            task.add_done_callback(lambda done: run_events.put_nowait((task_done, done)))
            try:
                while True:
                    kind, payload = await run_events.get()
                    if kind is task_done:
                        if payload is task:
                            return
                        continue
                    yield kind, payload
            finally:
                if not task.done():
                    # The run is closed or cancelled while the node works: stop the node before leaving, as
                    # awaiting it in place did.
                    task.cancel()
                    with CancelScope(shield=True):
                        await asyncio.wait({task})

        dag_batches = None if resuming or progress is not None else self._prepare_next_tasks_dag()
        if dag_batches is None:
            self._active_nodes = set(self.components)
        routes = MultiBranch(self) if dag_batches is None else None
        completed = place.completed if place is not None else routes.completed_before_pause(self.path) if routes and resuming else set()
        self._completed_in_route = completed if routes else None
        open_loops: dict[str, None] = dict.fromkeys(routes.open_loops(self.path[idx:])) if routes and (resuming or place is not None) else {}

        def _check_batch_cancellation() -> None:
            if self.is_canceled():
                msg = f"Task {self.task_id} has been canceled during batch execution."
                logging.info(msg)
                raise TaskCanceledException(msg)

        async def _run_batch(f: int, t: int, prepared: dict[str, dict[str, Any]]) -> None:
            _check_batch_cancellation()
            loop = asyncio.get_running_loop()
            calls: list[Callable[[], Any]] = []
            assignments: list[tuple[VariableAssigner, list[_VariableWrites]]] = []

            max_concurrency = getattr(self._thread_pool, "_max_workers", 5)
            sem = asyncio.Semaphore(max_concurrency)

            async def _invoke_one(cpn_obj, sync_fn, call_kwargs, use_async: bool, writes: list[_VariableWrites]):
                async with sem:
                    if use_async:
                        await cpn_obj.invoke_async(**(call_kwargs or {}))
                    else:
                        await loop.run_in_executor(self._thread_pool, copy_context().run, partial(sync_fn, **(call_kwargs or {})))
                if progress is not None:
                    await progress.keep(self, cpn_obj._id, writes)

            for i in range(f, t):
                cpn = self.get_component_obj(self.path[i])
                call_kwargs = prepared[cpn._id]
                if cpn.component_name.lower() in ["begin", "userfillup"]:
                    inputs = kwargs.get("inputs", {})
                    if progress is not None and progress.answers is not None:
                        # Every form has its own answer, even with equal field names.
                        inputs = progress.answers.get(cpn._id, {})
                    call_kwargs = {"inputs": inputs}

                pending: list[_VariableWrites] = []
                if isinstance(cpn, VariableAssigner):
                    # Submit in path order even when the workers finish out of order.
                    assignments.append((cpn, pending))
                    call_kwargs = {**(call_kwargs or {}), "_assignment_batch": pending}
                if progress is not None and progress.reuse(self, cpn._id, pending):
                    continue
                fn_invoke_async = getattr(cpn, "_invoke_async", None)
                use_async = (fn_invoke_async and asyncio.iscoroutinefunction(fn_invoke_async)) or asyncio.iscoroutinefunction(getattr(cpn, "_invoke", None))
                _logger.debug("Invoking component: step=%d type=%s inputs=%d async=%s", i, cpn.component_name, len(call_kwargs or {}), use_async)
                calls.append(partial(_invoke_one, cpn, cpn.invoke, call_kwargs, use_async, pending))

            # Start nothing before every saved result of this batch has been read.
            tasks = [asyncio.create_task(call()) for call in calls]
            if tasks:
                # A refused write must not leave a sibling still saving its own.
                outcomes = await asyncio.gather(*tasks, return_exceptions=progress is not None)
                raise_failure(outcomes)
            if assignments:
                _check_batch_cancellation()
                publish_assignments(self, [writes for node, ready in assignments if not node.error() for writes in ready])

        def _require_completed(owner: str) -> None:
            if owner not in completed:
                raise ValueError("Workflow input dependency has not completed")

        def _node_inputs(cpn_obj: ComponentBase, *, finished: bool = False) -> dict[str, Any]:
            # Resolve prompt references before invocation, without exporting the
            # canvas state, webhook payload, credentials or uploaded files.
            elements = cpn_obj.get_input_elements()
            # An explicit reference is not an execution edge. A saved draft
            # value or a sibling scheduled in this batch is not a ready input.
            if not finished and cpn_obj._id != "begin":
                for item in elements.values():
                    if isinstance(item, dict) and item.get("_cpn_id"):
                        _require_completed(item["_cpn_id"])
            values = {key: item.get("value") for key, item in elements.items() if isinstance(item, dict)}
            if finished:
                values.update(cpn_obj.get_input_values())
            values = {
                key: None if isinstance(value, partial) else value
                for key, value in values.items()
                if not key.lower().startswith(("env.", "_"))
                and key.lower() not in {"state", "webhook_payload", "files", "sys.files", "sys.file_refs", "sys.user_id"}
                and not key.lower().endswith("@download")
                and not any(part in key.lower() for part in ("password", "secret", "token", "api_key", "auth", "cookie"))
            }
            return self.redact_sensitive_data(values)

        async def _node_started(node: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
            # Prompt assembly can make synchronous model metadata queries.
            thoughts = await asyncio.to_thread(self.get_component_thoughts, node)
            return decorate(
                "node_started",
                {
                    "inputs": inputs if inputs is not None else _node_inputs(self.get_component_obj(node)),
                    "created_at": int(time.time()),
                    "component_id": node,
                    "component_name": self.get_component_name(node),
                    "component_type": self.get_component_type(node),
                    "thoughts": thoughts,
                },
            )

        def _validate_references(nodes: list[str]) -> None:
            # Validate references across the whole batch before resolving a
            # template, collecting thoughts or announcing even the first node.
            for node in nodes:
                for ref in self.get_component_obj(node).iter_variable_references():
                    owner, sep, _ = normalize_variable_ref(ref).partition("@")
                    if sep:
                        _require_completed(owner)

        async def _prepare_dag_inputs(nodes: list[str]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
            _validate_references(nodes)
            check_assignment_conflicts([self.get_component_obj(node) for node in nodes])
            visible = {node: _node_inputs(self.get_component_obj(node)) for node in nodes}
            calls = {node: {} if self.get_component_type(node).lower() in {"begin", "userfillup"} else self.get_component_obj(node).get_input() for node in nodes}
            return [await _node_started(node, visible[node]) for node in nodes], calls

        def _node_finished(cpn_obj: ComponentBase) -> dict[str, Any]:
            outputs = cpn_obj.output()
            started_at = cpn_obj.output("_created_time")
            if not started_at and outputs.get("_ERROR") == "Task has been canceled":
                # ToolBase can stop before invocation. Time the admitted batch
                # without writing an invocation marker into the resume snapshot.
                started_at = batch_started
            _logger.debug("Component finished: type=%s outputs=%d failed=%s", cpn_obj.component_name, len(outputs), bool(cpn_obj.error()))
            return decorate(
                "node_finished",
                {
                    "inputs": _node_inputs(cpn_obj, finished=True),
                    "outputs": self.redact_sensitive_data(outputs),
                    "component_id": cpn_obj._id,
                    "component_name": self.get_component_name(cpn_obj._id),
                    "component_type": self.get_component_type(cpn_obj._id),
                    "error": outputs.get("_ERROR"),
                    "elapsed_time": time.perf_counter() - started_at,
                    "created_at": started_at,
                },
            )

        def _fail_open_loops() -> Iterator[dict[str, Any]]:
            for parent in reversed(open_loops):
                obj = self.get_component_obj(parent)
                if not obj.error():
                    obj.set_output("_ERROR", "Loop execution stopped.")
                yield _node_finished(obj)
            open_loops.clear()

        def _finish_failed_batch(remaining: list[str]) -> Iterator[dict[str, Any]]:
            # Invocation has joined. The unvisited suffix also owns completed
            # siblings and unopened templates. Earlier steps are already final
            # except for producers whose completion awaits a reader.
            self._discard_unconsumed()
            for node in [*partials, *remaining]:
                obj = self.get_component_obj(node)
                if obj.component_name.lower() not in ("iteration", "loop"):
                    yield _node_finished(obj)
            yield from _fail_open_loops()

        # A restored step is already saved. Only the first step can hold answered forms.
        restored = place is not None
        answered = resuming or (progress is not None and progress.answers is not None)
        partials = []
        while idx < len(self.path):
            batch_started = time.perf_counter()
            waiting: list[str] = []
            try:
                if routes:
                    ready, waiting = routes.prepare_next_tasks(self.path[idx:], completed)
                    self._interruptible_route = routes.interruptible or progress is not None
                    forms = [node for node in ready if routes.kinds[node] == "userfillup"]
                    if forms:
                        other = [node for node in ready if node not in forms]
                        # Form submissions precede siblings that can refer to
                        # their answers. Never prompt for a blocked form.
                        if answered:
                            ready, waiting = forms, other + waiting
                        else:
                            _validate_references(forms)
                            another_inputs: dict[str, Any] = {}
                            tips = ""
                            for node in forms:
                                obj = self.get_component_obj(node)
                                obj.prepare_form()
                                another_inputs.update({k: v for k, v in obj.get_input_elements().items() if not self._is_input_field_satisfied(v)})
                                if obj.get_param("enable_tips"):
                                    tips = obj.output("tips")
                            if another_inputs:
                                last = self.path[idx - 1] if idx else None
                                self.path = forms + other + waiting
                                if progress is not None:
                                    await progress.pause(self, forms, completed, last)
                                yield decorate("user_inputs", {"inputs": self.redact_sensitive_data(another_inputs), "tips": tips})
                                return
                    self.path[idx:] = ready
                    for node in ready:
                        obj = self.get_component_obj(node)
                        if obj.error():
                            # A handled error belongs to its own loop round.
                            obj.set_output("_ERROR", None)
                to = len(self.path)
                starts, prepared = await _prepare_dag_inputs(self.path[idx:to])
            except ProgressError:
                raise
            except Exception:
                del self.path[idx:]
                for event in _finish_failed_batch([]):
                    yield event
                raise
            if progress is not None and not restored:
                await progress.boundary(self, self.path[idx:to] + waiting, completed, self.path[idx - 1] if idx else None)
            restored = answered = False
            for start in starts:
                yield start
            batch = asyncio.ensure_future(_run_batch(idx, to, prepared))
            async with aclosing(_arrivals_while(batch)) as arrivals:
                async for kind, payload in arrivals:
                    yield decorate(kind, payload)
            batch.result()
            if routes:
                open_loops.update(dict.fromkeys(node for node in self.path[idx:to] if routes.kinds[node] in {"iteration", "loop"}))
            batch_error = ""
            # post-processing of components invocation
            for i in range(idx, to):
                cpn = self.get_component(self.path[i])
                cpn_obj = self.get_component_obj(self.path[i])
                if cpn_obj.component_name.lower() == "message" and not cpn_obj.error():
                    tts_mdl = None
                    if cpn_obj.get_param("auto_play") and not text_only:
                        tts_mdl = await build_default_bundle_async(self._tenant_id, LLMType.TTS)
                    if isinstance(cpn_obj.output("content"), partial):
                        _m = ""
                        speech = SpeechText(tts_mdl, over=16)
                        stream = cpn_obj.output("content")()

                        def _process_stream(m: Any) -> Iterator[dict[str, Any]]:
                            nonlocal _m
                            if not m:
                                return
                            if m in ("<think>", "</think>"):
                                speech.take_in(m)
                                yield decorate("message", {"content": "", "start_to_think" if m == "<think>" else "end_to_think": True})
                                return

                            _m += m
                            yield decorate("message", {"content": m})
                            voice.read(speech.due(m))
                            for sound in voice.ready():
                                yield decorate("message", {"content": "", "audio_binary": sound})

                        async with Voice(tts_mdl) as voice:
                            if inspect.isasyncgen(stream):

                                async def _pump(pieces: AsyncIterator[Any] = stream) -> None:
                                    # One task reads the whole answer, so what the model's stream opens it also closes there.
                                    async with aclosing(pieces):
                                        async for m in pieces:
                                            run_events.put_nowait((answer_piece, m))

                                pump = asyncio.ensure_future(_pump())
                                try:
                                    async with aclosing(_arrivals_while(pump)) as arrivals:
                                        async for kind, payload in arrivals:
                                            for ev in _process_stream(payload) if kind is answer_piece else [decorate(kind, payload)]:
                                                yield ev
                                    pump.result()
                                except (asyncio.CancelledError, GeneratorExit):
                                    cpn_obj.set_output("content", None)
                                    raise
                                except Exception as error:
                                    cpn_obj.set_output("content", None)
                                    cpn_obj.set_output("_ERROR", str(error))
                                    for event in _finish_failed_batch(self.path[i:to]):
                                        yield event
                                    raise
                            else:
                                for m in stream:
                                    for ev in _process_stream(m):
                                        yield ev
                            cpn_obj.set_output("content", _m)
                            voice.read(speech.rest())
                            async for sound in voice.rest():
                                yield decorate("message", {"content": "", "audio_binary": sound})
                    else:
                        yield decorate("message", {"content": cpn_obj.output("content")})

                    message_end = self._build_message_end(cpn_obj)
                    yield decorate("message_end", message_end)

                    while partials:
                        _cpn_obj = self.get_component_obj(partials[0])
                        if isinstance(_cpn_obj.output("content"), partial):
                            break
                        yield _node_finished(_cpn_obj)
                        partials.pop(0)
                elif cpn_obj.component_name.lower() == "a2ui" and not cpn_obj.error():
                    yield decorate(
                        A2UI_EVENT,
                        {
                            "surface_id": cpn_obj.output("surface_id") or None,
                            "surface_ids": cpn_obj.output("surface_ids") or [],
                            "commands": cpn_obj.output("commands") or [],
                        },
                    )

                if cpn_obj.component_name.lower() in {"switch", "categorize"} and not cpn_obj.error():
                    # A saved Switch can still select deleted nodes. Filter
                    # before scheduling, including branches without a form.
                    targets = [node for node in cpn_obj.output("_next") if isinstance(node, str) and self.components.get(node) is not None]
                    cpn_obj.set_output("_next", targets)
                    if cpn_obj.component_name.lower() == "switch":
                        cpn_obj.set_output("next", [self.get_component_name(node) for node in targets])
                    if not targets:
                        cpn_obj.set_output("_ERROR", f"{cpn_obj.component_name} has no valid destination.")

                if cpn_obj.error():
                    ex = cpn_obj.exception_handler()
                    if "Task has been canceled" in str(cpn_obj.output("_ERROR")):
                        batch_error = str(cpn_obj.error())
                    elif ex and ex["goto"]:
                        if cpn_obj._id in open_loops:
                            del open_loops[cpn_obj._id]
                            yield _node_finished(cpn_obj)
                    elif ex and ex["default_value"]:
                        yield decorate("message", {"content": ex["default_value"]})
                        yield decorate("message_end", {})
                    elif cpn_obj.component_name.lower() in {"agent", "llm"} and any(
                        self.get_component(target) and self.get_component_type(target).lower() == "message" for target in cpn["downstream"]
                    ):
                        # HTTP stops forwarding frames as soon as self.error is set.
                        for event in _finish_failed_batch(self.path[i:to]):
                            yield event
                        self.error = "Model execution failed."
                        raise RuntimeError(self.error)
                    else:
                        batch_error = str(cpn_obj.error())
                        if cpn_obj.component_name.lower() in {"agent", "llm"}:
                            self.model_failure = str(cpn_obj.output("_ERROR"))

                if batch_error:
                    # Do not open a sibling stream after failure or cancellation.
                    for event in _finish_failed_batch(self.path[i:to]):
                        yield event
                    break
                if cpn_obj.component_name.lower() not in ("iteration", "loop"):
                    if isinstance(cpn_obj.output("content"), partial):
                        partials.append(self.path[i])
                    else:
                        yield _node_finished(cpn_obj)

            if routes and not batch_error:
                try:
                    finished, following = routes.advance(self.path[idx:to], waiting, completed)
                except Exception:
                    for event in _finish_failed_batch([]):
                        yield event
                    raise
                for parent in finished:
                    open_loops.pop(parent, None)
                    yield _node_finished(self.get_component_obj(parent))
                self.path.extend(following)
            else:
                completed.update(self.path[idx:to])
            idx = to
            if batch_error:
                self.error = batch_error
                logging.error("Workflow execution failed for task %s", self.task_id)
                break

            if dag_batches is not None:
                self.path.extend(next(dag_batches, []))
        self.path = self.path[:idx]
        if not self.error:
            if progress is not None and not restored:
                # Announce the end only when this process no longer matters.
                self._record_answer()
                await progress.boundary(self, [], completed, self.path[-1])
            yield decorate(
                "workflow_finished",
                {
                    "inputs": self.redact_sensitive_data(kwargs.get("inputs")),
                    "outputs": self.redact_sensitive_data(self.get_component_obj(self.path[-1]).output()),
                    "elapsed_time": time.perf_counter() - st,
                    "created_at": st,
                },
            )
            if progress is None:
                self._record_answer()
        elif "Task has been canceled" in self.public_error:
            yield decorate(
                "workflow_finished",
                {
                    "inputs": self.redact_sensitive_data(kwargs.get("inputs")),
                    "outputs": "Task has been canceled",
                    "elapsed_time": time.perf_counter() - st,
                    "created_at": st,
                },
            )

    @staticmethod
    def _is_input_field_satisfied(field: Any) -> bool:
        if not isinstance(field, dict):
            return field is not None
        value = field.get("value")
        if "file" in str(field.get("type", "")).lower():
            if field.get("optional") and value is None:
                return True
            return value not in (None, [], "")
        return value is not None

    def is_reff(self, exp: str) -> bool:
        exp = exp.strip("{").strip("}")
        if exp.find("@") < 0:
            return exp in self.globals
        arr = exp.split("@", 1)
        if len(arr) != 2:
            return False
        if self.get_component(arr[0]) is None:
            return False
        return True

    def get_history(self, window_size):
        convs = []
        if window_size <= 0:
            return convs
        for role, obj in self.history[window_size * -2 :]:
            if isinstance(obj, dict):
                content = obj.get("content", "")
                a2ui = obj.get("a2ui")
                if not content and isinstance(a2ui, dict) and isinstance(a2ui.get("commands"), list):
                    content = json.dumps(a2ui["commands"], ensure_ascii=False)
                if not content and isinstance(obj.get("commands"), list):
                    content = json.dumps(obj["commands"], ensure_ascii=False)
                convs.append({"role": role, "content": content})
            else:
                convs.append({"role": role, "content": str(obj)})
        return convs

    def add_user_input(self, question: Any) -> None:
        self.history.append(("user", question))
        rendered = json.dumps(question, ensure_ascii=False) if isinstance(question, dict) else question
        self.globals["sys.history"].append(f"user: {rendered}")

    def get_prologue(self):
        return self.components["begin"]["obj"]._param.prologue

    def get_mode(self):
        return self.components["begin"]["obj"]._param.mode

    def get_sys_query(self):
        return self.globals.get("sys.query", "")

    def set_global_param(self, **kwargs):
        self.globals.update(kwargs)

    def get_preset_param(self):
        return self.components["begin"]["obj"]._param.inputs

    def get_component_input_elements(self, cpnnm):
        return self.components[cpnnm]["obj"].get_input_elements()

    async def get_files_async(self, files: list[dict] | None, layout_recognize: str | None = None) -> list[str]:
        if not files:
            return []

        files = await FileService.resolve_runtime_uploads(self.artifact_owner_id, [file["id"] for file in files])

        def image_to_base64(file: dict[str, Any]) -> str:
            return "data:{};base64,{}".format(file["mime_type"], base64.b64encode(FileService.get_blob(self.artifact_owner_id, file["id"])).decode("utf-8"))

        def parse_file(file: dict[str, Any]) -> str:
            blob = FileService.get_blob(self.artifact_owner_id, file["id"])
            return FileService.parse(file["name"], blob, True, self.artifact_owner_id, layout_recognize)

        loop = asyncio.get_running_loop()
        tasks = []
        for file in files:
            if file["mime_type"].find("image") >= 0:
                tasks.append(loop.run_in_executor(self._thread_pool, copy_context().run, image_to_base64, file))
                continue
            tasks.append(loop.run_in_executor(self._thread_pool, copy_context().run, parse_file, file))
        return await asyncio.gather(*tasks)

    def get_files(self, files: list[dict] | None, layout_recognize: str | None = None) -> list[str]:
        """
        Synchronous wrapper for get_files_async, used by sync component invoke paths.
        """
        loop = getattr(self, "_loop", None)
        if loop and loop.is_running():
            return asyncio.run_coroutine_threadsafe(self.get_files_async(files, layout_recognize), loop).result()

        return asyncio.run(self.get_files_async(files, layout_recognize))

    def tool_use_callback(self, agent_id: str, func_name: str, params: dict, result: Any, elapsed_time=None):
        if self._progress is not None:
            # The host keeps every call, and a slow cache must not hold up the executor.
            return
        agent_ids = agent_id.split("-->")
        agent_name = self.get_component_name(agent_ids[0])
        path = agent_name if len(agent_ids) < 2 else agent_name + "-->" + "-->".join(agent_ids[1:])
        try:
            bin = REDIS_CONN.get(f"{self.task_id}-{self.message_id}-logs")
            if bin:
                obj = json.loads(bin.encode("utf-8"))
                if obj[-1]["component_id"] == agent_ids[0]:
                    obj[-1]["trace"].append({"path": path, "tool_name": func_name, "arguments": params, "result": result, "elapsed_time": elapsed_time})
                else:
                    obj.append({"component_id": agent_ids[0], "trace": [{"path": path, "tool_name": func_name, "arguments": params, "result": result, "elapsed_time": elapsed_time}]})
            else:
                obj = [{"component_id": agent_ids[0], "trace": [{"path": path, "tool_name": func_name, "arguments": params, "result": result, "elapsed_time": elapsed_time}]}]
            if REDIS_CONN.set_obj(f"{self.task_id}-{self.message_id}-logs", obj, 60 * 10) and self._id:
                # Only the server can bind this canvas/message pair to an execution task.
                REDIS_CONN.set_obj(f"agent-log-task:{self._id}:{self.message_id}", self.task_id, 60 * 10)
        except Exception as e:
            logging.error("Canvas runtime operation failed kind=%s", type(e).__name__)

    def add_reference(self, chunks: list[dict[str, Any]], doc_infos: list[dict[str, Any]]) -> None:
        if not self.retrieval:
            self.retrieval = [{"chunks": {}, "doc_aggs": {}}]

        r = self.retrieval[-1]
        for ck in chunks_format({"chunks": chunks}):
            cid = hash_str2int(ck["id"], 500)
            if cid not in r["chunks"] and str(cid) not in r["chunks"]:
                r["chunks"][cid] = ck

        for doc in doc_infos:
            if doc["doc_name"] not in r["doc_aggs"]:
                r["doc_aggs"][doc["doc_name"]] = doc
        if r["chunks"] or r["doc_aggs"]:
            r["total"] = len(r["chunks"])

    def get_reference(self):
        if not self.retrieval:
            return {"chunks": {}, "doc_aggs": {}}
        return self.retrieval[-1]

    def _has_reference(self) -> bool:
        ref = self.get_reference()
        if not isinstance(ref, dict):
            return False
        return bool(ref.get("chunks") or ref.get("doc_aggs"))

    def _build_message_end(self, cpn_obj: ComponentBase) -> dict[str, Any]:
        message_end = {}
        if cpn_obj.get_param("status"):
            message_end["status"] = cpn_obj.get_param("status")
        if isinstance(cpn_obj.output("attachment"), dict):
            message_end["attachment"] = cpn_obj.output("attachment")
        if downloads := message_downloads(cpn_obj.output("downloads")):
            message_end["downloads"] = downloads
        if self._has_reference():
            message_end["reference"] = self.get_reference()
        if cpn_obj.get_param("auto_play"):
            # For a client that asked for text only and reads the answer aloud itself.
            message_end["auto_play"] = True
        return message_end

    def add_memory(self, user: str, assist: str, summ: str):
        self.memory.append((user, assist, summ))

    def get_memory(self) -> list[tuple]:
        return self.memory

    def get_component_thoughts(self, cpn_id) -> str:
        return self.components.get(cpn_id)["obj"].thoughts()
