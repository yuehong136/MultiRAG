"""Ownership, TTL and one-time delivery through real JWT, PostgreSQL and Redis."""

import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from threading import Event
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import TenantModelInstance, User, UserTenant
from tests.support.provider_instances import http as http
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import registered_provider, tenant
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.integration


def test_aimlapi_device_grants_are_tenant_bound_and_single_use(http: tuple[Any, ...], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from api.apps import app, manager
    from api.apps.restful_apis import aimlapi_api
    from api.utils.api_utils import async_current_user
    from core.utils.redis_conn import REDIS_CONN

    client, owner, engine, _ = http
    other = uuid4().hex
    with Session(engine) as db:
        db.add(tenant(other))
        for identifier in (owner, other):
            db.add(User(id=identifier, nickname="AIMLAPI", password="unused", email=identifier + "@device.invalid", access_token="active"))
            db.add(UserTenant(id=uuid4().hex, tenant_id=identifier, user_id=identifier, role="owner", status="1", invited_by=identifier))
        db.commit()
    client.app.dependency_overrides.pop(async_current_user)
    client.app.include_router(aimlapi_api.router, prefix="/api/v1")
    auth, foreign = ({"Authorization": "Bearer " + manager.create_access_token(data={"sub": identifier})} for identifier in [owner, other])
    start = "/api/v1/llm/aimlapi/authorize/start"
    poll = "/api/v1/llm/aimlapi/authorize/poll"
    assert {start, poll} <= {path for path, methods in app.openapi()["paths"].items() if "post" in methods}
    cache = REDIS_CONN.REDIS
    journal = ResourceJournal("device-grants")
    grant = uuid4().hex
    key = "multirag:aimlapi:grant:" + grant
    lock = key + ":poll"
    journal.event("reserve-device-grant", keys=[key, lock])
    assert cache.exists(key, lock) == 0
    sent: list[str] = []
    mode = "pending"
    entered, release = Event(), Event()

    class Supplier(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert "Authorization" not in self.headers
            assert self.headers.get("X-AIMLAPI-Source") == "agent/team+dev"
            assert self.headers.get("X-AIMLAPI-Partner-ID") == "fixture-partner"
            sent.append(self.path)
            if mode == "redirect":
                self.send_response(307)
                self.send_header("Location", "/must-not-follow")
                self.end_headers()
                return
            if mode == "failed":
                self.send_error(401, "private-supplier-detail")
                return
            if self.path == "/v3/agent-auth/authorizations":
                assert payload == {"partnerId": "fixture-partner", "partnerName": "MultiRAG", "agentName": "MultiRAG", "returnUrl": "https://aimlapi.com", "requestedUsdLimitMinor": 1250}
                data = {"requestId": grant, "deviceCode": "ephemeral-device", "interval": "2", "expiresIn": "120", "verificationUri": "https://untrusted.invalid"}
            else:
                assert self.path == "/v3/agent-auth/token"
                assert payload == {"deviceCode": "ephemeral-device", "partnerId": "fixture-partner", "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}
                if mode == "parallel":
                    entered.set()
                    assert release.wait(timeout=10)
                    data = {"status": "ready", "access_token": "one-time-token"}
                elif mode == "stale":
                    cache.delete(key)
                    data = {"apiKey": "one-time-token"}
                elif mode == "rejected":
                    data = {"status": mode, "api_key": "never-deliver"}
                else:
                    data = {"status": mode}
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    def begin() -> None:
        response = client.post(start, headers=auth, json={})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert response.json()["data"] == {
            "request_id": grant,
            "verification_uri": "https://aimlapi.com/agent/authorize?request=" + grant + "&source=agent%2Fteam%2Bdev",
            "interval": 2,
            "expires_in": 120,
            "requested_usd_limit_minor": 1250,
        }
        assert 0 < cache.ttl(key) <= 120 and json.loads(cache.get(key))["user_id"] == owner
        assert "ephemeral-device" not in response.text

    def check() -> dict[str, Any]:
        response = client.post(poll, headers=auth, json={"request_id": grant})
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert "ephemeral-device" not in response.text
        return response.json()["data"]

    monkeypatch.delenv("AIMLAPI_PARTNER_NAME", raising=False)
    monkeypatch.delenv("AIMLAPI_VERIFICATION_BASE_URL", raising=False)
    monkeypatch.setenv("AIMLAPI_REQUESTED_USD_LIMIT_MINOR", "1250")
    monkeypatch.delenv("AIMLAPI_PARTNER_ID", raising=False)
    try:
        with registered_provider(Supplier, "aimlapi-device-loopback") as target:
            monkeypatch.setenv("AIMLAPI_APP_URL", target)
            for path, body in ((start, {}), (poll, {"request_id": grant})):
                denied = client.post(path, json=body)
                assert denied.status_code in (401, 403) and denied.headers["cache-control"] == "no-store"
            assert client.post(start, headers=auth, json={}).json()["data"] == {"status": "disabled"}
            monkeypatch.setenv("AIMLAPI_SOURCE", "agent/team+dev")
            monkeypatch.setenv("AIMLAPI_PARTNER_ID", "fixture-partner")
            monkeypatch.setenv("AIMLAPI_VERIFICATION_BASE_URL", "  ")
            for env, value in (
                ("AIMLAPI_SOURCE", "a\ninvalid"),
                ("AIMLAPI_APP_URL", "/"),
                ("AIMLAPI_VERIFICATION_BASE_URL", "/"),
                ("AIMLAPI_APP_URL", "http://untrusted.invalid"),
                ("AIMLAPI_VERIFICATION_BASE_URL", "https://aimlapi.com.invalid"),
            ):
                with monkeypatch.context() as patch:
                    patch.setenv(env, value)
                    assert client.post(start, headers=auth, json={}).json()["data"] == {"status": "disabled"}
            for path, body in ((start, {"returnUrl": "reflected-private-input"}), (poll, {"request_id": "../reflected-private-input"})):
                error = client.post(path, headers=auth, json=body)
                assert error.status_code == 422 and "reflected-private-input" not in error.text
            assert not sent
            begin()
            assert client.post(poll, json={"request_id": grant}, headers=foreign).status_code == 400
            with monkeypatch.context() as patch:
                patch.setenv("AIMLAPI_PARTNER_ID", "changed")
                assert client.post(poll, json={"request_id": grant}, headers=auth).status_code == 400
            with monkeypatch.context() as patch:
                patch.setenv("AIMLAPI_SOURCE", "changed")
                assert client.post(poll, json={"request_id": grant}, headers=auth).status_code == 400
            assert len(sent) == 1
            assert client.post(start, json={}, headers=foreign).status_code == 400
            assert json.loads(cache.get(key))["user_id"] == owner
            assert check() == {"status": "pending"} and not cache.exists(lock)
            mode = "parallel"
            with ThreadPoolExecutor(max_workers=1) as pool:
                winner = pool.submit(check)
                try:
                    assert entered.wait(timeout=10)
                    before = len(sent)
                    assert check() == {"status": "pending"} and len(sent) == before
                finally:
                    release.set()
                assert winner.result(timeout=10) == {"status": "ready", "api_key": "one-time-token"}
            assert not cache.exists(key, lock)
            assert check() == {"status": "expired"} and len(sent) == before
            for mode, status in (("rejected", "denied"), ("canceled", "cancelled"), ("expired", "expired"), ("stale", "expired")):
                begin()
                assert check() == {"status": status} and not cache.exists(key, lock)
            for mode in ("failed", "redirect"):
                response = client.post(start, json={}, headers=auth)
                assert response.status_code == 400 and "private-supplier-detail" not in response.text
                assert not cache.exists(key, lock)
            assert "/must-not-follow" not in sent
            assert not any(value in caplog.text for value in ("private-supplier-detail", "one-time-token", "ephemeral-device", "fixture-partner"))
            with Session(engine) as db:
                assert db.scalar(select(TenantModelInstance)) is None
    finally:
        release.set()
        cache.delete(key, lock)
        assert cache.exists(key, lock) == 0
        journal.event("cleaned-device-grant", keys=[key, lock])
