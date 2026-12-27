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
import time
from functools import partial

import infinity
from infinity.errors import ErrorCode

from common import settings
from common.app_config import get_app_config
from common.decorator import singleton
from common.doc_store.infinity_pool import BoundedInfinityPool, InfinityPoolTimeout


@singleton
class InfinityConnectionPool:
    def __init__(self) -> None:
        if hasattr(settings, "INFINITY"):
            self.INFINITY_CONFIG = settings.INFINITY
        else:
            self.INFINITY_CONFIG = settings.get_base_config("infinity", {"uri": "infinity:23817", "postgres_port": 5432, "db_name": "default_db"})

        self.pool_max_size = get_app_config().infinity.pool_max_size
        infinity_uri = self.INFINITY_CONFIG["uri"]
        if ":" in infinity_uri:
            host, port = infinity_uri.split(":")
            self.infinity_uri = infinity.common.NetworkAddress(host, int(port))

        self.conn_pool: BoundedInfinityPool | None = None
        for _ in range(24):
            conn_pool = None
            inf_conn = None
            try:
                conn_pool = BoundedInfinityPool(partial(infinity.connect, self.infinity_uri), self.pool_max_size)
                inf_conn = conn_pool.get_conn()
                res = inf_conn.show_current_node()
                if res.error_code == ErrorCode.OK and res.server_status in ["started", "alive"]:
                    self.conn_pool = conn_pool
                    break
                logging.warning(f"Infinity status: {res.server_status}. Waiting Infinity {infinity_uri} to be healthy.")
                time.sleep(5)
            except Exception as e:
                logging.warning(f"{e!s}. Waiting Infinity {infinity_uri} to be healthy.")
                time.sleep(5)
            finally:
                if inf_conn is not None and conn_pool is not None:
                    conn_pool.release_conn(inf_conn)
                if conn_pool is not None and conn_pool is not self.conn_pool:
                    conn_pool.destroy()

        if self.conn_pool is None:
            msg = f"Infinity {infinity_uri} is unhealthy in 120s."
            logging.error(msg)
            raise Exception(msg)

        logging.info(f"Infinity {infinity_uri} is healthy. Connection pool max_size={self.pool_max_size}")

    def get_conn_pool(self) -> BoundedInfinityPool:
        if self.conn_pool is None:
            raise RuntimeError("Infinity pool is unavailable")
        return self.conn_pool

    def refresh_conn_pool(self) -> BoundedInfinityPool:
        pool = self.get_conn_pool()
        try:
            inf_conn = pool.get_conn()
            try:
                res = inf_conn.show_current_node()
            finally:
                pool.release_conn(inf_conn)
            if res.error_code != ErrorCode.OK or res.server_status not in ("started", "alive"):
                raise RuntimeError(f"{res.error_code}: {res.server_status}")
        except InfinityPoolTimeout:
            # A busy pool is not evidence of an unhealthy node.
            raise
        except Exception:
            logging.exception("Infinity health check failed, retiring existing sessions")
            pool.reset()
        return pool

    def get_conn_uri(self) -> str:
        """Get connection URI for PostgreSQL protocol."""
        infinity_uri = self.INFINITY_CONFIG["uri"]
        postgres_port = self.INFINITY_CONFIG.get("postgres_port", 5432)
        db_name = self.INFINITY_CONFIG.get("db_name", "default_db")

        if ":" in infinity_uri:
            host, _ = infinity_uri.split(":")
            return f"host={host} port={postgres_port} dbname={db_name}"
        return f"host=localhost port={postgres_port} dbname={db_name}"

    def __del__(self) -> None:
        if hasattr(self, "conn_pool") and self.conn_pool:
            self.conn_pool.destroy()


INFINITY_CONN = InfinityConnectionPool()
