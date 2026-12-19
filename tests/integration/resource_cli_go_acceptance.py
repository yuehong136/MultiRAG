"""Run explicitly with scripts/run_integration.py and an installed Go toolchain."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.apps.services.memory_api_service import MessageService
from api.db.db_models import Dialog, Knowledgebase, Memory, Search, Tenant, UserCanvas, UserCanvasVersion
from api.db.joint_services import memory_write_runtime
from common import settings
from tests.support.agent_update_release import release_api as release_api
from tests.support.registered_model import register_model


def test_go_cli_resource_lifecycle(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Real CLI, JWT, FastAPI and scratch SQL. Empty external stores are controlled."""
    env = release_api
    owner = env["owners"][0]
    executable = tmp_path / "cli"
    subprocess.run([os.environ.get("MULTIRAG_TEST_GO", "go"), "build", "-o", str(executable), "./cmd/multirag-cli.go"], check=True, timeout=200)
    with Session(env["engine"]) as db:
        tenant = db.get(Tenant, owner)
        assert tenant is not None
        chat = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="gpt-4o-mini", api_key="fixture").id
        embedding = register_model(db, tenant_id=owner, provider_name="OpenAI", model_name="text-embedding-3-small", model_types=("embedding",), api_key="fixture").id
        tenant.tenant_llm_id, tenant.tenant_embd_id = chat, embedding
        tenant.llm_id, tenant.embd_id = chat, embedding
        db.commit()
    monkeypatch.setattr(memory_write_runtime, "supports_coordinated_writes", lambda: False)
    monkeypatch.setattr(MessageService, "has_index", lambda *_: False)
    deleted_indexes: list[str] = []
    monkeypatch.setattr(settings, "docStoreConn", SimpleNamespace(db_type=lambda: "milvus", delete_idx=lambda _, kb: deleted_indexes.append(kb)))
    monkeypatch.setattr(settings, "STORAGE_IMPL", SimpleNamespace())

    def run(statement: str, *, foreign: bool = False, failure: bool = False) -> str:
        args = [str(executable), "-h", urlsplit(env["base"]).netloc, "-t", env["jwts"][int(foreign)], "-o", "json", statement]
        result = subprocess.run(args, capture_output=True, text=True, timeout=60, cwd=tmp_path, env={**os.environ, "HOME": str(tmp_path)})
        assert (result.returncode != 0) == failure, statement
        return result.stdout

    for resource, entity in [("dataset", Knowledgebase), ("search", Search), ("chat", Dialog), ("agent", UserCanvas), ("memory", Memory)]:
        name = "cli" + resource + uuid4().hex[:6]
        clause = (entity.title == name) if entity is UserCanvas else (entity.name == name)
        scope = (entity.user_id == owner) if entity is UserCanvas else (entity.tenant_id == owner)

        def read(model: Any = entity, actor: Any = scope, label: Any = clause) -> Any:
            with Session(env["engine"]) as reader:
                return reader.scalar(select(model).where(actor, label))

        row = None
        try:
            body = run(f"CREATE {resource} '{name}';")
            row = read()
            assert row is not None and row.id in body
            if resource == "dataset":
                assert row.tenant_embd_id == embedding and row.parser_id == "naive"
            if resource == "memory":
                assert row.tenant_embd_id == embedding and row.tenant_llm_id == chat
                listed = run("LIST MEMORIES;")
                assert row.id in listed and name in listed
                assert row.id not in run("LIST MEMORIES;", foreign=True)
            statement = f"DROP {resource} '{name}';"
            run(statement, foreign=True, failure=True)
            assert read().id == row.id
            assert "SUCCESS" in run(statement)
            remaining = read()
            assert remaining is None or getattr(remaining, "status", "1") == "0"
            if resource == "dataset":
                assert deleted_indexes == [row.id]
            run(statement, failure=True)
        finally:
            with Session(env["engine"]) as db:
                if entity is UserCanvas and row is not None:
                    # Deletion intentionally preserves version snapshots.
                    db.execute(delete(UserCanvasVersion).where(UserCanvasVersion.user_canvas_id == row.id))
                elif entity is not UserCanvas:
                    db.execute(delete(entity).where(scope, clause))
                db.commit()
