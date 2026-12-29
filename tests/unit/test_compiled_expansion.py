"""Compiled products point to exact passages. They cannot authorize or invent them."""

import asyncio
import json
import threading
from functools import partial
from types import SimpleNamespace

import pytest

from common import settings
from core.advanced_rag import RAGTools
from core.advanced_rag.harness.orchestrator.direct import direct_search
from core.advanced_rag.harness.tools.exploration import graph_explore
from core.advanced_rag.harness.tools.search import hybrid_search
from core.advanced_rag.harness.types import Row
from core.utils.compilation_index import CompilationIndex


@pytest.fixture(autouse=True)
def local_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(vars(settings), "docStoreConn", SimpleNamespace(db_type=lambda: "elasticsearch"))


def product(typ: str, kind: str, key: str, **values: object) -> Row:
    return {"id": key, "doc_id": "book", "kb_id": "kb", "compile_kwd": typ, "compilation_template_kind_kwd": kind, "compilation_template_ids": [kind], **values}


def outline(kind: str) -> list[Row]:
    rows = []
    for index, label in enumerate(["Planet", "Orbit", "Year", "Calendar"]):
        node = {"name": label, "mention_count": index + 1}
        rows.append(product("hypergraph", kind, label, knowledge_graph_kwd="entity", content_with_weight=json.dumps(node), source_chunk_ids=[label]))
        if index:
            edge = {"from": label.lower(), "to": rows[-2]["id"].upper() if index == 1 else rows[-3]["id"].upper()}
            rows.append(product("hypergraph", kind, "link" + label, knowledge_graph_kwd="relation", content_with_weight=json.dumps(edge), source_chunk_ids=["link" + label]))
    return rows


def turn(rows: list[Row], calls: list[Row], *, doc_ids: list[str] | None = None, embed: object = None, raw: bool = True) -> RAGTools:
    async def retrieve(**kwargs: object) -> Row:
        calls.append(kwargs)
        assert kwargs["kb_ids"] == ["kb"] and kwargs["tenant_id"] == ["owner"] and kwargs["filter_exp"] == "public"
        keys = kwargs.get("chunk_ids", ["base"] if raw else [])
        assert isinstance(keys, list)
        if "chunk_ids" in kwargs:
            assert kwargs["doc_ids"] == ["book"] and kwargs["source_reader_id"] == "reader"
        chunks = [{"chunk_id": key, "doc_id": "book", "kb_id": "kb", "content_with_weight": str(key), "positions": [[1, 2, 3, 4, 5]]} for key in keys]
        return {"chunks": chunks, "doc_aggs": [{"doc_id": "book"}] if chunks else [], "total": len(chunks)}

    lookup = partial(retrieve, tenant_id=["owner"], kb_ids=["kb"], kb_names=["Library"], doc_ids=doc_ids, filter_exp="public", embd_mdl=embed)
    return RAGTools(None, {}, lookup, reader_id="reader", compilation={"kb": rows})


@pytest.mark.parametrize("kind", ["knowledge_graph", "mind_map", "timeline", "page_index", "tree"])
async def test_direct_search_adds_one_hop_sources_only_and_keeps_the_ordinary_cache_private(kind: str) -> None:
    rows = outline(kind)
    if kind == "tree":
        for row in rows:
            row["compile_kwd"] = "tree"
    calls: list[Row] = []
    tools = turn(rows, calls)
    await direct_search(tools, "Planet")
    assert [c["chunk_id"] for c in tools.kbinfos["chunks"]] == ["base", "Planet", "Orbit", "linkOrbit"]
    assert tools.kbinfos["total"] == 4 and tools.kbinfos["doc_aggs"] == [{"doc_id": "book"}]
    assert all(c["positions"] for c in tools.kbinfos["chunks"])
    ordinary = await hybrid_search(tools, "Planet")
    assert [c["chunk_id"] for c in ordinary["chunks"]] == ["base"] and len(calls) == 2
    assert tools.outcome == "sufficient"


@pytest.mark.parametrize("kind", ["wiki_page", "artifact_page", "essence"])
async def test_synthesis_requires_an_ordinary_hit_and_full_document_permission(kind: str) -> None:
    page = product(kind, "session_graph", "summary", source_doc_ids=["book"], title_kwd="Planet", source_chunk_ids=["base", "a", "a", "b", "c", "d", "e", "f"])
    missing = {**page, "id": "empty", "source_chunk_ids": []}
    foreign = {**page, "id": "foreign", "source_doc_ids": ["book", "private"], "source_chunk_ids": ["secret"]}
    calls: list[Row] = []
    tools = turn([foreign, page, missing], calls, doc_ids=["book"])
    result = await hybrid_search(tools, "Planet", use_compiled=True)
    assert [c["chunk_id"] for c in result["chunks"]] == ["base", "a", "b", "c", "d", "e"]
    assert len(calls) == 2 and calls[1]["chunk_ids"] == ["a", "b", "c", "d", "e"]
    tools = turn([page], calls, raw=False)
    assert not (await hybrid_search(tools, "Planet", use_compiled=True))["chunks"]
    assert len(calls) == 3


async def test_graph_explore_resolves_two_hops_but_no_unrelated_global_search(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Row] = []
    tools = turn(outline("knowledge_graph"), calls)

    async def ask(*args: object) -> str:
        return '{"is_sufficient":false,"answer":"invented"}'

    monkeypatch.setattr(tools, "ask", ask)
    result = await graph_explore(tools, "Planet")
    assert [c["chunk_id"] for c in result["chunks"]] == ["Planet", "Orbit", "Year", "linkOrbit", "linkYear"]
    assert "answer" not in result and len(calls) == 1
    assert not (await graph_explore(tools, "unmatched"))["chunks"]
    assert len(calls) == 1
    assert not (await graph_explore(turn([], calls), "Planet"))["chunks"] and len(calls) == 1


async def test_graph_seeds_have_a_dense_floor_and_mention_order(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        product(
            "hypergraph",
            "knowledge_graph",
            name,
            knowledge_graph_kwd="entity",
            content_with_weight=json.dumps({"name": name, "mention_count": count}),
            mention_count_int=count,
            source_chunk_ids=[name],
            q_2_vec=vector,
        )
        for name, count, vector in [("LowScore", 99, [0.0, 1.0]), ("First", 1, [1.0, 0.0]), ("Second", 9, [0.9, 0.2]), ("Third", 4, [0.85, 0.25])]
    ]
    calls: list[Row] = []
    tools = turn(rows, calls, embed=SimpleNamespace(encode_queries=lambda _: ([1.0, 0.0], 0)))

    async def ask(*args: object) -> str:
        return "{}"

    monkeypatch.setattr(tools, "ask", ask)
    result = await graph_explore(tools, "LowScore")
    assert [c["chunk_id"] for c in result["chunks"]] == ["Second", "Third"]


async def test_direct_search_cancellation_waits_for_owned_reads_before_releasing_the_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    entered = threading.Event()
    finish = threading.Event()
    original = CompilationIndex.read

    def hold(index: CompilationIndex, rows: list[Row]) -> list[Row]:
        entered.set()
        assert finish.wait(5)
        return original(index, rows)

    monkeypatch.setattr(CompilationIndex, "read", hold)
    calls: list[Row] = []
    tools = turn(outline("knowledge_graph"), calls)
    task = asyncio.create_task(direct_search(tools, "Planet"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) == 1 and not tools.kbinfos["chunks"]
