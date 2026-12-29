"""Scratch HTTP/auth/Redis OAuth roundtrip; only Google is a loopback token server."""

import base64
import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from sqlalchemy import delete, text
from sqlalchemy.orm import Session, sessionmaker

from api.apps.services import connector_oauth_service as oauth
from api.db.db_models import Connector, get_db
from common.constants import RetCode
from common.data_source.config import DocumentSource
from common.data_source.google_util.auth import get_google_oauth_creds
from common.data_source.google_util.constant import GOOGLE_SCOPES
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.smoke import smoke_command


@pytest.fixture
def oauth_api(runtime_upload_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    from api import apps

    env = runtime_upload_api
    sessions = sessionmaker(env["engine"], expire_on_commit=False)

    def scratch_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    monkeypatch.setattr(apps, "SessionLocal", sessions)
    monkeypatch.setitem(apps.app.dependency_overrides, get_db, scratch_db)
    # Local fake provider uses HTTP. This is confined to the test process.
    monkeypatch.setenv("OAUTHLIB_INSECURE_TRANSPORT", "1")
    exchanges: list[dict[str, list[str]]] = []
    expected: dict[str, Any] = {}

    class TokenServer(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
            exchanges.append(body)
            verifier = body.get("code_verifier", [""])[0]
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            valid = (
                self.path == "/token"
                and challenge == expected.get("challenge")
                and body.get("redirect_uri") == [expected.get("redirect")]
                and body.get("code") == ["scratch-code"]
                and body.get("grant_type") == ["authorization_code"]
            )
            self.send_response(200 if valid else 400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = (
                {"access_token": "scratch-token", "refresh_token": "scratch-refresh", "expires_in": 3600, "token_type": "Bearer", "scope": expected["scope"]} if valid else {"error": "invalid_grant"}
            )
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), TokenServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env.update(token_uri=f"http://127.0.0.1:{server.server_port}/token", exchanges=exchanges, expected=expected, oauth_keys=[])
    try:
        assert oauth.REDIS_CONN.REDIS.ping()
        yield env
    finally:
        if env["oauth_keys"]:
            oauth.REDIS_CONN.REDIS.delete(*env["oauth_keys"])
            assert not any(oauth.REDIS_CONN.REDIS.exists(key) for key in env["oauth_keys"])
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize("source", ["gmail", "google-drive"])
@pytest.mark.parametrize("prefix", ["/api/v1/connectors", "/v1/connector"])
def test_real_http_google_pkce_state_and_credentials(oauth_api: dict[str, Any], source: str, prefix: str) -> None:
    from api import apps

    env = oauth_api
    base = env["base"]
    if prefix == "/api/v1/connectors" and source == "gmail":
        smoke = subprocess.run(smoke_command(), env={**os.environ, "SMOKE_BASE_URL": base}, capture_output=True, text=True, timeout=60)
        env["record_path"].with_suffix(".smoke.log").write_text(smoke.stdout + smoke.stderr + f"\nexit={smoke.returncode}\n")
        assert smoke.returncode == 0, smoke.stdout + smoke.stderr
    headers = {"Authorization": f"Bearer {env['jwt']}"}
    credentials = {"web": {"client_id": "scratch-client", "client_secret": "scratch-secret", "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": env["token_uri"]}}
    start_url = f"{base}/api/v1/connectors/google/oauth/web/start"
    redirect = f"{base}{prefix}/{source}/oauth/web/callback"
    assert requests.post(start_url, params={"source": source}, json={"credentials": credentials}, timeout=10).status_code == 401
    started = requests.post(start_url, headers=headers, params={"source": source}, json={"credentials": credentials, "redirect_uri": redirect}, timeout=10)
    assert started.status_code == 200 and started.json()["retcode"] == 0
    data = started.json()["data"]
    state = data["flow_id"]
    state_key = oauth.web_state_cache_key(state, source)
    result_key = oauth.web_result_cache_key(state, source)
    env["oauth_keys"].extend([state_key, result_key])
    cache = oauth.REDIS_CONN.REDIS
    cached = json.loads(cache.get(state_key))
    query = parse_qs(urlsplit(data["authorization_url"]).query)
    verifier = cached["code_verifier"]
    assert cached["user_id"] == env["owners"][0] and cached["redirect_uri"] == redirect
    assert query["state"] == [state] and query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] == [base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")]
    assert verifier not in started.text and 0 < cache.ttl(state_key) <= oauth.WEB_FLOW_TTL_SECS
    scopes = GOOGLE_SCOPES[DocumentSource.GMAIL if source == "gmail" else DocumentSource.GOOGLE_DRIVE]
    assert query["scope"][0].split() == scopes
    env["expected"].update(challenge=query["code_challenge"][0], redirect=redirect, scope=" ".join(scopes))
    result_url = f"{base}/api/v1/connectors/google/oauth/web/result"
    pending = requests.post(result_url, headers=headers, params={"source": source}, json={"flow_id": state}, timeout=10)
    assert pending.json()["retcode"] == RetCode.RUNNING
    unregistered = requests.get(f"{base}/connectors/{source}/oauth/web/callback", params={"state": state, "code": "scratch-code"}, timeout=10)
    assert unregistered.status_code == 404 and cache.exists(state_key) and not cache.exists(result_key)
    wrong_source = "gmail" if source == "google-drive" else "google-drive"
    wrong = requests.get(f"{base}{prefix}/{wrong_source}/oauth/web/callback", params={"state": state, "code": "scratch-code"}, timeout=10)
    assert wrong.status_code == 200 and '"status": "error"' in wrong.text
    assert cache.get(state_key) and not env["exchanges"]
    callback = requests.get(redirect, params={"state": state, "code": "scratch-code"}, timeout=10)
    assert callback.status_code == 200 and '"status": "success"' in callback.text
    assert verifier not in callback.text and len(env["exchanges"]) == 1
    assert env["exchanges"][0]["code_verifier"] == [verifier]
    assert not cache.exists(state_key) and 0 < cache.ttl(result_key) <= oauth.WEB_FLOW_TTL_SECS
    other_token = apps.manager.create_access_token(data={"sub": env["owners"][1]})
    denied = requests.post(result_url, headers={"Authorization": f"Bearer {other_token}"}, params={"source": source}, json={"flow_id": state}, timeout=10)
    assert denied.status_code == 200 and denied.json()["retcode"] == RetCode.PERMISSION_ERROR and cache.exists(result_key)
    result = requests.post(result_url, headers=headers, params={"source": source}, json={"flow_id": state}, timeout=10)
    assert result.status_code == 200 and result.json()["retcode"] == 0 and not cache.exists(result_key)
    restored = get_google_oauth_creds(result.json()["data"]["credentials"], DocumentSource.GMAIL if source == "gmail" else DocumentSource.GOOGLE_DRIVE)
    assert restored and restored.valid and restored.refresh_token == "scratch-refresh" and restored.scopes == scopes
    replay = requests.get(redirect, params={"state": state, "code": "scratch-code"}, timeout=10)
    assert '"status": "error"' in replay.text and len(env["exchanges"]) == 1


@pytest.mark.parametrize("source", ["gmail", "google-drive"])
def test_real_http_google_callback_failure_cleanup(oauth_api: dict[str, Any], source: str) -> None:
    env = oauth_api
    base = env["base"] + "/api/v1/connectors"
    headers = {"Authorization": f"Bearer {env['jwt']}"}
    credentials = {"web": {"client_id": "scratch-client", "client_secret": "scratch-secret", "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": env["token_uri"]}}
    cache = oauth.REDIS_CONN.REDIS
    for failure in ["token", "cancel", "expired"]:
        started = requests.post(f"{base}/google/oauth/web/start", headers=headers, params={"source": source}, json={"credentials": credentials}, timeout=10)
        assert started.json()["retcode"] == 0
        state = started.json()["data"]["flow_id"]
        keys = [oauth.web_state_cache_key(state, source), oauth.web_result_cache_key(state, source)]
        env["oauth_keys"].extend(keys)
        params = {"state": state, "code": "rejected-code"}
        if failure == "cancel":
            params.update(error="access_denied", error_description="Cancelled")
        if failure == "expired":
            cache.delete(keys[0])
        before = len(env["exchanges"])
        env["expected"]["scope"] = ""
        response = requests.get(f"{base}/{source}/oauth/web/callback", params=params, timeout=10)
        assert response.status_code == 200 and '"status": "error"' in response.text
        assert not any(cache.exists(key) for key in keys)
        assert len(env["exchanges"]) == before + (1 if failure == "token" else 0)


@pytest.mark.parametrize("prefix", ["/api/v1/connectors", "/v1/connector"])
def test_box_oauth_http_replay_and_owner(oauth_api: dict[str, Any], prefix: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from api import apps

    env = oauth_api
    base = env["base"] + "/api/v1/connectors/box/oauth/web"
    callback_url = env["base"] + prefix + "/box/oauth/web/callback"
    headers = {"Authorization": "Bearer " + env["jwt"]}
    client = {"client_id": "scratch-client", "client_secret": "scratch-secret"}
    cache = oauth.REDIS_CONN.REDIS
    exchanges: list[str] = []

    def exchange(self: Any, code: str) -> SimpleNamespace:
        exchanges.append(code)
        if code != "scratch-code":
            raise ValueError("scratch-private-failure")
        return SimpleNamespace(access_token="scratch-access", refresh_token="scratch-refresh")

    monkeypatch.setattr(oauth.BoxOAuth, "get_tokens_authorization_code_grant", exchange)
    monkeypatch.setattr(oauth, "BOX_WEB_OAUTH_REDIRECT_URI", callback_url)
    assert requests.post(base + "/start", json=client, timeout=10).status_code == 401
    assert requests.post(base + "/result", json={"flow_id": "not-logged-in"}, timeout=10).status_code == 401
    for bad in ({"client_id": " "}, {"client_secret": " "}, {"redirect_uri": "https://other.invalid"}):
        response = requests.post(base + "/start", headers=headers, json=client | bad, timeout=10)
        assert response.json()["retcode"] == RetCode.ARGUMENT_ERROR and "scratch-secret" not in response.text

    def start() -> tuple[str, str, str]:
        response = requests.post(base + "/start", headers=headers, json=client, timeout=10)
        assert response.json()["retcode"] == 0 and "scratch-secret" not in response.text
        data = response.json()["data"]
        state = data["flow_id"]
        state_key, result_key = oauth.web_state_cache_key(state, "box"), oauth.web_result_cache_key(state, "box")
        env["oauth_keys"].extend([state_key, result_key])
        assert 0 < cache.ttl(state_key) <= oauth.WEB_FLOW_TTL_SECS
        url = urlsplit(data["authorization_url"])
        assert (url.scheme, url.netloc, url.path) == ("https", "account.box.com", "/api/oauth2/authorize")
        assert parse_qs(url.query) == {"state": [state], "client_id": [client["client_id"]], "response_type": ["code"], "redirect_uri": [callback_url]}
        return state, state_key, result_key

    for denied in ({"error": "declined", "error_description": "scratch-private-failure"}, {"code": "refused"}):
        state, state_key, result_key = start()
        failed = requests.get(callback_url, params={"state": state} | denied, timeout=10)
        assert '"status": "error"' in failed.text and "scratch-private-failure" not in failed.text
        assert not cache.exists(state_key, result_key)
    assert exchanges == ["refused"]

    state, state_key, result_key = start()

    unregistered = requests.get(env["base"] + "/connectors/box/oauth/web/callback", params={"state": state, "code": "scratch-code"}, timeout=10)
    assert unregistered.status_code == 404 and cache.exists(state_key) and not cache.exists(result_key)
    assert exchanges == ["refused"]

    def callback() -> str:
        result = requests.get(callback_url, params={"state": state, "code": "scratch-code"}, timeout=10)
        assert result.headers["Cache-Control"] == "no-store" and result.headers["Referrer-Policy"] == "no-referrer"
        assert "Box Authorization" in result.text and "multirag-box-oauth" in result.text and "scratch-" not in result.text
        return result.text

    def poll() -> dict[str, Any]:
        result = requests.post(base + "/result", headers=headers, json={"flow_id": state}, timeout=10)
        assert result.status_code == 200 and "user_id" not in result.text
        if result.json()["retcode"] == 0:
            assert result.headers["Cache-Control"] == "no-store"
        return result.json()

    assert poll()["retcode"] == RetCode.RUNNING
    with ThreadPoolExecutor(max_workers=2) as pool:
        callbacks = [pool.submit(callback) for _ in range(2)]
        assert sum('"status": "success"' in item.result() for item in callbacks) == 1
        assert exchanges == ["refused", "scratch-code"] and not cache.exists(state_key)
        assert 0 < cache.ttl(result_key) <= oauth.WEB_FLOW_TTL_SECS
        other_token = apps.manager.create_access_token(data={"sub": env["owners"][1]})
        foreign = requests.post(base + "/result", headers={"Authorization": "Bearer " + other_token}, json={"flow_id": state}, timeout=10)
        assert foreign.json()["retcode"] == RetCode.PERMISSION_ERROR and cache.exists(result_key)
        polls = [pool.submit(poll) for _ in range(2)]
        results = [item.result() for item in polls]
    assert sorted(item["retcode"] for item in results) == sorted([RetCode.RUNNING, RetCode.SUCCESS])
    assert next(item["data"] for item in results if item["retcode"] == 0) == {"credentials": client | {"access_token": "scratch-access", "refresh_token": "scratch-refresh"}}
    assert not cache.exists(state_key, result_key)


@pytest.mark.parametrize("source", ["gmail", "google_drive"])
def test_google_connector_private_settings(oauth_api: dict[str, Any], source: str) -> None:
    from api import apps

    env = oauth_api
    url = f"{env['base']}/api/v1/connectors"
    headers = {"Authorization": f"Bearer {env['jwt']}"}
    other = apps.manager.create_access_token(data={"sub": env["owners"][1]})

    def credentials(suffix: str) -> dict[str, str]:
        return {"google_primary_admin": "private-admin@example.test", "google_tokens": "private-" + suffix, "authentication_method": "uploaded"}

    def public(result: requests.Response, configured: bool = True) -> dict[str, Any]:
        assert result.status_code == 200 and result.json()["retcode"] == 0
        if "private-" in result.text:
            pytest.fail("connector response contained credentials")
        data: dict[str, Any] = result.json()["data"]
        assert "credentials" not in data["config"] and data["credentials_configured"] is configured
        return data

    config = {"sync_deleted_files": False, "credentials": credentials("first")}
    created = requests.post(url, headers=headers, json={"name": "Google", "source": source, "config": config}, timeout=10)
    identifier = created.json()["data"]["id"]
    detail = f"{url}/{identifier}"

    def stored() -> dict[str, Any]:
        with Session(env["engine"]) as db:
            row = db.get(Connector, identifier)
            assert row is not None and row.source == source and row.tenant_id == env["owners"][0]
            return dict(row.config)

    def patch(config: dict[str, Any]) -> requests.Response:
        return requests.patch(detail, headers=headers, json={"config": config}, timeout=12)

    try:
        assert public(created)["config"] == {"sync_deleted_files": False}
        assert public(requests.get(detail, headers=headers, timeout=10))["id"] == identifier
        assert requests.get(f"{env['base']}/v1/connector/{identifier}", headers=headers, timeout=10).status_code == 404
        listing = requests.get(url, headers=headers, timeout=10)
        assert listing.json()["retcode"] == 0 and "private-" not in listing.text
        assert any(row["id"] == identifier and "config" not in row for row in listing.json()["data"])
        for method in ("GET", "PATCH"):
            denied = requests.request(method, detail, headers={"Authorization": f"Bearer {other}"}, json={"config": {"credentials": {}}}, timeout=10)
            assert denied.json()["retcode"] != 0 and "private-" not in denied.text
        assert stored() == config

        # A worker refreshes tokens before the pending PATCH obtains its row lock.
        rotated = credentials("rotated")
        with ThreadPoolExecutor(max_workers=1) as pool:
            with Session(env["engine"]) as db, db.begin():
                row = db.get(Connector, identifier, with_for_update=True)
                assert row is not None
                row.config = {**config, "credentials": rotated}
                db.flush()
                pending = pool.submit(patch, {"sync_deleted_files": True})
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    with env["engine"].connect() as reader:
                        if reader.scalar(
                            text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname=current_database() AND wait_event_type='Lock' AND query ILIKE '%t_ai_connectors%FOR UPDATE%')")
                        ):
                            break
                    time.sleep(0.01)
                else:
                    pytest.fail("connector PATCH did not wait for rotation")
            assert public(pending.result(timeout=12))["config"] == {"sync_deleted_files": True}
        assert stored() == {"sync_deleted_files": True, "credentials": rotated}
        replaced = {"credentials": credentials("replaced")}
        public(patch(replaced))
        assert stored() == replaced
        for empty in ({}, {"google_tokens": "  "}, {"google_primary_admin": "private-admin"}):
            public(patch({"credentials": empty}), False)
            public(patch({"sync_deleted_files": False}), False)
            assert stored() == {"sync_deleted_files": False, "credentials": empty}
        public(patch({"credentials": {"google_service_account_key": "private-account"}}))
        assert stored()["credentials"] == {"google_service_account_key": "private-account"}
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(Connector).where(Connector.id == identifier))
            db.commit()
