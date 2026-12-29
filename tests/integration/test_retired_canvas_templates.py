import json
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from api.db import init_data
from api.db.db_models import Base, CanvasTemplate

pytestmark = pytest.mark.integration


def test_seed_retires_only_known_builtin_templates(pg_scratch_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Base.metadata.create_all(pg_scratch_engine, tables=[CanvasTemplate.__table__])
    folder = tmp_path / "agent" / "templates"
    folder.mkdir(parents=True)
    monkeypatch.setattr(init_data, "get_project_base_directory", lambda: str(tmp_path))
    retired = [
        {"id": key, "title": title, "canvas_category": "agent_canvas"}
        for key, title in [("old", {"en": "Original"}), ("changed", {"en": "Original"}), ("current", {"en": "Current"}), ("legacy", "Legacy title")]
    ]
    manifest = folder.parent / "retired_templates.json"
    manifest.write_text(json.dumps(retired), encoding="utf-8")
    template = folder / "current.json"
    with Session(pg_scratch_engine) as writer:
        writer.add(CanvasTemplate(id="local-retirement-fixture", title={"en": "Local"}))
        for row in retired:
            writer.add(CanvasTemplate(**(row | {"title": {"en": "Local"}} if row["id"] == "changed" else row)))
        writer.commit()
        init_data.add_graph_templates(writer)
        with Session(pg_scratch_engine) as reader:
            assert reader.get(CanvasTemplate, "old") is not None
        template.write_text(json.dumps({"id": "current", "title": {"en": "Current"}, "dsl": {"version": 2}}), encoding="utf-8")
        init_data.add_graph_templates(writer)
        init_data.add_graph_templates(writer)
        manifest.write_text('[{"id":"local-retirement-fixture"}]', encoding="utf-8")
        template.write_text(json.dumps({"id": "current", "title": {"en": "Current"}, "dsl": {"version": 3}}), encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid retired template"):
            init_data.add_graph_templates(writer)
    with Session(pg_scratch_engine) as reader:
        assert reader.get(CanvasTemplate, "old") is None
        assert reader.get(CanvasTemplate, "legacy") is None
        assert reader.get(CanvasTemplate, "changed").title == {"en": "Local"}
        assert reader.get(CanvasTemplate, "local-retirement-fixture").title == {"en": "Local"}
        assert reader.get(CanvasTemplate, "current").dsl == {"version": 2}


def test_compiler_catalogue_is_reusable_without_tenant_ids(pg_scratch_engine: Engine) -> None:
    from api.utils.compiler_selector import validate_compiler_selectors
    from api.utils.document_pipeline_validation import validate_document_pipeline

    Base.metadata.create_all(pg_scratch_engine, tables=[CanvasTemplate.__table__])
    with Session(pg_scratch_engine) as writer:
        init_data.add_graph_templates(writer)
        init_data.add_graph_templates(writer)
    with Session(pg_scratch_engine) as reader:
        template = reader.get(CanvasTemplate, "document-compiler")
        assert template.canvas_category == "dataflow_canvas"
        assert reader.get(CanvasTemplate, "47").dsl != template.dsl
        validate_compiler_selectors(template.dsl, required=True)
        validate_document_pipeline(template.dsl)
        nodes = template.dsl["components"]
        key = nodes["TokenChunker:SixApplesFall"]["downstream"][0]
        compiler = nodes[key]["obj"]
        assert compiler["component_name"] == "Compiler"
        assert compiler["params"] == {"builtin_compiler_id": "knowledge_graph", "llm_id": "", "outputs": {"chunks": {"type": "Array<Object>", "value": []}}}
        node = next(node for node in template.dsl["graph"]["nodes"] if node["id"] == key)
        assert node["type"] == "contextNode" and node["data"]["form"] == compiler["params"]
