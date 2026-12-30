import json
import logging
import random
import time
from typing import Any

from agent.dsl_migration import normalize_chunker_dsl
from api.db import CanvasCategory
from api.utils.compiler_selector import validate_compiler_selectors
from core.utils.redis_conn import REDIS_CONN, RedisDistributedLock


class CanvasReplicaService:
    """
    Manage per-user canvas runtime replicas stored in Redis.

    Lifecycle:
    - bootstrap: initialize/refresh replica from DB DSL
    - load_for_run: read replica before run
    - commit_after_run: atomically persist run result back to replica
    """

    TTL_SECS = 3 * 60 * 60
    # Old replicas may carry retired model references. A cache miss reloads
    # the canonical draft from SQL under the existing per-owner lock.
    SCHEMA_VERSION = 2
    REPLICA_KEY_PREFIX = "canvas:replica"
    LOCK_KEY_PREFIX = "canvas:replica:lock"
    LOCK_TIMEOUT_SECS = 10
    LOCK_BLOCKING_TIMEOUT_SECS = 1
    LOCK_RETRY_ATTEMPTS = 3
    LOCK_RETRY_SLEEP_SECS = 0.2

    @classmethod
    def normalize_dsl(cls, dsl: Any) -> dict[str, Any]:
        """Normalize DSL to a JSON-serializable dict. Raise ValueError on invalid input."""
        normalized = dsl
        if isinstance(normalized, str):
            try:
                normalized = json.loads(normalized)
            except Exception as e:
                raise ValueError("Invalid DSL JSON string.") from e

        if not isinstance(normalized, dict):
            raise ValueError("DSL must be a JSON object.")

        validate_compiler_selectors(normalized)
        try:
            return json.loads(json.dumps(normalize_chunker_dsl(normalized), ensure_ascii=False))
        except Exception as e:
            raise ValueError("DSL is not JSON-serializable.") from e

    @classmethod
    def _replica_key(cls, canvas_id: str, tenant_id: str, runtime_user_id: str) -> str:
        return f"{cls.REPLICA_KEY_PREFIX}:{canvas_id}:{tenant_id}:{runtime_user_id}"

    @classmethod
    def _lock_key(cls, canvas_id: str, tenant_id: str, runtime_user_id: str) -> str:
        return f"{cls.LOCK_KEY_PREFIX}:{canvas_id}:{tenant_id}:{runtime_user_id}"

    @classmethod
    def _read_payload(cls, replica_key: str) -> dict[str, Any] | None:
        """Only confirmed absence permits bootstrap; transport/corruption failures propagate."""
        client = REDIS_CONN.REDIS
        if client is None:
            raise ConnectionError("Canvas replica storage is unavailable.")
        cache_blob = client.get(replica_key)
        if cache_blob is None:
            return None
        try:
            payload = json.loads(cache_blob)
            if not isinstance(payload, dict):
                raise ValueError("Canvas replica must be an object.")
            if payload.get("schema_version") != cls.SCHEMA_VERSION:
                return None
            payload["dsl"] = cls.normalize_dsl(payload.get("dsl", {}))
            return payload
        except Exception as error:
            raise ValueError("Invalid canvas replica payload.") from error

    @classmethod
    def _write_payload(cls, replica_key: str, payload: dict[str, Any]) -> None:
        """Write payload and refresh TTL."""
        payload["updated_at"] = int(time.time())
        if not REDIS_CONN.set_obj(replica_key, payload, cls.TTL_SECS):
            raise ConnectionError("Failed to persist canvas replica.")

    @classmethod
    def _build_payload(
        cls,
        canvas_id: str,
        tenant_id: str,
        runtime_user_id: str,
        dsl,
        canvas_category=CanvasCategory.Agent,
        title="",
    ):
        return {
            "schema_version": cls.SCHEMA_VERSION,
            "canvas_id": canvas_id,
            "tenant_id": str(tenant_id),
            "runtime_user_id": str(runtime_user_id),
            "title": title or "",
            "canvas_category": canvas_category or CanvasCategory.Agent,
            "dsl": cls.normalize_dsl(dsl),
            "updated_at": int(time.time()),
        }

    @classmethod
    def create_if_absent(
        cls,
        canvas_id: str,
        tenant_id: str,
        runtime_user_id: str,
        dsl: Any,
        canvas_category: str = CanvasCategory.Agent,
        title: str = "",
    ) -> dict[str, Any]:
        """Initialize once under the same lock as explicit editor saves."""
        replica_key = cls._replica_key(canvas_id, str(tenant_id), str(runtime_user_id))
        payload = cls.load_for_run(canvas_id, tenant_id, runtime_user_id)
        if payload:
            return payload
        lock = cls._acquire_lock_with_retry(cls._lock_key(canvas_id, tenant_id, runtime_user_id))
        if lock is None:
            raise RuntimeError("Canvas replica initialization is busy; retry the request.")
        try:
            payload = cls.load_for_run(canvas_id, tenant_id, runtime_user_id)
            if payload:
                return payload
            payload = cls._build_payload(canvas_id, str(tenant_id), str(runtime_user_id), dsl, canvas_category, title)
            cls._write_payload(replica_key, payload)
            return payload
        finally:
            lock.release()

    @classmethod
    def bootstrap(
        cls,
        canvas_id: str,
        tenant_id: str,
        runtime_user_id: str,
        dsl,
        canvas_category=CanvasCategory.Agent,
        title="",
    ):
        """Bootstrap replica by creating it when absent and keeping existing runtime state."""
        return cls.create_if_absent(
            canvas_id=canvas_id,
            tenant_id=tenant_id,
            runtime_user_id=runtime_user_id,
            dsl=dsl,
            canvas_category=canvas_category,
            title=title,
        )

    @classmethod
    def load_for_run(cls, canvas_id: str, tenant_id: str, runtime_user_id: str) -> dict[str, Any] | None:
        """Load current runtime replica used by /completions."""
        replica_key = cls._replica_key(canvas_id, str(tenant_id), str(runtime_user_id))
        payload = cls._read_payload(replica_key)
        if payload is not None and (payload.get("canvas_id"), payload.get("tenant_id"), payload.get("runtime_user_id")) != (canvas_id, str(tenant_id), str(runtime_user_id)):
            raise ValueError("Canvas replica ownership is inconsistent.")
        return payload

    @classmethod
    def replace_for_set(
        cls,
        canvas_id: str,
        tenant_id: str,
        runtime_user_id: str,
        dsl,
        canvas_category=CanvasCategory.Agent,
        title="",
    ):
        """Replace replica content for `/set` under lock."""
        replica_key = cls._replica_key(canvas_id, str(tenant_id), str(runtime_user_id))
        lock_key = cls._lock_key(canvas_id, str(tenant_id), str(runtime_user_id))
        lock = cls._acquire_lock_with_retry(lock_key)
        if not lock:
            logging.error("Failed to acquire canvas replica lock after retry: %s", lock_key)
            return False

        try:
            updated_payload = cls._build_payload(
                canvas_id=canvas_id,
                tenant_id=str(tenant_id),
                runtime_user_id=str(runtime_user_id),
                dsl=dsl,
                canvas_category=canvas_category,
                title=title,
            )
            cls._write_payload(replica_key, updated_payload)
            return True
        except Exception:
            logging.exception("Failed to replace canvas replica from /set.")
            return False
        finally:
            try:
                lock.release()
            except Exception:
                logging.exception("Failed to release canvas replica lock: %s", lock_key)

    @classmethod
    def _acquire_lock_with_retry(cls, lock_key: str):
        """Acquire distributed lock with bounded retries; return lock object or None."""
        lock = RedisDistributedLock(
            lock_key,
            timeout=cls.LOCK_TIMEOUT_SECS,
            blocking_timeout=cls.LOCK_BLOCKING_TIMEOUT_SECS,
        )
        for idx in range(cls.LOCK_RETRY_ATTEMPTS):
            if lock.acquire():
                return lock
            if idx < cls.LOCK_RETRY_ATTEMPTS - 1:
                time.sleep(cls.LOCK_RETRY_SLEEP_SECS + random.uniform(0, 0.1))
        return None

    @classmethod
    def commit_after_run(
        cls,
        canvas_id: str,
        tenant_id: str,
        runtime_user_id: str,
        dsl: Any,
        canvas_category: str = CanvasCategory.Agent,
        title: str = "",
    ) -> bool:
        """
        Commit post-run DSL into replica.

        Returns:
            bool: True on committed/saved, False on commit failure.
        """
        new_dsl = cls.normalize_dsl(dsl)
        replica_key = cls._replica_key(canvas_id, str(tenant_id), str(runtime_user_id))
        lock_key = cls._lock_key(canvas_id, str(tenant_id), str(runtime_user_id))
        lock = None

        try:
            lock = cls._acquire_lock_with_retry(lock_key)
            if lock is None:
                return False
            latest_payload = cls.load_for_run(canvas_id, tenant_id, runtime_user_id)

            # Always write latest runtime DSL back to Redis first.
            updated_payload = cls._build_payload(
                canvas_id=canvas_id,
                tenant_id=str(tenant_id),
                runtime_user_id=str(runtime_user_id),
                dsl=new_dsl,
                canvas_category=canvas_category if not latest_payload else (canvas_category or latest_payload.get("canvas_category", CanvasCategory.Agent)),
                title=title if not latest_payload else (title or latest_payload.get("title", "")),
            )
            cls._write_payload(replica_key, updated_payload)

            return True
        except Exception:
            logging.exception("Failed to commit canvas runtime replica.")
            return False
        finally:
            if lock is not None:
                try:
                    lock.release()
                except Exception:
                    logging.exception("Failed to release canvas replica lock: %s", lock_key)
