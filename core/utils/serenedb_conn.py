"""SereneDB document engine. Dedicated PostgreSQL-wire connections only."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qs, urlsplit

import psycopg
from psycopg.conninfo import make_conninfo

from common import settings


def _connection_info() -> str:
    # A complete SERENEDB_DSN overrides all section values. Never fall back to
    # the application's PostgreSQL settings after a malformed override.
    url = os.environ.get("SERENEDB_DSN")
    try:
        if url:
            parsed = urlsplit(url)
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            if (
                parsed.scheme not in {"postgresql", "postgres"}
                or not parsed.hostname
                or not parsed.username
                or len(parsed.path) < 2
                or parsed.fragment
                or query.keys() & {"host", "hostaddr", "port", "service", "password", "dbname", "user"}
            ):
                raise ValueError
            return make_conninfo(url, port=parsed.port or 7890, sslmode=query.get("sslmode", ["disable"])[0], connect_timeout=10)
        config = settings.SERENEDB
        if not config:
            raise ValueError
        return make_conninfo(
            host=config["host"],
            port=config["port"],
            user=config["user"],
            password=config["password"],
            dbname=config["db_name"],
            sslmode=config["sslmode"],
            connect_timeout=10,
        )
    except (ValueError, KeyError, psycopg.Error):
        raise ValueError("SereneDB connection configuration invalid") from None


class SereneDBConnection:
    """A bounded pool owned by common.resources, shared by request threads."""

    def __init__(self) -> None:
        self._dsn = _connection_info()
        self._slots = threading.BoundedSemaphore(8)
        self._idle: list[psycopg.Connection[Any]] = []
        self._lock = threading.Lock()
        self._closed = False
        self.health()

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection[Any]]:
        if not self._slots.acquire(timeout=10):
            raise TimeoutError("SereneDB pool busy")
        conn = None
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("SereneDB connection pool closed")
                if self._idle:
                    conn = self._idle.pop()
            if conn is None:
                conn = psycopg.connect(self._dsn, autocommit=True, prepare_threshold=None)
            yield conn
        except psycopg.Error as exc:
            # Diagnostics may contain credentials, raw queries or indexed text.
            raise RuntimeError(f"SereneDB operation failed ({exc.sqlstate or 'connection'})") from None
        finally:
            try:
                if conn is not None:
                    with self._lock:
                        if not self._closed and not conn.closed and conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE and len(self._idle) < 2:
                            self._idle.append(conn)
                        else:
                            conn.close()
            finally:
                self._slots.release()

    def _run(self, sql: str, params: Sequence[Any] = (), fetch: bool = True) -> Any:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall() if fetch and cur.description else cur.rowcount

    def db_type(self) -> str:
        return "serenedb"

    def health(self) -> dict[str, str]:
        if self._run("SELECT 1") != [(1,)]:
            raise RuntimeError("SereneDB health check failed")
        return {"type": self.db_type(), "status": "green"}

    def close(self) -> None:
        with self._lock:
            self._closed = True
            while self._idle:
                self._idle.pop().close()
