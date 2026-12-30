import asyncio
import json
from collections.abc import Iterator
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.component import component_class, pipeline_chunker
from agent.component.pipeline_chunker import PipelineChunker, PipelineChunkerParam
from api.db.services.file_service import FileService, RuntimeAttachmentError
from tests.support.agent_update_release import message_dsl
from tests.unit.test_agent_runtime_file_boundary import runtime_uploads as runtime_uploads


def test_defaults_and_parser_registry() -> None:
    assert component_class("PipelineChunker") is PipelineChunker
    param = PipelineChunkerParam()
    assert param.check() and param.parser_id == "naive"
    for parser in pipeline_chunker._PARSER_MODULES:
        param.parser_id = parser.upper()
        assert param.check()
        assert callable(pipeline_chunker._load_chunker(param.parser_id))
    with pytest.raises(KeyError):
        pipeline_chunker._load_chunker("os")


@pytest.mark.parametrize("params", [{"parser_id": "os"}, {"inputs": "x"}, {"from_page": -1}, {"to_page": -1}, {"to_page": 4, "from_page": 5}, {"from_page": 1.5}, {"parser_config": []}])
def test_invalid_parameters(params: dict[str, Any]) -> None:
    param = PipelineChunkerParam()
    param.update(params)
    with pytest.raises(ValueError):
        param.check()


@pytest.fixture
def node(runtime_uploads: tuple[Any, dict[str, Any], dict[str, Any]]) -> Iterator[PipelineChunker]:
    dsl = message_dsl("answer")
    dsl["components"]["PipelineChunker:split"] = {
        "obj": {"component_name": "PipelineChunker", "params": {"inputs": ["{sys.file_refs}"], "parser_config": {"limit": 3}}},
        "upstream": [],
        "downstream": [],
    }
    canvas = Canvas(json.dumps(dsl), "caller")
    try:
        yield canvas.get_component_obj("PipelineChunker:split")
    finally:
        canvas._thread_pool.shutdown()


def test_debug_uses_owner_metadata_and_isolates_parser_failures(node: PipelineChunker, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def chunk(filename: str, binary: bytes, **options: Any) -> list[dict[str, Any]]:
        calls.append((filename, binary, options["tenant_id"], options["parser_config"].pop("limit")))
        if len(calls) == 1:
            raise ValueError("private parser details")
        return [{"content_with_weight": "first", "image": object()}, {"text": "second", "page": 2}]

    monkeypatch.setattr(pipeline_chunker, "_load_chunker", lambda _: chunk)
    ref = {"file_id": "a" * 32, "created_by": "resource-owner", "name": "forged.pdf"}
    assert node.get_input_form()["sys.file_refs"]["type"] == "file"
    output = asyncio.run(node.invoke_async(**{"sys.file_refs": [ref, {"id": "b" * 32}, ref]}))
    assert calls == [("actual.csv", b"value\nowned\n", "caller", 3)] * 2
    assert output["chunks"] == ["first", "second"]
    assert output["chunks_full"] == [{"content_with_weight": "first"}, {"text": "second", "page": 2}]
    assert "Files: 3 | Chunks: 2" in output["summary"] and output["summary"].count("error") == 2
    assert "private" not in json.dumps(output)
    node.reset()
    assert asyncio.run(node.invoke_async())["chunks"] == []
    assert node.get_input_form()["sys.file_refs"]["type"] == "file"


def test_preflight_checks_later_files(runtime_uploads: tuple[Any, dict[str, Any], dict[str, Any]]) -> None:
    dsl = message_dsl("answer")
    dsl["components"]["split"] = {"obj": {"component_name": "PipelineChunker", "params": {"inputs": ["{begin@files}"]}}}
    with pytest.raises(RuntimeAttachmentError):
        FileService.validate_agent_file_inputs("caller", {"files": {"value": [{"id": "a" * 32}, {"id": "b" * 32}]}}, dsl)


def test_cancel_stops_before_read(node: PipelineChunker, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(node, "check_if_canceled", lambda stage: stage == "PipelineChunker processing")
    monkeypatch.setattr(FileService, "get_blob", lambda *args: pytest.fail("cancelled file read"))
    assert asyncio.run(node.invoke_async(**{"sys.file_refs": [{"id": "a" * 32}]}))["chunks"] == []


@pytest.mark.parametrize("source", ["Begin", "UserFillUp"])
def test_form_file_references_survive_pause_and_clear_on_reset(source: str, runtime_uploads: tuple[Any, dict[str, Any], dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = message_dsl("answer")
    dsl["components"]["begin"]["obj"]["component_name"] = source
    dsl["components"]["split"] = {"obj": {"component_name": "PipelineChunker", "params": {"inputs": ["{begin@document}"]}}, "upstream": [], "downstream": []}
    monkeypatch.setattr(FileService, "parse", lambda *args: "parsed")
    canvas = Canvas(json.dumps(dsl), "caller")
    try:
        form = canvas.get_component_obj("begin")
        asyncio.run(form._invoke_async(inputs={"document": {"type": "file", "value": [runtime_uploads[1]]}}))
        assert form.output("document") == ["parsed"]
        resumed = Canvas(str(canvas), "caller")
        try:
            split = resumed.get_component_obj("split")
            assert split.get_input() == {"begin@document": [{"id": "a" * 32}]}
            resumed.get_component_obj("begin").reset(True)
            assert not split.get_input()["begin@document"]
        finally:
            resumed._thread_pool.shutdown()
    finally:
        canvas._thread_pool.shutdown()
