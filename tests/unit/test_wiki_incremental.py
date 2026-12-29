"""Incremental Wiki through the registered worker, including evidence and negative paths."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.advanced_rag.knowlege_compile import wiki
from core.advanced_rag.knowlege_compile import wiki_incremental as incremental
from core.svr import knowledge_compilation as worker
from core.utils.compilation_store import CompilationStore

Row = dict[str, Any]


class Vectors:
    llm_name = "embedding"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        self.calls.extend(texts)
        return [[0.0, 1.0] if "Pluto" in value else [1.0, 0.0] for value in texts], len(texts)


def source(name: str, mode: str | None = None) -> Row:
    return {
        "id": "doc-" + name,
        "chunks": [{"id": "chunk-" + name, "doc_id": "doc-" + name, "content_with_weight": "Article on " + name}],
        "templates": [{"kind": "wiki", "id": "same-template", "config": {} if mode is None else {"mode": mode}}],
    }


async def test_incremental_worker_keeps_independent_articles_and_invalidates_changed_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    mars, pluto = source("Mars"), source("Pluto")
    models = {d["id"]: SimpleNamespace(max_length=8192, llm_name=d["id"].removeprefix("doc-"), async_chat=AsyncMock(return_value="New article")) for d in (mars, pluto)}
    vectors = Vectors()
    docs = [mars]
    calls: list[tuple[str, str]] = []
    plan_calls: list[str] = []

    async def extract(system: str, prompt: str, model: Any, **kwargs: Any) -> Row:
        if system == wiki.WIKI_MAP_SYSTEM:
            name = "Pluto" if "Article on Pluto" in prompt else "Mars"
            calls.append((name, model.llm_name))
            return {"entities": [{"type": "planet", "name": name, "source_chunk_id": "C1"}], "topics": ["Astronomy", name]}
        assert system == wiki.WIKI_PLAN_PLANNING_SYSTEM
        plan_calls.append(prompt)
        name = "Pluto" if "Pluto (" in prompt else "Mars"
        return {"pages": [{"slug": "topic/" + name.lower(), "page_type": "topic", "topic": "Science", "title": name, "action": "CREATE", "entity_names": [name]}]}

    monkeypatch.setattr(wiki, "gen_json", extract)
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    store = CompilationStore("tenant", "kb", [], [])

    async def run() -> dict[str, Row]:
        nonlocal store
        store = CompilationStore("tenant", "kb", [r for doc in docs for r in doc["chunks"]], list(store.rows.values()))
        with store.activate():
            await worker.compile_wiki(store, docs, {"id": "job", "language": "en"}, models, vectors, "Solar", "")
        return {r["slug_kwd"]: r for r in store.rows.values() if r["compile_kwd"] == "wiki_page"}

    pages = await run()
    key = "entity/planet/mars"
    assert set(pages) == {key} and pages[key]["topic_kwd"] == "Astronomy"
    pages[key].update(manual_edit=True, content_with_weight="Reviewed by an editor")
    first = dict(pages[key])
    vectors.calls.clear()
    assert (await run())[key] == first
    assert calls == [("Mars", "Mars")] and not plan_calls and not vectors.calls
    pluto["templates"][0]["config"]["instruction"] = "Use separate observations"
    docs.append(pluto)
    pages = await run()
    assert pages[key] == first and pages["entity/planet/pluto"]["source_doc_ids"] == ["doc-Pluto"]
    assert calls == [("Mars", "Mars"), ("Pluto", "Pluto")]
    assert models["doc-Mars"].async_chat.await_count == models["doc-Pluto"].async_chat.await_count == 1
    assert "Use separate observations" in models["doc-Pluto"].async_chat.await_args.args[0]
    assert "Use separate observations" not in models["doc-Mars"].async_chat.await_args.args[0]
    pluto["chunks"][0]["content_with_weight"] += " with a revised date"
    assert (await run())[key] == first
    assert len(calls) == 3 and calls[-1] == ("Pluto", "Pluto")
    models["doc-Pluto"].llm_name = "another model"
    assert (await run())[key] == first and calls[-1] == ("Pluto", "another model")
    assert len(calls) == 4 and not plan_calls
    docs.pop()
    assert await run() == {key: first}
    assert len(calls) == 4
    assert all(r["doc_id"] != "doc-Pluto" and r.get("wiki_slug_kwd") != "entity/planet/pluto" for r in store.rows.values())
    mars["templates"][0]["config"]["mode"] = "topic"
    switched = await run()
    assert len(calls) == 5 and len(plan_calls) == 1 and set(switched) == {"topic/mars"}
    assert await run() == switched and len(calls) == 5 and len(plan_calls) == 1
    docs.append(pluto)
    with pytest.raises(ValueError, match="same mode"):
        await run()
    assert len(calls) == 5
    pluto["templates"][0]["config"]["mode"] = "topic"
    vectors.calls.clear()
    joined = await run()
    assert len(calls) == 6 and len(plan_calls) == 2
    assert joined["topic/mars"] == switched["topic/mars"] and "topic/pluto" in joined
    assert vectors.calls == ["Pluto", "Pluto New article"]
    assert (await run()) == joined and len(calls) == 6 and len(plan_calls) == 2


def test_typed_homonyms_merge_only_their_own_evidence_and_aliases() -> None:
    people = incremental.canonical_names(
        [
            {"name": "水星", "aliases": ["Mercury"], "type": "planet", "chunk_ids": ["one"]},
            {"name": "Mercury", "type": "planet", "chunk_ids": ["two"]},
            {"name": "水星", "type": "ship", "chunk_ids": ["other"]},
        ],
        "name",
    )
    claims = incremental.merge_facts([{"subject": "Mercury", "statement": "Fast", "chunk_ids": [cid]} for cid in ("one", "two")], ("subject", "statement"))
    assert len(claims) == 1 and claims[0]["chunk_ids"] == ["one", "two"]
    reduced = {
        "entities": people,
        "concepts": [{"term": "行星", "chunk_ids": ["one"]}],
        "claims": claims,
        "relations": [{"from": "Mercury", "to": "行星", "type": "is", "chunk_ids": ["one"]}],
        "topic_chunks": {"Astronomy": ["one", "two"], "水星": ["one", "two"]},
    }
    specs = incremental.assign_members(incremental.identities(reduced), [])
    pages = incremental.evidence_plan(reduced, specs, {"one": "a", "two": "b", "other": "c"}, "entity")
    by_slug = {row["slug"]: row for row in pages}
    assert set(by_slug) == {"entity/planet/水星", "entity/ship/水星", "concept/行星"}
    assert by_slug["entity/planet/水星"]["topic"] == "Astronomy"
    assert by_slug["entity/ship/水星"]["topic"] == "General"
    assert by_slug["entity/ship/水星"]["_sources"] == ["other"] and not by_slug["entity/ship/水星"]["_facts"]
    assert by_slug["entity/planet/水星"]["_sources"] == ["one", "two"]
    assert by_slug["concept/行星"]["related_kb_pages"] == ["entity/planet/水星"]
    assert by_slug["entity/planet/水星"]["related_kb_pages"] == ["concept/行星"]


async def test_candidates_respect_similarity_edges_and_membership() -> None:
    records = incremental.identities({"entities": [], "concepts": [{"term": name, "chunk_ids": [name]} for name in ["Mars", "Moon", "Pluto"]]})
    assert [len(g) for g in await incremental.topic_communities(records, [], Vectors())] == [2, 1]
    assert [len(g) for g in await incremental.topic_communities(records, [{"from": "Moon", "to": "Pluto"}], Vectors())] == [3]
    with pytest.raises(ValueError, match="grounded"):
        incremental.assign_members(records, [{"title": "unknown"}])
    proposed = [{"title": "Selected", "entity_names": ["Mars", "Moon", "invented"]}]
    assert [len(items) for _, items in incremental.assign_members(records, proposed)] == [2, 1]


@pytest.mark.parametrize("answer", [None, [], {"error": "rejected"}, {"entities": "bad"}, {"entities": [{"name": "fake", "source_chunk_id": "C8"}]}, "**ERROR** bad request", " "])
async def test_invalid_model_outputs_do_not_produce_a_page(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    chosen = source("Mars")
    extraction = {"entities": [{"name": "Mars", "type": "planet", "source_chunk_id": "C1"}]}
    monkeypatch.setattr(wiki, "gen_json", AsyncMock(return_value=extraction if isinstance(answer, str) else answer))
    chat = SimpleNamespace(max_length=8192, async_chat=AsyncMock(return_value=answer))
    store = CompilationStore("t", "k", chosen["chunks"], [])
    with store.activate(), pytest.raises(ValueError):
        await worker.compile_wiki(store, [chosen], {"id": "task", "language": "en"}, {"doc-Mars": chat}, Vectors(), "Test", "")
    assert all(r["compile_kwd"] != "wiki_page" for r in store.rows.values())


async def test_wiki_resume_requires_a_complete_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    store = CompilationStore("t", "k", [], [])
    rows = [
        {"id": f"map-{i}", "doc_id": "source", "compile_kwd": wiki.WIKI_MAP_COMPILE_KWD, "source_chunk_ids": [f"chunk-{i}"], "chunk_hash_kwd": str(i), "content_with_weight": "{}"}
        for i in range(10001)
    ]
    store.insert(rows, "k", "k")
    with store.activate():
        stamps = await wiki._wiki_load_resume_map("source", "t", "k")
        assert len(stamps) == len(rows) and stamps["chunk-10000"] == "10000"
        store.insert([{**rows[0], "id": "extra"}], "k", "k")
        assert (await wiki._wiki_load_resume_map("source", "t", "k"))["chunk-0"] == ""

        def failed(*args: Any) -> None:
            raise RuntimeError("failed scan")

        monkeypatch.setattr(store, "search", failed)
        for load in (wiki._wiki_compute_map_input_hash, wiki._wiki_load_refine_resume):
            with pytest.raises(RuntimeError, match="failed scan"):
                await load("t", "k")
