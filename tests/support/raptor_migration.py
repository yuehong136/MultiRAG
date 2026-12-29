"""Shared source documents for SQL and Milvus summary and graph readbacks."""

from typing import Any
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase
from core.advanced_rag.knowlege_compile.raptor import RecursiveAbstractiveProcessing4TreeOrganizedRetrieval as Raptor
from core.svr import task_executor


@pytest.fixture
def migration(raptor_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env = raptor_storage
    dataset, other, tenant, doc = (uuid4().hex for _ in range(4))
    with Session(env["engine"]) as db:
        db.add(Knowledgebase(id=dataset, name="g_owned", tenant_id=tenant, created_by=tenant, embd_id="controlled"))
        db.add(Document(id=doc, kb_id=dataset, name="source.txt", type="txt", parser_id="naive", created_by=tenant))
        db.commit()
    monkeypatch.setattr(task_executor, "db_connection", lambda: Session(env["engine"]))
    monkeypatch.setattr(task_executor.search, "index_name_one", lambda *args: env["collection"])
    monkeypatch.setitem(vars(task_executor.settings), "docStoreConn", env["store"])
    monkeypatch.setattr(task_executor, "has_canceled", lambda task_id: False)
    env.update(dataset=dataset, other=other, tenant=tenant, doc=doc, calls={"llm": 0, "embedding": 0})

    async def chat(self: Raptor, *args: Any) -> str:
        env["calls"]["llm"] += 1
        return f"summary-{env['calls']['llm']}"

    async def embedding(self: Raptor, text: str) -> np.ndarray:
        env["calls"]["embedding"] += 1
        return np.array([0.1, 0.2])

    monkeypatch.setattr(Raptor, "_check_task_canceled", lambda *args: None)
    monkeypatch.setattr(Raptor, "_chat", chat)
    monkeypatch.setattr(Raptor, "_embedding_encode", embedding)
    for n in range(2):
        insert_raptor_source(env, {"id": f"{doc}-{n}", "doc_id": doc, "kb_id": dataset, "content_with_weight": f"source {n}", "q_2_vec": [float(n), float(1 - n)], "chunk_order_int": n})
    insert_raptor_source(
        env,
        {
            "id": f"{doc}-legacy",
            "doc_id": doc,
            "kb_id": dataset,
            "content_with_weight": "legacy",
            "raptor_kwd": "raptor",
            "q_2_vec": [1.0, 0.0],
            "extra": {"raptor_method": "psi", "raptor_clustering_method": "ahc"},
        },
    )
    insert_raptor_source(env, {"id": f"{doc}-other", "doc_id": doc, "kb_id": other, "content_with_weight": "other KB", "raptor_kwd": "raptor", "q_2_vec": [0.0, 1.0]}, dataset=other)
    return env


def insert_raptor_source(env: dict[str, Any], row: dict[str, Any], dataset: str | None = None) -> None:
    data = {"pk": row["id"], "raptor_kwd": "", "raptor_layer_int": 0, "extra": {}, **row}
    assert env["store"].insert([data], env["collection"], dataset or env["dataset"]) == []
