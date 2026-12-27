import copy
from typing import Any

import pytest
from pydantic import ValidationError

from api.apps.restful_apis.dataset_api import CreateDatasetRequest, UpdateDatasetRequest
from api.apps.services.dataset_api_service import _merge_pipeline_parameters
from api.utils.api_utils import get_parser_config
from api.utils.document_pipeline_validation import pipeline_defaults, pipeline_with_parameters, validate_document_pipeline
from tests.support.document_parser_update import definition


def test_canonical_and_wrapped_pipeline_defaults_are_detached() -> None:
    source = definition()
    params = source["components"]["Parser"]["obj"]["params"]
    params["outputs"] = {"text": {"type": "string"}}
    original = copy.deepcopy(source)
    for value in (source, {"dsl": source}):
        validate_document_pipeline(value)
        result = pipeline_defaults(value)
        assert set(result) == {"Parser", "TokenChunker", "Tokenizer"}
        assert result["Parser"] == {"text&code": {"suffix": ["txt"], "output_format": "text"}}
        result["Parser"]["text&code"]["suffix"].append("csv")
        assert source == original


@pytest.mark.parametrize("previous", [{}, {"Parser": {"doc": {"output_format": "json"}}}])
def test_edit_only_seeds_missing_options_from_the_effective_canvas(previous: dict[str, Any]) -> None:
    graph = definition()
    options = graph["components"]["Parser"]["obj"]["params"]
    options["setups"]["pdf"] = {"parse_method": "deepdoc", "output_format": "json", "lang": "Chinese"}
    options["pdf"] = {"parse_method": "plain_text", "output_format": "text", "remove_toc": False}
    patch = {"Parser": {"pdf": {"remove_toc": True}}}
    originals = copy.deepcopy((graph, previous, patch))
    result = _merge_pipeline_parameters(graph, patch, previous)
    assert result == {"Parser": {**previous.get("Parser", {}), "pdf": {"parse_method": "plain_text", "output_format": "text", "remove_toc": True}}}
    result["Parser"]["pdf"].clear()
    result["Parser"].get("doc", {}).clear()
    assert (graph, previous, patch) == originals


@pytest.mark.parametrize("stored", [{}, {"output_format": "json"}])
def test_edit_normalizes_only_the_requested_parser_and_keeps_explicit_whole_families(stored: dict[str, Any]) -> None:
    graph = definition()
    options = graph["components"]["Parser"]["obj"]["params"]["setups"]
    options.update(pdf={"parse_method": "plain_text", "output_format": "text"}, doc={"remove_header_footer": True})
    previous = {"Parser": {"setups": {"pdf": {"lang": "Chinese"}, "doc": {"remove_header_footer": False}}, "pdf": stored}, "Tokenizer": {"setups": {"future": [1]}}}
    patch = {"Parser": {"setups": {"pdf": {"remove_header_footer": True}, "doc": {"remove_toc": True}}, "pdf": {"remove_toc": True}}}
    originals = copy.deepcopy((graph, previous, patch))
    result = _merge_pipeline_parameters(graph, patch, previous)
    assert result["Parser"] == {"pdf": {**stored, "remove_toc": True}, "doc": {"remove_header_footer": False, "remove_toc": True}}
    assert result["Tokenizer"] == previous["Tokenizer"]
    result["Tokenizer"]["setups"]["future"].append(2)
    assert (graph, previous, patch) == originals


def test_pipeline_defaults_and_nested_patches_do_not_seed_unedited_nodes() -> None:
    graph = definition()
    graph["components"]["TokenChunker"]["obj"]["params"] = {"chunk_size": 256, "options": {"enabled": True, "label": "canvas"}}
    config = _merge_pipeline_parameters(graph, {"TokenChunker": {"options": {"enabled": False}}}, {})
    assert config == {"TokenChunker": {"options": {"enabled": False, "label": "canvas"}}}
    assert _merge_pipeline_parameters(graph, {"Parser": {"setups": {"text&code": {"output_format": "json"}}}}, None)["Parser"] == {"text&code": {"suffix": ["txt"], "output_format": "json"}}


def test_pipeline_runtime_replaces_whole_top_level_options_only() -> None:
    base = {"pdf": {"parse_method": "naive", "output_format": "one"}, "doc": {"output_format": "one"}}
    graph = {"components": {"parser_0": {"obj": {"component_name": "Parser", "params": copy.deepcopy(base)}}, "sink": {"obj": {"component_name": "Tokenizer", "params": {"other": [2, 3]}}}}}
    patch = {"parser_0": {"pdf": {"output_format": "two"}, "docx": {"output_format": "one"}}, "unknown": {"none": None}}
    result = pipeline_with_parameters(graph, patch)["components"]
    params = result["parser_0"]["obj"]["params"]
    assert params == {"pdf": {"output_format": "two"}, "doc": {"output_format": "one"}, "docx": {"output_format": "one"}}
    assert result["sink"] == graph["components"]["sink"]
    params["pdf"].clear()
    result["sink"]["obj"]["params"]["other"].clear()
    assert graph["components"]["parser_0"]["obj"]["params"] == base
    assert patch["parser_0"]["pdf"] == {"output_format": "two"}
    assert graph["components"]["sink"]["obj"]["params"]["other"] == [2, 3]


@pytest.mark.parametrize("patch", [{"File": {"url": "new"}}, {"Parser": {"outputs": {}}}, {"Parser": []}, {"Parser": False}])
def test_file_and_outputs_are_not_dataset_parameters(patch: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="Invalid dataset parameters"):
        pipeline_with_parameters(definition(), patch)


def test_post_only_accepts_component_parameters_with_pipeline() -> None:
    patch = {"Extractor:one": {"auto_keywords": 0, "auto_questions": 3}}
    p = "1" * 32
    fields = {"name": "test", "parser_config": patch}
    with pytest.raises(ValidationError):
        CreateDatasetRequest.model_validate(fields)
    model = CreateDatasetRequest.model_validate({**fields, "parse_type": 2, "pipeline_id": p})
    assert model.parser_config and model.parser_config.model_dump(exclude_unset=True) == patch
    assert UpdateDatasetRequest.model_validate({"parser_config": patch, "pipeline_id": p}).model_dump(exclude_unset=True) == {"parser_config": patch, "pipeline_id": p}


@pytest.mark.parametrize("method", ["naive", "general", "manual", "paper", "book", "laws", "presentation", "qa"])
def test_graph_and_raptor_only_start_when_configured(method: str) -> None:
    config = get_parser_config(method, None)
    assert not {"graphrag", "raptor"} & config.keys()
    patch = {"raptor": {"use_raptor": True}, "graphrag": {"use_graphrag": False}}
    assert get_parser_config(method, patch) == {**config, **patch}


@pytest.mark.parametrize(
    ("selected", "fallback", "expected"),
    [
        ("model:" + "a" * 32, "tenant", "model:" + "a" * 32),
        ("chat@OpenAI", "tenant", "chat@OpenAI"),
        ("chat@rev@east@OpenAI", "tenant", "chat@rev@east@OpenAI"),
        ("", "tenant", "tenant"),
        ("  ", "tenant", "tenant"),
        ("", "", ""),
    ],
)
def test_dataset_extractor_uses_default_only_for_empty_models(monkeypatch: pytest.MonkeyPatch, selected: str, fallback: str, expected: str) -> None:
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from sqlalchemy.orm import Session

    from api.apps.services import dataset_api_service as service

    dsl = json.loads((Path(__file__).parents[2] / "agent/templates/ingestion_pipeline_general.json").read_text())["dsl"]
    key = "Extractor:AutoExtractDefault"
    params = dsl["components"][key]["obj"]["params"]
    params["llm_id"] = selected
    monkeypatch.setattr(service.TenantService, "get_by_id", lambda *_: SimpleNamespace(tenant_llm_id=fallback, llm_id=""))
    with Session() as db:
        config = service._pipeline_config(db, "owner", dsl, {})
        assert config[key]["llm_id"] == expected
        assert params["llm_id"] == selected
        assert service._pipeline_config(db, "owner", dsl, {key: {"llm_id": "other@OpenAI"}})[key]["llm_id"] == "other@OpenAI"
        assert service._pipeline_config(db, "owner", dsl, {key: {"auto_keywords": 1}}, previous=config)[key]["llm_id"] == expected
        with pytest.raises(ValueError, match="Invalid extractor model"):
            service._pipeline_config(db, "owner", dsl, {key: {"llm_id": 123}})
