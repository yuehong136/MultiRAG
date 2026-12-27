"""Real single-session provisioning, requests and independent SDK readback."""

import logging
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any
from uuid import uuid4

import infinity
import pytest
from infinity.common import ConflictType, NetworkAddress

from common.config_utils import CONFIGS
from common.doc_store.infinity_pool import BoundedInfinityPool, InfinityPoolTimeout
from core.utils.infinity_conn import InfinityConnection as DocumentStore
from memory.utils.infinity_conn import InfinityConnection as MemoryStore
from tests.support.resource_journal import ResourceJournal


def _store(factory: Callable[..., Any], pool: BoundedInfinityPool, database: str, mapping: str) -> Any:
    cls = next(cell.cell_contents for cell in factory.__closure__ if isinstance(cell.cell_contents, type))
    store = object.__new__(cls)
    store.dbName = database
    store.connPool = pool
    store.mapping_file_name = mapping
    store.table_name_prefix = "memory_" if mapping.startswith("message_") else "multirag_"
    store.logger = logging.getLogger("test.infinity.pool")
    return store


def test_single_slot_first_insert_and_concurrent_reuse() -> None:
    host, port = os.environ.get("INFINITY_TEST_URI", CONFIGS["infinity"]["uri"]).rsplit(":", 1)
    address = NetworkAddress(host, int(port))
    journal = ResourceJournal("single-slot Infinity pool")
    name = "single_slot_" + uuid4().hex
    reader = infinity.connect(address)
    pool = BoundedInfinityPool(partial(infinity.connect, address), 1)
    try:
        assert name not in reader.list_databases().db_names
        journal.event("reserve-database", name=name, host=host, port=port)
        db = reader.create_database(name, ConflictType.Error)
        try:
            chunks = _store(DocumentStore, pool, name, "infinity_mapping.json")
            memory = _store(MemoryStore, pool, name, "message_infinity_mapping.json")
            held = pool.get_conn()
            try:
                with pytest.raises(InfinityPoolTimeout):
                    pool.get_conn(timeout=0.01)
            finally:
                pool.release_conn(held)
            with pytest.raises(ValueError, match="infer vector size"):
                chunks.insert([{"id": "bad"}], "chunks", "kb")
            assert "chunks_kb" not in (db.list_tables().table_names or [])

            def insert(i: int) -> None:
                vector = [1.0] + [0.0] * 7
                assert chunks.insert([{"id": f"chunk{i}", "kb_id": "kb", "doc_id": "doc", "q_8_vec": vector}], "chunks", "kb") == []
                assert memory.insert([{"id": f"msg{i}", "memory_id": "m", "message_id": i, "content_embed": vector}], "memory", "m") == []

            with ThreadPoolExecutor(max_workers=3) as workers:
                list(workers.map(insert, range(1, 4)))
            for table, prefix in (("chunks_kb", "chunk"), ("memory_m", "msg")):
                values, _ = db.get_table(table).output(["id"]).to_df()
                assert sorted(values["id"]) == [f"{prefix}{i}" for i in range(1, 4)]
            conn = pool.get_conn(timeout=0)
            try:
                assert conn is held
                assert set(conn.get_database(name).list_tables().table_names) == {"chunks_kb", "memory_m"}
            finally:
                pool.release_conn(conn)
        finally:
            pool.destroy()
            reader.get_database("default_db")
            reader.drop_database(name, ConflictType.Ignore)
            assert name not in reader.list_databases().db_names
            journal.event("database-absent", name=name)
    finally:
        reader.disconnect()
