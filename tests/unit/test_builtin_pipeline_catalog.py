import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from api.apps.restful_apis.dataset_api import CreateDatasetRequest, UpdateDatasetRequest
from api.utils import builtin_pipelines
from api.utils.api_utils import get_parser_config
from api.utils.document_parser_mode import resolve_parser_mode
from api.utils.document_update_contract import DocumentUpdatePatch


def test_public_pipeline_catalog_and_parser_contract(client: Any) -> None:
    response = client.get("/api/v1/pipelines?type=builtin")
    assert response.status_code == 200 and response.json()["code"] == 0
    catalog = response.json()["data"]
    assert catalog == client.get("/api/v1/pipelines").json()["data"]
    expected = sorted("general qa resume manual table paper book laws presentation picture one audio email".split())
    assert set(catalog) == {"canvas", "total"}
    assert catalog["total"] == len(expected)
    assert [entry["id"] for entry in catalog["canvas"]] == expected
    for entry in catalog["canvas"]:
        parser_id = entry["id"]
        assert entry["filename"] == f"ingestion_pipeline_{parser_id}.json"
        template = json.loads((Path(__file__).parents[2] / "agent" / "templates" / entry["filename"]).read_text())
        assert entry["title"] == template["title"]["en"]
        details = client.get(f"/api/v1/pipelines/{parser_id}")
        assert details.status_code == 200 and details.json()["code"] == 0
        assert details.json()["data"] == {"dsl": template["dsl"]}
        if parser_id == "audio":
            dsl = details.json()["data"]["dsl"]
            [parser] = [item["obj"]["params"] for item in dsl["components"].values() if item["obj"]["component_name"] == "Parser"]
            assert parser["audio"]["output_format"] == "text"
        if parser_id == "picture":
            dsl = details.json()["data"]["dsl"]
            [parser] = [item["obj"]["params"] for item in dsl["components"].values() if item["obj"]["component_name"] == "Parser"]
            assert parser["image"]["output_format"] == "json"
            assert parser["video"]["output_format"] == "text"
        assert set(entry) <= {"title", "filename", "description", "id", "enabled"}
    assert client.get("/api/v1/pipelines?type=user").status_code == 400
    for parser_id in [*expected, "naive"]:
        assert CreateDatasetRequest(name="test", chunk_method=parser_id).chunk_method == parser_id
        assert UpdateDatasetRequest(chunk_method=parser_id).chunk_method == parser_id
        patch = DocumentUpdatePatch(chunk_method=parser_id)
        assert resolve_parser_mode(parser_id, None, chunk_method=patch.chunk_method).parser_id == parser_id
        assert get_parser_config(parser_id, None)["table_context_size"] == 0
    assert get_parser_config("general", None) == get_parser_config("naive", None)
    for parser_id in ["", "invalid", "NAIVE", "knowledge_graph", "../manual"]:
        with pytest.raises(ValueError, match="chunk_method"):
            resolve_parser_mode("naive", None, chunk_method=DocumentUpdatePatch(chunk_method=parser_id).chunk_method)
        for request in [CreateDatasetRequest, UpdateDatasetRequest]:
            with pytest.raises(ValidationError):
                request(name="test", chunk_method=parser_id)
    first = builtin_pipelines.list_builtin_pipelines()
    first[0]["title"] = "mutated"
    assert builtin_pipelines.list_builtin_pipelines() == catalog["canvas"]
    dsl = builtin_pipelines.builtin_pipeline_dsl("naive")
    assert dsl is not None and dsl == builtin_pipelines.builtin_pipeline_dsl("general")
    dsl["components"].clear()
    fresh = client.get("/api/v1/pipelines/naive").json()["data"]
    assert fresh["dsl"]["components"] and fresh == client.get("/api/v1/pipelines/general").json()["data"]
    for unknown_id in ("unknown", "knowledge_graph", "0" * 32):
        error = client.get(f"/api/v1/pipelines/{unknown_id}")
        assert error.status_code == 200 and error.json() == {"code": 102, "message": "pipeline not found"}


@pytest.mark.parametrize("content", [None, "{", "{}", '{"dsl": {}}', '{"dsl": {"components": {"File": {}}}}'])
def test_missing_or_malformed_pipeline_fails_closed(client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None) -> None:
    monkeypatch.setattr(builtin_pipelines, "_TEMPLATES", tmp_path)
    if content is not None:
        (tmp_path / "ingestion_pipeline_general.json").write_text(content)
    builtin_pipelines._registry.cache_clear()
    try:
        for path in ("/api/v1/pipelines", "/api/v1/pipelines/general"):
            response = client.get(path)
            assert response.status_code == 500 and response.json()["code"] == 500
            assert "data" not in response.json() and str(tmp_path) not in response.text
    finally:
        builtin_pipelines._registry.cache_clear()


@pytest.mark.parametrize("engine", ["milvus", "infinity", "elasticsearch"])
def test_retired_parser_is_absent_on_every_engine(client: Any, monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    monkeypatch.setenv("DOC_ENGINE", engine)
    rows = client.get("/api/v1/pipelines").json()["data"]["canvas"]
    assert len(rows) == 13 and all(item["id"] != "tag" and item["enabled"] is True for item in rows)
    assert client.get("/api/v1/pipelines/tag").json()["code"] != 0


@pytest.mark.parametrize("request_type", [CreateDatasetRequest, UpdateDatasetRequest])
def test_ambiguous_extension_cannot_override_parser(request_type: type[CreateDatasetRequest] | type[UpdateDatasetRequest]) -> None:
    for ext in ({"parser_id": "general"}, {"parser_id": "general", "chunk_method": "manual"}):
        with pytest.raises(ValidationError) as exc:
            request_type(name="test", chunk_method="naive", ext=ext)
        assert [(error["loc"], error["type"]) for error in exc.value.errors()] == [(("ext",), "extra_forbidden")]


@pytest.mark.parametrize("name", ["notes.txt", "paper.PDF", "book.docx", "inventory.xlsx", "faq.md"])
def test_preview_accepts_general_where_naive_is_supported(name: str) -> None:
    from api.db.services.document_service import DocumentService

    legacy, _ = DocumentService._resolve_parser_for_filename(name, "naive")
    current, parser_id = DocumentService._resolve_parser_for_filename(name, "general")
    assert current is legacy and parser_id == "general"


@pytest.mark.parametrize("name", ["slide.pptx", "mail.eml", "photo.png", "speech.mp3"])
def test_preview_respects_media_restrictions_for_both_general_aliases(name: str) -> None:
    from api.db.services.document_service import DocumentService

    for parser_id in ("naive", "general"):
        with pytest.raises(ValueError, match="Unsupported parser_id"):
            DocumentService._resolve_parser_for_filename(name, parser_id)


def test_laws_and_resume_runtime_and_editor_defaults(client: Any) -> None:
    laws = client.get("/api/v1/pipelines/laws").json()["data"]["dsl"]
    parser = "Parser:HipSignsRhyme"
    assert laws["components"][parser]["obj"]["params"]["pdf"]["remove_toc"] is True
    parser_form = next(node["data"]["form"] for node in laws["graph"]["nodes"] if node["id"] == parser)
    assert next(item for item in parser_form["setups"] if item["fileFormat"] == "pdf")["remove_toc"] is True

    resume = client.get("/api/v1/pipelines/resume").json()["data"]["dsl"]
    chunker = "TitleChunker:FlatMiceFix"
    form = next(node["data"]["form"] for node in resume["graph"]["nodes"] if node["id"] == chunker)
    for params, depth in [(form, "1"), (resume["components"][chunker]["obj"]["params"], 1)]:
        assert "root_chunk_as_heading" not in params
        assert params["hierarchy"] == depth and params["method"] == "hierarchy"


async def test_resume_header_appears_once_but_explicit_override_survives(client: Any) -> None:
    from agent.canvas import Graph
    from core.flow.chunker.title_chunker import TitleChunker, TitleChunkerParam

    dsl = client.get("/api/v1/pipelines/resume").json()["data"]["dsl"]
    component = "TitleChunker:FlatMiceFix"
    config = dsl["components"][component]["obj"]["params"]
    graph = Graph('{"components": {}}', tenant_id="resume")
    graph._doc_id = None
    try:
        for root in [False, True]:
            param = TitleChunkerParam().update({**config, **({"root_chunk_as_heading": True} if root else {})})
            chunker = TitleChunker(graph, component, param)
            items = [{"text": text} for text in ["张三 " + "简介 " * 120, "教育经历", "大学 " * 120, "工作经历", "工程师 " * 120]]
            result = await chunker.invoke(name="resume.docx", output_format="json", json=items)
            assert "_ERROR" not in result
            text = "".join(item["text"] for item in result["chunks"])
            assert text.count("张三") == (2 if root else 1)
            assert text.count("教育经历") == text.count("工作经历") == 1
            assert text.index("张三") < text.index("教育经历") < text.index("工作经历")
    finally:
        graph._thread_pool.shutdown(wait=True)
