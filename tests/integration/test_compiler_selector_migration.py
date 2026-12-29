"""Exercise transactional migration and rollback on a disposable PostgreSQL database."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Base, CanvasTemplate, CompilationTemplateGroup, Document, Knowledgebase, Task, UserCanvas, UserCanvasVersion
from scripts.migrate_compiler_selectors import DSN, GROUP_FIELD, OLD, Blocked, run

pytestmark = pytest.mark.integration


def test_offline_compiler_upgrade_and_rollback(pg_scratch_engine: sa.Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = pg_scratch_engine
    tables = [model.__table__ for model in (UserCanvas, CanvasTemplate, UserCanvasVersion, CompilationTemplateGroup, Knowledgebase, Document, Task)]
    Base.metadata.create_all(engine, tables=tables)
    database = engine.url.database
    assert database
    tenant, other, canvas, group, kb, doc, other_canvas, version, task, global_template = (uuid4().hex for _ in range(10))
    args = (database, tenant)
    monkeypatch.setenv(DSN, engine.url.set(drivername="postgresql").render_as_string(hide_password=False))
    backup = tmp_path / "private.json"
    tmp_path.chmod(0o700)
    legacy = {OLD: [group, group]}
    selected = {GROUP_FIELD: group}

    def dsl(params: dict[str, Any]) -> dict[str, Any]:
        return {"components": {"Compiler:x": {"obj": {"component_name": "Compiler", "params": params}}}, "graph": {"nodes": [{"id": "Compiler:x", "data": {"label": "Compiler", "form": params}}]}}

    def settings(params: dict[str, Any]) -> dict[str, Any]:
        return {"Compiler:x": params, GROUP_FIELD: [group, "another-default"], "other": {"kind": "opaque"}}

    with Session(engine) as db:
        db.add_all(
            [
                UserCanvas(id=canvas, user_id=tenant, title="Private", canvas_category="dataflow_canvas", dsl=dsl(legacy)),
                UserCanvas(id=other_canvas, user_id=other, title="Other", canvas_category="dataflow_canvas", dsl=dsl(legacy)),
                CanvasTemplate(id=global_template, title={"en": "Historical"}, canvas_category="dataflow_canvas", dsl=dsl(legacy)),
                UserCanvasVersion(id=version, user_canvas_id=canvas, dsl=dsl(legacy), release=True),
                CompilationTemplateGroup(id=group, tenant_id=tenant, name="Owned", scope="file", templates=[{"id": "leaf", "kind": "tree", "config": {}}]),
                Knowledgebase(id=kb, tenant_id=tenant, created_by=tenant, name="Research", embd_id="controlled", pipeline_id=canvas, parser_config=settings(legacy)),
                Document(id=doc, kb_id=kb, name="notes.txt", type="txt", parser_id="naive", parser_config=settings(legacy), created_by=tenant, pipeline_id=None),
            ]
        )
        db.commit()

    def verify(expected: dict[str, Any]) -> None:
        with Session(engine) as reader:
            assert reader.get(UserCanvas, canvas).dsl == dsl(expected)
            assert reader.get(Knowledgebase, kb).parser_config == settings(expected)
            assert reader.get(Document, doc).parser_config == settings(expected)
            assert reader.get(UserCanvas, other_canvas).dsl == dsl(legacy)
            assert reader.get(UserCanvasVersion, version).dsl == dsl(legacy)
            assert reader.get(CanvasTemplate, global_template).dsl == dsl(legacy)

    verify(legacy)
    with pytest.raises(Blocked, match="database mismatch"):
        run(database + "-different", tenant)
    assert run(database, other)["blocked"][0]["reason"].startswith("group missing")
    first = run(*args)
    assert len(first["changes"]) == 3 and not first["blocked"] and len(first["retained"]) >= 2
    assert all(identifier not in json.dumps(first) for identifier in (canvas, doc, kb, group, tenant))
    verify(legacy)
    with pytest.raises(Blocked, match="offline"):
        run(*args, apply=first["digest"], backup=backup)
    with Session(engine) as db:
        db.get(Document, doc).parser_config = settings({OLD: ["other", group]})
        db.commit()
    plan = run(*args)
    assert plan["blocked"] and not backup.exists()
    with pytest.raises(Blocked, match="ambiguous"):
        run(*args, apply=plan["digest"], backup=backup, writers_stopped=True)
    with Session(engine) as db:
        assert db.get(UserCanvas, canvas).dsl == dsl(legacy)
        db.get(Document, doc).parser_config = settings(legacy)
        db.add(Task(id=task, doc_id=doc, progress=0))
        db.commit()
    assert any("active task" in item["reason"] for item in run(*args)["blocked"])
    with Session(engine) as db:
        db.get(Task, task).progress = 1
        db.commit()
    with pytest.raises(Blocked, match="stale"):
        run(*args, apply=first["digest"], backup=backup, writers_stopped=True)
    backup.write_text("preserve")
    with pytest.raises(FileExistsError):
        run(*args, apply=run(*args)["digest"], backup=backup, writers_stopped=True)
    assert backup.read_text() == "preserve"
    verify(legacy)
    backup.unlink()
    applied = run(*args, apply=run(*args)["digest"], backup=backup, writers_stopped=True)
    assert applied["verified"] == 3 and backup.stat().st_mode & 0o777 == 0o600
    assert not run(*args)["changes"]
    verify(selected)
    with pytest.raises(Blocked, match="digest"):
        run(*args, rollback="wrong", backup=backup, writers_stopped=True)
    assert run(*args, rollback=applied["rollback_digest"], backup=backup, writers_stopped=True)["verified"] == 3
    verify(legacy)
    second = tmp_path / "next.json"
    applied = run(*args, apply=run(*args)["digest"], backup=second, writers_stopped=True)
    with Session(engine) as db:
        db.get(Document, doc).name = "Newer editing session"
        db.commit()
    with pytest.raises(Blocked, match="concurrent"):
        run(*args, rollback=applied["rollback_digest"], backup=second, writers_stopped=True)
    verify(selected)
