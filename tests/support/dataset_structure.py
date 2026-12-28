"""End-to-end dataset structures on the disposable product HTTP fixture."""

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import redis
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from api.apps.services import dataset_api_service
from api.db.db_models import CompilationRow, CompilationTemplateGroup, Document, File, File2Document, PipelineOperationLog, Task
from api.db.services.llm_service import LLMBundle
from common import settings
from common.config_utils import CONFIGS
from common.constants import SVR_CONSUMER_GROUP_NAME, TaskStatus
from core.nlp import search
from core.svr import dataset_structure, task_executor
from core.utils.compilation_index import CompilationIndex
from tests.support.dataset_search_http import request

Data = dict[str, Any]


def index_request(env: Data, method: str, job: str, **params: Any) -> Data:
    response = request(env, method, "/index", params={"type": job, **params})
    result = response.json()
    assert result["code"] == 0, result
    if method == "POST":
        env["task_ids"].append(result["data"]["task_id"])
    return result["data"]


def execute(env: Data, job: str) -> str:
    task = index_request(env, "POST", job)["task_id"]
    consume(env)
    result = index_request(env, "GET", job)
    assert result["id"] == task and result["progress"] == 1, result
    return task


def consume(env: Data) -> None:
    asyncio.run(task_executor.handle_task())
    assert env["redis"].xpending(env["queue"], SVR_CONSUMER_GROUP_NAME)["pending"] == 0


def graph(env: Data, kind: str) -> Data:
    response = request(env, "GET", "/artifacts/structure", params={"kind": kind})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store", response.text
    return response.json()["data"]


def parts(env: Data) -> set[str]:
    docs = env["reader"].query(env["index"].collection, filter='scope_kwd == "dataset" or compile_kwd == "dataset_graph"', output_fields=["pk"], consistency_level="Strong")
    return {row["pk"] for row in docs}


def publish(env: Data) -> list[Data]:
    kb, tenant = env["dataset"], env["owners"][0]
    rows = []
    for template in env["templates"]:
        for doc, title in zip(env["documents"], ("West", "East"), strict=True):
            name = template["name"]
            for typ, payload in (("entity", {"name": name}), ("entity", {"name": title}), ("relation", {"source": title, "target": name})):
                rows.append(
                    {
                        "id": uuid4().hex,
                        "doc_id": doc,
                        "knowledge_graph_kwd": typ,
                        "compile_kwd": "hypergraph",
                        "source_chunk_ids": [f"e-{title}"],
                        "compilation_template_ids": [template["id"]],
                        "compilation_template_kind_kwd": template["kind"],
                        "content_with_weight": json.dumps(payload),
                    }
                )
    manifests = env["index"].write(rows)
    with Session(env["engine"]) as db:
        for item in manifests:
            db.add(CompilationRow(tenant_id=tenant, kb_id=kb, domain="structure", kind="hypergraph", id=item["id"], doc_id=item["doc_id"], payload=item))
        db.commit()
    return manifests


@pytest.fixture
def structures(search_api: Data, monkeypatch: pytest.MonkeyPatch) -> Iterator[Data]:
    env = search_api
    kb, tenant = env["dataset"], env["owners"][0]
    queue = "structure-" + uuid4().hex
    redis_cfg = CONFIGS["redis"]
    host, port = redis_cfg["host"].rsplit(":", 1)
    reader = redis.Redis(host=host, port=int(port), password=redis_cfg.get("password"), db=redis_cfg.get("db", 1))
    monkeypatch.setattr(settings, "get_svr_queue_name", lambda priority: queue)
    monkeypatch.setattr(settings, "get_svr_queue_names", lambda: [queue])
    monkeypatch.setattr(dataset_api_service, "db_connection", search.db_connection)
    monkeypatch.setattr(task_executor, "db_connection", search.db_connection)
    monkeypatch.setattr(task_executor, "UNACKED_ITERATOR", None)
    extra, group_id = uuid4().hex, uuid4().hex
    templates = [
        {"id": uuid4().hex, "kind": kind, "name": name, "config": {}}
        for kind, name in [("knowledge_graph", "Planets"), ("knowledge_graph", "Stars"), ("mind_map", "Mind"), ("timeline", "Year"), ("session_graph", "Dialog"), ("session_essence", "Summary")]
    ]
    env["journal"].event("reserve-compiled-structures", scope=kb, document=extra, queue=queue, group=group_id, file_tenant=tenant)
    tasks: list[str] = []

    class Encoder(LLMBundle):
        def __init__(self) -> None:
            self.calls: list[list[str]] = []
            self.max_length = 2048
            self.version = "local-v1"

        def encode(self, texts: list[str | None]) -> tuple[list[list[float]], int]:
            values = [str(text) for text in texts]
            self.calls.append(values)
            return [[float(name == "Stars"), float(name != "Stars")] + [0.0] * 766 for name in values], 0

    encoder = Encoder()

    def config(db: Session, owner: str, model_type: str, model: str) -> Data:
        assert (owner, model_type, model) == (tenant, "embedding", "controlled")
        return {"id": encoder.version, "llm_name": model, "llm_factory": "local-test"}

    monkeypatch.setattr(dataset_structure, "get_model_config_by_type_and_name", config)
    monkeypatch.setattr(dataset_structure, "detached_bundle", lambda *_: encoder)
    try:
        with Session(env["engine"]) as db:
            db.execute(update(Document).where(Document.id == env["doc"]).values(run=TaskStatus.DONE.value, progress=1.0))
            db.add(Document(id=extra, kb_id=kb, created_by=tenant, name="second.txt", type="txt", parser_id="naive", parser_config={}, run=TaskStatus.DONE.value, progress=1.0))
            db.add(CompilationTemplateGroup(id=group_id, tenant_id=tenant, name="Orbits", scope="file", templates=templates))
            db.commit()
        env = {
            **env,
            "queue": queue,
            "task_ids": tasks,
            "redis": reader,
            "group_id": group_id,
            "templates": templates,
            "documents": [env["doc"], extra],
            "encoder": encoder,
            "index": CompilationIndex(tenant, kb, "search_" + kb),
        }
        yield {**env, "source": publish(env)}
    finally:
        # A document deletion initializes the fixture tenant's entire file tree,
        # including the link to the sibling dataset in search_api.
        links = File2Document.document_id.in_([env["doc"], extra, env["second_doc"]])
        files = File.tenant_id == tenant
        with Session(env["engine"]) as db:
            db.execute(delete(CompilationRow).where(CompilationRow.kb_id == kb))
            db.execute(delete(CompilationTemplateGroup).where(CompilationTemplateGroup.id == group_id))
            db.execute(delete(PipelineOperationLog).where(PipelineOperationLog.kb_id == kb))
            db.execute(delete(Task).where(Task.id.in_(tasks)))
            db.execute(delete(File2Document).where(links))
            db.execute(delete(File).where(files))
            db.execute(delete(Document).where(Document.id == extra))
            db.commit()
        with env["engine"].connect() as check:
            assert check.scalar(select(Task.id).where(Task.id.in_(tasks))) is None
            assert check.scalar(select(File2Document.id).where(links)) is None
            assert check.scalar(select(File.id).where(files)) is None
        keys = [queue, *[f"{task}-cancel" for task in tasks]]
        reader.delete(*keys)
        assert not reader.exists(*keys)
        reader.close()
