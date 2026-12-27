"""Exercise real CLI commands against controlled HTTP responses."""

import importlib
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
    module = importlib.import_module("multirag_client")
    replies: list[tuple[int, Any]] = []
    requests: list[tuple[str, str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def respond(self) -> None:
            requests.append((self.command, self.path, self.rfile.read(int(self.headers.get("Content-Length", 0)))))
            status, data = replies.pop(0) if replies else (500, b"unexpected request")
            payload = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Authorization", "untrusted-login-token")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_DELETE = do_PUT = do_PATCH = respond

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        transport = module.HttpClient(port=server.server_port)
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield SimpleNamespace(
                module=module,
                transport=transport,
                admin=module.MultiRAGClient(transport, "admin"),
                user=module.MultiRAGClient(transport, "user"),
                replies=replies,
                requests=requests,
            )
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize(
    "status,payload",
    [
        (502, b"<html>private-proxy-body</html>"),
        (204, b""),
        (403, {"code": 0, "data": [{"role": "private-proxy-body"}]}),
        (200, b""),
        (200, []),
        (200, {"data": [{"role": "private-proxy-body"}]}),
        (200, {"code": False, "data": [{"role": "private-proxy-body"}]}),
        (200, {"code": 0, "retcode": 101, "data": [{"role": "private-proxy-body"}]}),
        (200, {"code": 102, "message": "Denied", "data": [{"role": "private-proxy-body"}]}),
    ],
)
def test_roles_require_an_acknowledgement(endpoint: Any, capsys: pytest.CaptureFixture[str], status: int, payload: Any) -> None:
    endpoint.replies.append((status, payload))
    endpoint.module.run_command(endpoint.admin, {"type": "list_roles"})
    out = capsys.readouterr().out
    assert "Fail to list roles" in out and "private-proxy-body" not in out
    if status != 200:
        assert f"HTTP {status}" in out
    if isinstance(payload, dict) and payload.get("message"):
        assert "Denied" in out


def test_http_failure_is_checked_before_json_and_login(endpoint: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from user import AuthException, login_user

    response = SimpleNamespace(status_code=503, json=lambda: pytest.fail("unexpected JSON decoding"))
    assert endpoint.module._command_result(response)["message"] == "HTTP 503"
    monkeypatch.setattr("user.encrypt_password", lambda _: "opaque")
    endpoint.replies.append((401, {"code": 0, "message": "private-proxy-body"}))
    with pytest.raises(AuthException, match="HTTP 401") as exc:
        login_user(endpoint.transport, "admin", "local", "test-only")
    assert "private-proxy-body" not in str(exc.value) and endpoint.transport.login_token is None


def test_admin_and_benchmark_count_only_success(endpoint: Any, capsys: pytest.CaptureFixture[str]) -> None:
    endpoint.replies.append((200, {"code": 0, "data": [{"role": "editor"}]}))
    endpoint.module.run_command(endpoint.admin, {"type": "list_roles"})
    assert "editor" in capsys.readouterr().out
    endpoint.replies.extend([(200, {"code": 0}), (500, {"code": 0}), (200, {"code": False}), (200, b"not JSON"), (200, {"code": 103})])
    endpoint.module.run_command(endpoint.admin, {"type": "benchmark", "command": {"type": "live_server"}, "iterations": 5})
    assert "SUCCESS: 1, FAILURE: 4" in capsys.readouterr().out
    assert len(endpoint.requests) == 6 and not endpoint.replies


@pytest.mark.parametrize("doc,expected", [({"dataset_id": "new", "kb_id": "old"}, "new"), ({"dataset_id": "", "kb_id": "old"}, "old"), ({}, None)])
def test_metadata_resolves_one_dataset_before_writing(endpoint: Any, doc: dict[str, str], expected: str | None, capsys: pytest.CaptureFixture[str]) -> None:
    endpoint.replies.extend([(200, {"code": 0, "data": [doc]}), (200, {"code": 0})])
    endpoint.module.run_command(endpoint.user, {"type": "set_metadata", "doc_id": "doc", "meta": '{"key":7}'})
    assert endpoint.requests[0][:2] == ("POST", "/v1/document/infos")
    out = capsys.readouterr().out
    if expected is None:
        assert len(endpoint.requests) == 1 and "Dataset ID not found" in out
    else:
        assert len(endpoint.requests) == 2 and "Success" in out
        method, path, body = endpoint.requests[1]
        assert (method, path) == ("PATCH", f"/api/v1/datasets/{expected}/documents/doc")
        assert json.loads(body) == {"meta_fields": {"key": 7}}


@pytest.mark.parametrize("operation", ["remove_tags", "drop_user_dataset", "import_docs_into_dataset"])
def test_dataset_lookup_failure_never_mutates(endpoint: Any, operation: str, capsys: pytest.CaptureFixture[str]) -> None:
    endpoint.replies.append((200, {"code": 101, "message": "Rejected", "data": [{"name": "kb", "id": "wrong"}]}))
    endpoint.module.run_command(endpoint.user, {"type": operation, "dataset_name": "kb", "tags": ["red"], "document_paths": []})
    assert len(endpoint.requests) == 1 and endpoint.requests[0][0] == "GET"
    assert "Rejected" in capsys.readouterr().out


def test_upload_and_remove_commands_require_http_success(endpoint: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "document.txt"
    path.write_text("document data")
    dataset = (200, {"code": 0, "data": [{"id": "d", "name": "kb"}]})
    endpoint.replies.extend([dataset, (503, {"code": 0}), dataset, (502, b"<html>private-proxy-body</html>"), (404, b"")])
    endpoint.module.run_command(endpoint.user, {"type": "import_docs_into_dataset", "dataset_name": "kb", "document_paths": [str(path)]})
    endpoint.module.run_command(endpoint.user, {"type": "remove_tags", "dataset_name": "kb", "tags": ["tag"]})
    endpoint.module.run_command(endpoint.user, {"type": "remove_chunks", "doc_id": "doc", "chunk_ids": ["chunk"]})
    out = capsys.readouterr().out
    assert all(f"HTTP {status}" in out for status in (503, 502, 404)) and "private-proxy-body" not in out and "Success" not in out
    assert len(endpoint.requests) == 5 and b"document data" in endpoint.requests[1][2]
    assert json.loads(endpoint.requests[3][2]) == {"tags": ["tag"]}
    assert json.loads(endpoint.requests[4][2]) == {"doc_id": "doc", "chunk_ids": ["chunk"]}


def test_provider_only_resumes_known_conflict(endpoint: Any, capsys: pytest.CaptureFixture[str]) -> None:
    endpoint.replies.extend([(409, {"message": "Another conflict"}), (409, {"message": "Provider already exists"}), (200, {"code": 0})])
    command = {"type": "create_model_provider", "provider_name": "local", "provider_key": "confidential-test-value"}
    endpoint.module.run_command(endpoint.user, command)
    assert len(endpoint.requests) == 1
    endpoint.module.run_command(endpoint.user, command)
    assert [row[0] for row in endpoint.requests] == ["PUT", "PUT", "POST"]
    out = capsys.readouterr().out
    assert out.count("Success") == 1 and "confidential-test-value" not in out


def test_health_failure_displays_only_component_statuses(endpoint: Any, capsys: pytest.CaptureFixture[str]) -> None:
    endpoint.replies.extend(
        [
            (500, {"code": 500, "data": {"status": "nok", "storage": "nok", "_meta": "sensitive", "redis": "private-host"}}),
            (500, b"<html>proxy body</html>"),
        ]
    )
    for expected in ('{"status": "nok", "storage": "nok"}', ""):
        with pytest.raises(RuntimeError, match="unavailable"):
            endpoint.module.run_command(endpoint.admin, {"type": "health_server"})
        assert capsys.readouterr().out.strip() == expected
