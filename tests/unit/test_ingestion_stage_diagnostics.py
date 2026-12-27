"""The ingestion pipeline reports only structural counts, after successful work."""

import logging
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.canvas import Graph
from core.flow.chunker.title_chunker import TitleChunker, TitleChunkerParam
from core.flow.extractor.extractor import Extractor, ExtractorParam
from core.flow.parser.parser import FileService, Parser, ParserParam
from core.flow.tokenizer.tokenizer import Tokenizer, TokenizerParam


@pytest.fixture
def canvas(caplog: pytest.LogCaptureFixture) -> Iterator[Graph]:
    caplog.set_level(logging.DEBUG, logger="core.flow")
    graph = Graph('{"components": {}}', tenant_id="private-tenant")
    graph._doc_id = ""
    try:
        yield graph
    finally:
        graph._thread_pool.shutdown(wait=True)
        for record in caplog.records:
            if " stage " in record.getMessage():
                assert "private-" not in record.getMessage()
                assert record.levelno == logging.DEBUG


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if " stage " in r.getMessage() and r.name.startswith("core.flow.")]


@pytest.mark.parametrize("output_format", ["json", "text"])
async def test_parser_counts_after_image_writes(canvas: Graph, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, output_format: str) -> None:
    monkeypatch.setattr(FileService, "get_blob", lambda *_: b"private-payload")
    param = ParserParam()
    param.setups["text&code"]["output_format"] = output_format
    inputs = {"name": "private-input.txt", "file": {"created_by": "private-owner", "id": "private-file"}}
    result = await Parser(canvas, "Parser:normal", param).invoke(**inputs)
    assert "_ERROR" not in result and result["output_format"] == output_format
    count = int(output_format == "json")
    assert messages(caplog) == [f"parser stage output output_format={output_format} json_items={count}"]
    if count:
        caplog.clear()
        monkeypatch.setattr("core.flow.parser.parser.image2id", AsyncMock(side_effect=RuntimeError("write failed")))
        with pytest.raises(RuntimeError, match="write failed"):
            await Parser(canvas, "Parser:fail", param)._invoke(**inputs)
        assert messages(caplog) == []


@pytest.mark.parametrize("method", ["group", "hierarchy"])
@pytest.mark.parametrize("data", ["", "# First\nprivate-content"])
async def test_title_counts(canvas: Graph, caplog: pytest.LogCaptureFixture, method: str, data: str) -> None:
    param = TitleChunkerParam()
    param.method = method
    param.hierarchy = 1
    param.levels = [[r"^# "]]
    result = await TitleChunker(canvas, "TitleChunker:test", param).invoke(name="private-input.md", output_format="markdown", markdown=data)
    assert "_ERROR" not in result
    groups, summary = messages(caplog)
    assert groups == f"chunker stage variant={method} groups={len(result['chunks'])}"
    assert f"variant={method} records={2 if data else 0} body_level={int(bool(data))}" in summary
    assert ("heading_levels={1: 1}" if data else "heading_levels={}") in summary
    assert summary.endswith(f"chunks={len(result['chunks'])} plain_text=True")


@pytest.mark.parametrize("size", [0, 1])
async def test_chunk_counts(canvas: Graph, caplog: pytest.LogCaptureFixture, size: int) -> None:
    inputs = {"chunks": [{"text": "private-content"}] * size, "name": "private-input.txt", "output_format": "chunks"}
    extractor = Extractor(canvas, "Extractor:plain", ExtractorParam())
    result = await extractor.invoke(**inputs)
    assert "_ERROR" not in result and len(result["chunks"]) == size
    param = TokenizerParam()
    param.search_method = ["full_text"]
    result = await Tokenizer(canvas, "Tokenizer:plain", param).invoke(**inputs)
    assert "_ERROR" not in result and len(result["chunks"]) == size
    assert messages(caplog) == [f"{node} stage {direction}_chunks={size}" for node in ("extractor", "tokenizer") for direction in ("input", "output")]


async def test_failure_has_no_completion(canvas: Graph, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    inputs: dict[str, Any] = {"name": "private-input.txt", "chunks": [{"text": "private-content"}]}
    extractor = Extractor(canvas, "Extractor:fail", ExtractorParam())
    monkeypatch.setattr(extractor, "_enrich", AsyncMock(side_effect=RuntimeError("model failed")))
    with pytest.raises(RuntimeError, match="model failed"):
        await extractor._invoke(**inputs)
    param = TokenizerParam()
    param.search_method = ["embedding"]
    tokenizer = Tokenizer(canvas, "Tokenizer:fail", param)
    monkeypatch.setattr(tokenizer, "_embedding", AsyncMock(side_effect=RuntimeError("model failed")))
    with pytest.raises(RuntimeError, match="model failed"):
        await tokenizer._invoke(**inputs)
    assert messages(caplog) == ["extractor stage input_chunks=1", "tokenizer stage input_chunks=1"]


async def test_toc_output_count_excludes_content(canvas: Graph, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    param = ExtractorParam()
    param.field_name = "toc"
    param.llm_id = "private-model"
    extractor = Extractor(canvas, "Extractor:toc", param)
    monkeypatch.setattr(extractor, "get_input_elements", lambda: {})
    monkeypatch.setattr(extractor, "_prepare_chat_model", AsyncMock())
    monkeypatch.setattr(extractor, "chat_mdl", object(), raising=False)
    monkeypatch.setattr("core.flow.extractor.extractor.run_toc_from_text", AsyncMock(return_value=[{"chunk_id": 0, "title": "private-heading"}]))
    await extractor._invoke(chunks=[{"text": "private-content"}])
    assert messages(caplog) == ["extractor stage input_chunks=1", "extractor stage toc_entries=1", "extractor stage output_chunks=2"]
    assert "private-heading" not in caplog.text
