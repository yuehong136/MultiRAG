"""Route contracts of the Feishu web sign-in (EIM-ADR-29).

The service layer is replaced by recorders; these tests pin what the HTTP
surface adds: where a session is issued, which callers may manage sign-in
methods, and the request validation in front of the service.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from types import ModuleType
from typing import Any

import jwt
import pytest

from api.db import UserAccountKind
from api.db.db_models import User
from api.identity.principal import AuthenticatedActor, AuthenticationContext, AuthenticationSource, IdentityAssurance, Principal, TenantMembershipEvidence, build_principal_from_authenticated_actor
from api.web_login.feishu_settings import FeishuLoginSettings, RegistrationMode
from api.web_login.service import Outcome, UnlinkRefused, WebLoginResult
from tests.unit.conftest import iter_api_routes

STATE = "s" * 43
SECRET = "f" * 43


@pytest.fixture(autouse=True)
def _session_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from common import resources

    monkeypatch.setitem(resources._state, "secret_key", "test-only-web-login-routes")


def _routes() -> ModuleType:
    # api.apps loads route files by path under the stem without "_api".
    return sys.modules["api.apps.restful_apis.web_login"]


def _user() -> User:
    return User(
        id="a" * 32,
        access_token="session:" + "a" * 32,
        nickname="Feishu person",
        email=None,
        password=None,
        account_kind=UserAccountKind.EXTERNAL.value,
        login_channel="feishu",
        status="1",
        is_active=True,
    )


def _principal(source: AuthenticationSource) -> Principal:
    return build_principal_from_authenticated_actor(
        actor=AuthenticatedActor(platform_user_id="b" * 32),
        membership=TenantMembershipEvidence(platform_user_id="b" * 32, tenant_id="b" * 32),
        authentication=AuthenticationContext(source=source, assurance=IdentityAssurance.AUTHENTICATED, validated_at=datetime.now(UTC)),
    )


def test_routes_are_registered(client: Any) -> None:
    routes = {(method, route.path) for route in iter_api_routes(client.app) for method in route.methods}
    assert {
        ("GET", "/api/v1/auth/login-options"),
        ("POST", "/api/v1/auth/feishu/start"),
        ("POST", "/api/v1/auth/feishu/complete"),
        ("POST", "/api/v1/auth/feishu/register"),
        ("POST", "/api/v1/auth/feishu/link"),
        ("GET", "/api/v1/users/me/login-identities"),
        ("POST", "/api/v1/users/me/login-identities/feishu/start"),
        ("POST", "/api/v1/users/me/login-identities/feishu/complete"),
        ("DELETE", "/api/v1/users/me/login-identities/{identity_id}"),
    } <= routes


def test_sign_in_issues_a_session_for_the_user_id(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    web_login_api = _routes()

    seen: dict[str, Any] = {}

    async def complete(db: Any, store: Any, oauth: Any, **kwargs: Any) -> WebLoginResult:
        seen.update(kwargs)
        return WebLoginResult(Outcome.SIGNED_IN, user=_user())

    monkeypatch.setattr(web_login_api, "complete_flow", complete)
    response = client.post("/api/v1/auth/feishu/complete", json={"state": STATE, "flow_secret": SECRET, "code": "code-value"})
    body = response.json()
    assert (response.status_code, body["retcode"], body["data"]["outcome"]) == (200, 0, "signed_in")
    assert jwt.decode(response.headers["Authorization"], options={"verify_signature": False})["sub"] == "a" * 32
    assert "password" not in body["data"]["user"] and "access_token" not in body["data"]["user"]
    assert (seen["intent"], seen.get("current_user_id")) == ("login", None)


def test_outcomes_without_a_user_issue_no_session(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    web_login_api = _routes()

    async def complete(db: Any, store: Any, oauth: Any, **kwargs: Any) -> WebLoginResult:
        return WebLoginResult(Outcome.ACCOUNT_NOT_FOUND, ticket="t" * 43, registration=RegistrationMode.APPROVAL)

    monkeypatch.setattr(web_login_api, "complete_flow", complete)
    response = client.post("/api/v1/auth/feishu/complete", json={"state": STATE, "flow_secret": SECRET, "code": "code-value"})
    assert "Authorization" not in response.headers
    assert response.json()["data"] == {"outcome": "account_not_found", "ticket": "t" * 43, "registration": "approval"}


def test_linking_from_settings_never_issues_a_new_session(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    web_login_api = _routes()

    seen: dict[str, Any] = {}

    async def complete(db: Any, store: Any, oauth: Any, **kwargs: Any) -> WebLoginResult:
        seen.update(kwargs)
        return WebLoginResult(Outcome.LINKED, user=_user())

    monkeypatch.setattr(web_login_api, "complete_flow", complete)
    response = client.post("/api/v1/users/me/login-identities/feishu/complete", json={"state": STATE, "flow_secret": SECRET, "code": "code-value"})
    assert response.json()["data"]["outcome"] == "linked"
    assert "Authorization" not in response.headers
    assert seen["intent"] == "link" and seen["current_user_id"]


@pytest.mark.parametrize(
    "payload",
    [
        {"state": STATE, "flow_secret": SECRET},
        {"state": "short", "flow_secret": SECRET, "code": "c"},
        {"state": STATE, "flow_secret": SECRET + "!", "code": "c"},
        {"state": STATE, "flow_secret": SECRET, "code": "c", "extra": 1},
    ],
)
def test_complete_validates_before_the_service(client: Any, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> None:
    web_login_api = _routes()

    async def complete(*args: Any, **kwargs: Any) -> WebLoginResult:
        raise AssertionError("service must not be reached")

    monkeypatch.setattr(web_login_api, "complete_flow", complete)
    response = client.post("/api/v1/auth/feishu/complete", json=payload)
    assert response.status_code == 422 or response.json()["retcode"] != 0


START_PATHS = [("/api/v1/auth/feishu/start", "login"), ("/api/v1/users/me/login-identities/feishu/start", "link")]


@pytest.mark.parametrize(("path", "intent"), START_PATHS)
@pytest.mark.parametrize(("body", "in_client"), [(None, False), ({}, False), ({"in_client": False}, False), ({"in_client": True}, True)])
def test_start_asks_for_an_in_client_flow_only_when_told(client: Any, monkeypatch: pytest.MonkeyPatch, path: str, intent: str, body: dict[str, Any] | None, in_client: bool) -> None:
    web_login_api = _routes()

    seen: dict[str, Any] = {}

    async def start(db: Any, store: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        seen.update(kwargs)
        return None, {"state": STATE, "app_id": "cli_route_fixture", "flow_secret": SECRET, "expires_in": 600}

    monkeypatch.setattr(web_login_api, "start_flow", start)
    response = client.post(path, json=body)
    assert response.json()["retcode"] == 0
    assert (seen["intent"], seen["in_client"]) == (intent, in_client)
    # Sign-in starts count per client address (the test client has none);
    # link starts count per signed-in user.
    if intent == "login":
        assert seen["client"] == "address:unknown"
    else:
        assert seen["client"].startswith("user:") and len(seen["client"]) > len("user:")


@pytest.mark.parametrize(("path", "intent"), START_PATHS)
@pytest.mark.parametrize("body", [{"in_client": "yes"}, {"in_client": 1}, {"in_client": True, "app_id": "cli_other"}])
def test_start_validates_its_options_before_the_service(client: Any, monkeypatch: pytest.MonkeyPatch, path: str, intent: str, body: dict[str, Any]) -> None:
    web_login_api = _routes()

    async def start(*args: Any, **kwargs: Any) -> tuple[None, dict[str, Any]]:
        raise AssertionError("service must not be reached")

    monkeypatch.setattr(web_login_api, "start_flow", start)
    response = client.post(path, json=body)
    assert response.status_code == 422 or response.json()["retcode"] != 0


def test_sdk_tokens_cannot_manage_sign_in_methods(client: Any) -> None:
    from api.utils import api_utils

    client.app.dependency_overrides[api_utils.async_current_user] = lambda: _principal(AuthenticationSource.SDK_API_TOKEN)
    for method, path in [
        ("GET", "/api/v1/users/me/login-identities"),
        ("POST", "/api/v1/users/me/login-identities/feishu/start"),
        ("DELETE", "/api/v1/users/me/login-identities/" + "c" * 32),
    ]:
        assert client.request(method, path).json()["retcode"] == 403


def test_unlink_refuses_the_last_sign_in_method(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    web_login_api = _routes()

    async def refuse(db: Any, user_id: str, identity_id: str) -> None:
        raise UnlinkRefused("last_sign_in_method")

    monkeypatch.setattr(web_login_api, "unlink_identity", refuse)
    body = client.delete("/api/v1/users/me/login-identities/" + "c" * 32).json()
    assert (body["retcode"], body["data"]) == (103, {"outcome": "last_sign_in_method"})


def test_link_rejects_an_undecryptable_password_and_honours_disabled_password_login(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    web_login_api = _routes()

    async def link(*args: Any, **kwargs: Any) -> WebLoginResult:
        raise AssertionError("service must not be reached")

    monkeypatch.setattr(web_login_api, "link_with_password", link)
    payload = {"ticket": "t" * 43, "email": "person@example.test", "password": "not-rsa"}
    assert client.post("/api/v1/auth/feishu/link", json=payload).json()["retcode"] == 101
    monkeypatch.setattr(web_login_api.settings, "DISABLE_PASSWORD_LOGIN", True)
    assert client.post("/api/v1/auth/feishu/link", json=payload).json()["retcode"] == 403


def test_login_options_expose_no_secret(client: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    web_login_api = _routes()

    async def load(db: Any) -> FeishuLoginSettings:
        return FeishuLoginSettings(enabled=True, app_id="cli_unit", app_secret="route-secret", redirect_uri="https://cairvo.test/cb", registration=RegistrationMode.OPEN)

    monkeypatch.setattr(web_login_api, "load_feishu_settings", load)
    monkeypatch.setattr(web_login_api.settings, "OAUTH_CONFIG", {"oidc": {"display_name": "Company SSO"}})
    monkeypatch.setattr(web_login_api.settings, "DISABLE_PASSWORD_LOGIN", False)
    monkeypatch.setattr(web_login_api.settings, "REGISTER_ENABLED", True)
    response = client.get("/api/v1/auth/login-options")
    assert "route-secret" not in response.text and "cli_unit" not in response.text
    assert response.json()["data"] == {
        "password": {"enabled": True, "registration": True},
        "feishu": {"enabled": True, "domain": "feishu", "registration": "open"},
        "sso": [{"channel": "oidc", "display_name": "Company SSO", "icon": "sso"}],
    }
