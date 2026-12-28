"""Trusted, expiring ownership of one execution attempt, shared with Go."""

import hashlib
import json
import logging
import re
from typing import Literal, NotRequired, TypedDict, cast

from redis import Redis

from common.exceptions import TaskCanceledException
from core.utils.redis_conn import REDIS_CONN

TASK_RUNTIME_TTL = 24 * 60 * 60
TASK_CANCEL_MARKER = "[cancel_requested]"
TASK_RUNTIME_PREFIX = "task-runtime:v1:"
_AGENT_SESSION_PREFIX = "agent-runtime-session:v1:"
RuntimeFinish = Literal["unbound", "finished", "cancel_requested"]


def checkpoint_key(task_id: str) -> str:
    return f"dataflow:{task_id}:checkpoint"


def discard_checkpoints(task_ids: list[str]) -> None:
    for task_id in task_ids:
        if not REDIS_CONN.delete(checkpoint_key(task_id)):
            logging.warning("Dataflow checkpoint cleanup pending expiry.")


class TaskBinding(TypedDict):
    version: int
    principal_id: str
    tenant_id: str
    resource_id: str
    kind: str
    state: str
    session_key: NotRequired[str]


# A public Agent session is stable across turns. Bind it before the first
# event, while the unique execution ID continues to own logs and cancel flags.
REGISTER_AGENT_SCRIPT = """
if redis.call('EXISTS', KEYS[1], KEYS[2]) ~= 0 then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""


# Compare the entire server-written binding. A concurrent finish or expiry must
# win over a stale request; keys and ownership never come from a request body.
CANCEL_RUNTIME_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
local binding = cjson.decode(ARGV[1])
if binding.state ~= 'active' then return 0 end
if binding.session_key and redis.call('GET', binding.session_key) ~= ARGV[4] then return 0 end
binding.state = 'cancel_requested'
binding.cancel_token = ARGV[2]
redis.call('SET', KEYS[1], cjson.encode(binding), 'EX', ARGV[3])
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
return 1
"""

RESTORE_RUNTIME_SCRIPT = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local binding = cjson.decode(raw)
if binding.cancel_token ~= ARGV[2] then return 0 end
if redis.call('GET', KEYS[2]) ~= ARGV[2] then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
redis.call('DEL', KEYS[2])
return 1
"""

FINISH_RUNTIME_SCRIPT = """
local raw = redis.call('GET', KEYS[1])
if not raw then return 0 end
local binding = cjson.decode(raw)
if binding.version ~= 1 then return redis.error_reply('Invalid task runtime binding') end
if binding.session_key and redis.call('GET', binding.session_key) == ARGV[2] then
    redis.call('DEL', binding.session_key)
end
if binding.state == 'cancel_requested' then return 2 end
if binding.state == 'finished' then return 1 end
if binding.state ~= 'active' then return redis.error_reply('Invalid task runtime state') end
if binding.state == 'active' then
    binding.state = 'finished'
    redis.call('SET', KEYS[1], cjson.encode(binding), 'EX', ARGV[1])
end
return 1
"""

DELETE_CANCEL_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('DEL', KEYS[1])
return 1
"""


def runtime_redis() -> Redis:
    client = REDIS_CONN.REDIS
    if client is None:
        raise ConnectionError("Task runtime Redis is unavailable.")
    return cast(Redis, client)


def binding_key(task_id: str) -> str:
    return TASK_RUNTIME_PREFIX + task_id


def read_binding(task_id: str) -> tuple[str, TaskBinding] | None:
    raw = runtime_redis().get(binding_key(task_id))
    if raw is None:
        return None
    raw = raw.decode() if isinstance(raw, bytes) else str(raw)
    binding = json.loads(raw)
    if (
        not isinstance(binding, dict)
        or type(binding.get("version")) is not int
        or binding["version"] != 1
        or binding.get("kind") not in {"agent", "dataflow"}
        or binding.get("state") not in {"active", "cancel_requested", "finished"}
        or any(not isinstance(binding.get(key), str) or not binding[key] for key in ("principal_id", "tenant_id", "resource_id"))
    ):
        raise ValueError("Invalid task runtime binding.")
    return raw, cast(TaskBinding, binding)


def agent_session_key(session_id: str) -> str:
    return _AGENT_SESSION_PREFIX + hashlib.sha256(session_id.encode()).hexdigest()


def read_session_runtime(session_id: str) -> tuple[str, tuple[str, TaskBinding]] | None:
    key = agent_session_key(session_id)
    value = runtime_redis().get(key)
    if value is None:
        return None
    task_id = value.decode() if isinstance(value, bytes) else str(value)
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise ValueError("Invalid Agent execution reference.")
    current = read_binding(task_id)
    if current is None:
        return None
    if current[1]["kind"] != "agent" or current[1].get("session_key") != key:
        raise ValueError("Invalid Agent session binding.")
    return task_id, current


def register_runtime(task_id: str, principal_id: str, tenant_id: str, resource_id: str, kind: Literal["agent", "dataflow"], *, session_id: str | None = None) -> None:
    binding: TaskBinding = {"version": 1, "principal_id": principal_id, "tenant_id": tenant_id, "resource_id": resource_id, "kind": kind, "state": "active"}
    if session_id is not None:
        if kind != "agent" or not session_id or not re.fullmatch(r"[a-f0-9]{32}", task_id):
            raise ValueError("Invalid Agent session or execution ID.")
        binding["session_key"] = agent_session_key(session_id)
        if not runtime_redis().eval(REGISTER_AGENT_SCRIPT, 2, binding_key(task_id), binding["session_key"], json.dumps(binding), task_id, TASK_RUNTIME_TTL):
            raise RuntimeError("Agent session already has an active turn.")
        return
    if not runtime_redis().set(binding_key(task_id), json.dumps(binding), ex=TASK_RUNTIME_TTL, nx=True):
        raise RuntimeError("Failed to register task runtime ownership.")


def _release_failed_session(task_id: str) -> None:
    # Preserve the failed attempt and cancellation marker. A lost finish
    # response may race with a new turn, so only release our own claim.
    try:
        current = read_binding(task_id)
        if current is None or current[1]["kind"] != "agent":
            return
        key = current[1].get("session_key")
        if key and re.fullmatch(_AGENT_SESSION_PREFIX + r"[a-f0-9]{64}", key):
            runtime_redis().eval(DELETE_CANCEL_SCRIPT, 1, key, task_id)
    except Exception:
        logging.warning("Failed to release the Agent session claim after a completion error.")


def finish_runtime(task_id: str) -> RuntimeFinish:
    """Atomically resolve finish against cancel, without reviving a cancelled run.

    Ordinary background tasks have no runtime binding and return unbound.
    Agent success must require finished before persisting or emitting success.
    """
    outcomes: dict[int, RuntimeFinish] = {0: "unbound", 1: "finished", 2: "cancel_requested"}
    try:
        result = runtime_redis().eval(FINISH_RUNTIME_SCRIPT, 1, binding_key(task_id), TASK_RUNTIME_TTL, task_id)
        if type(result) is not int or result not in outcomes:
            raise ConnectionError("Failed to resolve task runtime completion.")
    except Exception:
        _release_failed_session(task_id)
        raise
    return outcomes[result]


def require_runtime_finish(task_id: str) -> None:
    outcome = finish_runtime(task_id)
    if outcome == "cancel_requested":
        raise TaskCanceledException(f"Task {task_id} has been canceled before completion.")
    if outcome == "unbound":
        raise RuntimeError("Task runtime ownership is unavailable at completion.")


def request_runtime_cancel(task_id: str, expected: str, token: str) -> bool:
    return bool(runtime_redis().eval(CANCEL_RUNTIME_SCRIPT, 2, binding_key(task_id), f"{task_id}-cancel", expected, token, TASK_RUNTIME_TTL, task_id))


def restore_runtime(task_id: str, expected: str, token: str) -> bool:
    return bool(runtime_redis().eval(RESTORE_RUNTIME_SCRIPT, 2, binding_key(task_id), f"{task_id}-cancel", expected, token, TASK_RUNTIME_TTL))
