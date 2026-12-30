"""Dataset scope validation must retain partial parser configuration semantics."""

from typing import Any

import pytest
from pydantic import ValidationError

from api.apps.restful_apis.dataset_api import CreateDatasetRequest, UpdateDatasetRequest
from api.utils.validation_utils import RaptorConfig


@pytest.mark.parametrize("scope", ["file", "dataset"])
def test_create_dataset_retains_raptor_scope_and_zero_limits(scope: str) -> None:
    request = CreateDatasetRequest(
        name="scope",
        parser_config={"raptor": {"scope": scope, "clustering_threshold": 0, "clustering_ratio": 1, "auto_disable_for_structured_data": False}, "auto_questions": 7},
    )
    config = request.model_dump()["parser_config"]
    assert config["raptor"]["scope"] == scope
    assert config["raptor"]["clustering_threshold"] == 0 and config["raptor"]["clustering_ratio"] == 1
    assert config["raptor"]["auto_disable_for_structured_data"] is False
    assert config["auto_questions"] == 7
    assert "ext" not in config and "ext" not in config["raptor"]


def test_create_scope_default_is_file() -> None:
    config = RaptorConfig()
    assert config.scope == "file"
    assert (config.max_token, config.clustering_threshold, config.clustering_ratio) == (512, 0.3, 0.5)
    assert "{cluster_content}" in config.prompt and "title" in config.prompt.lower()


@pytest.mark.parametrize("scope", ["file", "dataset"])
def test_dataset_scope_patch_stays_partial(scope: str) -> None:
    config = {"raptor": {"scope": scope, "future": False, "custom": 7}, "metadata": [{"key": "author"}]}
    request = UpdateDatasetRequest(parser_config=config)
    assert request.model_dump(exclude_unset=True) == {"parser_config": config}


def test_dataset_patch_without_scope_does_not_inject_file_default() -> None:
    config = {"raptor": {"use_raptor": False, "auto_disable_for_structured_data": False}, "parent_child": {}}
    assert UpdateDatasetRequest(parser_config=config).model_dump(exclude_unset=True) == {"parser_config": config}
    assert UpdateDatasetRequest(parser_config={}).model_dump(exclude_unset=True) == {"parser_config": {}}
    assert UpdateDatasetRequest(description="rename").model_dump(exclude_unset=True) == {"description": "rename"}


@pytest.mark.parametrize("scope", ["all", "Dataset", "", None, 0, [], {}])
@pytest.mark.parametrize("request_type", [CreateDatasetRequest, UpdateDatasetRequest])
def test_invalid_dataset_scope_is_rejected(scope: Any, request_type: type[CreateDatasetRequest] | type[UpdateDatasetRequest]) -> None:
    kwargs: dict[str, Any] = {"parser_config": {"raptor": {"scope": scope}}}
    if request_type is CreateDatasetRequest:
        kwargs["name"] = "scope"
    with pytest.raises(ValidationError):
        request_type(**kwargs)


def test_pipeline_create_keeps_scope_and_parser_dependency_contract() -> None:
    request = CreateDatasetRequest(name="pipeline", parse_type=2, pipeline_id="a" * 32, parser_config={"raptor": {"scope": "dataset"}})
    assert request.model_dump()["parser_config"]["raptor"]["scope"] == "dataset"
    assert request.chunk_method is None
    with pytest.raises(ValidationError):
        CreateDatasetRequest(name="pipeline", parse_type=2, pipeline_id="a" * 32, chunk_method="naive")


@pytest.mark.parametrize("request_type", [CreateDatasetRequest, UpdateDatasetRequest])
@pytest.mark.parametrize(
    "payload",
    [
        {"ext": {}},
        {"ext": {"pipeline_id": "a" * 32}},
        {"parser_config": {"ext": None}},
        {"parser_config": {"ext": {"chunk_token_num": 700}}},
        {"parser_config": {"raptor": {"ext": {"tree_builder": "psi"}}}},
        {"parser_config": {"raptor": {"ext": {}}}},
        {"parser_config": {"raptor": {"psi_bucket_size": None}}},
        {"parser_config": {"raptor": {"psi_exact_max_leaves": True}}},
        {"parser_config": {"raptor": {"psi_bucket_size": 4097}}},
    ],
)
def test_dataset_rejects_envelopes_and_invalid_psi_fields(request_type: type[CreateDatasetRequest] | type[UpdateDatasetRequest], payload: dict[str, Any]) -> None:
    kwargs = {"name": "scope", "parse_type": 2, "pipeline_id": "a" * 32} if request_type is CreateDatasetRequest else {}
    with pytest.raises(ValidationError):
        request_type.model_validate({**kwargs, **payload})


@pytest.mark.parametrize("key", ["threshold", "cluster_percentile", "tree_order", "max_cluster", "random_seed", "clustering_method", "tree_builder", "psi_exact_max_leaves", "psi_bucket_size", "ext"])
@pytest.mark.parametrize("request_type", [CreateDatasetRequest, UpdateDatasetRequest])
def test_old_raptor_fields_fail_before_partial_filter(key: str, request_type: type[CreateDatasetRequest] | type[UpdateDatasetRequest]) -> None:
    with pytest.raises(ValidationError):
        request_type(name="old-raptor", parser_config={"raptor": {"clustering_ratio": 0.5, key: None}})


@pytest.mark.parametrize("key", ["clustering_threshold", "clustering_ratio"])
@pytest.mark.parametrize("value", [float("inf"), float("nan"), -0.01, 1.01, False, "0", None])
def test_invalid_partial_clustering_number(key: str, value: object) -> None:
    with pytest.raises(ValidationError):
        UpdateDatasetRequest(parser_config={"raptor": {key: value}})
