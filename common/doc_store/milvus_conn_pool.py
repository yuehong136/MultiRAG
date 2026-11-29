#
#  Copyright 2025 The MultiRAG Authors. All Rights Reserved.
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
import logging
import threading
import time
from typing import Any

from pymilvus import MilvusClient

from common import settings
from common.decorator import singleton

ATTEMPT_TIME = 2


@singleton
class MilvusConnectionPool:
    def __init__(self) -> None:
        if hasattr(settings, "MILVUS"):
            self.MILVUS_CONFIG = settings.MILVUS
        else:
            self.MILVUS_CONFIG = settings.get_base_config("milvus", {"hosts": "http://localhost:19530", "db_name": "default"})

        uri = self.MILVUS_CONFIG.get("hosts", "http://localhost:19530")
        self._client: MilvusClient | None = None
        self._conn_lock = threading.RLock()

        for attempt in range(ATTEMPT_TIME):
            try:
                client = self.get_client()
                version = client.get_server_version()
                if not version:
                    raise RuntimeError("Milvus returned an empty server version")
                self.is_self_hosted = client.get_server_type() == "milvus"
                logging.info("Milvus %s connected, server version: %s", uri, version)
                break
            except Exception as exc:
                if attempt == ATTEMPT_TIME - 1:
                    raise RuntimeError(f"Milvus {uri} health check failed") from exc
                logging.warning("Waiting for Milvus at %s: %s", uri, exc)
                time.sleep(5)

    def _connection_options(self) -> dict[str, Any]:
        config = self.MILVUS_CONFIG
        user, password, token = config.get("username"), config.get("password"), config.get("token")
        options: dict[str, Any] = {"uri": config.get("hosts", "http://localhost:19530")}
        if user and password:
            options.update(user=user, password=password)
        elif token:
            options["token"] = token
        database = config.get("db_name")
        if database:
            options["db_name"] = database
        if config.get("timeout") is not None:
            options["timeout"] = config["timeout"]
        options.update(config.get("kwargs", {}))
        return options

    def get_client(self) -> MilvusClient:
        """Reuse the configured database connection across knowledge and memory operations."""
        with self._conn_lock:
            if self._client is None:
                self._client = MilvusClient(**self._connection_options())
            return self._client

    def close(self) -> None:
        with self._conn_lock:
            if self._client is not None:
                self._client.close()
                self._client = None


MILVUS_CONN = MilvusConnectionPool()
