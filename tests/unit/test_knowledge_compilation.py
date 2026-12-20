"""Exercise the real compilation pipeline against deterministic provider responses."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from api.db.services.compilation_template_group_service import GroupCreate, builtin_templates
from api.utils.document_parser_config import merge_document_parser_config
from common.doc_store.doc_store_base import MatchDenseExpr, OrderByExpr
from common.misc_utils import thread_pool_exec
from core.advanced_rag.knowlege_compile import structure, wiki
from core.svr import knowledge_compilation as worker
from core.utils.compilation_store import CompilationStore, current_store

Row = dict[str, Any]


class Embedding:
    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [[1.0, 0.0] for t in texts], len(texts)


def test_group_validation_and_partial_patch() -> None:
    builtins = builtin_templates()
    assert {item["id"] for item in builtins} == {"tree", "knowledge_graph", "timeline", "page_index", "mind_map", "empty", "wiki", "session_graph", "session_essence"}
    for item in builtins:
        if item["kind"] == "empty":
            continue
        GroupCreate(name="test", templates=[{"name": item["display_name"], "kind": item["kind"], "config": item["config"]}])
    tree = {"name": "Tree", "kind": "tree", "config": {"raptor": {"rechunk": True}}}
    with pytest.raises(ValidationError, match="Only one tree"):
        GroupCreate(name="Duplicates", templates=[tree, {**tree, "name": "Tree2"}])
    with pytest.raises(ValidationError, match="artifacts"):
        GroupCreate(name="Mixed", templates=[tree, {"name": "Artifact", "kind": "artifacts", "config": {}}])
    with pytest.raises(ValidationError, match="model ID"):
        GroupCreate(name="Foreign", templates=[{**tree, "config": {"llm_id": "unregistered"}}])
    old = {"pages": [[1, 3]], "extra": {"legacy": True}}
    patch = merge_document_parser_config(old, {"compilation_template_group_id": [" g ", "a", "g"]})
    assert patch == {**old, "compilation_template_group_id": ["g", "a"]}
    assert "compilation_template_group_id" not in old


async def test_isolated_workspace_does_not_write_source_rows() -> None:
    store = CompilationStore("tenant", "kb", [{"id": "c", "doc_id": "d"}], [])
    with store.activate():
        assert await thread_pool_exec(current_store) is store
        with pytest.raises(PermissionError):
            store.get("c", "kb", ["foreign"])
        with pytest.raises(ValueError):
            store.insert([{"id": "c", "compile_kwd": "tree"}], "kb", "kb")
        for key, vec in (("e1", [0.0, 1.0]), ("e2", [1.0, 0.0])):
            store.insert([{"id": key, "compile_kwd": "timeline", "compilation_template_ids": ["t"], "q_2_vec": vec}], "kb", "kb")
        dense = MatchDenseExpr("q_2_vec", [1.0, 0.0], "float", "cosine", 1, {"similarity": 0.8})
        results = store.search([], [], {"compilation_template_ids": ["t"]}, [dense], OrderByExpr(), 0, 1, "kb", ["kb"])
        assert store.get_fields(results, ["_score"]) == {"e2": {"_score": 1.0}}
        assert store.delete({"id": "c"}, "kb", "kb") == 0
        assert store.get("c", "kb", ["kb"]) == {"id": "c", "doc_id": "d"}
    with pytest.raises(LookupError):
        current_store()


def source(kind: str) -> Row:
    return {
        "id": "document",
        "name": "Guide",
        "chunks": [{"id": "c1", "doc_id": "document", "content_with_weight": "Mars is a planet."}],
        "templates": [{"name": "Template", "id": "t", "kind": kind, "config": {"kind": kind}}],
    }


async def test_structure_links_source_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=[{"items": [{"name": "Mars", "type": "planet"}]}, {"items": []}]))
    doc = source("knowledge_graph")
    store = CompilationStore("t", "kb", doc["chunks"], [])
    with store.activate():
        await worker.compile_structure(store, doc, {"id": "task", "language": "en"}, {"t": SimpleNamespace(max_length=8192)}, Embedding())
    graphs = [r for r in store.rows.values() if r["knowledge_graph_kwd"] == "graph"]
    assert len(graphs) == 1
    assert graphs[0]["compilation_template_kind_kwd"] == "knowledge_graph"
    assert graphs[0]["template_name"] == "Template"
    entity = json.loads(graphs[0]["content_with_weight"])["entities"][0]
    assert entity["source_chunk_ids"] == ["c1"] and entity["name"] == "Mars"


async def test_map_reduce_plan_refine_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    doc = source("artifacts")
    store = CompilationStore("tenant", "kb", doc["chunks"], [])
    extractor = AsyncMock(
        side_effect=[
            {"entities": [{"name": "Mars", "type": "planet", "source_chunk_id": "C1", "description": "A planet"}]},
            {"pages": [{"slug": "concept/mars", "page_type": "concept", "title": "Mars", "entity_names": ["Mars"]}]},
        ]
    )
    monkeypatch.setattr(wiki, "gen_json", extractor)
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="# Mars\n\nA planet. [[concept/space]]"))
    with store.activate():
        for _ in range(2):
            await worker.compile_artifacts(store, [doc], {"id": "task", "language": "en"}, {"t": chat}, Embedding(), "test", "")
        page = next(r for r in store.rows.values() if r["compile_kwd"] == "artifact_page")
        page.update(manual_edit=True, content_with_weight=page["content_with_weight"] + " edited")
        await worker.compile_artifacts(store, [doc], {"id": "task", "language": "en"}, {"t": chat}, Embedding(), "test", "")
    assert extractor.await_count == 2
    assert chat.async_chat.await_count == 1
    pages = [r for r in store.rows.values() if r["compile_kwd"] == "artifact_page"]
    assert len(pages) == 1
    assert pages[0]["topic_kwd"] == "Mars"
    assert [r["slug_kwd"] for r in store.rows.values() if r["compile_kwd"] == "artifact_page_topic"] == ["topic/mars"]
    assert pages[0]["content_with_weight"].endswith(" edited")
    assert pages[0]["outlinks_kwd"] == ["concept/space"]
    assert pages[0]["source_doc_ids"] == ["document"]
    assert pages[0]["source_chunk_ids"] == ["c1"]
    assert "(artifact/kb/concept/space)" in pages[0]["content_with_weight"]


async def test_tree_navigation_and_cluster_vectors_share_the_template_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    doc = source("tree")
    doc["templates"][0]["config"]["raptor"] = {"rechunk": True}
    doc["chunks"].append({"id": "c2", "doc_id": "document", "content_with_weight": "It has moons."})
    root = {"title": "Solar system", "children": [{"title": "Orbit", "source_chunk_ids": ["c2"]}, {"title": "Mars", "source_chunk_ids": ["c1"]}]}
    monkeypatch.setattr(worker.Raptor, "__call__", AsyncMock(return_value=root))
    store = CompilationStore("t", "kb", doc["chunks"], [])
    with store.activate():
        await worker.compile_structure(store, doc, {"id": "task", "language": "en"}, {"t": SimpleNamespace(max_length=8192)}, Embedding())
    rows = {row["compile_kwd"]: row for row in store.rows.values()}
    assert rows["dataset_nav"]["md_with_weight"] == "- **document**: Solar system"
    merged = rows["tree_chunk"]
    assert merged["q_2_vec"] == [1.0, 0.0] and merged["source_chunk_ids"] == ["c1", "c2"]
    assert merged["content_with_weight"] == "Mars is a planet.\n\nIt has moons."
    assert json.loads(rows["tree"]["content_with_weight"])["entities"][0]["rechunked_chunk_id"] == merged["id"]
    assert all(row["doc_id"] == "document" and row["compilation_template_ids"] == ["t"] for row in rows.values())
    assert list(store.sources.values()) == doc["chunks"]


async def test_session_synthesis_is_template_scoped_and_cancellable(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = source("session_graph")
    builtin = {t["kind"]: t["config"] for t in builtin_templates()}
    doc["templates"] = [{"kind": kind, "config": builtin[kind], "id": kind, "name": kind} for kind in ("session_graph", "session_essence")]
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="Mars is a planet."))
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=[{"items": [{"name": "Mars", "type": "topic"}]}, {"items": []}] * 2))
    monkeypatch.setattr(wiki, "gen_json", AsyncMock(return_value={"pages": [{"slug": "topic/mars", "title": "Mars", "page_type": "topic", "entity_names": ["Mars"]}]}))
    store = CompilationStore("tenant", "kb", doc["chunks"], [])
    task = {"id": "t", "language": "en"}
    with store.activate():
        await worker.compile_structure(store, doc, task, {t["id"]: chat for t in doc["templates"]}, Embedding())
        assert current_store() is store
        assert {r["compile_kwd"] for r in store.rows.values()} == {"timeline", "artifact_page", "essence"}
        (article,) = [r for r in store.rows.values() if r["compile_kwd"] == "artifact_page"]
        assert article["slug_kwd"].startswith("topic/mars-") and article["compilation_template_ids"] == ["session_graph"]
        (summary,) = [r for r in store.rows.values() if r["compile_kwd"] == "essence"]
        assert summary["source_chunk_ids"] == ["c1"] and summary["doc_id"] == "document"
        assert summary["q_2_vec"] == [1.0, 0.0] and summary["compilation_template_ids"] == ["session_essence"]
        assert "Mars is a planet." in summary["content_with_weight"]
        assert "executive summary" in str(chat.async_chat.call_args_list)
        monkeypatch.setattr(worker, "has_canceled", Mock(side_effect=[False, True]))
        with pytest.raises(worker.TaskCanceledException):
            await worker.synthesize_graph(store, doc, task, doc["templates"][1], chat, Embedding())
        assert current_store() is store and chat.async_chat.await_count == 2


@pytest.mark.parametrize("config", [{"enabled": "true"}, {"enabled": True}, {"enabled": True, "compile_kwd": "skill", "example": "brief"}])
def test_invalid_synthesis_settings(config: Row) -> None:
    with pytest.raises(ValidationError, match="synthesis"):
        GroupCreate(name="Test", templates=[{"name": "Test", "kind": "session_essence", "config": {"kind": "knowledge_graph", "synthesis": config}}])


def test_wiki_presets_are_file_backed_and_isolate_invalid_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services import compilation_template_group_service as service

    monkeypatch.setattr(service, "TEMPLATES_DIR", tmp_path)
    assert service.load_wiki_presets_from_files() == []
    directory = tmp_path / "wiki"
    directory.mkdir()
    source = directory / "new.yml"
    source.write_text('topic: " space "\ninstruction: |\n  First\n')
    (directory / "bad.yaml").write_text("[broken")
    (directory / "list.yaml").write_text("[]")
    (directory / "ignored.txt").write_text("topic: ignored")
    assert service.load_wiki_presets_from_files() == [{"id": "new", "topic": "space", "instruction": "First\n", "page_example": ""}]
    source.write_text("page_example: updated")
    assert service.load_wiki_presets_from_files()[0]["page_example"] == "updated"


def test_wiki_topic_names_and_slugs() -> None:
    assert worker._wiki_topic_from_page({"topic": " ", "title": "  中文  "}) == "中文"
    assert worker._wiki_topic_from_page({"topic": 42, "page_type": "concept"}) == "concept"
    assert worker._wiki_topic_from_page({}, " fallback ") == "fallback"
    assert worker._wiki_topic_slug("Earth & Mars") == "topic/earth-mars"
    assert worker._wiki_topic_slug("中文") == worker._wiki_topic_slug("中文") != worker._wiki_topic_slug("星球")
    assert worker._wiki_topic_slug("x" * 90) == "topic/" + "x" * 80


async def test_runner_bounds_extraction_flushes_and_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.exceptions import TaskCanceledException
    from core.advanced_rag.knowlege_compile import runner

    chunks = [{"id": str(i), "content_with_weight": str(i)} for i in range(9)]
    template = source("timeline")["templates"][0]
    batches: list[int] = []
    merges: list[list[str]] = []

    async def extract(rows: list[Row], *args: Any, **kwargs: Any) -> list[Row]:
        batches.append(len(rows))
        return rows

    async def merge(rows: list[Row], *args: Any, **kwargs: Any) -> Row:
        merges.append([row["id"] for row in rows])
        return {"graphs": 1, "inserted": len(rows), "updated": 0, "duplicates_dropped": 0}

    correct = AsyncMock(side_effect=lambda rows, *_: rows)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_DOCS", 5)
    monkeypatch.setattr(structure, "compile_structure_from_text", extract)
    monkeypatch.setattr(structure, "merge_compiled_structures", merge)
    monkeypatch.setattr(structure, "validate_and_correct_chain", correct)
    await runner.run_structure_compile_over_batches(chunks, template, None, None, "t", "kb", "doc", "en", lambda: False)
    assert batches == [4, 4, 1] and merges == [list("01234"), list("5678")] and correct.await_count == 2
    with pytest.raises(TaskCanceledException):
        await runner.run_structure_compile_over_batches(chunks, template, None, None, "t", "kb", "doc", "en", lambda: True)
    assert batches == [4, 4, 1]
