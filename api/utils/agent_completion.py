"""JSON-safe event aggregation shared by native Agent execution surfaces."""

from __future__ import annotations

import copy
import json
from typing import Any


def canvas_json_default(value: Any) -> None:
    """Deferred streaming handles are not public output; reject other opaque objects."""
    if callable(value):
        return None
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def message_downloads(items: Any) -> list[dict[str, Any]]:
    """Project generated files to references. Inline bodies stay in the component."""
    if not isinstance(items, list):
        return []
    keys = ("doc_id", "filename", "mime_type", "size", "preview_url")
    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        if isinstance(item, dict) and isinstance(doc_id := item.get("doc_id"), str) and doc_id and doc_id not in by_id:
            by_id[doc_id] = {key: item[key] for key in keys if isinstance(item.get(key), (str, int))}
    return list(by_id.values())


def normalize_agent_event(event: Any) -> dict[str, Any]:
    if not isinstance(event, dict):
        raise ValueError("Invalid agent completion event.")
    try:
        normalized = json.loads(json.dumps(event, ensure_ascii=False, default=canvas_json_default, allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        # A diagnostic snapshot must not break the answer stream. Never turn
        # malformed answers, errors or workflow results into successful events.
        node = event.get("data")
        if event.get("event") not in ("node_started", "node_finished") or not isinstance(node, dict):
            raise
        if any(event.get(key) not in (0, None) for key in ("code", "retcode")):
            raise
        identity = {field: node.get(field) for field in ("component_id", "component_name", "component_type")}
        # Executable definitions without a layout have an empty display name.
        if not all(isinstance(value, str) for value in identity.values()) or not identity["component_id"] or not identity["component_type"]:
            raise
        frame = {key: event[key] for key in ("event", "message_id", "task_id", "session_id", "run_id", "created_at") if key in event}
        return json.loads(json.dumps({**frame, "data": identity}, ensure_ascii=False, allow_nan=False))
    if not isinstance(normalized.get("data", {}), dict):
        raise ValueError("Invalid agent completion event data.")
    data = normalized.setdefault("data", {})
    if normalized.get("event") == "message_end" and "downloads" in data:
        data["downloads"] = message_downloads(data["downloads"])
    if normalized.get("event") in {"node_finished", "workflow_finished"} and isinstance(outputs := data.get("outputs"), dict):
        if "downloads" in outputs:
            outputs["downloads"] = message_downloads(outputs["downloads"])
        # The generator's JSON string is a local value for downstream nodes.
        # Expose its reference in run events without forwarding inline file data.
        if isinstance(raw := outputs.get("download"), str) and outputs.get("doc_id") and outputs.get("filename"):
            try:
                descriptor = json.loads(raw)
            except ValueError:
                descriptor = None
            if isinstance(descriptor, dict) and descriptor.get("doc_id") == outputs["doc_id"] and "base64" in descriptor:
                descriptor.pop("base64")
                outputs["download"] = json.dumps(descriptor, ensure_ascii=False)
    return normalized


# A tool's arguments are the model's own words about the request, and its error is the provider's wording:
# both are for whoever builds the Agent. A viewer of a published Agent learns which tool ran, its state, how
# long it took and the files it made, as upstream RAGFlow's chat stream passes "tool identity and outcome".
TOOL_EVENTS = frozenset({"tool_call", "tool_result"})
_BUILDER_ONLY_TOOL_FIELDS = ("args", "args_truncated", "error")
# How a node is set up is its builder's to correct: a viewer of a published Agent is not sent these at all.
BUILDER_ONLY_EVENTS = frozenset({"node_warning"})


def public_agent_event(event: dict[str, Any]) -> dict[str, Any]:
    """Drop from a run event what only the Agent's builder should read."""
    data = event.get("data")
    if not isinstance(data, dict):
        return event
    if event.get("event") in TOOL_EVENTS:
        for field in _BUILDER_ONLY_TOOL_FIELDS:
            data.pop(field, None)
    elif event.get("event") == "workflow_finished":
        data.pop("inputs", None)
        data.pop("outputs", None)
    elif event.get("event") in {"node_started", "node_finished"}:
        # A model step's thoughts quote the prompt it starts from.
        data.pop("thoughts", None)
        data.pop("inputs", None)
    return event


# A published bot shares a canvas event envelope, but never exposes the
# builder's debug trace. Unknown events must be reviewed before publication.
_BOT_NODE_FIELDS = ("component_id", "component_name", "component_type", "created_at", "elapsed_time", "status")
_BOT_TOOL_FIELDS = ("call_id", "component_id", "tool", "tool_type", "status", "duration_ms", "error_code", "expected_output", "files")
_BOT_EVENT_FIELDS = {
    "workflow_started": ("created_at",),
    "workflow_finished": ("created_at", "elapsed_time", "usage", "reference"),
    "node_started": _BOT_NODE_FIELDS,
    "node_finished": _BOT_NODE_FIELDS,
    "tool_call": _BOT_TOOL_FIELDS,
    "tool_result": _BOT_TOOL_FIELDS,
    "message": ("content", "start_to_think", "end_to_think", "audio_binary", "reference"),
    "message_end": ("component_id", "status", "attachment", "downloads", "reference", "auto_play"),
    "user_inputs": ("component_id", "inputs", "tips", "reference"),
    "a2ui_command": ("commands", "surface_id", "surface_ids"),
}


def public_agentbot_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Project the same public progress for streams and optional JSON traces."""
    kind = event.get("event")
    fields = _BOT_EVENT_FIELDS.get(kind) if isinstance(kind, str) else None
    if fields is None:
        return None
    data = event.get("data", {})
    if not isinstance(data, dict):
        raise ValueError("Invalid agent event data.")
    payload = {key: data[key] for key in fields if key in data}
    if kind == "node_finished" and "outputs" in data:
        outputs = data["outputs"]
        if not isinstance(outputs, dict):
            raise ValueError("Invalid agent node outputs.")
        if "structured" in outputs:
            payload["outputs"] = {"structured": outputs["structured"]}
    if kind == "workflow_finished" and isinstance(usage := payload.get("usage"), dict):
        payload["usage"] = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens", "calls") if type(usage.get(key)) is int}
    public = {key: event[key] for key in ("event", "message_id", "task_id", "session_id", "run_id", "created_at") if key in event}
    public["data"] = payload
    return normalize_agent_event(public)


def parse_agent_completion_chunk(chunk: Any) -> list[dict[str, Any]]:
    """Decode complete SSE chunks, including batched frames and multiline data.

    Keep failure envelopes intact so callers can read their error before
    normalizing successful event data. Malformed frames must fail the run.
    """
    if isinstance(chunk, dict):
        return [chunk]
    if not isinstance(chunk, str):
        raise ValueError("Invalid agent completion chunk.")
    events: list[dict[str, Any]] = []
    data_lines: list[str] = []
    for line in [*chunk.splitlines(), ""]:
        if not line:
            payload = "\n".join(data_lines).strip()
            data_lines = []
            if not payload or payload == "[DONE]":
                continue
            event = json.loads(payload)
            if not isinstance(event, dict):
                raise ValueError("Invalid agent completion event.")
            events.append(event)
        elif not line.startswith(":"):
            field, _, value = line.partition(":")
            if field == "data":
                data_lines.append(value.removeprefix(" "))
            elif field not in {"event", "id", "retry"}:
                raise ValueError("Invalid agent completion SSE field.")
    return events


class AgentCompletionAccumulator:
    def __init__(self, *, return_trace: bool = False) -> None:
        self.return_trace = return_trace
        self.content = ""
        self.reference: dict[str, Any] = {}
        self.structured: dict[str, Any] = {}
        self.downloads: dict[str, dict[str, Any]] = {}
        self.attachment: dict[str, Any] = {}
        self.trace: list[dict[str, Any]] = []
        self.final: dict[str, Any] = {}
        self.terminal: dict[str, Any] = {}
        self.usage: dict[str, int] | None = None
        self.has_output = False

    def add(self, event: dict[str, Any]) -> None:
        data = event.get("data", {})
        kind = event.get("event")
        if kind == "message":
            content = data.get("content", "")
            if not isinstance(content, str):
                raise ValueError("Invalid agent message content.")
            self.content += content
            self.has_output |= bool(content)
        if reference := data.get("reference"):
            if not isinstance(reference, dict):
                raise ValueError("Invalid agent reference.")
            self.reference.update(copy.deepcopy(reference))
            self.has_output |= any(reference.values())
        if kind == "node_finished":
            outputs = data.get("outputs", {})
            if not isinstance(outputs, dict):
                raise ValueError("Invalid agent node outputs.")
            component_id = data.get("component_id")
            if component_id is not None and "structured" in outputs:
                self.structured[str(component_id)] = copy.deepcopy(outputs["structured"])
                self.has_output |= outputs["structured"] not in (None, "", [], {})
            if self.return_trace:
                self.trace.append({"component_id": component_id, "trace": [copy.deepcopy(data)]})
        if kind in {"message_end", "workflow_finished", "user_inputs"}:
            # Session delivery flushes earlier message ends after committing
            # the pause. Keep the form as the JSON response's terminal event.
            if kind != "message_end" or self.terminal.get("event") != "user_inputs":
                self.terminal = copy.deepcopy(event)
            if kind == "workflow_finished" and isinstance(usage := data.get("usage"), dict):
                self.usage = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens", "calls") if type(usage.get(key)) is int}
            if kind == "workflow_finished" and isinstance(outputs := data.get("outputs"), dict):
                self.has_output |= any(not key.startswith("_") and value not in (None, "", [], {}) for key, value in outputs.items())
            if kind == "user_inputs":
                self.has_output |= bool(data.get("inputs") or data.get("tips"))
            if kind == "message_end":
                for item in message_downloads(data.get("downloads")):
                    self.downloads[item["doc_id"]] = item
                if isinstance(attachment := data.get("attachment"), dict):
                    self.attachment = copy.deepcopy(attachment)
            self.has_output |= bool(self.downloads or data.get("attachment"))
        if kind == "a2ui_command":
            self.has_output |= bool(data.get("commands"))
        self.final = copy.deepcopy(event)

    def finish(self, *, require_terminal: bool = False, require_output: bool = True) -> dict[str, Any]:
        if not self.final:
            raise ValueError("Agent completion returned no events.")
        if require_terminal and not self.terminal:
            raise ValueError("Agent completion ended without a terminal event.")
        if require_output and not self.has_output:
            raise ValueError("Agent completion returned no output.")
        answer = copy.deepcopy(self.terminal or self.final)
        data = answer.setdefault("data", {})
        data.update(content=self.content, reference=copy.deepcopy(self.reference))
        if self.downloads:
            data["downloads"] = list(self.downloads.values())
        if self.attachment:
            data["attachment"] = copy.deepcopy(self.attachment)
        if self.usage is not None:
            data["usage"] = self.usage.copy()
        if self.structured:
            data["structured"] = copy.deepcopy(self.structured)
        if self.return_trace:
            data["trace"] = copy.deepcopy(self.trace)
        return answer
