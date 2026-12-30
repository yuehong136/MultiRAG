"""Round-trip a populated database, including Wiki and session pages sharing the old marker."""

from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from api.db.db_models import CompilationRow, CompilationTemplateGroup, CompilationVersion, Knowledgebase, PipelineOperationLog, Task
from tests.support.database import _alembic_config, scratch_database


def test_wiki_migration_preserves_sources_history_and_bindings(tmp_path: Path) -> None:
    cfg = _alembic_config()
    revision = "7d9a219c64be"
    parent = ScriptDirectory.from_config(cfg).get_revision(revision).down_revision
    completed = datetime(2026, 4, 12, 17, 25, 48, 123456)
    session = {"id": "other", "compile_kwd": "artifact_page", "source_doc_ids": ["talk"]}
    draft = {"id": "draft", "compile_kwd": "wiki_page_draft", "wiki_slug_kwd": "planet", "parts": ["immutable"], "source_doc_ids": ["book"]}
    template = {"id": "stable", "kind": "wiki", "name": "artifacts", "config": {"kind": "wiki", "example": "artifacts"}}
    with scratch_database(tmp_path) as engine:
        with Session(engine) as db:
            db.add(Knowledgebase(id="kb", tenant_id="user", name="Reference", created_by="user", embd_id="model", wiki_task_id="job", wiki_task_finish_at=completed))
            db.flush()
            db.add(Task(id="job", task_type="wiki", progress=1.0, doc_id="fake"))
            db.add(
                PipelineOperationLog(
                    id="log",
                    tenant_id="user",
                    kb_id="kb",
                    parser_id="llm",
                    task_type="Wiki",
                    document_name="book",
                    document_suffix="txt",
                    document_type="text",
                    source_from="local",
                    operation_status="done",
                )
            )
            db.add(CompilationTemplateGroup(id="set", tenant_id="user", name="List", scope="dataset", templates=[template]))
            db.add(CompilationRow(tenant_id="user", kb_id="kb", domain="structure", id="other", kind="artifact_page", doc_id="talk", payload=session))
            db.add(CompilationRow(tenant_id="user", kb_id="kb", domain="wiki", id="draft", kind="wiki_page_draft", doc_id="kb", payload=draft))
            db.add(CompilationVersion(id="version", tenant_id="user", kb_id="kb", file_id="draft", author_id="user", message="Notes", snapshot={"text": "artifact_page"}))
            db.commit()
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.downgrade(cfg, parent)
        with engine.begin() as conn:
            assert conn.execute(text("SELECT artifact_task_id, artifact_task_finish_at FROM usr_ai.t_ai_knowledgebases WHERE id='kb'")).one() == ("job", completed)
            assert conn.scalar(text("SELECT task_type FROM usr_ai.t_pipeline_operation_log WHERE id='log'")) == "Artifact"
            assert conn.scalar(text("SELECT task_type FROM usr_ai.t_ai_tasks WHERE id='job'")) == "artifact"
            assert conn.scalar(text("SELECT templates FROM usr_ai.t_ai_compilation_template_groups WHERE id='set'")) == [
                {**template, "kind": "artifacts", "config": {"kind": "artifacts", "example": "artifacts"}}
            ]
            assert conn.scalar(text("SELECT payload FROM usr_ai.t_ai_compilation_rows WHERE domain='artifact' AND kind='artifact_page_draft'")) == {
                "id": "draft",
                "compile_kwd": "artifact_page_draft",
                "artifact_slug_kwd": "planet",
                "parts": ["immutable"],
                "source_doc_ids": ["book"],
            }
            conn.execute(text("UPDATE usr_ai.t_ai_tasks SET progress=0 WHERE id='job'"))
        with pytest.raises(RuntimeError, match="cancel active Wiki jobs"), engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
        with engine.begin() as conn:
            assert "wiki_task_id" not in {column["name"] for column in inspect(conn).get_columns("t_ai_knowledgebases", schema="usr_ai")}
            assert conn.scalar(text("SELECT version_num FROM usr_ai.alembic_version")) == parent
            conn.execute(text("UPDATE usr_ai.t_ai_tasks SET progress=1 WHERE id='job'"))
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, revision)
        with Session(engine) as db:
            kb = db.get(Knowledgebase, "kb")
            assert (kb.wiki_task_id, kb.wiki_task_finish_at) == ("job", completed)
            assert db.get(Task, "job").task_type == "wiki"
            assert db.get(PipelineOperationLog, "log").task_type == "Wiki"
            assert db.get(CompilationTemplateGroup, "set").templates == [template]
            row = db.get(CompilationRow, ("user", "kb", "draft"))
            assert (row.domain, row.kind, row.payload) == ("wiki", "wiki_page_draft", draft)
            assert db.get(CompilationRow, ("user", "kb", "other")).payload == session
            assert db.get(CompilationVersion, "version").snapshot == {"text": "artifact_page"}
