"""Inbound MCP retrieval must enrich chunks only from complete document scans."""

import importlib.util
from pathlib import Path
from typing import Any

import httpx
import pytest

_spec = importlib.util.spec_from_file_location("multirag_mcp_metadata", Path(__file__).resolve().parents[2] / "mcp/server/server.py")
assert _spec is not None and _spec.loader is not None
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)


def _page(start: int, count: int, **fields: Any) -> httpx.Response:
    docs = [{"id": f"doc-{i}", "name": f"name-{i}", "meta_fields": {"index": i}} for i in range(start, start + count)]
    return httpx.Response(200, json={"code": 0, "data": {"docs": docs, **fields}})


def _connector(pages: list[httpx.Response | Exception | None]) -> tuple[Any, list[dict], list[str]]:
    connector = server.MultiRAGConnector(base_url="http://stub")
    requests: list[dict] = []
    dataset_requests: list[str] = []

    async def get(path: str, api_key: str, params: dict) -> httpx.Response | None:
        if path == "/datasets":
            dataset_requests.append(params["id"])
            return httpx.Response(200, json={"code": 0, "data": [{"name": f"dataset-{len(dataset_requests)}"}]})
        requests.append({"path": path, **params})
        if not pages:
            pytest.fail("unexpected page request or non-terminating pagination")
        response = pages.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    connector._get = get
    return connector, requests, dataset_requests


@pytest.mark.parametrize("count", [0, 5, 15, 30, 31, 45, 60, 90])
async def test_fetches_every_document_across_pages(count: int) -> None:
    connector, requests, _ = _connector([_page(start, min(30, count - start), total=count) for start in range(0, count + 1, 30)])
    first = await connector._get_document_metadata_cache(["ds"], api_key="a")
    assert {key: doc["meta_fields"]["index"] for key, doc in first[0].items()} == {f"doc-{i}": i for i in range(count)}
    assert await connector._get_document_metadata_cache(["ds"], api_key="a") == first
    assert requests == [{"path": "/datasets/ds/documents", "page": page, "page_size": 30, "orderby": "create_time"} for page in range(1, count // 30 + 2)]


@pytest.mark.parametrize("fields", [{}, {"total": None}, {"total": "invalid"}, {"total": -1}, {"total": 30}, {"total": 1000}])
async def test_short_page_ends_scan_regardless_of_total(fields: dict) -> None:
    connector, requests, _ = _connector([_page(0, 30, **fields), _page(30, 1, **fields)])
    docs, _ = await connector._get_document_metadata_cache(["ds"], api_key="a")
    assert len(docs) == 31 and docs["doc-30"]["name"] == "name-30"
    assert [request["page"] for request in requests] == [1, 2]


@pytest.mark.parametrize(
    "failure",
    [
        None,
        httpx.ReadTimeout("timeout"),
        httpx.Response(503, json={"code": 0, "data": {"docs": []}}),
        httpx.Response(200, json={"code": 100, "data": {"docs": []}}),
        httpx.Response(200, text="invalid json"),
        httpx.Response(200, json={"code": 0, "data": {}}),
        httpx.Response(200, json={"code": 0, "data": {"docs": None}}),
        httpx.Response(200, json={"code": 0, "data": {"docs": ["invalid"]}}),
        _page(0, 30),
    ],
)
async def test_later_failure_discards_pages_and_retries_only_failed_dataset(failure: httpx.Response | Exception | None) -> None:
    connector, requests, _ = _connector([_page(0, 30), failure, _page(90, 1), _page(0, 30), _page(30, 1)])
    docs, _ = await connector._get_document_metadata_cache(["one", "two"], api_key="a")
    assert set(docs) == {"doc-90"}
    docs, _ = await connector._get_document_metadata_cache(["one", "two"], api_key="a")
    assert set(docs) == {f"doc-{i}" for i in range(31)} | {"doc-90"}
    assert [request["page"] for request in requests] == [1, 2, 1, 1, 2]


async def test_first_page_error_is_not_an_empty_cache_hit() -> None:
    connector, requests, _ = _connector([httpx.Response(200, json={"code": 100}), _page(0, 1)])
    assert (await connector._get_document_metadata_cache(["ds"], api_key="a"))[0] == {}
    assert not connector._document_metadata_cache
    assert "doc-0" in (await connector._get_document_metadata_cache(["ds"], api_key="a"))[0]
    assert len(requests) == 2


async def test_both_caches_partition_identities_and_refresh() -> None:
    connector, requests, datasets = _connector([_page(1, 1), _page(2, 1), _page(3, 1), _page(0, 30), None, _page(4, 1)])
    load = connector._get_document_metadata_cache
    first = await load(["ds"], api_key="alpha")
    second = await load(["ds"], api_key="beta")
    assert first[1]["ds"]["name"] == "dataset-1" and set(first[0]) == {"doc-1"}
    assert second[1]["ds"]["name"] == "dataset-2" and set(second[0]) == {"doc-2"}
    assert await load(["ds"], api_key="alpha") == first
    refreshed = await load(["ds"], api_key="alpha", force_refresh=True)
    assert refreshed[1]["ds"]["name"] == "dataset-3" and set(refreshed[0]) == {"doc-3"}
    assert await load(["ds"], api_key="alpha") == refreshed
    assert (await load(["ds"], api_key="alpha", force_refresh=True))[0] == {}
    assert set((await load(["ds"], api_key="alpha"))[0]) == {"doc-4"}
    assert await load(["ds"], api_key="beta") == second
    assert len(requests) == 6 and len(datasets) == 4
    for cache in (connector._document_metadata_cache, connector._dataset_metadata_cache):
        assert "alpha" not in repr(cache) and "beta" not in repr(cache)


def test_independent_lru_limits_and_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = server.MultiRAGConnector("http://stub")
    limit = connector._MAX_DOCUMENT_CACHE
    assert limit == 32
    connector._MAX_DATASET_CACHE = 2
    keys = [(b"owner", str(i)) for i in range(limit + 8)]
    for key in keys:
        connector._set_cached_document_metadata_by_dataset(key, [("doc", {"name": key[1]})])
        connector._set_cached_dataset_metadata(key, {"name": key[1]})
    assert list(connector._document_metadata_cache) == keys[-limit:]
    assert list(connector._dataset_metadata_cache) == keys[-2:]
    assert connector._get_cached_document_metadata_by_dataset(keys[8]) == {"doc": {"name": "8"}}
    assert connector._get_cached_dataset_metadata(keys[-2]) == {"name": keys[-2][1]}
    connector._set_cached_document_metadata_by_dataset(keys[0], [])
    connector._set_cached_dataset_metadata(keys[0], {})
    assert keys[9] not in connector._document_metadata_cache and keys[8] in connector._document_metadata_cache
    assert list(connector._dataset_metadata_cache) == [keys[-2], keys[0]]
    monkeypatch.setattr(connector, "_is_cache_valid", lambda _: False)
    assert connector._get_cached_document_metadata_by_dataset(keys[0]) is None
    assert connector._get_cached_dataset_metadata(keys[0]) is None
    assert keys[0] not in connector._document_metadata_cache and keys[0] not in connector._dataset_metadata_cache
