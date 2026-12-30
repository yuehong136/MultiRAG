"""HTTP pagination rejects ambiguous/coerced inputs before service execution."""

import sys
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.utils.pagination_utils import parse_pagination, validate_pagination, validate_rest_api_page_size
from api.utils.validation_utils import ListDatasetReq
from tests.support.resource_journal import ResourceJournal

ROUTES = [
    "/datasets",
    "/files",
    "/compilation-template-groups",
    "/datasets/kb/ingestions",
    "/datasets/kb/artifacts",
    "/datasets/kb/artifacts/topics",
    "/datasets/kb/documents",
    "/datasets/kb/documents/doc/chunks",
    "/agents",
    "/agents/agent/sessions",
    "/chats",
    "/chats/chat/sessions",
    "/connectors/connector/logs",
    "/mcp/servers",
    "/memories",
    "/memories/memory",
    "/searches",
    "/workspaces/kb/commits",
    "/datasets/kb/commits",
]


@pytest.fixture(autouse=True)
def case_journal(request: pytest.FixtureRequest) -> Iterator[ResourceJournal]:
    journal = ResourceJournal(request.node.nodeid)
    journal.event("boundaries", external_services=False)
    yield journal
    journal.event("case-complete", external_resources_created=False)


@pytest.mark.parametrize("value", [0, "0", 101, 1000, -1, True, False, None, 1.0, 1.2, float("nan"), float("inf"), "1.0", "", "true", [], {}])
def test_page_size_does_not_coerce_or_truncate(value: Any) -> None:
    with pytest.raises(ValueError):
        validate_rest_api_page_size(value)
    with pytest.raises(ValidationError):
        ListDatasetReq(page_size=value)


@pytest.mark.parametrize("value", [1, 100, "1", "100"])
def test_page_size_preserves_legal_boundaries(value: Any) -> None:
    assert validate_rest_api_page_size(value) == int(value)


@pytest.mark.parametrize("path", ROUTES)
def test_page_size_openapi_declares_bounded_defaults(client: TestClient, path: str) -> None:
    # Resolve templated paths from the public OpenAPI schema rather than a route fake.
    templates = {
        "/datasets/kb/artifacts": "/datasets/{dataset_id}/artifacts",
        "/datasets/kb/artifacts/topics": "/datasets/{dataset_id}/artifacts/topics",
        "/datasets/kb/ingestions": "/datasets/{dataset_id}/ingestions",
        "/datasets/kb/documents": "/datasets/{dataset_id}/documents",
        "/datasets/kb/documents/doc/chunks": "/datasets/{dataset_id}/documents/{document_id}/chunks",
        "/agents/agent/sessions": "/agents/{canvas_id}/sessions",
        "/chats/chat/sessions": "/chats/{chat_id}/sessions",
        "/connectors/connector/logs": "/connectors/{connector_id}/logs",
        "/memories/memory": "/memories/{memory_id}",
    }
    for scope in ("workspaces", "datasets"):
        templates[f"/{scope}/kb/commits"] = f"/{scope}/{{entity_id}}/commits"
    schema = client.app.openapi()["paths"]["/api/v1" + templates.get(path, path)]["get"]
    number = next(item["schema"] for item in schema["parameters"] if item["name"] == "page")
    assert number["minimum"] == 1 and number["default"] == 1
    size = next(item["schema"] for item in schema["parameters"] if item["name"] == "page_size")
    assert size["maximum"] == 100 and size["default"] == 30
    assert size["minimum"] == 1


@pytest.mark.parametrize("path", ROUTES)
def test_invalid_query_stops_before_handler(client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    # Avoid the independent agent ownership dependency querying a real DB; the
    # endpoint body is never allowed to run for invalid input.
    from types import SimpleNamespace

    agent_api = sys.modules["api.apps.restful_apis.agent"]
    client.app.dependency_overrides[agent_api._require_canvas_access] = lambda: SimpleNamespace(id="agent")
    invalid = ["0", "-1", "101", "1000", "", "1.0", "1.5", "nan", "inf", "true", "false", "null"]
    bad_pages = ["-1", "0", "1.0", "1.5", "nan", "inf", "true", "false", "null", "", "1_0", str(sys.maxsize)]
    for value in invalid:
        response = client.get("/api/v1" + path, params={"page_size": value})
        assert response.status_code == 422, (path, value, response.text)
    for value in bad_pages:
        response = client.get("/api/v1" + path, params={"page": value})
        assert response.status_code == 422, (path, value, response.text)
    for params in [
        [("page", str(sys.maxsize // 100 + 1)), ("page_size", "100")],
        [("page_size", "1"), ("page_size", "100")],
        [("page_size", "100"), ("page_size", "100")],
        [("page", "1"), ("page", "2")],
    ]:
        response = client.get("/api/v1" + path, params=params)
        assert response.status_code == 422, (path, params, response.text)


def test_retrieval_body_page_size_is_strict(client: TestClient) -> None:
    from api.utils.api_utils import async_current_user, current_user

    client.app.dependency_overrides[current_user] = client.app.dependency_overrides[async_current_user]
    for value in [0, -1, sys.maxsize, True, 1.0, "1", None, [], {}]:
        response = client.post("/api/v1/retrieval", json={"question": "q", "dataset_ids": ["kb"], "page": value})
        assert response.status_code == 422, (value, response.text)
    for value in [0, 101, True, 1.0, "1", None, [], {}]:
        response = client.post("/api/v1/retrieval", json={"question": "q", "dataset_ids": ["kb"], "page_size": value})
        assert response.status_code == 422, (value, response.text)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", (1, 30)),
        ("page=2", (2, 30)),
        ("page_size=1", (1, 1)),
        ("page=%20%2B0001&page_size=100&keywords=extra", (1, 100)),
        (f"page={sys.maxsize // 100}&page_size=100", (sys.maxsize // 100, 100)),
        (f"page={sys.maxsize}&page_size=1", (sys.maxsize, 1)),
    ],
)
async def test_public_pagination_window(query: str, expected: tuple[int, int]) -> None:
    request = Request({"type": "http", "query_string": query.encode()})
    assert await parse_pagination(request) == expected
    assert request.scope["query_string"] == query.encode()


@pytest.mark.parametrize(
    "query",
    [
        "page=0",
        "page_size=",
        "page=-0",
        "page_size=-1",
        "page_size=101",
        "page_size=1.0",
        "page=1e2",
        "page_size=1_0",
        "page_size=%EF%BC%92",
        "page=0x10",
        "page=1&page=2",
        "page_size=10&page_size=10",
        "page_size=private-value",
        "page=%20",
        f"page={sys.maxsize // 100 + 1}&page_size=100",
        "page=" + "9" * 5000,
    ],
)
async def test_public_pagination_invalid(query: str) -> None:
    request = Request({"type": "http", "query_string": query.encode()})
    with pytest.raises(RequestValidationError) as failure:
        await parse_pagination(request)
    errors = failure.value.errors()
    assert errors[0]["loc"] == ("query", query.split("=")[0])
    assert "private-value" not in str(errors)
    assert "input" not in errors[0]


@pytest.mark.parametrize("value", [None, True, 1.0, "1", 0, -2])
def test_public_pagination_json_does_not_coerce(value: Any) -> None:
    with pytest.raises(ValueError):
        validate_pagination(1, value)
    with pytest.raises(ValueError):
        validate_pagination(value, 1)
