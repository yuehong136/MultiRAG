"""Registered FastAPI, real login and isolated account HTTP responses."""

import json
from http.server import BaseHTTPRequestHandler
from typing import Any
from uuid import uuid4

import pytest
import requests
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from api.db.db_models import TenantModelInstance, TenantModelProvider
from api.db.services import provider_balance
from tests.integration.test_agent_db_probe_transition import bootstrapped_engine as bootstrapped_engine
from tests.integration.test_provider_instances import registered_provider
from tests.support.agent_update_release import release_api as release_api


def test_balance_is_owned_read_only_and_never_follows_redirects(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    env = release_api
    pid, iid, unsupported_pid, unsupported_iid = (uuid4().hex for _ in range(4))
    owner, other = env["jwts"][:2]
    headers = {"Authorization": "Bearer " + owner}
    key = "owned-canary-" + uuid4().hex
    calls: list[tuple[str, bool]] = []
    status = 200
    payload = json.dumps({"balance": 12.5, "debug": key}).encode()

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return None

        def do_GET(self) -> None:
            calls.append((self.path, self.headers.get("Authorization") == "Bearer " + key))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/other")
            self.end_headers()
            self.wfile.write(payload)

    with registered_provider(Provider, "owned-account-read") as origin:
        base = env["base"] + "/api/v1/providers/"
        path = base + "GiteeAI/instances/one/balance"
        by_id = f"{base}{pid}/instances/{iid}/balance"
        try:
            with Session(env["engine"]) as db:
                for provider, provider_id, identifier in (("GiteeAI", pid, iid), ("OpenAI", unsupported_pid, unsupported_iid)):
                    db.add(TenantModelProvider(id=provider_id, tenant_id=env["owners"][0], provider_name=provider))
                    db.flush()
                    db.add(TenantModelInstance(id=identifier, provider_id=provider_id, instance_name="one", api_key=key, base_url=origin + "/v1"))
                db.commit()
            assert requests.get(path, timeout=10).status_code == 401
            assert requests.get(by_id, headers={"Authorization": "Bearer " + other}, timeout=10).status_code == 404
            assert requests.get(base + "OpenAI/instances/one/balance", headers=headers, timeout=10).status_code == 501
            assert requests.get(path + "?key=override", headers=headers, timeout=10).status_code == 400
            assert requests.get(path, headers=headers, timeout=10).status_code == 400
            assert not calls

            # Only the exact registered listener is granted by the test. The
            # production guard above has already denied this HTTP destination.
            def controlled(url: str, **options: Any) -> tuple[str, str]:
                assert url == origin + "/v1/tokens/packages/balance" and options["allowed_schemes"] == {"https"}
                return "127.0.0.1", "127.0.0.1"

            monkeypatch.setattr(provider_balance, "assert_url_is_safe", controlled)
            for url in (path, by_id):
                response = requests.get(url, headers=headers, timeout=10)
                assert response.json() == {"code": 0, "message": "success", "data": {"balance": 12.5, "currency": "CNY"}}
                assert response.headers["Cache-Control"] == "no-store"
            for status, payload in ((302, b""), (403, key.encode()), (200, b"not json"), (200, b'{"balance":false}'), (200, b" " * (provider_balance.MAX_BODY_BYTES + 1))):
                response = requests.get(path, headers=headers, timeout=10)
                assert response.status_code == response.json()["code"] == 502 and key not in response.text
            with Session(env["engine"]) as db:
                saved = db.get(TenantModelInstance, iid)
                assert saved and saved.api_key == key and saved.status == "active"
                db.execute(update(TenantModelInstance).where(TenantModelInstance.id == iid).values(status="inactive"))
                db.commit()
            assert requests.get(path, headers=headers, timeout=10).status_code == 400
            assert calls == [("/v1/tokens/packages/balance", True)] * 7 and key not in caplog.text
        finally:
            with Session(env["engine"]) as db:
                db.execute(delete(TenantModelInstance).where(TenantModelInstance.id.in_((iid, unsupported_iid))))
                db.execute(delete(TenantModelProvider).where(TenantModelProvider.id.in_((pid, unsupported_pid))))
                db.commit()
