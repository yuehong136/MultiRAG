"""Opt-in, server-side Canvas recording. Replay never constructs a Canvas or invokes tools."""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Literal, Self
from uuid import UUID, uuid4

from redis.asyncio import Redis

from agent.persondata_input import redact_persondata_inputs
from common.exceptions import TaskCanceledException

_logger = logging.getLogger(__name__)
Outcome = Literal["completed", "interrupted", "failed", "cancelled"]
_PRIVATE_FIELDS = {
    "input",
    "inputs",
    "args",
    "arguments",
    "files",
    "attachments",
    "webhook_payload",
    "state",
    "audio_binary",
    "error",
    "exception",
    "prompt",
    "sys_prompt",
    "system_prompt",
    "system",
    "messages",
    "history",
    "query",
    "skills",
    "methods",
    "reasoning",
    "reasoning_content",
    "thinking",
    "thoughts",
    "tool_calls",
    "tool_result",
    "tool_results",
}
_METADATA = ("component_id", "component_type", "call_id", "tool_type", "status", "duration_ms", "elapsed_time")


def _encode(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False, sort_keys=True)


def _safe_output(data: dict[str, Any]) -> dict[str, Any]:
    """Apply the Canvas private-field boundary even to trusted projections."""

    def clean(value: Any) -> Any:
        if isinstance(value, (tuple, list)):
            return [clean(item) for item in value]
        if not isinstance(value, dict):
            return value
        return {
            key: clean(item)
            for key, item in value.items()
            if not key.lower().startswith(("env.", "sys.", "_"))
            and key.lower().replace("-", "_") not in _PRIVATE_FIELDS
            and not key.lower().endswith("@download")
            and not any(marker in key.lower().replace("-", "_") for marker in ("password", "secret", "token", "api_key", "apikey", "auth", "cookie"))
        }

    return clean(redact_persondata_inputs(data))


def _scope(tenant_id: str, owner_id: str) -> str:
    if not tenant_id or not owner_id:
        raise ValueError("Recording requires an authenticated tenant and owner")
    return sha256(_encode([tenant_id, owner_id]).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class CanvasTrace:
    """Immutable recorded frames. Clock n is the one-based position in this turn."""

    trace_id: UUID
    outcome: Outcome
    _scope_id: str = field(repr=False)
    _frames: tuple[str, ...] = field(repr=False)
    parent: UUID | None = None

    def replay(self, *, after: int = 0, until: int | None = None, event: str | None = None, node: str | None = None) -> list[dict[str, Any]]:
        """Resume after a saved clock. Each returned frame owns its payload."""
        if after < 0 or (until is not None and until < after):
            raise ValueError("Invalid clock range")
        rows = []
        for clock, raw in enumerate(self._frames[after:until], after + 1):
            frame = json.loads(raw)
            if (event is None or frame["event"] == event) and (node is None or frame["data"].get("component_id") == node):
                rows.append({"clock": clock, **frame})
        return rows

    def fork(self, replacements: dict[int, dict[str, Any]]) -> Self:
        """Substitute captured outputs by clock. This performs no live execution."""
        frames = list(self._frames)
        for clock, data in replacements.items():
            if not 1 <= clock <= len(frames):
                raise ValueError("Unknown fork point")
            frame = json.loads(frames[clock - 1])
            if frame["event"] not in ("message", "node_finished", "tool_result"):
                raise ValueError("Only output events can be substituted")
            frame["data"]["output"] = _safe_output(data)
            frames[clock - 1] = _encode(frame)
        return type(self)(uuid4(), self.outcome, self._scope_id, tuple(frames), self.trace_id)

    def diff(self, other: Self) -> list[int]:
        """Return changed, missing and additional clocks."""
        if self._scope_id != other._scope_id:
            raise PermissionError("Trace scope mismatch")
        return [i + 1 for i in range(max(len(self._frames), len(other._frames))) if self._frames[i : i + 1] != other._frames[i : i + 1]]

    def metrics(self) -> dict[str, Any]:
        rows = self.replay()
        counts = Counter(row["event"] for row in rows)
        finished: dict[str, Any] = next((row["data"] for row in rows if row["event"] == "workflow_finished"), {})
        return {
            "outcome": self.outcome,
            "events": dict(counts),
            "usage": finished.get("usage", {}),
            "elapsed_time": finished.get("elapsed_time"),
            "tool_failures": sum(row["event"] == "tool_result" and row["data"].get("status") == "failed" for row in rows),
        }

    def _key(self) -> str:
        return f"canvas:trace:{self._scope_id}:{self.trace_id.hex}"

    async def save(self, redis: Redis, *, ttl: int = 3600) -> None:
        """Publish one complete immutable turn with bounded retention."""
        payload = _encode({"trace": self.trace_id.hex, "scope": self._scope_id, "outcome": self.outcome, "parent": self.parent.hex if self.parent else None, "frames": self._frames})
        if not await redis.set(self._key(), payload, nx=True, ex=ttl):
            raise FileExistsError("Trace already exists")

    @classmethod
    async def load(cls, redis: Redis, trace_id: UUID, *, tenant_id: str, owner_id: str) -> Self:
        scope = _scope(tenant_id, owner_id)
        raw = await redis.get(f"canvas:trace:{scope}:{trace_id.hex}")
        if raw is None:
            raise LookupError("Trace unavailable")
        payload = json.loads(raw)
        if payload["scope"] != scope or payload["trace"] != trace_id.hex:
            raise LookupError("Trace unavailable")
        return cls(trace_id, payload["outcome"], scope, tuple(payload["frames"]), UUID(payload["parent"]) if payload["parent"] else None)


class CanvasRecorder:
    """Bind a trusted observer to one owner. Never accept a recorder from request kwargs.

    Only structural metadata is kept by default. An optional trusted projection
    can explicitly select safe fields from output events. It must not retain
    personal data, credentials, or private tool results.
    """

    def __init__(self, *, tenant_id: str, owner_id: str, project: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None) -> None:
        self._scope_id = _scope(tenant_id, owner_id)
        self._project = project
        self.trace: CanvasTrace | None = None
        self.error: Exception | None = None
        self._active = False

    @asynccontextmanager
    async def turn(self, tenant_id: str | None, owner_id: str | None) -> AsyncIterator[Callable[[dict[str, Any]], None]]:
        if not tenant_id or not owner_id or self._scope_id != _scope(tenant_id, owner_id):
            raise PermissionError("Recorder scope mismatch")
        if self._active:
            raise RuntimeError("Recorder already in use")
        self._active = True
        self.trace = self.error = None
        frames: list[str] = []
        outcome: Outcome = "failed"

        def record(event: dict[str, Any]) -> None:
            nonlocal outcome
            if self.error is not None:
                return
            try:
                kind, data = event["event"], event["data"]
                kept = {key: data[key] for key in _METADATA if isinstance(data.get(key), (str, float, int))}
                if data.get("error"):
                    kept["failed"] = True
                if kind == "workflow_finished":
                    outcome = "cancelled" if data.get("outputs") == "Task has been canceled" else "completed"
                    counts = data["usage"]
                    kept["usage"] = {key: counts[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens", "calls") if isinstance(counts.get(key), int)}
                elif kind == "user_inputs":
                    outcome = "interrupted"
                if self._project is not None and kind in ("message", "node_finished", "tool_result"):
                    kept["output"] = _safe_output(self._project(kind, _safe_output(data)))
                frames.append(_encode({"event": kind, "data": kept}))
            except Exception as exc:
                # Do not cause the caller to retry completed side effects. A
                # partial recording is never made available for replay.
                self.error = TypeError("Invalid Canvas projection") if isinstance(exc, TypeError) else RuntimeError("Canvas recording failed")
                _logger.warning("Canvas recording stopped (%s)", type(exc).__name__)

        try:
            yield record
        except (asyncio.CancelledError, GeneratorExit, TaskCanceledException):
            if outcome not in ("completed", "interrupted"):
                outcome = "cancelled"
            raise
        except BaseException:
            outcome = "failed"
            raise
        finally:
            if self.error is None:
                self.trace = CanvasTrace(uuid4(), outcome, self._scope_id, tuple(frames))
            self._active = False
