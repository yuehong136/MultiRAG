"""Real route contracts; only the accepted image service boundary is faked."""

import asyncio
import inspect
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute, iter_route_contexts
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps.services.document_image_http import ImageReadRoute, thumbnail_url
from api.db.db_models import get_async_db
from api.db.services.document_image_service import ImageBytes, ImageStorageFailure, ImageUnavailable, InvalidImageBytes, InvalidImageInput
from api.identity.principal import Principal
from api.utils.api_utils import SDKAuthError, async_beta_token_required, async_current_user, async_document_reader

_READS = [
    ("/api/v1/thumbnails", "list_thumbnails", {"doc_ids": ["a", "b", "a"]}),
    ("/api/v1/documents/images/kb-key", "read_dataset_image", {}),
    ("/api/v1/documents/runtime/" + "a" * 32 + "/image", "read_runtime_image", {}),
]


def _module() -> Any:
    return sys.modules["api.apps.restful_apis.document"]


def _headers(response: Any) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in response.headers
    assert int(response.headers["content-length"]) == len(response.content)


def test_image_routes_have_real_async_dependencies_and_local_adapter(client: Any) -> None:
    contexts = {context.path: context.original_route for context in iter_route_contexts(client.app.routes) if isinstance(context.original_route, APIRoute)}
    for path in ["/api/v1/thumbnails", "/api/v1/documents/images/{image_id:path}", "/api/v1/documents/runtime/{file_id}/image"]:
        route = contexts[path]
        assert isinstance(route, ImageReadRoute)
        assert inspect.iscoroutinefunction(route.endpoint)
        dependencies = {dep.call for dep in route.dependant.dependencies}
        auth = async_current_user if "runtime" in path else async_document_reader
        assert auth in dependencies
        if "runtime" not in path:
            assert get_async_db in dependencies
        principal_dependency = next(dep for dep in route.dependant.dependencies if dep.call is auth)
        assert get_async_db in {dep.call for dep in principal_dependency.dependencies}
    assert not isinstance(contexts["/api/v1/documents/ingest"], ImageReadRoute)


@pytest.mark.parametrize("path,function,params", _READS)
def test_image_success_uses_trusted_dependencies(client: Any, monkeypatch: pytest.MonkeyPatch, path: str, function: str, params: dict[str, Any]) -> None:
    calls: list[tuple[Any, ...]] = []

    async def read(*args: Any) -> Any:
        calls.append(args)
        return {"a": None, "b": "data:image/webp;base64,abc"} if function == "list_thumbnails" else ImageBytes(b"raw-raster-result", "image/webp")

    monkeypatch.setattr(_module(), function, read)
    response = client.get(path, params=params)
    assert response.status_code == 200
    _headers(response)
    if function == "list_thumbnails":
        assert response.json() == {"code": 0, "message": "success", "data": {"a": None, "b": "data:image/webp;base64,abc"}}
        assert calls[0][2] == ["a", "b", "a"]
    else:
        assert response.content == b"raw-raster-result"
        assert response.headers["content-type"] == "image/webp"
    if function != "read_runtime_image":
        assert isinstance(calls[0][0], AsyncSession)
        principal = calls[0][1]
    else:
        principal = calls[0][0]
    assert isinstance(principal, Principal) and principal.platform_user_id == "user-unit"


@pytest.mark.parametrize("path,function,params", _READS)
@pytest.mark.parametrize(
    "failure,status,code,message",
    [
        (InvalidImageInput, 400, 101, "Invalid image request."),
        (ImageUnavailable, 404, 102, "Image is unavailable."),
        (InvalidImageBytes, 415, 102, "Image data is invalid."),
        (ImageStorageFailure, 500, 500, "Image could not be read."),
        (ValueError, 500, 500, "Image could not be read."),
        (RuntimeError, 500, 500, "Image could not be read."),
    ],
)
def test_image_errors_are_safe_json(
    client: Any, monkeypatch: pytest.MonkeyPatch, path: str, function: str, params: dict[str, Any], failure: type[Exception], status: int, code: int, message: str
) -> None:
    async def read(*args: Any) -> Any:
        raise failure() if failure in {InvalidImageInput, ImageUnavailable, InvalidImageBytes, ImageStorageFailure} else failure("private-key/private-token")

    monkeypatch.setattr(_module(), function, read)
    response = client.get(path, params=params)
    assert response.status_code == status
    assert response.json() == {"code": code, "message": message, "data": None}
    assert response.headers["content-type"] == "application/json"
    _headers(response)


@pytest.mark.parametrize("status,code", [(401, 401), (403, 109)])
@pytest.mark.parametrize("path,function,params", _READS)
def test_image_dependency_rejections_have_headers_and_safe_challenge(client: Any, monkeypatch: pytest.MonkeyPatch, path: str, function: str, params: dict[str, Any], status: int, code: int) -> None:
    async def deny() -> Principal:
        raise HTTPException(status, "private principal detail", headers={"WWW-Authenticate": "Bearer", "X-Private": "secret"})

    async def forbid(*args: Any) -> Any:
        pytest.fail("rejected credential reached image service")

    client.app.dependency_overrides[async_current_user if "runtime" in path else async_document_reader] = deny
    monkeypatch.setattr(_module(), function, forbid)
    response = client.get(path, params=params)
    assert response.status_code == status
    assert response.json() == {"code": code, "message": "Unauthorized", "data": None}
    _headers(response)
    assert response.headers["www-authenticate"] == "Bearer"
    assert "x-private" not in response.headers


def test_image_missing_query_validation_is_feature_local(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def forbid(*args: Any) -> Any:
        pytest.fail("invalid query reached service")

    monkeypatch.setattr(_module(), "list_thumbnails", forbid)
    response = client.get("/api/v1/thumbnails")
    assert response.status_code == 422
    assert response.json() == {"code": 101, "message": "Invalid image request.", "data": None}
    _headers(response)
    ordinary = client.post("/api/v1/documents/ingest", json={})
    assert ordinary.status_code == 422 and "cache-control" not in ordinary.headers


def test_image_openapi_removal(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert "/v1/document/thumbnails" not in paths
    assert not any(path.startswith("/v1/document/image") for path in paths)
    assert "/api/v1/documents/images/{image_id}" in paths
    assert paths["/api/v1/thumbnails"]["get"]["parameters"][0]["schema"]["type"] == "array"
    from api.db.services.document_service import DocumentService

    def forbid(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("removed JSON route reached service")

    monkeypatch.setattr(DocumentService, "get_thumbnails", forbid)
    response = client.get("/v1/document/thumbnails", params={"doc_ids": "private"})
    assert response.status_code == 404 and response.json()["code"] == 404
    assert "cache-control" not in response.headers


@pytest.mark.parametrize("method", ["GET", "POST", "HEAD"])
@pytest.mark.parametrize("path", ["/v1/document/image/kb-key.png", "/v1/document/image/kb-a-b%20%E7%A9%BA%25%2Fimage.png", "/v1/document/image/", "/v1/document/image"])
@pytest.mark.parametrize("authorization", [None, "Bearer malformed.jwt", "Bearer old-api-key"])
def test_retired_binary_image_is_routing_absence(client: Any, monkeypatch: pytest.MonkeyPatch, method: str, path: str, authorization: str | None) -> None:
    from urllib.parse import unquote, urlsplit

    from common import settings

    def forbid(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("retired image route reached a private dependency")

    for name in ["list_thumbnails", "read_dataset_image", "read_runtime_image"]:
        monkeypatch.setattr(_module(), name, forbid)
    monkeypatch.setattr(settings, "STORAGE_IMPL", SimpleNamespace(get=forbid, get_bytes=forbid))
    client.app.dependency_overrides[get_async_db] = forbid
    headers = {"Authorization": authorization} if authorization else {}
    response = client.request(method, path, headers=headers, params={"owner": "untrusted"}, follow_redirects=False)
    assert response.status_code == 404 and "location" not in response.headers
    assert response.headers["content-type"] == "application/json"
    if method == "HEAD":
        assert response.content == b""
    else:
        assert response.json() == {"code": 404, "message": "Not Found: " + unquote(urlsplit(str(response.request.url)).path), "data": None, "error": "Not Found"}


@pytest.mark.parametrize("value", [None, "", "data:image/png;base64,abc", "data:image/jpeg;base64,abc", "data:image/webp;base64,abc"])
def test_inline_and_absent_thumbnail_are_preserved(value: str | None) -> None:
    assert thumbnail_url("kb", value) == value


def test_thumbnail_reserved_characters_are_encoded_once() -> None:
    assert thumbnail_url("kb", "a-b 空间%/image.png") == "/api/v1/documents/images/kb-a-b%20%E7%A9%BA%E9%97%B4%25%2Fimage.png"


async def test_route_does_not_swallow_cancellation(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.requests import Request

    route = next(context.original_route for context in iter_route_contexts(client.app.routes) if context.path == "/api/v1/thumbnails")

    async def cancelled(request: Request) -> Any:
        raise asyncio.CancelledError()

    monkeypatch.setattr(APIRoute, "get_route_handler", lambda self: cancelled)
    with pytest.raises(asyncio.CancelledError):
        await route.get_route_handler()(Request({"type": "http"}))


def test_retired_image_read_distinguishes_queue_age_from_a_write() -> None:
    from copy import deepcopy

    from tests.support.document_image_http import _assert_retirement_unchanged

    before: dict[str, Any] = {
        "redis": {
            "age_sample_start_ms": 1000,
            "age_sample_end_ms": 1001,
            "consumers": {"readers": [{"idle": 2524, "inactive": -1}]},
            "pending": {"readers": [{"time_since_delivered": 2524}]},
            "dump": b"original stream",
        }
    }
    after = deepcopy(before)
    after["redis"].update(
        age_sample_start_ms=4528,
        age_sample_end_ms=4529,
        consumers={"readers": [{"idle": 6052, "inactive": -1}]},
        pending={"readers": [{"time_since_delivered": 6052}]},
    )
    _assert_retirement_unchanged(before, after)

    # A consumer can be touched between reads and still appear older than in the first snapshot.
    touched = deepcopy(after)
    touched["redis"]["consumers"]["readers"][0]["idle"] = 3000
    with pytest.raises(AssertionError):
        _assert_retirement_unchanged(before, touched)
    after["redis"]["dump"] = b"changed stream"
    with pytest.raises(AssertionError):
        _assert_retirement_unchanged(before, after)


_SHARED = "/api/v1/agentbots/agent-shared/sessions/session-one/images/" + "a" * 32


def _shared_module() -> Any:
    return sys.modules["api.apps.restful_apis.bot"]


def test_shared_run_image_route_reads_by_share_token(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    contexts = {context.path: context.original_route for context in iter_route_contexts(client.app.routes) if isinstance(context.original_route, APIRoute)}
    route = contexts["/api/v1/agentbots/{agent_id}/sessions/{session_id}/images/{file_id}"]
    assert isinstance(route, ImageReadRoute) and inspect.iscoroutinefunction(route.endpoint)
    dependencies = {dep.call for dep in route.dependant.dependencies}
    # A viewer of a shared Agent has its token and no account: the signed-in user is not asked for.
    assert async_beta_token_required in dependencies and get_async_db in dependencies and async_current_user not in dependencies
    calls: list[tuple[Any, ...]] = []

    async def tenant() -> str:
        return "tenant-of-the-token"

    async def read(*args: Any) -> ImageBytes:
        calls.append(args)
        return ImageBytes(b"raw-raster-result", "image/webp")

    client.app.dependency_overrides[async_beta_token_required] = tenant
    monkeypatch.setattr(_shared_module(), "read_shared_runtime_image", read)
    response = client.get(_SHARED)
    assert response.status_code == 200 and response.content == b"raw-raster-result" and response.headers["content-type"] == "image/webp"
    _headers(response)
    assert isinstance(calls[0][0], AsyncSession) and calls[0][1:] == ("tenant-of-the-token", "agent-shared", "session-one", "a" * 32)


@pytest.mark.parametrize(
    "failure,status,code,message",
    [
        (InvalidImageInput, 400, 101, "Invalid image request."),
        (ImageUnavailable, 404, 102, "Image is unavailable."),
        (InvalidImageBytes, 415, 102, "Image data is invalid."),
        (ImageStorageFailure, 500, 500, "Image could not be read."),
        (RuntimeError, 500, 500, "Image could not be read."),
    ],
)
def test_shared_run_image_errors_are_safe_json(client: Any, monkeypatch: pytest.MonkeyPatch, failure: type[Exception], status: int, code: int, message: str) -> None:
    async def tenant() -> str:
        return "tenant-of-the-token"

    async def read(*args: Any) -> Any:
        raise failure("private-key/private-token") if failure is RuntimeError else failure()

    client.app.dependency_overrides[async_beta_token_required] = tenant
    monkeypatch.setattr(_shared_module(), "read_shared_runtime_image", read)
    response = client.get(_SHARED)
    assert response.status_code == status and response.json() == {"code": code, "message": message, "data": None}
    _headers(response)


@pytest.mark.parametrize("authorization", [None, "Bearer", "Basic share-token", "share-token"])
def test_shared_run_image_without_a_share_token_is_unauthorized(client: Any, monkeypatch: pytest.MonkeyPatch, authorization: str | None) -> None:
    async def forbid(*args: Any) -> Any:
        pytest.fail("a request with no share token reached the image service")

    monkeypatch.setattr(_shared_module(), "read_shared_runtime_image", forbid)
    # The real dependency: a credential that is not a bearer token is refused before any lookup.
    response = client.get(_SHARED, headers={"Authorization": authorization} if authorization else {})
    assert response.status_code == 401 and response.json() == {"code": 401, "message": "Unauthorized", "data": None}
    _headers(response)


def test_shared_run_image_refused_token_says_nothing_of_why(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refused() -> str:
        raise SDKAuthError("Authentication error: API key is invalid!")

    client.app.dependency_overrides[async_beta_token_required] = refused
    response = client.get(_SHARED)
    assert response.status_code == 401 and response.json() == {"code": 401, "message": "Unauthorized", "data": None}
    _headers(response)
