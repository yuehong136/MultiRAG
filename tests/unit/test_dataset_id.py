from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.apps.restful_apis import dataset_api


def test_dataset_ids_are_canonical_before_duplicate_checks() -> None:
    for version in "0123456789abcdef":
        raw = f"018F42CE-5F00-{version}B44-B337-43E18F115169"
        key = UUID(raw).hex
        assert dataset_api.DeleteDatasetRequest(ids=[raw, "opaque-key"]).ids == [key, "opaque-key"]
        with pytest.raises(ValidationError, match="Duplicate"):
            dataset_api.DeleteDatasetRequest(ids=[raw, key])
    with pytest.raises(ValidationError, match="Invalid UUID"):
        dataset_api.DeleteDatasetRequest(ids=["0" * 32])


def test_dataset_tag_aggregation_normalizes_before_lookup(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "018F42CE-5F00-7B44-B337-43E18F115169"
    aggregate = AsyncMock(return_value=(True, []))
    monkeypatch.setattr(dataset_api.dataset_api_service, "aggregate_tags_async", aggregate)
    url = "/api/v1/datasets/tags/aggregation"
    assert client.get(url, params={"dataset_ids": f"{raw},{UUID(raw).hex}"}).json()["code"] == 0
    assert aggregate.await_args.args[1] == [UUID(raw).hex]
    assert client.get(url, params={"dataset_ids": f"{raw},{UUID(int=0)}"}).json()["code"] != 0
    assert aggregate.await_count == 1
