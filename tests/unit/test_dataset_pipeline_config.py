import copy
from typing import Any

import pytest
from pydantic import ValidationError

from api.apps.restful_apis.dataset_api import CreateDatasetRequest, UpdateDatasetRequest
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
