"""Task-scoped, expiring checkpoints for linear ingestion flows."""

import hashlib
import json
import logging
from typing import Any

from core.utils.redis_conn import REDIS_CONN
from core.utils.task_runtime import TASK_RUNTIME_TTL, checkpoint_key


class FlowCheckpoint:
    """Only data crosses a worker restart. The graph always comes from SQL."""

    def __init__(self, task_id: str, scope: list[Any], required: bool) -> None:
        self.key = checkpoint_key(task_id)
        self.scope = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        self.required = required
        self._read_failed = False

    def load(self, chain: list[str]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        try:
            raw = REDIS_CONN.REDIS.get(self.key)
        except Exception as exc:
            # Never replace or clear an unknown boundary, even if Redis
            # reconnects before this delivery reaches the next node.
            self._read_failed = True
            if self.required:
                raise ConnectionError("Dataflow checkpoint store unavailable.") from exc
            logging.warning("Dataflow checkpoint unavailable, starting at source.")
            return [], {}
        if raw:
            try:
                snapshot = json.loads(raw)
                outputs = snapshot["outputs"]
                templates = snapshot["templates"]
                if (
                    snapshot["scope"] == self.scope
                    and isinstance(outputs, list)
                    and 0 < len(outputs) < len(chain)
                    and snapshot["path"] == chain[: len(outputs)]
                    and all(isinstance(out, dict) and not out.get("_ERROR") for out in outputs)
                    and isinstance(templates, dict)
                    and all(isinstance(t, dict) for t in templates.values())
                ):
                    return outputs, templates
            except (ValueError, TypeError, KeyError, RecursionError):
                logging.warning("Invalid dataflow checkpoint, restarting at source.")
            self.clear()
        return [], {}

    def save(self, path: list[str], outputs: list[dict[str, Any]], templates: dict[str, dict[str, Any]]) -> None:
        if self._read_failed:
            return
        # Binary images and non-JSON objects cannot be safely reconstructed.
        # Keep the last lossless boundary, never pickle a component or DSL.
        payload = {"scope": self.scope, "path": path, "outputs": outputs, "templates": templates}
        try:
            raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            if len(raw.encode()) <= 8 * 1024 * 1024 and json.loads(raw) == payload and REDIS_CONN.set(self.key, raw, TASK_RUNTIME_TTL):
                return
        except (TypeError, ValueError, RecursionError):
            pass
        if self.required:
            raise RuntimeError("Dataflow checkpoint could not be stored.")
        logging.warning("Dataflow checkpoint skipped, retaining previous boundary.")

    def clear(self) -> None:
        if not self._read_failed and not REDIS_CONN.delete(self.key):
            logging.warning("Dataflow checkpoint cleanup pending expiry.")
