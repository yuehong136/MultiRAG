"""Prove the RAPTOR inventory, selective upgrade and rollback on private PostgreSQL."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Base, CompilationTemplateGroup, Document, Knowledgebase, Task
from scripts.migrate_raptor_settings import DATASET, DOCUMENT, DSN, GROUP, run
from scripts.offline_json_migration import Blocked

pytestmark = pytest.mark.integration


def test_review_and_restore_raptor_settings(pg_scratch_engine: sa.Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = pg_scratch_engine
    Base.metadata.create_all(engine, tables=[model.__table__ for model in (CompilationTemplateGroup, Knowledgebase, Document, Task)])
    database = engine.url.database
    assert database
    tenant, other, group, foreign, kb, doc, task = (uuid4().hex for _ in range(7))
    args = database, tenant
    monkeypatch.setenv(DSN, engine.url.set(drivername="postgresql").render_as_string(hide_password=False))
    backup = tmp_path / "before.json"
    tmp_path.chmod(0o700)
    orders = [2, 4, 5, 10]
    legacy = [{"id": str(n), "kind": "tree", "config": {"raptor": {"tree_order": n, "max_token": 768, "rechunk": False}}} for n in orders]
    opaque = {"id": "private", "kind": "graph", "config": {"tree_order": "keep", "precision": 0}}
    parser = {"raptor": {"clustering_threshold": 0, "clustering_ratio": 0, "extension": "private"}}
    with Session(engine) as db:
        db.add_all(
            [
                CompilationTemplateGroup(id=group, tenant_id=tenant, name="Owned", scope="file", templates=[opaque, *legacy]),
                CompilationTemplateGroup(id=foreign, tenant_id=other, name="Foreign", scope="file", templates=legacy),
                Knowledgebase(id=kb, tenant_id=tenant, created_by=tenant, name="Research", embd_id="controlled", parser_config=parser, raptor_task_id=task),
                Document(id=doc, kb_id=kb, name="notes.txt", type="txt", parser_id="naive", parser_config=parser, created_by=tenant),
                Task(id=task, doc_id="graph_raptor_x", progress=0),
            ]
        )
        db.flush()
        db.execute(sa.text("UPDATE usr_ai.t_ai_compilation_template_groups SET templates=jsonb_set(templates,'{0,config,precision}', '0.12345678901234567890123') WHERE id=:id"), {"id": group})
        db.commit()

    def verify(upgraded: bool) -> None:
        with Session(engine) as reader:
            templates = reader.get(CompilationTemplateGroup, group).templates
            assert templates[0]["config"]["tree_order"] == "keep"
            assert reader.scalar(sa.text("SELECT templates #>> '{0,config,precision}' FROM usr_ai.t_ai_compilation_template_groups WHERE id=:id"), {"id": group}) == "0.12345678901234567890123"
            if upgraded:
                assert templates[1:] == [
                    {"id": str(n), "kind": "tree", "config": {"raptor": {"clustering_threshold": 1 / n, "clustering_ratio": 1, "max_token": 768, "rechunk": False}}} for n in orders
                ]
            else:
                assert templates[1:] == legacy
            assert reader.get(CompilationTemplateGroup, foreign).templates == legacy
            assert reader.get(Knowledgebase, kb).parser_config == reader.get(Document, doc).parser_config == parser

    with pytest.raises(Blocked, match="database mismatch"):
        run(database + "-different", tenant)
    busy = run(*args)
    assert len(busy["blocked"]) == 1 and "active task" in busy["blocked"][0]["reason"]
    with Session(engine) as db:
        db.get(Task, task).progress = 1
        db.commit()
    first = run(*args)
    assert not first["blocked"] and [change["table"] for change in first["changes"]] == [GROUP]
    assert all(value not in json.dumps(first) for value in (kb, group, task, tenant, doc, "private", engine.url.password or "unused"))
    verify(False)
    with pytest.raises(Blocked, match="offline"):
        run(*args, apply=first["digest"], backup=backup)
    with Session(engine) as db:
        db.get(Knowledgebase, kb).parser_config = {"raptor": {"clustering_method": "psi"}}
        db.get(Document, doc).parser_config = {"raptor": {"threshold": 0.1}}
        db.get(CompilationTemplateGroup, group).templates = [{"kind": "tree", "config": {"raptor": {"tree_order": 3}}}]
        db.commit()
    plan = run(*args)
    assert len(plan["blocked"]) == 3 and not plan["changes"]
    with pytest.raises(Blocked, match="ambiguous"):
        run(*args, apply=plan["digest"], backup=backup, writers_stopped=True)
    assert not backup.exists()
    with Session(engine) as db:
        db.get(Knowledgebase, kb).parser_config = parser
        db.get(Document, doc).parser_config = parser
        db.get(CompilationTemplateGroup, group).templates = [opaque, *legacy]
        db.flush()
        db.execute(sa.text("UPDATE usr_ai.t_ai_compilation_template_groups SET templates=jsonb_set(templates,'{0,config,precision}', '0.12345678901234567890123') WHERE id=:id"), {"id": group})
        db.commit()
    with pytest.raises(Blocked, match="stale"):
        run(*args, apply=first["digest"], backup=backup, writers_stopped=True)
    applied = run(*args, apply=run(*args)["digest"], backup=backup, writers_stopped=True)
    assert applied["verified"] == 1 and backup.stat().st_mode & 0o777 == 0o600
    assert not run(*args)["changes"]
    verify(True)
    with pytest.raises(Blocked, match="digest"):
        run(database, other, rollback=applied["rollback_digest"], backup=backup, writers_stopped=True)
    assert run(*args, rollback=applied["rollback_digest"], backup=backup, writers_stopped=True)["verified"] == 1
    verify(False)
    next_backup = tmp_path / "second.json"
    applied = run(*args, apply=run(*args)["digest"], backup=next_backup, writers_stopped=True)
    with Session(engine) as db:
        db.get(CompilationTemplateGroup, group).name = "New revision"
        db.commit()
    with pytest.raises(Blocked, match="concurrent edit"):
        run(*args, rollback=applied["rollback_digest"], backup=next_backup, writers_stopped=True)
    verify(True)


def test_offline_parser_promotion_preserves_zero_and_rolls_back(pg_scratch_engine: sa.Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = pg_scratch_engine
    Base.metadata.create_all(engine, tables=[model.__table__ for model in (CompilationTemplateGroup, Knowledgebase, Document, Task)])
    tenant, other, kb, foreign, doc = (uuid4().hex for _ in range(5))
    database = engine.url.database
    assert database
    args = database, tenant
    monkeypatch.setenv(DSN, engine.url.set(drivername="postgresql").render_as_string(hide_password=False))
    tmp_path.chmod(0o700)
    backup = tmp_path / "verified.json"
    old = {"raptor": {"ext": {"clustering_threshold": 0}, "clustering_ratio": 0, "max_token": 128, "prompt": "private-template", "extension": {"keep": True}}, "chunk_token_num": 768}
    current = {"raptor": {**old["raptor"], "clustering_threshold": 0, "max_token": 512}, "chunk_token_num": 768}
    del current["raptor"]["ext"]
    with Session(engine) as db:
        db.add_all([Knowledgebase(id=key, tenant_id=user, created_by=user, name="Research", embd_id="controlled", parser_config=old) for key, user in [(kb, tenant), (foreign, other)]])
        db.add(Document(id=doc, kb_id=kb, name="notes.txt", type="txt", parser_id="naive", parser_config=old, created_by=tenant))
        db.commit()

    def verify(expected: dict[str, Any]) -> None:
        with Session(engine) as db:
            assert db.get(Knowledgebase, kb).parser_config == db.get(Document, doc).parser_config == expected
            assert db.get(Knowledgebase, foreign).parser_config == old

    first = run(*args)
    assert not first["blocked"] and [change["table"] for change in first["changes"]] == [DATASET, DOCUMENT]
    assert "private-template" not in json.dumps(first)
    verify(old)
    executed = run(*args, apply=first["digest"], backup=backup, writers_stopped=True)
    assert executed["verified"] == 2 and not run(*args)["changes"]
    verify(current)
    assert run(*args, rollback=executed["rollback_digest"], backup=backup, writers_stopped=True)["verified"] == 2
    verify(old)
    for patch in ({"clustering_threshold": 0.1}, {"ext": {"unknown": False}}, {"max_token": True}, {"max_token": -1}, {"tree_builder": "psi"}, {"threshold": 0.4}):
        with Session(engine) as db:
            db.get(Document, doc).parser_config = {"raptor": {**old["raptor"], **patch}}
            db.commit()
        report = run(*args)
        assert len(report["blocked"]) == 1 and report["blocked"][0]["table"] == DOCUMENT
        refused = tmp_path / "refused.json"
        with pytest.raises(Blocked, match="ambiguous"):
            run(*args, apply=report["digest"], backup=refused, writers_stopped=True)
        assert not refused.exists()
        with Session(engine) as db:
            assert db.get(Knowledgebase, kb).parser_config == old
