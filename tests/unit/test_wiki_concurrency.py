"""Task-local admission, document snapshots and ordered Wiki publication inputs."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from core.advanced_rag.knowlege_compile import _common, structure, wiki
from core.advanced_rag.knowlege_compile.structure import LLMCallPool, PooledChatModel
from core.svr import knowledge_compilation as worker
from core.utils.compilation_store import CompilationStore

Row = dict[str, Any]


class Embedding:
    def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
        return [[0.0, 1.0] for _ in texts], len(texts)


@pytest.mark.parametrize("workers", [0, -1, 3])
async def test_batch_queue_is_lazy_ordered_and_keeps_none(workers: int) -> None:
    seen: set[asyncio.Task[Any] | None] = set()
    released = asyncio.Event()
    progress = Mock()

    async def run(entries: list[Row], index: int, total: int) -> int | None:
        assert entries == [{"i": index}] and total == 2000
        seen.add(asyncio.current_task())
        if index == 0:
            await released.wait()
        elif index == 1999:
            released.set()
        await asyncio.sleep(0)
        return index if index != 173 else None

    batches = [[{"i": i}] if i != 2 else [] for i in range(2000)]
    async with asyncio.timeout(15):
        result = await _common.run_chunked_pipeline(batches, process_batch=run, aggregate=tuple, callback=progress, max_workers=workers)
    assert len(seen) == (workers if workers > 0 else 6)
    assert result == tuple(i if i != 173 else None for i in range(2000) if i != 2)
    progress.assert_called_once_with(1.0, "chunked_pipeline: 2000 batch(es) complete")
    assert await _common.run_chunked_pipeline([[]], process_batch=run, aggregate=tuple) == ()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_phase_drains_workers_without_success(cancel: bool) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    completed = []
    callback = Mock()

    async def process(_: list[Row], index: int, total: int) -> None:
        if index == 2:
            entered.set()
        try:
            if index == 0 and not cancel:
                await entered.wait()
                raise RuntimeError("controlled failure")
            await release.wait()
        finally:
            await asyncio.sleep(0)
            completed.append(index)

    task = asyncio.create_task(_common.run_chunked_pipeline([[{}]] * 100, process_batch=process, max_workers=3, callback=callback))
    await asyncio.wait_for(entered.wait(), 10)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await task
    assert sorted(completed) == [0, 1, 2]
    callback.assert_not_called()


@pytest.mark.parametrize("available", [10, 20])
async def test_pool_bounds_admission_before_queuing_and_recovers_canceled_slots(monkeypatch: pytest.MonkeyPatch, available: int) -> None:
    # The process-wide model limit may be below this Wiki's local admission limit.
    gate = asyncio.Semaphore(available)
    monkeypatch.setattr(structure, "chat_limiter", gate)
    pool = LLMCallPool(20, max_pending=25)
    assert LLMCallPool(2, 1).max_pending == 2
    release = asyncio.Event()
    started = []

    async def hold(label: str, history: list[Row], **kwargs: Any) -> str:
        started.append(label)
        assert pool.active_count <= 20 and pool.pending_count <= 25
        await release.wait()
        return label

    model = SimpleNamespace(async_chat=hold, model_config={"fixture": True})
    proxy = pool.wrap(model, priority=2)
    assert proxy.model_config == model.model_config
    tasks = [asyncio.create_task(proxy.async_chat(str(i), [])) for i in range(30)]
    try:
        await asyncio.sleep(0)
        assert (pool.active_count, pool.pending_count) == (20, 25)
        for index in (29, 22, 1):
            tasks[index].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[index]
        await asyncio.sleep(0)
        if available == 20:
            assert len(started) == 21 and started[-1] == "20"
        else:
            assert started == [str(i) for i in range(11)]
        assert gate.locked()
        assert (pool.active_count, pool.pending_count) == (20, 25)
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert started == [str(i) for i in range(30) if i not in (22, 29)]
    assert pool.active_count == pool.pending_count == 0
    assert not gate.locked()
    assert await proxy.async_chat("reuse", []) == "reuse"


def document(index: int) -> Row:
    return {
        "id": str(index),
        "chunks": [{"id": f"chunk-{index}", "doc_id": str(index), "content_with_weight": f"Document number {index}"}],
        "templates": [{"id": str(index % 2), "kind": "wiki", "config": {"example": f"Style {index % 2}"}}],
    }


async def test_slow_first_document_selects_shared_reduction_and_refinement(monkeypatch: pytest.MonkeyPatch) -> None:
    docs = [document(i) for i in range(45)]
    store = CompilationStore("t", "kb", [d["chunks"][0] for d in docs], [])
    task = {"id": "job", "language": "en"}
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    done = asyncio.Event()
    models = {str(i): SimpleNamespace(llm_name=str(i)) for i in (0, 1)}
    pools = set()
    order = []
    active = peak = 0

    async def mapped(chunks: list[Row], model: PooledChatModel, embedding: Any, doc_id: str, *args: Any, **kwargs: Any) -> None:
        nonlocal active, peak
        pools.add(model.pool)
        assert model.chat_model is models[str(int(doc_id) % 2)]
        assert kwargs["parser_config"] == {"example": "Style " + model.llm_name}
        assert kwargs["max_workers"] == 6 and kwargs["batch_size_cap"] == 8
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        if doc_id == "0":
            await done.wait()
        order.append(doc_id)
        if len(order) == 44:
            done.set()
        active -= 1

    stage = []

    async def follow(model: PooledChatModel, *args: Any, **kwargs: Any) -> Row:
        assert model.pool in pools and model.chat_model is models["0"]
        assert (model.pool.max_concurrency, model.pool.max_pending) == (20, 25)
        assert order[-1] == "0"
        stage.append(kwargs)
        return {"pages": [{"slug": "concept/a"}]}

    async def write(*args: Any, **kwargs: Any) -> list[Row]:
        await follow(*args, **kwargs)
        return [{"slug": "concept/a", "title": "A", "page_type": "concept", "content_md_rendered": "# A"}]

    monkeypatch.setattr(wiki, "wiki_map_from_chunks", mapped)
    monkeypatch.setattr(wiki, "wiki_reduce_from_extracts", follow)
    monkeypatch.setattr(wiki, "wiki_plan_from_reduction", follow)
    monkeypatch.setattr(wiki, "wiki_refine_from_plan", write)
    with store.activate():
        async with asyncio.timeout(10):
            await worker.compile_wiki(store, docs, task, {doc["id"]: models[doc["templates"][0]["id"]] for doc in docs}, Embedding(), "Planets", "")
    assert sorted(map(int, order)) == list(range(len(docs)))
    assert peak == 20 and len(pools) == 1
    sources = stage[1]["writers"]
    assert stage == [{"mode": "entity"}, {"kb_name": "Planets", "kb_description": "", "mode": "entity", "writers": sources}, {"max_workers": 20, "writers": sources}]
    assert set(sources) == {f"chunk-{index}" for index in range(len(docs))}
    for i in range(len(docs)):
        bound, blueprint, instruction = sources[f"chunk-{i}"]
        assert bound.pool in pools and bound.chat_model is models[str(i % 2)]
        assert blueprint == f"Style {i % 2}" and instruction is None


async def test_large_document_is_compared_once_per_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"id": f"chunk-{i:03}", "doc_id": "doc", "content_with_weight": "sample text " + str(i)} for i in range(129)]
    store = CompilationStore("t", "kb", rows, [])
    gen = AsyncMock(return_value={"entities": []})
    monkeypatch.setattr(wiki, "gen_json", gen)
    chat = SimpleNamespace(max_length=8192)

    async def map_rows(chunks: list[Row]) -> Row:
        return (await wiki.wiki_map_from_chunks(chunks, chat, Embedding(), "doc", "t", "kb", batch_size_cap=8, window_fraction=0.5))["_meta"]

    with store.activate():
        assert (await map_rows(rows))["new"] == 129
        assert len(store.rows) == 129 and gen.await_count == 17
        assert (await map_rows(rows))["unchanged"] == 129
        assert gen.await_count == 17
        rows[0]["content_with_weight"] = "New content"
        rows[-1]["id"] = "replacement"
        delta = await map_rows(rows)
        assert delta == {"doc_id": "doc", "new": 1, "changed": 1, "deleted": 1, "unchanged": 127, "had_delta": True}
        assert len(store.rows) == 129 and gen.await_count == 18
        assert (await map_rows([]))["deleted"] == 129 and not store.rows


@pytest.mark.parametrize("failure", ["read", "model", "write"])
async def test_map_failure_never_enters_reduce(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    docs = [document(i) for i in range(2)]
    store = CompilationStore("t", "kb", [doc["chunks"][0] for doc in docs], [])
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    reduce = AsyncMock()
    monkeypatch.setattr(wiki, "wiki_reduce_from_extracts", reduce)
    monkeypatch.setattr(wiki, "gen_json", AsyncMock(side_effect=ValueError("controlled") if failure == "model" else None, return_value={"entities": []}))
    if failure != "model":
        monkeypatch.setattr(store, "search" if failure == "read" else "insert", Mock(side_effect=ValueError("controlled")))
    models = {str(i): SimpleNamespace(max_length=8192) for i in range(2)}
    with store.activate(), pytest.raises(ValueError, match="controlled"):
        await worker.compile_wiki(store, docs, {"id": "task", "language": "en"}, models, Embedding(), "Book", "")
    reduce.assert_not_awaited()
    assert not store.rows


async def test_refinement_interleaves_cached_and_pending_in_plan_order(monkeypatch: pytest.MonkeyPatch) -> None:
    specs = [{"slug": f"concept/{i}", "priority": i, "title": str(i)} for i in range(30)]
    cached = {"slug": "concept/1", "content_md_rendered": "Saved page", "content_md": "Saved page", "outlinks": [], "summary": "Saved page"}
    monkeypatch.setattr(wiki, "_wiki_load_plan_resume", AsyncMock(return_value=({"pages": specs[::-1]}, "current")))
    cache_key = wiki._chunk_hash("current\0" + wiki.WIKI_REFINE_WRITER_SYSTEM)
    monkeypatch.setattr(wiki, "_wiki_load_refine_resume", AsyncMock(return_value={"concept/1": (cached, cache_key), "concept/4": ({"slug": "concept/4"}, "old")}))
    ready = asyncio.Event()
    count = 0
    peak = 0
    started = []

    async def write(spec: Row, *args: Any, **kwargs: Any) -> str:
        nonlocal count, peak
        started.append(spec["slug"])
        count += 1
        peak = max(peak, count)
        try:
            if len(started) == 1:
                await ready.wait()
            elif len(started) == 29:
                ready.set()
            await asyncio.sleep(0)
            return "# " + spec["title"]
        finally:
            count -= 1

    monkeypatch.setattr(wiki, "_wiki_write_page_simple", write)
    store = CompilationStore("t", "kb", [], [])
    model = SimpleNamespace(async_chat=AsyncMock())
    with store.activate():
        async with asyncio.timeout(15):
            pages = await wiki.wiki_refine_from_plan(model, Embedding(), "t", "kb", max_workers=3)
        assert pages[1] == cached and len(store.rows) == 29 and "concept/1" not in started
        assert [page["slug"] for page in pages] == [spec["slug"] for spec in specs]
        assert peak == 3 and not count
        monkeypatch.setattr(store, "insert", Mock(side_effect=ValueError("fixture write failure")))
        with pytest.raises(ValueError, match="fixture write failure"):
            await wiki.wiki_refine_from_plan(model, Embedding(), "t", "kb", max_workers=3)
        assert not count


@pytest.mark.parametrize("slugs", [[], ["expected", "expected"], ["unexpected"]])
async def test_incomplete_plan_is_never_published(slugs: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "has_canceled", lambda _: False)
    monkeypatch.setattr(wiki, "wiki_map_from_chunks", AsyncMock())
    monkeypatch.setattr(wiki, "wiki_reduce_from_extracts", AsyncMock())
    monkeypatch.setattr(wiki, "wiki_plan_from_reduction", AsyncMock(return_value={"pages": [{"slug": "expected"}]}))
    monkeypatch.setattr(wiki, "wiki_refine_from_plan", AsyncMock(return_value=[{"slug": s} for s in slugs]))
    previous = {"id": "prior", "compile_kwd": "wiki_page", "doc_id": "kb", "content_with_weight": "unchanged"}
    store = CompilationStore("t", "kb", [], [previous])
    with store.activate(), pytest.raises(ValueError, match="Incomplete"):
        await worker.compile_wiki(store, [document(0)], {"id": "task", "language": "en"}, {"0": object()}, Embedding(), "book", "")
    assert list(store.rows) == ["prior"] and store.rows["prior"]["content_with_weight"] == "unchanged"


async def test_refinement_repairs_cached_links_without_losing_raw_or_rewriting_clean_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = {"pages": [{"slug": "concept/a", "title": "Alpha"}, {"slug": "concept/b", "title": "Beta"}]}
    raw = "See [[concept/b]] and [[concept/lost|a memory]]."
    stale = {"slug": "concept/a", "title": "Alpha", "content_md_raw": raw, "outlinks": ["concept/lost"]}
    second = {"slug": "concept/b", "title": "Beta", "content_md_raw": "Beta", "content_md": "Beta", "content_md_rendered": "Beta", "summary": "Beta", "outlinks": []}
    monkeypatch.setattr(wiki, "_wiki_load_plan_resume", AsyncMock(return_value=(plan, "same")))
    cache_key = wiki._chunk_hash("same\0" + wiki.WIKI_REFINE_WRITER_SYSTEM)
    monkeypatch.setattr(wiki, "_wiki_load_refine_resume", AsyncMock(side_effect=lambda *_: {"concept/a": (dict(stale), cache_key), "concept/b": (dict(second), cache_key)}))
    save = AsyncMock(side_effect=RuntimeError("cleanup write failed"))
    monkeypatch.setattr(wiki, "_wiki_persist_draft", save)
    model = SimpleNamespace(async_chat=AsyncMock())
    with pytest.raises(RuntimeError, match="cleanup write failed"):
        await wiki.wiki_refine_from_plan(model, Embedding(), "t", "kb")
    save.reset_mock(side_effect=True)
    page, other = await wiki.wiki_refine_from_plan(model, Embedding(), "t", "kb")
    assert page["content_md_raw"] == raw
    assert page["content_md"] == page["content_md_rendered"] == "See [Beta](artifact/kb/concept/b) and a memory."
    assert page["summary"] == page["content_md"] and page["outlinks"] == ["concept/b"]
    assert other == second
    save.assert_awaited_once_with(page, "t", "kb", plan_input_hash=cache_key)
    stale.update(page)
    assert await wiki.wiki_refine_from_plan(model, Embedding(), "t", "kb") == [page, other]
    assert save.await_count == 1
    model.async_chat.assert_not_awaited()
