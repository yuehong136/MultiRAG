"""Credential rotation, denial and redaction across HTTP and isolated SQL."""

import base64
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.apps.services import langfuse_api_service
from api.db.db_models import TenantLangfuse
from tests.support.rest_document_contract import call
from tests.support.rest_document_contract import rest_documents as rest_documents


def test_langfuse_credentials_http(rest_documents: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = rest_documents
    public, first, second = (uuid4().hex for _ in range(3))
    expected_secret = first
    mode = "ok"
    calls = []

    class ProjectHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            calls.append(self.path)
            expected = base64.b64encode(f"{public}:{expected_secret}".encode()).decode()
            valid = self.headers.get("Authorization") == "Basic " + expected
            self.send_response(401 if not valid else 302 if mode == "redirect" else 502 if mode == "outage" else 200)
            if mode == "redirect":
                self.send_header("Location", "/redirected")
            self.end_headers()
            payload = {"data": [{"id": "project", "name": second if mode == "reflect" else "safe"}]}
            self.wfile.write(json.dumps(payload).encode() if mode != "outage" else second.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), ProjectHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host = f"http://127.0.0.1:{server.server_port}"
        path = "/langfuse/api-key"
        monkeypatch.setattr(langfuse_api_service, "get_app_config", lambda: SimpleNamespace(observability=SimpleNamespace(langfuse_allowed_hosts=["127.0.0.1"])))
        keys = {"host": host, "public_key": public, "secret_key": first}

        def send(method: str, **kwargs: Any) -> dict[str, Any]:
            response = call(env, method, path, **kwargs)
            assert not any(key in response.text for key in (public, first, second))
            return response.json()

        def stored() -> list[Any]:
            with env["engine"].connect() as reader:
                return list(reader.execute(sa.select(TenantLangfuse.tenant_id, TenantLangfuse.secret_key)))

        assert send("GET")["data"] == {"configured": False}
        assert send("POST", json={"secret_key": first})["code"] != 0
        assert send("POST", json={**keys, "host": "https://example.invalid"})["code"] != 0
        assert not calls and not stored()
        assert send("POST", json=keys)["data"] == {"tenant_id": env["owners"][0], "host": host}
        assert send("GET", credential=env["jwt"][1])["data"] == {"configured": False}
        assert send("DELETE", credential=env["keys"][1])["code"] != 0
        assert send("PUT", json={**keys, "secret_key": second})["code"] != 0
        assert stored() == [(env["owners"][0], first)]
        expected_secret = second
        assert send("GET")["data"] == {"configured": True}
        assert send("PUT", json={**keys, "secret_key": second}, credential=env["jwt"][0])["retcode"] == 0
        assert stored() == [(env["owners"][0], second)]
        assert send("GET")["data"] == {"host": host, "tenant_id": env["owners"][0], "project_id": "project", "project_name": "safe"}
        for mode in ("outage", "reflect", "redirect"):
            result = send("GET")
            assert result["code"] == 500 and result["data"] == {"configured": True}
        assert set(calls) == {"/api/public/projects"}
        assert send("DELETE")["data"] is True
        assert not stored()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
