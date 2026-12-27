"""Two heterogeneous XLSX uploads through the worker and the REST chat SQL path."""

import asyncio
from collections import Counter
from collections.abc import Iterator
from io import BytesIO
from typing import Any

import numpy as np
import pytest
import sqlalchemy as sa
from openpyxl import Workbook
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

import core.llm as providers
from api.db import db_models
from api.db.db_models import LLM, Document, DocumentMetadata, Knowledgebase, Task
from api.db.services import tenant_llm_service
from api.db.services.document_service import DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.task_service import TaskService
from common import settings
from common.constants import TaskStatus
from core.svr import task_executor as worker
from tests.support.document_parse_retirement import index_snapshot
from tests.support.document_parse_retirement import parse_api as parse_api
from tests.support.registered_model import register_model
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.runtime_upload import read_object
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


class _Embedding:
    def __init__(self, key: str, model: str, **kwargs: Any) -> None:
        assert key == "controlled" and model == "embedding"

    def encode(self, texts: list[str]) -> tuple[np.ndarray, int]:
        return np.full((len(texts), 768), 0.2), len(texts)

    def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
        return np.full(768, 0.2), len(text)


@pytest.fixture
def table_chat(parse_api: dict[str, Any], rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch) -> Iterator[RestChatContract]:
    env = parse_api
    ctx = rest_chat_contract
    engine = create_async_engine(env["engine"].url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    monkeypatch.setattr(tenant_llm_service, "async_session_factory", sessions)
    monkeypatch.setitem(providers.EmbeddingModel, ctx.factory, _Embedding)
    try:
        with Session(env["engine"]) as db:
            db.add(LLM(fid=ctx.factory, llm_name="embedding", mdl_type="embedding", tags="EMBEDDING", max_tokens=8192, is_tools=False))
            model = register_model(db, tenant_id=env["owners"][0], provider_name=ctx.factory, model_name="embedding", model_types=("embedding",), api_key="controlled")
            kb = db.get(Knowledgebase, env["kb"])
            assert kb is not None
            kb.embd_id = kb.tenant_embd_id = model.id
            db.commit()
        yield ctx
    finally:
        asyncio.run(engine.dispose())
        with Session(env["engine"]) as db:
            db.execute(sa.delete(DocumentMetadata).where(DocumentMetadata.kb_id == env["kb"]))
            db.commit()
        with Session(env["engine"]) as db:
            assert db.scalar(sa.select(DocumentMetadata.id).where(DocumentMetadata.kb_id == env["kb"])) is None


def _xlsx(*rows: list[str]) -> bytes:
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def _upload_tables(ctx: RestChatContract) -> dict[str, str]:
    env = ctx.runtime
    path = f"/datasets/{env['kb']}"
    changed = ctx.request("PUT", path, json={"chunk_method": "table"})
    assert changed.status_code == 200 and changed.json()["code"] == 0, changed.text
    tables = {
        "employees.xlsx": _xlsx(
            ["employee_id", "name", "department", "salary"],
            ["E001", "Alice Johnson", "Engineering", "95000"],
            ["E002", "Bob Smith", "Marketing", "65000"],
            ["E003", "Carol Williams", "Engineering", "88000"],
        ),
        "products.xlsx": _xlsx(
            ["product", "price", "category"],
            ["Laptop", "999", "Electronics"],
            ["Keyboard", "79", "Electronics"],
            ["Desk", "299", "Furniture"],
        ),
    }
    uploaded = ctx.request("POST", path + "/documents", files=[("file", pair) for pair in tables.items()])
    assert uploaded.status_code == 200 and uploaded.json()["code"] == 0, uploaded.text
    ids = {doc["name"]: doc["id"] for doc in uploaded.json()["data"]}
    assert ids.keys() == tables.keys() and len(set(ids.values())) == 2
    with Session(env["engine"]) as db:
        for name, doc_id in ids.items():
            doc = db.get(Document, doc_id)
            assert doc is not None and doc.parser_id == "table"
            assert read_object(env["storage"], env["bucket"], env["kb"] + "/" + doc.location) == tables[name]
    parsed = ctx.request("POST", path + "/documents/parse", json={"document_ids": list(ids.values())})
    assert parsed.status_code == 200 and parsed.json()["code"] == 0, parsed.text
    with Session(env["engine"]) as db:
        tasks = list(db.execute(sa.select(Task.doc_id, Task.id).where(Task.doc_id.in_(ids.values()), Task.progress < 1)))
    assert Counter(doc_id for doc_id, _ in tasks) == Counter(ids.values())
    for _, task_id in tasks:
        with Session(env["engine"]) as db:
            task = TaskService.get_task(db, task_id)
            assert task is not None
            asyncio.run(worker.do_handle_task(db, task))
    with Session(env["engine"]) as db:
        DocumentService.update_progress_immediately(db, [{"id": doc_id} for doc_id in ids.values()])
    with Session(env["engine"]) as db:
        for doc_id, task_id in tasks:
            assert db.get(Task, task_id).progress == 1
            doc = db.get(Document, doc_id)
            assert doc.run == TaskStatus.DONE.value and doc.chunk_num == 3, doc.to_dict()
        config = db.get(Knowledgebase, env["kb"]).parser_config
    listing = ctx.request("GET", path + "/documents")
    assert listing.status_code == 200 and listing.json()["code"] == 0, listing.text
    assert {d["id"]: d["run"] for d in listing.json()["data"]["docs"]} == dict.fromkeys(ids.values(), "DONE")
    rows = index_snapshot(env)
    assert Counter(row["doc_id"] for row in rows) == Counter(dict.fromkeys(ids.values(), 3))
    assert set(config["field_map"]) == {"employee_id", "name", "department", "salary", "product", "price", "category"}, (config, [r["chunk_data"] for r in rows])
    assert set(config["table_column_names"]) == set(config["field_map"])
    env["journal"].event("table-chat-upload", documents=ids, rows=len(rows), fields=config["field_map"], tasks=[row[1] for row in tasks])
    return ids


def test_heterogeneous_xlsx_multi_turn_sql_chat(table_chat: RestChatContract) -> None:
    ctx = table_chat
    env = ctx.runtime
    ids = _upload_tables(ctx)
    chat = ctx.create_chat(
        dataset_ids=[env["kb"]],
        prompt_config={
            "system": "Use table knowledge to answer questions.",
            "parameters": [{"key": "knowledge", "optional": True, "value": "Answer with table evidence."}],
        },
    )
    path = f"/chats/{chat['id']}/sessions"
    created = ctx.request("POST", path, json={"name": "table_parser_session"})
    assert created.status_code == 200 and created.json()["code"] == 0, created.text
    session_id = created.json()["data"]["id"]
    products = ids["products.xlsx"]
    employees = ids["employees.xlsx"]
    table = env["collection"]
    select_product = f'SELECT doc_id, docnm_kwd, chunk_data["product"] AS product FROM {table}'
    select_name = f'SELECT doc_id, docnm_kwd, chunk_data["name"] AS name FROM {table}'
    # Only the supplier's SQL generation is controlled. All values and citations
    # must come from Milvus, including COUNT(*) which bypasses the model.
    for question, sql, expected, citations in [
        ("show me column of product", select_product + """ WHERE chunk_data["product"] != ''""", {"Laptop", "Keyboard", "Desk"}, {products: 3}),
        ("which product has price 79", select_product + ' WHERE chunk_data["price"] == 79', {"Keyboard"}, {products: 1}),
        ("How many rows in the dataset?", "", {"6"}, {employees: 3, products: 3}),
        ("Show me all employees in Engineering department", select_name + """ WHERE chunk_data["department"] == 'Engineering'""", {"Alice Johnson", "Carol Williams"}, {employees: 2}),
    ]:
        ctx.provider.update(answer=sql, calls=[])
        body = {"chat_id": chat["id"], "session_id": session_id, "messages": [{"role": "user", "content": question}], "stream": False}
        response = ctx.request("POST", "/chat/completions", json=body)
        assert response.status_code == 200 and response.json()["code"] == 0, (question, response.text)
        data = response.json()["data"]
        assert data["session_id"] == session_id and data["chat_id"] == chat["id"]
        assert {line.split("|")[1].strip() for line in data["answer"].splitlines()[2:]} == expected, (question, data)
        assert len(ctx.provider["calls"]) == int(bool(sql))
        if sql:
            prompt = ctx.provider["calls"][0]["history"][-1]["content"]
            assert question in prompt and f"Table: {table}\n" in prompt and "product" in prompt and "department" in prompt
        history = ctx.request("GET", f"{path}/{session_id}").json()
        assert history["code"] == 0, history
        persisted = ctx.read_session(session_id)
        assert persisted is not None and persisted["message"] == history["data"]["messages"]
        assert [msg["content"] for msg in persisted["message"][-2:]] == [question, data["answer"]]
        chunks = history["data"]["reference"][-1]["chunks"]
        assert Counter(chunk["document_id"] for chunk in chunks) == citations
        assert all(chunk["dataset_id"] == env["kb"] and ids[chunk["document_name"]] == chunk["document_id"] for chunk in chunks)
        assert Counter(chunk["document_id"] for chunk in data["reference"]["chunks"]) == citations
        env["journal"].event("table-chat-turn", question=question, answer=data["answer"], session=session_id, citations=citations, model_calls=len(ctx.provider["calls"]))

    for enabled, expected_sources in [(0, {employees: 3}), (1, {employees: 3, products: 3})]:
        changed = ctx.request("POST", f"/datasets/{env['kb']}/documents/batch-update-status", json={"doc_ids": [products], "status": enabled})
        assert changed.status_code == 200 and changed.json()["code"] == 0, changed.text
        assert changed.json()["data"] == {products: {"status": str(enabled)}}
        assert Counter(row["doc_id"] for row in index_snapshot(env) if row["available_int"] == 1) == expected_sources
        with Session(env["engine"]) as db:
            assert db.get(Document, products).status == str(enabled)
            assert ("product" in KnowledgebaseService.get_field_map(db, [env["kb"]])) is bool(enabled)

        ctx.provider.update(answer="", calls=[])
        body = {"chat_id": chat["id"], "session_id": session_id, "messages": [{"role": "user", "content": "How many rows in the dataset?"}], "stream": False}
        response = ctx.request("POST", "/chat/completions", json=body)
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        data = response.json()["data"]
        actual_sources = Counter(chunk["document_id"] for chunk in data["reference"]["chunks"])
        env["journal"].event("table-chat-status", enabled=enabled, answer=data["answer"], returned=dict(actual_sources), visible=expected_sources)
        assert data["answer"].splitlines()[2:] == [f"|{sum(expected_sources.values())}|"], data
        assert actual_sources == expected_sources and ctx.provider["calls"] == []
        # Exercise an unfiltered aggregate and a disjunction. A trailing AND
        # without grouping would let the disabled first operand through.
        store = settings.docStoreConn
        assert store.sql(f"SELECT COUNT(*) AS rows FROM {table}", 128, "json")["rows"] == [[sum(expected_sources.values())]]
        both = f"SELECT doc_id, docnm_kwd FROM {table} WHERE doc_id = '{products}' OR doc_id = '{employees}'"
        matches = store.sql(both, 128, "json")
        assert Counter(row[0] for row in matches["rows"]) == expected_sources
        total = store.sql(f"""SELECT SUM(chunk_data["price"]) AS total FROM {table} WHERE doc_id = '{products}'""", 128, "json")
        assert total["rows"] == ([[1377]] if enabled else [])

    deleted = ctx.request("DELETE", f"/datasets/{env['kb']}/documents", json={"ids": [products]})
    assert deleted.status_code == 200 and deleted.json() == {"code": 0, "data": {"deleted": 1}}, deleted.text
    with Session(env["engine"]) as db:
        assert db.get(Document, products) is None and db.get(DocumentMetadata, products) is None
        remaining = KnowledgebaseService.get_field_map(db, [env["kb"]])
        assert set(remaining) == {"employee_id", "name", "department", "salary"}
        config = db.get(Knowledgebase, env["kb"]).parser_config
        assert config["field_map"] == remaining and set(config["table_column_names"]) == set(remaining)
    assert Counter(row["doc_id"] for row in index_snapshot(env)) == {employees: 3}
    env["journal"].event("table-chat-removal", removed=products, survivor=employees, fields=remaining)

    # Clearing a table for a fresh parse removes its SQL fields immediately,
    # even before a replacement worker can publish the same parse digest.
    for action in ("parse", "stop"):
        result = ctx.request("POST", f"/datasets/{env['kb']}/documents/{action}", json={"document_ids": [employees]})
        assert result.status_code == 200 and result.json()["code"] == 0, result.text
        with Session(env["engine"]) as db:
            assert db.get(Document, employees).chunk_num == 0
            assert bool(db.scalar(sa.select(Task.id).where(Task.doc_id == employees))) is (action == "parse")
            assert KnowledgebaseService.get_field_map(db, [env["kb"]]) == {}
        assert index_snapshot(env) == []

    deleted = ctx.request("DELETE", f"/datasets/{env['kb']}/documents", json={"ids": [employees]})
    assert deleted.status_code == 200 and deleted.json() == {"code": 0, "data": {"deleted": 1}}, deleted.text
    with Session(env["engine"]) as db:
        assert db.get(Document, employees) is None and db.get(DocumentMetadata, employees) is None
        assert KnowledgebaseService.get_field_map(db, [env["kb"]]) == {}
        config = db.get(Knowledgebase, env["kb"]).parser_config
        assert config["field_map"] == {} and config["table_column_names"] == []
    assert index_snapshot(env) == []
    env["journal"].event("table-chat-removal", removed=employees, survivor=None, fields={})
