"""file RESTful API 契约测试（Phase 2.5 批次 3：AsyncSession 收口）。

路由按 IO 面分形态，测试锁各自的类型契约：
- 纯 DB（create_folder/list/root/parent/ancestors/link-to-datasets）：路由层 run_sync——桩断言
  收到同步 facade（``sqlalchemy.orm.Session``）且在事件循环线程上；
- 混轨（upload/delete/move，存储与 DB 交错在共享 helper 内）：service ``*_async``
  包装——桩断言在工作线程收到 ``db_connection`` 自开的同步 Session；
- download：DB 面 run_sync（回调内取纯字段，ORM 不逸出），存储读取 to_thread。
upload_info 已于 11.11 转换（tests 见 test_upload_info_routes.py）。
link-to-datasets 使用独立的 ``restful_apis/file2document_api.py`` 网关。
"""

import asyncio
import sys
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from api.apps import deps
from api.apps.services import file_api_service
from api.db.db_models import get_db
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.utils.api_utils import async_current_tenant_id, async_runtime_upload_owner, current_tenant_id
from common.constants import RetCode


@pytest.fixture(autouse=True)
def ordinary_file_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.skills import core_files

    async def no_core(*args: Any, **kwargs: Any) -> None:
        return None

    async def ordinary_delete(svc: Any, tenant: str, ids: list[str]) -> Any:
        return await file_api_service.delete_files_async(tenant, ids)

    monkeypatch.setattr(core_files, "resolve", no_core)
    monkeypatch.setattr(core_files, "delete_files", ordinary_delete)


def _record(records, s):
    records.append({"session": s, "off_loop": threading.current_thread() is not threading.main_thread()})


def _assert_sync_facade(records, *, off_loop=None):
    assert records
    for r in records:
        assert isinstance(r["session"], Session), f"同步 service 收到 {type(r['session']).__name__}，应为 sqlalchemy.orm.Session"
        if off_loop is not None:
            assert r["off_loop"] is off_loop


def _route_module():
    """app 绑定的是 register_page spec-load 的模块实例（无 `_api` 后缀）。"""
    return sys.modules["api.apps.restful_apis.file"]


def _link_route_module():
    return sys.modules["api.apps.restful_apis.file2document"]


# ---------------------------------------------------------------------------
# 纯 DB 形态（路由层 run_sync）
# ---------------------------------------------------------------------------


def test_file_create_folder_json_branch(client, monkeypatch):
    records: list[dict] = []

    def _create_folder(s, tenant_id, name, pf_id, file_type):
        _record(records, s)
        assert (tenant_id, name, pf_id, file_type) == ("tenant-unit", "docs", None, "folder")
        return True, {"id": "f-1", "name": "docs"}

    monkeypatch.setattr(file_api_service, "create_folder", _create_folder)

    resp = client.post("/api/v1/files", json={"name": "docs", "type": "folder"})

    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == {"id": "f-1", "name": "docs"}
    _assert_sync_facade(records)


@pytest.mark.parametrize(
    "query,page,page_size",
    [
        ("", 1, 30),
        ("page=2", 2, 30),
        ("page_size=15", 1, 15),
        ("page=2&page_size=1", 2, 1),
        (f"page={sys.maxsize // 100}&page_size=100", sys.maxsize // 100, 100),
    ],
)
def test_file_list_envelope(client: TestClient, monkeypatch: pytest.MonkeyPatch, query: str, page: int, page_size: int) -> None:
    records: list[dict[str, Any]] = []
    requests: list[tuple[str, dict[str, Any]]] = []
    payload = {"total": 1, "files": [{"id": "f-1"}], "parent_folder": {"id": "root"}}

    def _list(s: Session, tenant_id: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        _record(records, s)
        requests.append((tenant_id, args))
        return True, payload

    monkeypatch.setattr(file_api_service, "list_files", _list)
    response = client.get("/api/v1/files" + ("?" + query if query else ""))

    assert response.status_code == 200
    assert requests == [("tenant-unit", {"parent_id": None, "keywords": "", "page": page, "page_size": page_size, "orderby": "create_time", "desc": True})]
    body = response.json()
    assert body["code"] == 0
    assert body["data"] == payload
    _assert_sync_facade(records)


@pytest.mark.parametrize(
    "query",
    ["page=0", "page_size=0", "page_size=101", "page=1&page=2", "page_size=15&page_size=30", "page_size=1.5", f"page={sys.maxsize // 100 + 1}&page_size=100"],
)
def test_invalid_file_list_window_never_calls_service(client: TestClient, monkeypatch: pytest.MonkeyPatch, query: str) -> None:
    calls: list[dict[str, Any]] = []

    def _list(s: Session, tenant_id: str, args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        calls.append(args)
        return True, {}

    monkeypatch.setattr(file_api_service, "list_files", _list)
    response = client.get(f"/api/v1/files?{query}")

    assert response.status_code == 422
    assert not calls


def test_file_root_folder(client, monkeypatch):
    records: list[dict] = []
    monkeypatch.setattr(FileService, "get_root_folder", classmethod(lambda cls, s, tid: _record(records, s) or {"id": "root", "name": "/"}))

    body = client.get("/api/v1/files/root").json()

    assert body["code"] == 0
    assert body["data"] == {"root_folder": {"id": "root", "name": "/"}}
    _assert_sync_facade(records)


def test_file_parent_and_ancestors(client, monkeypatch):
    records: list[dict] = []
    monkeypatch.setattr(file_api_service, "get_parent_folder", lambda s, fid, user_id=None: _record(records, s) or (True, {"parent_folder": {"id": "p-1"}}))
    monkeypatch.setattr(file_api_service, "get_all_parent_folders", lambda s, fid, user_id=None: _record(records, s) or (True, {"parent_folders": [{"id": "p-1"}]}))

    parent = client.get("/api/v1/files/f-1/parent").json()
    ancestors = client.get("/api/v1/files/f-1/ancestors").json()

    assert parent["code"] == 0 and parent["data"] == {"parent_folder": {"id": "p-1"}}
    assert ancestors["code"] == 0 and ancestors["data"] == {"parent_folders": [{"id": "p-1"}]}
    _assert_sync_facade(records)


# ---------------------------------------------------------------------------
# 混轨形态（service *_async 包装：工作线程 + db_connection 自开短会话）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "multipart,global_limit,expected",
    [
        ("", "", 1 << 30),
        ("   ", "45", 45),
        (" 78 ", "45", 78),
        ("0", "4", 1 << 30),
        ("-1", "10", 1 << 30),
        ("1_000", "3", 1 << 30),
        ("2MB", "", 1 << 30),
        ("", str(1 << 63), 1 << 30),
        (str((1 << 63) - 1), "", (1 << 63) - 1),
    ],
)
def test_deployment_upload_limit(monkeypatch: pytest.MonkeyPatch, multipart: str, global_limit: str, expected: int) -> None:
    monkeypatch.setenv("MAX_MULTIPART_CONTENT_LENGTH", multipart)
    monkeypatch.setenv("MAX_CONTENT_LENGTH", global_limit)
    assert file_api_service.deployment_upload_max_bytes() == expected


def test_upload_stream_and_service_enforce_batch_limit(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    request = httpx.Request("POST", "http://testserver/api/v1/files", files=[("file", ("a", b"hello")), ("file", ("b", b"world"))])
    body = request.read()
    monkeypatch.setenv("MAX_MULTIPART_CONTENT_LENGTH", str(len(body) - 1))
    response = client.post("/api/v1/files", headers={"Content-Type": request.headers["content-type"], "Content-Length": "1"}, content=body)
    assert response.status_code == 413, response.text
    monkeypatch.setenv("MAX_MULTIPART_CONTENT_LENGTH", "9")
    with Session() as db:
        ok, error = file_api_service.upload_file(db, "owner", None, [(b"hello", "a"), (b"world", "b")])
        assert not ok and "upload limit" in error


@pytest.mark.parametrize("reason", ["cancel", "read", "overrun", "incomplete"])
async def test_partial_upload_closes_spooled_file(client: TestClient, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    from starlette import formparsers
    from starlette.requests import Request

    opened: list[Any] = []
    original = formparsers.SpooledTemporaryFile

    def track(*args: Any, **kwargs: Any) -> Any:
        temp = original(*args, **kwargs)
        opened.append(temp)
        return temp

    monkeypatch.setattr(formparsers, "SpooledTemporaryFile", track)
    chunk = b'--b\r\nContent-Disposition: form-data; name="file"; filename="test.txt"\r\n\r\n' + b"x" * (2 << 20)
    messages = [{"type": "http.request", "body": chunk, "more_body": True}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        if reason == "cancel":
            raise asyncio.CancelledError()
        if reason == "read":
            raise OSError("controlled read failure")
        return {"type": "http.request", "body": b"" if reason == "incomplete" else b"!", "more_body": False}

    request = Request({"type": "http", "headers": [(b"content-type", b"multipart/form-data; boundary=b")]}, receive)
    error = {"cancel": asyncio.CancelledError, "read": OSError}.get(reason, formparsers.MultiPartException)
    with pytest.raises(error):
        await _route_module()._upload_form(request, len(chunk))
    assert len(opened) == 1 and opened[0].closed


def test_file_upload_multipart_runs_off_loop(client, monkeypatch):
    records: list[dict] = []

    def _upload(s, tenant_id, pf_id, file_contents):
        _record(records, s)
        assert (tenant_id, pf_id) == ("tenant-unit", "pf-1")
        assert file_contents == [(b"hello", "a.txt")]
        return True, [{"id": "f-1", "name": "a.txt"}]

    monkeypatch.setattr(file_api_service, "upload_file", _upload)

    resp = client.post("/api/v1/files", files=[("file", ("a.txt", b"hello"))], data={"parent_id": "pf-1"})

    body = resp.json()
    assert body["code"] == 0
    assert body["data"] == [{"id": "f-1", "name": "a.txt"}]
    _assert_sync_facade(records, off_loop=True)  # 混轨块必须在工作线程执行


def test_file_upload_requires_file_part(client):
    resp = client.post("/api/v1/files", files=[("other", ("a.txt", b"x"))])

    body = resp.json()
    assert body["code"] == int(RetCode.ARGUMENT_ERROR)
    assert body["message"] == "No file part!"


def test_file_delete_runs_off_loop(client, monkeypatch):
    records: list[dict] = []

    def _delete(s, uid, file_ids):
        _record(records, s)
        assert (uid, file_ids) == ("tenant-unit", ["f-1", "f-2"])
        return True, {"success_count": 2, "errors": []}

    monkeypatch.setattr(file_api_service, "delete_files", _delete)

    body = client.request("DELETE", "/api/v1/files", json={"ids": ["f-1", "f-2"]}).json()

    assert body["code"] == 0
    assert body["data"] == {"success_count": 2, "errors": []}
    _assert_sync_facade(records, off_loop=True)


def test_file_move_runs_off_loop(client, monkeypatch):
    records: list[dict] = []

    def _move(s, uid, src_file_ids, dest_file_id, new_name):
        _record(records, s)
        assert (src_file_ids, dest_file_id, new_name) == (["f-1"], "d-1", "renamed.txt")
        return True, True

    monkeypatch.setattr(file_api_service, "move_files", _move)

    body = client.post("/api/v1/files/move", json={"src_file_ids": ["f-1"], "dest_file_id": "d-1", "new_name": "renamed.txt"}).json()

    assert body["code"] == 0
    assert body["data"] is True
    _assert_sync_facade(records, off_loop=True)


# ---------------------------------------------------------------------------
# download（DB run_sync + 存储 to_thread）
# ---------------------------------------------------------------------------


class _FakeStorage:
    def __init__(self, blobs):
        self.blobs = blobs
        self.calls: list[dict] = []

    def get_bytes(self, bucket, name):
        self.calls.append({"bucket": bucket, "name": name, "off_loop": threading.current_thread() is not threading.main_thread()})
        return self.blobs.get((bucket, name))

    get = get_bytes


def test_file_download_streams_blob_off_loop(client, monkeypatch):
    records: list[dict] = []
    monkeypatch.setattr(
        file_api_service,
        "get_file_content",
        lambda s, uid, fid: _record(records, s) or (True, SimpleNamespace(parent_id="pf-1", location="a.txt", name="a.txt", type="doc")),
    )
    storage = _FakeStorage({("pf-1", "a.txt"): b"hello"})
    client.app.dependency_overrides[deps.get_storage] = lambda: storage

    resp = client.get("/api/v1/files/f-1")

    assert resp.status_code == 200
    assert resp.content == b"hello"
    assert resp.headers["content-disposition"] == "attachment; filename=a.txt"
    assert storage.calls and all(c["off_loop"] for c in storage.calls)  # 存储读取必须在工作线程
    _assert_sync_facade(records)


def test_file_download_falls_back_to_document_address(client, monkeypatch):
    records: list[dict] = []
    monkeypatch.setattr(
        file_api_service,
        "get_file_content",
        lambda s, uid, fid: _record(records, s) or (True, SimpleNamespace(parent_id="pf-1", location="gone.txt", name="gone.txt", type="doc")),
    )
    monkeypatch.setattr(File2DocumentService, "get_storage_address", classmethod(lambda cls, s, file_id: _record(records, s) or ("kb-bucket", "doc-loc")))
    storage = _FakeStorage({("kb-bucket", "doc-loc"): b"fallback"})
    client.app.dependency_overrides[deps.get_storage] = lambda: storage

    resp = client.get("/api/v1/files/f-1")

    assert resp.content == b"fallback"
    assert [(c["bucket"], c["name"]) for c in storage.calls] == [("pf-1", "gone.txt"), ("kb-bucket", "doc-loc")]
    _assert_sync_facade(records)


@pytest.mark.parametrize("fallback", [False, True])
def test_file_download_zero_bytes_are_valid(client: Any, monkeypatch: pytest.MonkeyPatch, fallback: bool) -> None:
    monkeypatch.setattr(file_api_service, "get_file_content", lambda *args: (True, SimpleNamespace(parent_id="pf-1", location="empty", name="empty.txt", type="doc")))
    addresses: list[str] = []
    monkeypatch.setattr(File2DocumentService, "get_storage_address", classmethod(lambda cls, s, file_id: addresses.append(file_id) or ("kb", "empty-fallback")))
    storage = _FakeStorage({("kb", "empty-fallback") if fallback else ("pf-1", "empty"): b""})
    client.app.dependency_overrides[deps.get_storage] = lambda: storage
    response = client.get("/api/v1/files/f-1")
    assert response.status_code == 200 and response.content == b""
    assert response.headers["content-disposition"] == "attachment; filename=empty.txt"
    assert len(storage.calls) == (2 if fallback else 1)
    assert addresses == (["f-1"] if fallback else [])


@pytest.mark.parametrize("mode", ["missing", "transport", "invalid", "legacy", "fallback-transport"])
def test_file_download_missing_and_uncertain_reads(client: Any, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setattr(file_api_service, "get_file_content", lambda *args: (True, SimpleNamespace(parent_id="pf-1", location="gone", name="gone.txt", type="doc")))
    addresses: list[str] = []
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(File2DocumentService, "get_storage_address", classmethod(lambda cls, s, file_id: addresses.append(file_id) or ("kb", "gone")))

    def read(bucket: str, key: str) -> Any:
        calls.append((bucket, key))
        if mode == "transport" or (mode == "fallback-transport" and bucket == "kb"):
            raise OSError("private storage details")
        return "not bytes" if mode == "invalid" else None

    def forbidden(*args: Any) -> Any:
        pytest.fail("download reached legacy storage or wrote storage")

    storage = SimpleNamespace(get=forbidden, put=forbidden, rm=forbidden)
    if mode != "legacy":
        storage.get_bytes = read
    client.app.dependency_overrides[deps.get_storage] = lambda: storage
    response = client.get("/api/v1/files/f-1")
    assert response.status_code == (404 if mode == "missing" else 503)
    assert response.json()["code"] != 0 and response.json()["data"] is None
    assert "private" not in response.text and "content-disposition" not in response.headers
    assert addresses == (["f-1"] if mode in {"missing", "fallback-transport"} else [])
    assert len(calls) == (0 if mode == "legacy" else 2 if mode in {"missing", "fallback-transport"} else 1)


def test_file_download_denied(client, monkeypatch):
    monkeypatch.setattr(file_api_service, "get_file_content", lambda s, uid, fid: (False, "no authorization"))

    body = client.get("/api/v1/files/f-1").json()

    assert body["code"] == int(RetCode.DATA_ERROR)
    assert body["message"] == "no authorization"


# ---------------------------------------------------------------------------
# convert 与 attachment 下载（收编自 sdk/files.py 的专有端点）
# ---------------------------------------------------------------------------


def test_file_link_to_datasets_schedules_background_work(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    records: list[dict] = []
    folder = SimpleNamespace(id="folder-1", type="folder")
    inner = SimpleNamespace(id="inner-1", type="doc")
    monkeypatch.setattr(
        FileService,
        "get_by_ids",
        classmethod(lambda cls, s, ids: _record(records, s) or ([folder] if ids == ["folder-1"] else [inner])),
    )
    monkeypatch.setattr(FileService, "get_all_innermost_file_ids", classmethod(lambda cls, s, fid, acc: _record(records, s) or ["inner-1"]))
    kb = SimpleNamespace(id="kb-1")
    monkeypatch.setattr(KnowledgebaseService, "get_by_id", classmethod(lambda cls, s, kid: _record(records, s) or kb))
    route_module = _link_route_module()
    monkeypatch.setattr(route_module, "is_skill_managed", lambda *_args: False)
    monkeypatch.setattr(route_module, "is_python_core", lambda *_args: False)
    monkeypatch.setattr(route_module.File2DocumentService, "get_by_file_id", lambda *args: [])
    monkeypatch.setattr(route_module, "check_file_team_permission", lambda *_args: True)
    monkeypatch.setattr(route_module, "check_kb_team_permission", lambda *_args: True)
    scheduled: list[tuple] = []
    monkeypatch.setattr(route_module, "convert_files_with_new_session", lambda *args: scheduled.append(args))

    resp = client.post("/api/v1/files/link-to-datasets?mode=add", json={"kb_ids": ["kb-1"], "file_ids": ["folder-1"]})

    body = resp.json()
    assert body["retcode"] == 0
    assert body["data"] is True
    assert scheduled == [(["inner-1"], ["kb-1"], "tenant-unit", "add")]  # TestClient 同步执行 background task
    _assert_sync_facade(records)


@pytest.mark.parametrize(
    "body",
    [
        "{}",
        '{"file_ids":["f"]}',
        '{"kb_ids":[]}',
        '{"file_ids":[],"kb_ids":[]}',
        '{"file_ids":["f"],"kb_ids":null}',
        '{"file_ids":["f"],"kb_ids":[" "]}',
        '{"file_ids":["f"],"kb_ids":[],"remove_kb_ids":null}',
        '{"file_ids":["f"],"kb_ids":[1]}',
        '{"file_ids":["f"],"kb_ids":[],"extra":false}',
        '{"file_ids":["f"],"kb_ids":["k"],"remove_kb_ids":["k"]}',
        '{"file_ids":["f"],"kb_ids":["k"],"kb_ids":[]}',
        '{"file_ids":["f"],"kb_ids":[]}{}',
    ],
)
def test_link_invalid_body_cannot_clear_links(client: TestClient, body: str) -> None:
    response = client.post("/api/v1/files/link-to-datasets", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("query", ["?mode=add", "?mode=add&mode=replace", "?mode=", "?other=1"])
def test_link_invalid_mode_cannot_clear_links(client: TestClient, query: str) -> None:
    response = client.post("/api/v1/files/link-to-datasets" + query, json={"kb_ids": [], "file_ids": ["f"], "remove_kb_ids": ["k"]})
    assert response.status_code == 422, response.text


def test_file_link_to_datasets_rejects_missing_file(client, monkeypatch):
    monkeypatch.setattr(FileService, "get_by_ids", classmethod(lambda cls, s, ids: []))
    scheduled: list[tuple] = []
    monkeypatch.setattr(_link_route_module(), "convert_files_with_new_session", lambda *args: scheduled.append(args))

    body = client.post("/api/v1/files/link-to-datasets", json={"kb_ids": ["kb-1"], "file_ids": ["missing"]}).json()

    assert body["retmsg"] == "File not found!"
    assert scheduled == []


def test_file_link_to_datasets_rejects_unauthorized_file(client, monkeypatch):
    file = SimpleNamespace(id="file-1", type="doc")
    monkeypatch.setattr(FileService, "get_by_ids", classmethod(lambda cls, s, ids: [file]))
    monkeypatch.setattr(KnowledgebaseService, "get_by_id", classmethod(lambda cls, s, kid: SimpleNamespace(id=kid)))
    route_module = _link_route_module()
    monkeypatch.setattr(route_module, "check_file_team_permission", lambda *_args: False)
    monkeypatch.setattr(route_module, "check_kb_team_permission", lambda *_args: True)
    scheduled: list[tuple] = []
    monkeypatch.setattr(route_module, "convert_files_with_new_session", lambda *args: scheduled.append(args))

    body = client.post("/api/v1/files/link-to-datasets", json={"kb_ids": ["kb-1"], "file_ids": ["file-1"]}).json()

    assert body["message"] == "no authorization"
    assert scheduled == []


def test_file_link_route_replaces_removed_legacy_routes(client):
    schema = client.app.openapi()

    assert schema["paths"]["/api/v1/files/link-to-datasets"]["post"].get("deprecated") is not True
    assert "/api/v1/file/convert" not in schema["paths"]
    assert "/v1/file2document/convert" not in schema["paths"]


def test_file_download_attachment_off_loop(client):
    storage = _FakeStorage({("tenant-unit", "att-1"): b"# md"})
    client.app.dependency_overrides[deps.get_storage] = lambda: storage

    resp = client.get("/api/v1/file/download/att-1?ext=md")

    assert resp.status_code == 200
    assert resp.content == b"# md"
    assert storage.calls[0]["off_loop"] is True


@pytest.mark.parametrize("blobs", [{}, {("tenant-unit", "att-1"): b""}, {("foreign", "att-1"): b"foreign bytes"}])
def test_file_download_attachment_missing_or_empty(client: Any, blobs: dict[tuple[str, str], bytes]) -> None:
    storage = _FakeStorage(blobs)
    client.app.dependency_overrides[deps.get_storage] = lambda: storage

    response = client.get("/api/v1/file/download/att-1")

    assert response.status_code == 404
    assert response.json() == {"code": int(RetCode.DATA_ERROR), "message": "Attachment not found!", "data": None}
    assert storage.calls == [{"bucket": "tenant-unit", "name": "att-1", "off_loop": True}]


def test_file_download_attachment_storage_error(client: Any) -> None:
    def read(_bucket: str, _name: str) -> bytes:
        raise OSError("private storage details")

    client.app.dependency_overrides[deps.get_storage] = lambda: SimpleNamespace(get_bytes=read)

    response = client.get("/api/v1/file/download/att-1")

    assert response.status_code == 503
    assert response.json() == {"code": int(RetCode.SERVER_ERROR), "message": "Attachment could not be read", "data": None}


# ---------------------------------------------------------------------------
# 依赖树（11 条路由全部纯异步轨）
# ---------------------------------------------------------------------------


def test_file_routes_have_pure_async_dependency_tree(client: TestClient, route_dependency_calls: Callable[[Any, str, str], set]) -> None:
    import api.apps as api_apps

    for method, path in (
        ("POST", "/api/v1/files"),
        ("GET", "/api/v1/files"),
        ("POST", "/api/v1/files/upload_info"),
        ("GET", "/api/v1/files/root"),
        ("DELETE", "/api/v1/files"),
        ("POST", "/api/v1/files/move"),
        ("GET", "/api/v1/files/{file_id}"),
        ("GET", "/api/v1/files/{file_id}/parent"),
        ("GET", "/api/v1/files/{file_id}/ancestors"),
        ("POST", "/api/v1/files/link-to-datasets"),
        ("GET", "/api/v1/file/download/{attachment_id}"),
    ):
        calls = route_dependency_calls(client.app, method, path)
        assert get_db not in calls, f"{method} {path} 依赖树含同步 get_db"
        assert current_tenant_id not in calls, f"{method} {path} 依赖树含同步 current_tenant_id"
        assert api_apps.manager not in calls, f"{method} {path} 依赖树含同步 manager"
        auth = async_runtime_upload_owner if path == "/api/v1/files/upload_info" else async_current_tenant_id
        assert auth in calls, f"{method} {path} 缺异步鉴权依赖"


def test_file_delete_partial_failure_keeps_payload(client, monkeypatch) -> None:
    monkeypatch.setattr(file_api_service, "delete_files", lambda *args: (False, {"success_count": 1, "errors": ["No authorization for file f-2"]}))
    response = client.request("DELETE", "/api/v1/files", json={"ids": ["f-1", "f-2"]})
    assert response.status_code == 200
    assert response.json()["code"] == int(RetCode.DATA_ERROR)
    assert response.json()["data"] == {"success_count": 1, "errors": ["No authorization for file f-2"]}
