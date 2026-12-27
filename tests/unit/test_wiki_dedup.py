"""Bounded Wiki candidates and ordered resolution, including cross-block aliases."""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import numpy as np
import pytest
from sklearn.metrics.pairwise import cosine_similarity

from core.advanced_rag.knowlege_compile import _common as common
from core.advanced_rag.knowlege_compile.structure import LLMCallPool


@pytest.mark.parametrize("count", [0, 1, 1023, 1024, 1025, 2051])
async def test_upper_blocks_and_types_match_dense_reference(count: int, monkeypatch: pytest.MonkeyPatch) -> None:
    items = [{"name": str(i), "kind": "label", "mention_count": i % 5} for i in range(count)]
    vectors = np.random.default_rng(7).normal(size=(count, 35))
    if count > 1:
        vectors[0] = 0
        vectors[-1] = vectors[1]
        vectors[-2] = vectors[1]
        items[-2]["kind"] = "foreign"
        vectors[2] = [1, 0] + [0] * 33
        vectors[3] = [0.75, np.sqrt(1 - 0.75**2)] + [0] * 33
        vectors[4] = [0.9, np.sqrt(1 - 0.9**2)] + [0] * 33
    raw = vectors.tolist()
    encode = AsyncMock(return_value=raw)
    monkeypatch.setattr(common, "encode", encode)
    reference = cosine_similarity(vectors) if count else np.empty((0, 0))
    seen = []
    product = np.matmul

    def spy(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        assert a.shape[0] <= 1024 and b.shape[1] <= 1024
        seen.append((a.shape[0], b.shape[1]))
        return product(a, b)

    monkeypatch.setattr(np, "matmul", spy)
    actual, ambiguous, embedded = await common._embedding_dedup(items, object(), name_key="name", type_key="kind")
    if count <= 1:
        encode.assert_not_awaited()
        assert (actual, ambiguous, embedded) == ({}, [], [])
        return
    assert embedded == raw and seen
    expected: dict[int, int] = {}
    overlaps = []

    def root(i: int) -> int:
        while i in expected:
            i = expected[i]
        return i

    for i, j in zip(*np.nonzero(np.triu(reference >= 0.75, k=1)), strict=True):
        if items[i]["kind"] != items[j]["kind"]:
            continue
        if reference[i, j] < 0.9:
            overlaps.append((i, j))
            continue
        a, b = root(i), root(j)
        if a != b:
            if items[a]["mention_count"] >= items[b]["mention_count"]:
                expected[b] = a
            else:
                expected[a] = b
    assert expected == actual
    assert ambiguous == [(i, j) for i, j in overlaps if root(i) != root(j)]
    assert root(count - 1) == root(1) != root(count - 2)
    if count > 2048:
        assert len(seen) >= 6


@pytest.mark.parametrize("reply", [None, [], [[1]], [[1], [1, 2]], [[1], [float("nan")]]])
async def test_invalid_embedding_never_cross_links_items(reply: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "encode", AsyncMock(return_value=reply))
    parents, pairs, _ = await common._embedding_dedup([{"name": "a"}, {"name": "b"}], object(), name_key="name")
    assert parents == {} and pairs == []


async def test_real_json_calls_apply_in_pair_order_and_skip_resolved_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.graphrag import utils

    monkeypatch.setattr(utils, "get_llm_cache", lambda *_: None)
    monkeypatch.setattr(utils, "set_llm_cache", lambda *_: None)
    order = []
    release = asyncio.Event()
    pool = LLMCallPool(2, 3)

    async def respond(system: str, history: list[dict[str, Any]], **kwargs: Any) -> str:
        prompt = history[-1]["content"]
        if '"a" vs "b"' in prompt:
            await release.wait()
            order.append("ab")
        elif '"b" vs "c"' in prompt:
            assert pool.active_count == 2
            order.append("bc")
            release.set()
        else:
            assert '"a" vs "d"' in prompt
            order.append("ad")
            return '{"decisions":[false]}'
        return "[true]"

    chat = pool.wrap(SimpleNamespace(max_length=4096, llm_name="controlled", async_chat=respond), priority=10)
    async with asyncio.timeout(5):
        result = await common._resolve_ambiguous_pairs([{"name": n} for n in "abcd"], [(0, 1), (1, 2), (0, 2), (0, 3)], {}, chat, name_key="name", batch_size=1)
    assert order == ["bc", "ab", "ad"]
    assert result == {1: 0, 2: 0}
    assert pool.pending_count == 0


async def test_invalid_or_failed_decision_is_local_and_never_a_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = AsyncMock(side_effect=[{"data": ["false", None]}, [True], TimeoutError(), RuntimeError("controlled"), {"unrelated": True}, [1, False]])
    monkeypatch.setattr(common, "gen_json", answer)
    chat = SimpleNamespace(pool=LLMCallPool(1))
    pairs = [(0, j) for j in range(1, 13)]
    result = await common._resolve_ambiguous_pairs([{"name": str(i)} for i in range(13)], pairs, {}, chat, batch_size=2, name_key="name")
    assert answer.await_count == 6
    assert result == {3: 0}


@pytest.mark.parametrize("key", ["name", "term"])
async def test_real_bulk_entry_and_ambiguous_wave_cancellation(key: str, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = SimpleNamespace(pool=LLMCallPool(2))
    items = [{key: label, "chunk_ids": [label]} for label in "ABC"]
    monkeypatch.setattr(common, "encode", AsyncMock(return_value=[[1, 0, 0], [0.8, 0.6, 0], [0.8, 0, 0.6]]))
    ready = asyncio.Event()
    active = 0

    async def pause(*args: Any, **kwargs: Any) -> None:
        nonlocal active
        active += 1
        if active == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            active -= 1

    monkeypatch.setattr(common, "gen_json", pause)
    task = asyncio.create_task(common.bulk_dedup_items(items, name_key=key, chat_mdl=chat, embd_mdl=object(), ambiguous_batch_size=1))
    await asyncio.wait_for(ready.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not active
    monkeypatch.setattr(common, "gen_json", AsyncMock(return_value=[True]))
    merged = await common.bulk_dedup_items(items, name_key=key, chat_mdl=chat, embd_mdl=object(), ambiguous_batch_size=1)
    assert len(merged) == 1 and merged[0]["chunk_ids"] == ["A", "B", "C"]
