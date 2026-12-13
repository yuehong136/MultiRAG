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


def test_dataset_tag_routes_normalize_before_lookup(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "018F42CE-5F00-7B44-B337-43E18F115169"
    for method, operation, body in (
        ("GET", "list_tags_async", None),
        ("PUT", "rename_tag_async", {"from_tag": "a", "to_tag": "b"}),
        ("DELETE", "delete_tags_async", {"tags": ["a"]}),
    ):
        service = AsyncMock(return_value=(True, []))
        monkeypatch.setattr(dataset_api.dataset_api_service, operation, service)
        assert client.request(method, f"/api/v1/datasets/{raw}/tags", json=body).json()["code"] == 0
        assert service.await_args.args[1] == UUID(raw).hex
        assert client.request(method, f"/api/v1/datasets/{UUID(int=0)}/tags", json=body).json()["code"] != 0
        assert service.await_count == 1
