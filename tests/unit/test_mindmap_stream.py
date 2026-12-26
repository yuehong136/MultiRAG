"""Mind map streaming, visibility, failures and cancellation."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from core.advanced_rag.knowlege_compile.mind_map_extractor import MindMapExtractor


class StreamModel:
    llm_name = "controlled"
    max_length = 4096

    def __init__(self, deltas: list[str | Exception], *, wait: bool = False) -> None:
        self.deltas = deltas
        self.wait = wait
        self.calls = 0
        self.closed = 0
        self.started = asyncio.Event()

    async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any] | None = None, **kwargs: Any) -> str:
        raise AssertionError("A streamed request must not retry as a completion")

    async def async_chat_streamly_delta(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any]) -> AsyncIterator[str]:
        assert "mind map" in system
        assert "first\nsecond" in system
        assert history == [{"role": "user", "content": "Output:"}]
        self.calls += 1
        self.started.set()
        try:
            for delta in self.deltas:
                if isinstance(delta, Exception):
                    raise delta
                yield delta
            if self.wait:
                await asyncio.Event().wait()
        finally:
            self.closed += 1


async def test_stream_preserves_fenced_markdown_and_multiple_headings() -> None:
    model = StreamModel(["<thi", "nk>\n# private\n</think>\n ```markdown\r\n# A\r\n- x\r\n  - y\r\n  - z\r\n- p\r\n", "<THINK>\n# hide\n</THINK>\n# B\n- q\n```\n<think>\n# clipped"])
    result = await MindMapExtractor(model)(["first", "second"])
    assert result.output == {
        "id": "root",
        "children": [
            {
                "id": "A",
                "children": [{"id": "x", "children": [{"id": "y", "children": []}, {"id": "z", "children": []}]}, {"id": "p", "children": []}],
            },
            {"id": "B", "children": [{"id": "q", "children": []}]},
        ],
    }
    assert model.calls == model.closed == 1


@pytest.mark.parametrize("deltas", [[], ["  \n"], ["<think>\n# private"], ["<think>outer<think>inner</think>\n# private\n</think>"], ["```markdown\n```"]])
async def test_empty_streams_are_empty_trees(deltas: list[str]) -> None:
    model = StreamModel(deltas)
    extractor = MindMapExtractor(model)
    expected = {"id": "root", "children": []}
    assert (await extractor([])).output == expected
    assert model.calls == 0
    assert (await extractor(["first", "second"])).output == expected
    assert model.calls == model.closed == 1


@pytest.mark.parametrize("end", [[RuntimeError("provider failed")], ["**ERR", "OR**: provider failed"]])
async def test_partial_failure_is_not_returned_or_retried(end: list[str | Exception]) -> None:
    model = StreamModel(["# Partial", *end])
    with pytest.raises(RuntimeError):
        await MindMapExtractor(model)(["first", "second"])
    assert model.calls == model.closed == 1


async def test_cancel_closes_stream_without_retry() -> None:
    model = StreamModel(["# Partial"], wait=True)
    task = asyncio.create_task(MindMapExtractor(model)(["first", "second"]))
    try:
        await asyncio.wait_for(model.started.wait(), timeout=5)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert model.calls == model.closed == 1
