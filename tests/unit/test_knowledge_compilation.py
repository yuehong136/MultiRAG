"""Exercise the real compilation pipeline against deterministic provider responses."""

import asyncio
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
from core.advanced_rag.knowlege_compile import runner, structure, wiki
from core.svr import knowledge_compilation as worker
from core.utils.compilation_store import CompilationStore, current_store

Row = dict[str, Any]


class Embedding:
    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [[1.0, 0.0] for t in texts], len(texts)


def test_group_validation_and_partial_patch() -> None:
    builtins = builtin_templates()
    assert {item["id"] for item in builtins} == {"tree", "knowledge_graph", "timeline", "page_index", "mind_map", "wiki", "session_graph", "session_essence"}
    for item in builtins:
        GroupCreate(name="test", templates=[{"name": item["display_name"], "kind": item["kind"], "config": item["config"]}])
    tree = {"name": "Tree", "kind": "tree", "config": {"raptor": {"rechunk": True}}}
    with pytest.raises(ValidationError, match="Only one tree"):
        GroupCreate(name="Duplicates", templates=[tree, {**tree, "name": "Tree2"}])
    with pytest.raises(ValidationError, match="wiki"):
        GroupCreate(name="Mixed", templates=[tree, {"name": "Wiki", "kind": "wiki", "config": {}}])
    with pytest.raises(ValidationError, match="kind"):
        GroupCreate(name="Obsolete", templates=[{"name": "Old", "kind": "artifacts", "config": {}}])
    with pytest.raises(ValidationError, match="model ID"):
        GroupCreate(name="Foreign", templates=[{**tree, "config": {"llm_id": "unregistered"}}])
    old = {"pages": [[1, 3]], "extra": {"legacy": True}}
    patch = merge_document_parser_config(old, {"compilation_template_group_id": [" g ", "a", "g"]})
    assert patch == {**old, "compilation_template_group_id": ["g", "a"]}
    assert "compilation_template_group_id" not in old


@pytest.mark.parametrize("config", [{"rechunk": 1}, {"rechunk": None}, {"rechunk": "true"}, {"rechunk_rules": False}, {"rechunk_rules": []}, {"rechunk_rules": None}])
def test_semantic_rechunk_config_types(config: Row) -> None:
    with pytest.raises(ValidationError, match="rechunking"):
        GroupCreate(name="Test", templates=[{"name": "Graph", "kind": "knowledge_graph", "config": config}])


def test_semantic_rechunking_is_independent_of_tree_and_not_an_option_for_conversations() -> None:
    templates = {item["kind"]: item["config"] for item in builtin_templates()}
    enabled = {"rechunk": True, "rechunk_rules": "Keep headings together"}
    for kind in ("tree", "wiki", "empty", "session_graph", "session_essence"):
        with pytest.raises(ValidationError, match="rechunking"):
            GroupCreate(name="Test", templates=[{"name": kind, "kind": kind, "config": {**templates.get(kind, {}), **enabled}}])
    group = GroupCreate(
        name="Test",
        templates=[
            {"name": "Tree", "kind": "tree", "config": {"raptor": {"rechunk": True}}},
            *[{"name": k, "kind": k, "config": {**templates[k], **enabled}} for k in ("timeline", "knowledge_graph", "page_index", "mind_map")],
        ],
    )
    assert "rechunk" not in group.templates[0].config
    assert all(t.config["rechunk"] is True for t in group.templates[1:])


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
    from core.graphrag import utils

    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(utils, "get_llm_cache", lambda *_: None)
    monkeypatch.setattr(utils, "set_llm_cache", lambda *_: None)
    chat = SimpleNamespace(
        llm_name="controlled",
        max_length=8192,
        async_chat=AsyncMock(side_effect=['{"items":[{"name":"Mars","type":"planet"}]}', '{"items":[]}']),
    )
    doc = source("knowledge_graph")
    doc["templates"][0]["config"] = next(template["config"] for template in builtin_templates() if template["id"] == "knowledge_graph")
    store = CompilationStore("t", "kb", doc["chunks"], [])
    with store.activate():
        await worker.compile_structure(store, doc, {"id": "task", "language": "en"}, {"t": chat}, Embedding())
    assert chat.async_chat.await_count == 2 and "Mars" in chat.async_chat.await_args.args[0]
    graphs = [r for r in store.rows.values() if r["knowledge_graph_kwd"] == "graph"]
    assert len(graphs) == 1
    assert {row["compile_kwd"] for row in store.rows.values()} == {"hypergraph"}
    assert graphs[0]["compilation_template_kind_kwd"] == "knowledge_graph"
    assert graphs[0]["template_name"] == "Template"
    entity = json.loads(graphs[0]["content_with_weight"])["entities"][0]
    assert entity["source_chunk_ids"] == ["c1"] and entity["name"] == "Mars"


@pytest.mark.parametrize("language", ["en", "zh"])
async def test_page_index_grounds_compact_parent_and_child_summaries(monkeypatch: pytest.MonkeyPatch, language: str) -> None:
    from core.graphrag import utils

    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(utils, "get_llm_cache", lambda *_: None)
    monkeypatch.setattr(utils, "set_llm_cache", lambda *_: None)
    doc = source("page_index")
    doc["templates"][0]["config"] = next(template["config"] for template in builtin_templates() if template["id"] == "page_index")
    doc["chunks"][0]["content_with_weight"] = "# 1 Market\n## 1.1 Visitors\nIn 2024, 130 visitors arrived in March."
    nodes = [
        {"type": "title", "name": "1 Market", "description": "Visitor totals for the market in 2024."},
        {"type": "title", "name": "1.1 Visitors", "description": "130 visitors arrived in March 2024."},
    ]
    if language == "zh":
        doc["chunks"][0]["content_with_weight"] = "# 第一章 接待情况\n## 第一节 访客\n2024 年 3 月，展馆共接待访客 130 人。"
        doc["chunks"].append({"id": "c2", "doc_id": "document", "content_with_weight": "图注：停车场俯视图。"})
        nodes = [
            {"type": "title", "name": "第一章 接待情况", "description": "本章介绍 2024 年展馆的接待规模。"},
            {"type": "title", "name": "第一节 访客", "description": "2024 年 3 月展馆接待访客 130 人。"},
        ]
    for item in nodes:
        item["source_chunk_ids"] = ["c1"]
    edge = {"type": "include", "source": nodes[0]["name"], "target": nodes[1]["name"], "source_chunk_ids": ["c1"]}

    async def reply(system: str, history: list[dict[str, Any]], **kwargs: Any) -> str:
        if "duplicat" in system.casefold() and "Source Text" not in str(history):
            return json.dumps({"duplicated": False})
        assert "[CHUNK_ID: c1]" in str(history)
        if language == "zh":
            assert "[CHUNK_ID: c2]" in str(history) and "停车场俯视图" in str(history)
        if "Known Entities" in system:
            return json.dumps({"items": [edge]})
        return json.dumps({"items": nodes})

    chat = SimpleNamespace(llm_name="controlled", max_length=8192, async_chat=AsyncMock(side_effect=reply))
    store = CompilationStore("t", "kb", doc["chunks"], [])
    with store.activate():
        await worker.compile_structure(store, doc, {"id": "task", "language": language}, {"t": chat}, Embedding())
    assert chat.async_chat.await_count == 3
    prompt = chat.async_chat.await_args_list[0].args[0]
    assert all(
        text in prompt
        for text in (
            "exact clean heading text",
            "50–100 English words",
            "80–180 Chinese characters",
            "no direct body",
            "Do not invent content",
            "supported heading in source order",
            "source_chunk_ids",
            "`-1`",
            "title|fact|conclusion",
        )
    )
    request = str(chat.async_chat.await_args_list[0].args[1])
    if language == "zh":
        assert "第一节 访客" in request and "访客 130 人" in request
        assert "停车场俯视图" in request and request.count("[END_CHUNK]") == 3
        assert "image captions" in prompt and "do not copy the child" in prompt
    else:
        assert "130 visitors" in request
    edge_prompt = chat.async_chat.await_args_list[1].args[0]
    assert all(node["name"] in edge_prompt for node in nodes)
    assert "exactly one nearest-title parent" in edge_prompt and "Every `source` and `target`" in edge_prompt
    assert all(row["source_chunk_ids"] == ["c1"] for row in store.rows.values() if row["knowledge_graph_kwd"] in {"entity", "relation"})
    (graph,) = [json.loads(row["content_with_weight"]) for row in store.rows.values() if row["knowledge_graph_kwd"] == "graph"]
    assert {entity["name"]: (entity["description"], entity["source_chunk_ids"]) for entity in graph["entities"]} == {node["name"]: (node["description"], ["c1"]) for node in nodes}


async def test_page_index_preserves_unheaded_marker_without_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.graphrag import utils

    monkeypatch.setattr(utils, "get_llm_cache", lambda *_: None)
    monkeypatch.setattr(utils, "set_llm_cache", lambda *_: None)
    config = next(template["config"] for template in builtin_templates() if template["id"] == "page_index")
    marker = {"type": "title", "name": "-1", "description": ""}
    chat = SimpleNamespace(llm_name="controlled", max_length=8192, async_chat=AsyncMock(side_effect=[json.dumps({"items": [marker]}), '{"items":[]}']))
    nodes, edges = await structure._struct_extract_hypergraph("图注：停车场俯视图。", config, chat, "zh")
    assert (nodes, edges) == ([marker], [])
    assert "use `-1` only when no heading is supported" in chat.async_chat.await_args_list[0].args[0]
    assert "is an invalid title" in chat.async_chat.await_args_list[1].args[0]


def test_wiki_links_follow_source_order_and_keep_custom_labels() -> None:
    raw = (
        "[[entity/new-york]] [solar_system](/artifact/kb/concept/solar_system) "
        "[[entity/new-york|纽约市]] [new-york](https://artifact/kb/entity/new-york) "
        "[Custom](./artifact/kb/concept/solar_system) [Luna](kb/concept/luna) "
        "[[concept/deep-space]] [火星](artifact/kb/entity/%E7%81%AB%E6%98%9F)"
    )
    titles = {"entity/new-york": "  New York City  ", "entity/火星": "火星"}
    rendered, links = wiki._wiki_transform_links(raw, "kb", titles)
    assert rendered == (
        "[New York City](artifact/kb/entity/new-york) [Solar System](artifact/kb/concept/solar_system) "
        "[纽约市](artifact/kb/entity/new-york) [New York City](artifact/kb/entity/new-york) "
        "[Custom](artifact/kb/concept/solar_system) [Luna](artifact/kb/concept/luna) "
        "[Deep Space](artifact/kb/concept/deep-space) [火星](artifact/kb/entity/火星)"
    )
    assert links == ["entity/new-york", "concept/solar_system", "concept/luna", "concept/deep-space", "entity/火星"]
    assert wiki._wiki_transform_links(rendered, "kb", titles) == (rendered, links)


def test_wiki_links_escape_planned_title_without_creating_another_link() -> None:
    titles = {"concept/earth": "Earth](outside)\n[Moon"}
    rendered = r"[Earth\](outside) \[Moon](artifact/kb/concept/earth)"
    assert wiki._wiki_transform_links("[[concept/earth]]", "kb", titles) == (rendered, ["concept/earth"])
    assert wiki._wiki_transform_links(rendered, "kb") == (rendered, ["concept/earth"])


@pytest.mark.parametrize(
    "text",
    [
        "[name](artifact/different/entity/name) [name](https://other.invalid/artifact/kb/entity/name)",
        "[name](https://artifact.example/kb/entity/name) [name](https://artifact@other.invalid/kb/entity/name)",
        "[name](//other.invalid/kb/entity/name) [name](file://artifact/kb/entity/name) [malformed](https://[/kb/entity/name)",
        "[id](artifact/kb/entity/id#note) [id](artifact/kb/entity/id?raw=1) [jump](#note) [id](artifact/kb/entity/%FF)",
        "[id](artifact/kb/entity/../id) [id](artifact/kb/entity/%2F) [id](artifact/kb/entity/%252f) [[../foreign]]",
        "![photo](artifact/kb/entity/name) `[[entity/name]]` `[name](artifact/kb/entity/name)`",
        r"\[[entity/name]] \[name](artifact/kb/entity/name) [[ ]] [[missing",
        "```markdown\r\n[[entity/name]]\r\n```\r\n    [[concept/other]]\n",
        "~~~\n[Earth](artifact/kb/concept/earth)\n~~~",
    ],
)
def test_wiki_links_ignore_unrelated_markdown_and_malformed_paths(text: str) -> None:
    assert wiki._wiki_transform_links(text, "kb") == (text, [])


async def test_map_reduce_plan_refine_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    doc = source("wiki")
    config = doc["templates"][0]["config"]
    config.update(mode="topic", instruction="Lead with evidence.\n\nName the mission.", example="## Mars\n\n{latitude}")
    store = CompilationStore("tenant", "kb", doc["chunks"], [])
    extractor = AsyncMock(
        side_effect=[
            {"entities": [{"name": "Mars", "type": "planet", "source_chunk_id": "C1", "description": "A planet"}]},
            {"pages": [{"action": "CREATE", "topic": "Mars", "slug": "concept/mars", "page_type": "concept", "title": "Mars", "entity_names": ["Mars"]}]},
        ]
    )
    monkeypatch.setattr(wiki, "gen_json", extractor)
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="# Mars\n\nA planet. [[concept/space]] [mars](artifact/kb/concept/mars)"))
    with store.activate():
        for _ in range(2):
            await worker.compile_wiki(store, [doc], {"id": "task", "language": "en"}, {doc["id"]: chat}, Embedding(), "test", "")
        page = next(r for r in store.rows.values() if r["compile_kwd"] == "wiki_page")
        page.update(manual_edit=True, content_with_weight=page["content_with_weight"] + " edited")
        await worker.compile_wiki(store, [doc], {"id": "task", "language": "en"}, {doc["id"]: chat}, Embedding(), "test", "")
    assert extractor.await_count == 2
    assert chat.async_chat.await_count == 1
    prompt = chat.async_chat.await_args.args[0]
    assert config["instruction"] in prompt and config["example"] in prompt
    pages = [r for r in store.rows.values() if r["compile_kwd"] == "wiki_page"]
    assert len(pages) == 1
    assert pages[0]["topic_kwd"] == "Mars"
    assert [r["slug_kwd"] for r in store.rows.values() if r["compile_kwd"] == "wiki_page_topic"] == ["topic/mars"]
    assert pages[0]["content_with_weight"].endswith(" edited")
    assert pages[0]["outlinks_kwd"] == ["concept/mars"]
    assert pages[0]["source_doc_ids"] == ["document"]
    assert pages[0]["source_chunk_ids"] == ["c1"]
    assert "Space [Mars](artifact/kb/concept/mars)" in pages[0]["content_with_weight"]
    with store.activate():
        await wiki.wiki_refine_from_plan(chat, Embedding(), "tenant", "kb", example=config["example"], instruction="New guidance")
        assert chat.async_chat.await_count == 2 and "New guidance" in chat.async_chat.await_args.args[0]
        await wiki.wiki_refine_from_plan(chat, Embedding(), "tenant", "kb", example=config["example"], instruction="New guidance")
        assert chat.async_chat.await_count == 2
    assert wiki.WIKI_TEMPLATE_EXAMPLE in wiki._build_refine_writer_system("", "New guidance")
    assert wiki._build_refine_writer_system("  ", "  ") == wiki.WIKI_REFINE_WRITER_SYSTEM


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
    assert doc["navigation"] == ("t", "Solar system")
    merged = rows["tree_chunk"]
    assert merged["q_2_vec"] == [1.0, 0.0] and merged["source_chunk_ids"] == ["c1", "c2"]
    assert merged["content_with_weight"] == "Mars is a planet.\n\nIt has moons."
    assert json.loads(rows["tree"]["content_with_weight"])["entities"][0]["rechunked_chunk_id"] == merged["id"]
    assert all(row["doc_id"] == "document" and row["compilation_template_ids"] == ["t"] for row in rows.values())
    assert list(store.sources.values()) == doc["chunks"]
    children = [row for row in store.rows.values() if row.get("knowledge_graph_kwd") == "relation"]
    assert {(r["from_entity_kwd"], r["to_entity_kwd"]) for r in children} == {("Solar system", "Mars"), ("Solar system", "Orbit")}
    assert all(json.loads(r["content_with_weight"])["type"] == "child" and r["source_chunk_ids"] == [] for r in children)
    entities = {r["name_kwd"]: r for r in store.rows.values() if r.get("knowledge_graph_kwd") == "entity"}
    assert set(entities) == {"solar system", "mars", "orbit"}
    assert entities["mars"]["source_chunk_ids"] == ["c1"] and entities["orbit"]["source_chunk_ids"] == ["c2"]
    for item in [*children, *entities.values()]:
        assert item["compilation_template_ids"] == ["t"] and item["compilation_template_kind_kwd"] == "tree"
        assert item["q_2_vec"] == [1.0, 0.0]


async def test_session_synthesis_is_template_scoped_and_cancellable(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = source("session_graph")
    builtin = {t["kind"]: t["config"] for t in builtin_templates()}
    doc["templates"] = [{"kind": kind, "config": builtin[kind], "id": kind, "name": kind} for kind in ("session_graph", "session_essence")]
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value="Mars is a planet."))
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(structure, "gen_json", AsyncMock(side_effect=[{"items": [{"name": "Mars", "type": "topic"}]}, {"items": []}] * 2))
    monkeypatch.setattr(
        wiki, "gen_json", AsyncMock(return_value={"pages": [{"action": "CREATE", "topic": "Mars", "slug": "topic/mars", "title": "Mars", "page_type": "topic", "entity_names": ["Mars"]}]})
    )
    store = CompilationStore("tenant", "kb", doc["chunks"], [])
    task = {"id": "t", "language": "en"}
    with store.activate():
        await worker.compile_structure(store, doc, task, {t["id"]: chat for t in doc["templates"]}, Embedding())
        assert current_store() is store
        assert {r["compile_kwd"] for r in store.rows.values()} == {"hypergraph", "artifact_page", "essence"}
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
    assert service.load_wiki_presets_from_files() == [{"id": "new", "topic": "space", "instruction": "First\n", "example": ""}]
    source.write_text("page_example: retired")
    assert service.load_wiki_presets_from_files()[0]["example"] == ""
    source.write_text("example: updated")
    assert service.load_wiki_presets_from_files()[0]["example"] == "updated"


def test_wiki_topic_names_and_slugs() -> None:
    assert worker._wiki_topic_from_page({"topic": " ", "title": "  中文  "}) == "中文"
    assert worker._wiki_topic_from_page({"topic": 42, "page_type": "concept"}) == "concept"
    assert worker._wiki_topic_from_page({}, " fallback ") == "fallback"
    assert worker._wiki_topic_slug("Earth & Mars") == "topic/earth-mars"
    assert worker._wiki_topic_slug("中文") == worker._wiki_topic_slug("中文") != worker._wiki_topic_slug("星球")
    assert worker._wiki_topic_slug("x" * 90) == "topic/" + "x" * 80


async def test_runner_bounds_extraction_flushes_and_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.exceptions import TaskCanceledException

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

    async def cleanup(*args: Any, **kwargs: Any) -> int:
        assert merges == [list("01234"), list("5678")]
        return 0

    finish = AsyncMock(side_effect=cleanup)
    monkeypatch.setattr(structure, "cleanup_timeline_isolated_entities", finish)
    correct = AsyncMock(side_effect=lambda rows, *_: rows)
    monkeypatch.setattr(runner, "num_tokens_from_string", lambda _: 12_500)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_DOCS", 5)
    monkeypatch.setattr(structure, "compile_structure_from_text", extract)
    monkeypatch.setattr(structure, "merge_compiled_structures", merge)
    monkeypatch.setattr(structure, "validate_and_correct_chain", correct)
    await runner.run_structure_compile_over_batches([runner.StructureInput(template, chunks, None, "en")], None, "t", "kb", "doc", lambda: False)
    assert batches == [4, 4, 1] and merges == [list("01234"), list("5678")] and correct.await_count == 2
    with pytest.raises(TaskCanceledException):
        await runner.run_structure_compile_over_batches([runner.StructureInput(template, chunks, None, "en")], None, "t", "kb", "doc", lambda: True)
    assert batches == [4, 4, 1]
    finish.assert_awaited_once_with("t", "kb", "doc", compilation_template_id=template["id"])


async def test_runner_limits_completed_backlog_and_serializes_templates(monkeypatch: pytest.MonkeyPatch) -> None:
    slow, full, flush_wait, blocked = (asyncio.Event() for _ in range(4))
    chunks = [{"id": str(i), "content_with_weight": str(i)} for i in range(5)]
    inputs = [runner.StructureInput({"id": key, "kind": "set", "config": {}}, chunks, None, "en") for key in ("A", "B")]
    started: list[str] = []
    writes: list[str] = []
    progress: list[str] = []

    async def extract(batch: list[Row], config: Row, chat: Any, *args: Any, **kwargs: Any) -> list[Row]:
        assert isinstance(chat, structure.PooledChatModel) and chat.priority == 30
        name = kwargs["compilation_template_id"] + batch[0]["id"]
        started.append(name)
        if name == "A0":
            await slow.wait()
        elif name == "A1":
            full.set()
        elif name == "A2":
            blocked.set()
        return [{"id": name}]

    async def merge(rows: list[Row], chat: Any, *args: Any, **kwargs: Any) -> Row:
        assert chat.priority == 20
        if not writes:
            await flush_wait.wait()
        writes.append(rows[0]["id"])
        return {"graphs": 1, "inserted": 1, "updated": 0, "duplicates_dropped": 0}

    monkeypatch.setattr(runner, "num_tokens_from_string", lambda _: 50_000)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_COMPILE_MAX_IN_FLIGHT", 3)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_DOCS", 1)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_IN_FLIGHT", 2)
    monkeypatch.setattr(structure, "compile_structure_from_text", extract)
    monkeypatch.setattr(structure, "merge_compiled_structures", merge)
    work = asyncio.create_task(runner.run_structure_compile_over_batches(inputs, None, "tenant", "kb", "doc", lambda: False, progress.append))
    try:
        async with asyncio.timeout(5):
            await full.wait()
            await asyncio.sleep(0)
            assert started == ["A0", "B0", "A1"] and not writes
            slow.set()
            await blocked.wait()
            await asyncio.sleep(0)
            assert len(started) == 5 and not writes
            flush_wait.set()
            await work
    finally:
        slow.set()
        flush_wait.set()
        await asyncio.gather(work, return_exceptions=True)
    assert writes == [f"{key}{i}" for i in range(5) for key in ("A", "B")]
    assert len(progress) == len(writes)


@pytest.mark.parametrize("failure", ["late-extraction", "merge", "cancel", "task-cancel"])
async def test_runner_drains_owned_tasks_while_head_is_stalled(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    started, release, canceled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    inputs = [runner.StructureInput({"id": "t", "kind": "set", "config": {}}, [{"id": k, "content_with_weight": k} for k in ("a", "b", "c")], None, "en")]
    running: set[str] = set()

    async def extract(batch: list[Row], *args: Any, **kwargs: Any) -> list[Row]:
        name = batch[0]["id"]
        running.add(name)
        try:
            if name == "c":
                started.set()
                if failure == "late-extraction":
                    raise RuntimeError("extraction failed")
            if failure != "merge" or name != "a":
                await release.wait()
            return batch
        finally:
            running.remove(name)

    monkeypatch.setattr(runner, "num_tokens_from_string", lambda _: 50_000)
    monkeypatch.setattr(runner, "DOC_STRUCTURE_MERGE_MAX_DOCS", 1)
    monkeypatch.setattr(structure, "compile_structure_from_text", extract)
    monkeypatch.setattr(structure, "merge_compiled_structures", AsyncMock(side_effect=RuntimeError("merge failed")))
    work = asyncio.create_task(runner.run_structure_compile_over_batches(inputs, None, "tenant", "kb", "doc", canceled.is_set))
    try:
        async with asyncio.timeout(3):
            await started.wait()
            if failure == "task-cancel":
                work.cancel()
            if failure == "cancel":
                canceled.set()
            with pytest.raises({"task-cancel": asyncio.CancelledError, "cancel": worker.TaskCanceledException}.get(failure, RuntimeError)):
                await work
            assert not running
    finally:
        release.set()
        await asyncio.gather(work, return_exceptions=True)


def test_load_chunks_filters_previously_compiled_rows_before_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    def chunks(*args: Any, **kwargs: Any) -> list[Row]:
        assert kwargs["retrieve_all"] and "compile_kwd" in kwargs["fields"]
        base = {"doc_id": "doc", "content_with_weight": "text"}
        return [{**base, "id": "source"}, {**base, "id": "index", "compile_kwd": "timeline"}, {**base, "id": "disabled", "available_int": 0}, {**base, "id": "other", "doc_id": "foreign"}]

    from common import settings

    monkeypatch.setitem(vars(settings), "retriever", SimpleNamespace(chunk_list=chunks))
    assert worker.load_chunks("tenant", "kb", "doc") == [{"id": "source", "doc_id": "doc", "content_with_weight": "text"}]


async def test_chain_timeout_retains_prepared_rows_and_drains_the_validator(monkeypatch: pytest.MonkeyPatch) -> None:
    drained = asyncio.Event()
    rows = [{"id": "one", "content_with_weight": "one"}]

    async def stalled(*_: Any) -> list[Row]:
        try:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")
        finally:
            drained.set()

    merge = AsyncMock(return_value={"graphs": 1, "inserted": 1, "updated": 0, "duplicates_dropped": 0})
    monkeypatch.setattr(runner, "STRUCTURE_CHAIN_CORRECTION_TIMEOUT_S", 0.01)
    monkeypatch.setattr(structure, "compile_structure_from_text", AsyncMock(return_value=rows))
    monkeypatch.setattr(structure, "validate_and_correct_chain", stalled)
    monkeypatch.setattr(structure, "merge_compiled_structures", merge)
    item = runner.StructureInput(source("timeline")["templates"][0], rows, None, "en")
    with CompilationStore("t", "kb", [], []).activate():
        await runner.run_structure_compile_over_batches([item], None, "t", "kb", "doc", lambda: False)
    assert drained.is_set() and merge.await_count == 1 and merge.await_args.args[0] == rows


@pytest.mark.parametrize("field", ["compilation_template_group_id", "compilation_template_id", "builtin_compiler_id"])
def test_compiler_single_source(field: str) -> None:
    from api.utils.compiler_selector import compiler_selection
    from core.flow.compiler.compiler import CompilerParam

    params = CompilerParam()
    params.update({field: "  g  ", "llm_id": "controlled"})
    params.check()
    assert compiler_selection(vars(params)).parameters() == {field: "g"}
    for invalid in (None, "", " ", ["g"], ["g", "h"], 1, False):
        params = CompilerParam()
        params.update({field: invalid})
        with pytest.raises(ValueError, match="Compiler selection"):
            params.check()


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        {"compilation_template_group_id": "g", "compilation_template_id": "t"},
        {"compilation_template_id": "t", "builtin_compiler_id": "tree"},
        {"compilation_template_group_ids": ["g"]},
        {"compilation_template_group_ids": "g"},
        {"compilation_template_id": "t", "group_ids": []},
        {"compilation_template_ids": ["t"]},
        {"builtin_compiler_id": "tree", "variant": "tree"},
    ],
)
def test_compiler_rejects_ambiguous_and_retired_sources(invalid: dict[str, Any]) -> None:
    from core.flow.compiler.compiler import CompilerParam

    params = CompilerParam()
    params.update(invalid)
    with pytest.raises(ValueError, match="Compiler selection"):
        params.check()


def test_compiler_model_may_be_omitted_without_skipping_other_validation() -> None:
    from core.flow.compiler.compiler import CompilerParam

    params = CompilerParam()
    params.update({"compilation_template_group_id": "file"})
    params.check()
    assert params.llm_id == ""
    for invalid in (" ", False, 123):
        params.llm_id = invalid
        with pytest.raises(ValueError, match="model reference"):
            params.check()
    params.llm_id = ""
    params.max_tokens = -1
    with pytest.raises(ValueError):
        params.check()


def test_entity_projection_preserves_payload_and_relation_identity_after_merging() -> None:
    payload = {"name": "Mixed Case", "mention_count": "5", "description": "A useful subject"}
    doc = structure._structure_row(payload, "list", "doc", ["c1"], [1.0, 0.0], "entity", compilation_template_id="key")
    assert (doc["name_kwd"], doc["mention_count_int"]) == ("mixed case", 5)
    assert json.loads(doc["content_with_weight"]) == payload
    updated = structure._rebuild_structure_row({"name": "New", "mention_count": 7}, doc, [1.0, 0.0], ["c1", "c2"])
    assert (updated["name_kwd"], updated["mention_count_int"]) == ("new", 7)
    assert updated["compilation_template_ids"] == ["key"] and updated["source_chunk_ids"] == ["c1", "c2"]
    assert structure._struct_graph_entity({"name": "Old", "discription": "formerly", "mention_count": "bad"}) == {
        "name": "Old",
        "description": "formerly",
        "mention_count": 1,
        "type": "other",
        "aliases": [],
        "source_chunk_ids": [],
    }
    edge = structure._structure_row({"from": "A", "to": "B"}, "list", "doc", ["c1"], [1.0, 0.0], "relation")
    changed = structure._rebuild_structure_row({"source": "X", "target": "Y"}, edge, [0.0, 1.0], ["c1"])
    assert "name_kwd" not in changed
    assert (changed["from_entity_kwd"], changed["to_entity_kwd"]) == ("A", "B")
    assert wiki._wiki_type_rules([{"type": "person", "description": "full name"}]) == "type: person\n  - description: full name"


async def test_runner_uses_each_models_context_and_reserves_graph_output_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    lengths = [500, 524, 600, 425, 2050, 50]
    chunks = [{"id": str(i), "content_with_weight": str(value)} for i, value in enumerate(lengths)]
    inputs = []
    batches: dict[str, list[str]] = {}
    for key, kind, limit in [("A", "page_index", 1024), ("B", "timeline", 4096), ("C", "knowledge_graph", 4096), ("D", "mind_map", None)]:
        inputs.append(runner.StructureInput({"id": key, "kind": kind, "config": {"kind": kind}}, chunks, SimpleNamespace(max_length=limit), "en"))
        batches[key] = []

    async def extract(batch: list[Row], *args: Any, **kwargs: Any) -> list[Row]:
        batches[kwargs["compilation_template_id"]].append("".join(item["id"] for item in batch))
        return batch

    async def merge(rows: list[Row], *args: Any, **kwargs: Any) -> Row:
        assert [r["id"] for r in rows] == list("012345")
        return {"graphs": 1, "inserted": len(rows), "updated": 0, "duplicates_dropped": 0}

    monkeypatch.setattr(runner, "num_tokens_from_string", int)
    monkeypatch.setattr(structure, "compile_structure_from_text", extract)
    monkeypatch.setattr(structure, "merge_compiled_structures", merge)
    monkeypatch.setattr(structure, "validate_and_correct_chain", AsyncMock(side_effect=lambda rows, *_: rows))
    monkeypatch.setattr(structure, "cleanup_timeline_isolated_entities", AsyncMock())
    await runner.run_structure_compile_over_batches(inputs, None, "t", "kb", "doc", lambda: False)
    assert batches == {"A": ["01", "2", "3", "4", "5"], "B": ["012", "3", "4", "5"], "C": ["012", "3", "4", "5"], "D": ["012345"]}
    inputs[0].chunks = [{"id": "empty", "content_with_weight": "  "}]
    with pytest.raises(ValueError, match="No compiled structure"):
        await runner.run_structure_compile_over_batches(inputs[:1], None, "t", "kb", "doc", lambda: False)


def test_wiki_render_limits_only_internal_targets_to_the_actual_publication() -> None:
    literal = "[other](artifact/elsewhere/entity/gone) [site](https://example.org/x) \x60[[entity/gone]]\x60\n~~~\n[[entity/gone]]\n~~~"
    raw = "[[entity/red-dwarf]] [[entity/gone|Old]] [More](artifact/kb/entity/gone) [[entity/stars]] [[entity/stars|Night]] " + literal
    titles = {"entity/red-dwarf": "Red Dwarf", "entity/stars": "Stars"}
    cleaned = "Red Dwarf Old More [Stars](artifact/kb/entity/stars) [Night](artifact/kb/entity/stars) " + literal
    assert wiki._wiki_transform_links(raw, "kb", titles, valid_slugs={"entity/stars"}) == (cleaned, ["entity/stars"])
    assert wiki._wiki_transform_links(cleaned, "kb", titles, valid_slugs={"entity/stars"}) == (cleaned, ["entity/stars"])
    assert wiki._wiki_transform_links(raw, "kb", titles, valid_slugs=set()) == ("Red Dwarf Old More Stars Night " + literal, [])
    assert wiki._wiki_transform_links(raw, "kb", titles)[1] == ["entity/red-dwarf", "entity/gone", "entity/stars"]
