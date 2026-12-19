"""Provider task results use the selected instance only."""

import json
from http.server import BaseHTTPRequestHandler
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from tests.integration.test_provider_instances import registered_provider
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine


def test_owned_task_detail(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps.restful_apis import provider_task_api
    from api.utils.api_utils import async_current_user
    from common import settings
    from common.app_config import get_factory_llm_infos

    client, *_ = http
    client.app.include_router(provider_task_api.router, prefix="/api/v1")
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    secret = "fixture-task-token"
    calls: list[tuple[str, bool]] = []
    details: dict[str, Any] = {"task_id": "job", "status": "pending"}
    segments: list[Any] = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer " + secret))
            self.send_response(200)
            self.end_headers()
            body = details if self.path.endswith("/status") else {"segments": segments, "debug": secret}
            self.wfile.write(json.dumps(body).encode())

    with registered_provider(Provider, "task-detail") as origin:
        base = "/api/v1/providers/GiteeAI/instances"
        body = {"instance_name": "one", "api_key": secret, "base_url": origin + "/v1/", "model_ids": [], "custom_model": {"model_name": "fixture", "model_types": ["chat"], "max_tokens": 4096}}
        instance = client.post(base, json=body).json()["data"]
        path = base + "/one/tasks/job"
        by_id = base + "/" + instance["id"] + "/tasks/job"
        with monkeypatch.context() as patch:
            patch.setitem(client.app.dependency_overrides, async_current_user, lambda: SimpleNamespace(id=uuid4().hex))
            assert client.get(path).status_code == client.get(by_id).status_code == 404
        assert client.get(path + ".zip").status_code == 400
        assert not calls
        assert client.get(path).json()["data"] == details
        assert calls == [("/v1/tasks/job/status", True)]
        for details in ({"task_id": "wrong", "status": "pending"}, {"status": "failed"}, {"status": "cancelled"}, {"status": "unexpected"}):
            assert client.get(by_id).status_code == 502
        details = {"task_id": "job", "status": "success"}
        segment = {"index": 0, "content": "first"}
        for segments in ([], [segment, segment], [{"index": -1, "content": "x"}], [{"index": False, "content": "x"}], [{"index": 1, "content": " "}], [{"index": 1, "content": "unsafe " + secret}]):
            response = client.get(by_id)
            assert response.status_code == 502 and secret not in response.text
        segments = [{"index": 1, "content": "second", "debug": secret}, segment]
        response = client.get(by_id)
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["data"] == {**details, "segments": [segment, {"index": 1, "content": "second"}]}
        assert calls[-2:] == [("/v1/tasks/job/status", True), ("/v1/tasks/job/get", True)]
