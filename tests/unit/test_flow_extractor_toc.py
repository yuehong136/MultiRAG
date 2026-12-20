import json
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import xxhash

from agent.canvas import Graph
from core.flow.extractor import extractor


@pytest.mark.parametrize("has_toc", [True, False])
async def test_extractor_emits_directory_chunk_only_when_generated(monkeypatch: pytest.MonkeyPatch, has_toc: bool) -> None:
    source = [
        {"text": "第三段", "page_num_int": [2], "top_int": [1]},
        {"text": "第一段", "page_num_int": [1], "top_int": [10]},
        {"text": "第二段", "page_num_int": [1], "top_int": [20]},
    ]
    original = deepcopy(source)
    doc_id = "document-1"
    canvas = Mock(spec=Graph)
    canvas._doc_id = doc_id
    canvas.get_variable_value.return_value = source
    model = object()
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda self: (model, None))
    param = extractor.ExtractorParam()
    param.field_name = "toc"
    param.llm_id = "unit-model"
    component = extractor.Extractor(canvas, "toc", param)
    headings: list[dict[str, Any]] = [{"chunk_id": 0, "title": "目录"}, {"chunk_id": 2, "title": "Résumé"}]
    generate = AsyncMock(return_value=headings if has_toc else [])
    monkeypatch.setattr(extractor, "run_toc_from_text", generate)

    result = await component.invoke()

    assert result["output_format"] == "chunks"
    assert "_ERROR" not in result
    ids = [xxhash.xxh64((chunk["text"] + doc_id).encode("utf-8")).hexdigest() for chunk in original]
    expected_chunks = [dict(chunk, id=chunk_id, doc_id=doc_id) for chunk, chunk_id in zip(original, ids, strict=True)]
    if has_toc:
        toc = result["chunks"][-1]
        assert toc["toc"] == toc["content_with_weight"]
        assert "目录" in toc["toc"] and "Résumé" in toc["toc"]
        assert json.loads(toc["toc"]) == [{"title": "目录", "ids": [ids[1], ids[2], ids[0]]}, {"title": "Résumé", "ids": [ids[0]]}]
        assert toc["toc_kwd"] == "toc" and toc["available_int"] == 0
        assert toc["doc_id"] == doc_id and toc["page_num_int"] == [100000000]
        assert toc["id"] == xxhash.xxh64((toc["toc"] + doc_id).encode("utf-8")).hexdigest()
        expected_chunks.append(toc)
    assert result["chunks"] == expected_chunks
    assert source == original
    generate.assert_awaited_once_with(["第一段", "第二段", "第三段"], model)


@pytest.mark.parametrize(("field", "kind"), [("set", "set"), ("graph", "hypergraph"), ("list", "list")])
async def test_extractor_defers_compilation_until_source_write(monkeypatch: pytest.MonkeyPatch, field: str, kind: str) -> None:
    source = [{"text": "one"}]
    canvas = Mock(spec=Graph)
    canvas._doc_id = "doc"
    canvas.compilation_templates = {}
    canvas.get_variable_value.return_value = source
    monkeypatch.setattr(extractor.Extractor, "_load_chat_model", lambda self: (object(), None))
    param = extractor.ExtractorParam()
    param.field_name = field
    param.llm_id = "unit-model"
    param.knowledge_compilation = {"global_rules": "rules"}
    component = extractor.Extractor(canvas, "flow", param)
    result = await component.invoke()
    assert result["chunks"] == [{"text": "one", "doc_id": "doc", "id": xxhash.xxh64(b"onedoc").hexdigest()}]
    assert source == [{"text": "one"}]
    (template,) = canvas.compilation_templates.values()
    assert template["kind"] == kind and template["config"] == {"kind": kind, "global_rules": "rules"}
    assert template["pipeline_model"] == "unit-model"
