"""Basic Feishu web sign-in against PostgreSQL (EIM-ADR-29).

The Feishu endpoints are an ``httpx.MockTransport`` and Redis is an in-memory
one-time store; everything the service writes goes to the scratch database
and is read back through a separate connection. Each test uses its own App ID,
so identities never collide across tests sharing the session database.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from api.db import UserAccountKind, UserTenantRole
from api.db.db_models import File, LoginRegistrationRequest, SystemSettings, Tenant, User, UserLoginIdentity, UserTenant
from api.web_login import feishu_settings, service
from api.web_login.feishu_oauth import FeishuOAuthClient
from api.web_login.feishu_settings import FeishuLoginSettings, FeishuSettingsError, RegistrationMode
from api.web_login.flow_store import TICKET_MAX_PASSWORD_ATTEMPTS, FlowStore, FlowStoreUnavailable
from api.web_login.registration_review import RegistrationReviewError, approve_request, list_requests, reject_request
from api.web_login.service import Outcome, UnlinkRefused, WebLoginResult, complete_flow, link_with_password, list_identities, register_with_ticket, start_flow, unlink_identity
from common.app_config import AppConfig

REDIRECT = "https://cairvo.test/auth/feishu/callback"


class MemoryStore:
    """Redis NX / GETDEL semantics; an asyncio lock stands in for atomicity."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.lock = asyncio.Lock()

    async def put(self, key: str, value: str, ttl: int) -> bool:
        async with self.lock:
            if key in self.values:
                return False
            self.values[key] = value
            return True

    async def take(self, key: str) -> str | None:
        async with self.lock:
            return self.values.pop(key, None)

    async def peek(self, key: str) -> str | None:
        return self.values.get(key)

    async def discard(self, *keys: str) -> None:
        for key in keys:
            self.values.pop(key, None)

    async def bump(self, key: str, ttl: int) -> int:
        async with self.lock:
            count = int(self.values.get(key, "0")) + 1
            self.values[key] = str(count)
            return count


@dataclass
class Env:
    engine: Engine
    sessions: async_sessionmaker[AsyncSession]
    settings: FeishuLoginSettings
    store: FlowStore = field(default_factory=lambda: FlowStore(MemoryStore()))
    profile: dict[str, Any] = field(default_factory=dict)

    @property
    def client(self) -> FeishuOAuthClient:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path in {"/open-apis/authen/v2/oauth/token", "/oauth/v3/token"}:
                return httpx.Response(200, json={"code": 0, "access_token": "u-" + self.profile["open_id"], "expires_in": 7200})
            assert request.headers["Authorization"] == "Bearer u-" + self.profile["open_id"]
            return httpx.Response(200, json={"code": 0, "data": dict(self.profile)})

        return FeishuOAuthClient(transport=httpx.MockTransport(handler))

    async def sign_in(self, open_id: str, *, tenant_key: str = "tk_it", intent: str = "login", user_id: str | None = None) -> WebLoginResult:
        self.profile = {"open_id": open_id, "union_id": "on_" + open_id, "tenant_key": tenant_key, "name": "Person " + open_id[-4:], "avatar_url": "https://cdn.test/" + open_id}
        async with self.sessions() as db:
            blocked, data = await start_flow(db, self.store, intent=intent, user_id=user_id)  # type: ignore[arg-type]
            assert blocked is None
        state = parse_qs(urlsplit(data["authorize_url"]).query)["state"][0]
        async with self.sessions() as db:
            return await complete_flow(db, self.store, self.client, intent=intent, state=state, flow_secret=data["flow_secret"], code="it-code", error=None, current_user_id=user_id)  # type: ignore[arg-type]

    async def register(self, ticket: str) -> WebLoginResult:
        async with self.sessions() as db:
            return await register_with_ticket(db, self.store, ticket)

    async def link(self, ticket: str, email: str, password: str) -> WebLoginResult:
        async with self.sessions() as db:
            return await link_with_password(db, self.store, ticket, email=email, password=password)

    def local_user(self) -> tuple[str, str, str]:
        from api.db.services.user_service import UserService

        user_id = uuid4().hex
        email, password = user_id + "@web-login.test", "it-password-" + user_id[:8]
        with Session(self.engine) as db:
            UserService.save(db, id=user_id, email=email, nickname="Local person", password=password, account_kind=UserAccountKind.LOCAL.value)
        return user_id, email, password

    def scalar(self, statement: Any) -> Any:
        with Session(self.engine) as reader:
            return reader.scalar(statement)


@pytest.fixture
async def env(bootstrapped_engine: Engine, bootstrapped_async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Env]:
    from common import resources

    monkeypatch.setitem(resources._state, "secret_key", "test-only-web-login-integration")
    environment = Env(
        engine=bootstrapped_engine,
        sessions=async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False),
        settings=FeishuLoginSettings(enabled=True, app_id="cli_" + uuid4().hex[:12], app_secret="it-app-secret", redirect_uri=REDIRECT, registration=RegistrationMode.OPEN),
    )

    async def load(db: AsyncSession) -> FeishuLoginSettings:
        return environment.settings

    monkeypatch.setattr(service, "load_feishu_settings", load)
    yield environment


def _identities(env: Env, subject: str) -> list[UserLoginIdentity]:
    with Session(env.engine) as reader:
        return list(reader.scalars(sa.select(UserLoginIdentity).where(UserLoginIdentity.issuer == env.settings.app_id, UserLoginIdentity.subject == subject)))


async def test_open_registration_builds_one_complete_account_and_signs_back_in(env: Env) -> None:
    from api.apps import create_session_token
    from api.utils.api_utils import _principal_for_token

    first = await env.sign_in("ou_open")
    assert (first.outcome, first.registration) == (Outcome.ACCOUNT_NOT_FOUND, RegistrationMode.OPEN)
    assert first.ticket and first.account and first.account.display_name == "Person open"
    created = await env.register(first.ticket)
    assert (created.outcome, created.account_created) == (Outcome.SIGNED_IN, True)
    # The login page remembers who signed in from the Feishu profile.
    profile = created.payload()["profile"]
    assert (profile["name"], profile["tenant_key"]) == ("Person open", "tk_it")
    assert created.user is not None
    user_id = created.user.id
    assert (await env.register(first.ticket)).outcome is Outcome.EXPIRED

    with Session(env.engine) as reader:
        user = reader.get(User, user_id)
        assert user is not None
        assert (user.account_kind, user.email, user.password, user.login_channel, user.nickname) == ("external", None, None, "feishu", "Person open")
        assert reader.get(Tenant, user_id) is not None
        assert reader.scalar(sa.select(UserTenant.role).where(UserTenant.user_id == user_id, UserTenant.tenant_id == user_id)) == UserTenantRole.OWNER.value
        assert reader.scalar(sa.select(sa.func.count()).select_from(File).where(File.tenant_id == user_id, File.name == "/")) == 1
        principal = _principal_for_token(reader, create_session_token(user_id))
        assert principal.id == user_id
    (identity,) = _identities(env, "ou_open")
    assert (identity.user_id, identity.provider, identity.union_id, identity.tenant_key) == (user_id, "feishu", "on_ou_open", "tk_it")

    again = await env.sign_in("ou_open")
    assert again.outcome is Outcome.SIGNED_IN and again.user is not None and again.user.id == user_id
    assert again.payload()["profile"]["name"] == "Person open"
    assert len(_identities(env, "ou_open")) == 1


async def test_racing_first_sign_ins_end_in_one_account(env: Env) -> None:
    tickets = [(await env.sign_in("ou_race")).ticket for _ in range(2)]
    results = await asyncio.gather(*(env.register(ticket) for ticket in tickets if ticket))
    assert {result.outcome for result in results} == {Outcome.SIGNED_IN}
    assert len({result.user.id for result in results if result.user}) == 1
    assert len(_identities(env, "ou_race")) == 1


async def test_approval_creates_the_account_only_when_an_admin_approves(env: Env) -> None:
    env.settings = replace(env.settings, registration=RegistrationMode.APPROVAL)
    admin_id, _, _ = env.local_user()
    first = await env.sign_in("ou_wait")
    assert (first.outcome, first.registration) == (Outcome.ACCOUNT_NOT_FOUND, RegistrationMode.APPROVAL)
    assert first.ticket
    assert (await env.register(first.ticket)).outcome is Outcome.PENDING_APPROVAL
    assert _identities(env, "ou_wait") == []
    assert (await env.sign_in("ou_wait")).outcome is Outcome.PENDING_APPROVAL

    with Session(env.engine) as db:
        queue = list_requests(db, state="pending", page=1, page_size=100)
        (row,) = [item for item in queue["items"] if item["issuer"] == env.settings.app_id]
        approved = approve_request(db, row["id"], decided_by=admin_id)
        db.commit()
    assert (approved["state"], approved["decided_by"]) == ("approved", admin_id)
    (identity,) = _identities(env, "ou_wait")
    assert identity.user_id == approved["user_id"]

    signed_in = await env.sign_in("ou_wait")
    assert signed_in.outcome is Outcome.SIGNED_IN and signed_in.user is not None and signed_in.user.id == approved["user_id"]
    with Session(env.engine) as db, pytest.raises(RegistrationReviewError) as caught:
        approve_request(db, row["id"], decided_by=admin_id)
    assert caught.value.reason == "already_decided"


async def test_a_failed_approval_leaves_no_half_built_account(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.joint_services import user_account_service

    env.settings = replace(env.settings, registration=RegistrationMode.APPROVAL)
    admin_id, _, _ = env.local_user()
    first = await env.sign_in("ou_fail")
    assert first.ticket
    await env.register(first.ticket)
    request_id = env.scalar(sa.select(LoginRegistrationRequest.id).where(LoginRegistrationRequest.issuer == env.settings.app_id))

    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("controlled model initialisation failure")

    monkeypatch.setattr(user_account_service, "initialize_tenant_models", explode)
    users_before = env.scalar(sa.select(sa.func.count()).select_from(User))
    with Session(env.engine) as db, pytest.raises(RuntimeError):
        approve_request(db, request_id, decided_by=admin_id)
    assert env.scalar(sa.select(sa.func.count()).select_from(User)) == users_before
    assert env.scalar(sa.select(LoginRegistrationRequest.state).where(LoginRegistrationRequest.id == request_id)) == "pending"
    assert _identities(env, "ou_fail") == []


async def test_a_rejected_person_can_still_link_an_existing_account(env: Env) -> None:
    env.settings = replace(env.settings, registration=RegistrationMode.APPROVAL)
    admin_id, _, _ = env.local_user()
    local_id, email, password = env.local_user()
    first = await env.sign_in("ou_reject")
    assert first.ticket
    await env.register(first.ticket)
    request_id = env.scalar(sa.select(LoginRegistrationRequest.id).where(LoginRegistrationRequest.issuer == env.settings.app_id))
    with Session(env.engine) as db:
        reject_request(db, request_id, decided_by=admin_id)
        db.commit()

    rejected = await env.sign_in("ou_reject")
    assert rejected.outcome is Outcome.REGISTRATION_REJECTED and rejected.ticket
    assert (await env.register(rejected.ticket)).outcome is Outcome.REGISTRATION_REJECTED  # ticket kept

    wrong = await env.link(rejected.ticket, email, "not-the-password")
    assert (wrong.outcome, wrong.ticket) == (Outcome.INVALID_CREDENTIALS, rejected.ticket)
    linked = await env.link(rejected.ticket, email, password)
    assert linked.outcome is Outcome.LINKED and linked.user is not None and linked.user.id == local_id
    assert env.scalar(sa.select(User.account_kind).where(User.id == local_id)) == UserAccountKind.HYBRID.value
    assert env.scalar(sa.select(sa.func.count()).select_from(LoginRegistrationRequest).where(LoginRegistrationRequest.id == request_id)) == 0

    again = await env.sign_in("ou_reject")
    assert again.outcome is Outcome.SIGNED_IN and again.user is not None and again.user.id == local_id


async def test_closed_registration_keeps_the_ticket_and_wrong_passwords_burn_it(env: Env) -> None:
    env.settings = replace(env.settings, registration=RegistrationMode.CLOSED)
    _, email, password = env.local_user()
    first = await env.sign_in("ou_closed")
    assert first.ticket
    assert (await env.register(first.ticket)).outcome is Outcome.REGISTRATION_CLOSED
    assert env.scalar(sa.select(sa.func.count()).select_from(LoginRegistrationRequest).where(LoginRegistrationRequest.issuer == env.settings.app_id)) == 0
    for _ in range(TICKET_MAX_PASSWORD_ATTEMPTS - 1):
        assert (await env.link(first.ticket, email, "wrong")).outcome is Outcome.INVALID_CREDENTIALS
    assert (await env.link(first.ticket, email, "wrong")).outcome is Outcome.EXPIRED
    assert (await env.link(first.ticket, email, password)).outcome is Outcome.EXPIRED
    assert _identities(env, "ou_closed") == []


async def test_linking_from_settings_guards_both_unique_keys(env: Env) -> None:
    taken = await env.sign_in("ou_taken")
    assert taken.ticket
    await env.register(taken.ticket)
    local_id, _, _ = env.local_user()

    assert (await env.sign_in("ou_taken", intent="link", user_id=local_id)).outcome is Outcome.IDENTITY_IN_USE
    assert (await env.sign_in("ou_mine", intent="link", user_id=local_id)).outcome is Outcome.LINKED
    assert (await env.sign_in("ou_mine", intent="link", user_id=local_id)).outcome is Outcome.LINKED  # idempotent
    assert (await env.sign_in("ou_second", intent="link", user_id=local_id)).outcome is Outcome.ALREADY_LINKED
    assert [identity.user_id for identity in _identities(env, "ou_mine")] == [local_id]
    assert _identities(env, "ou_second") == []
    assert env.scalar(sa.select(User.account_kind).where(User.id == local_id)) == UserAccountKind.HYBRID.value


async def test_tenant_allowlist_and_disabled_accounts_stop_sign_in(env: Env) -> None:
    created = await env.sign_in("ou_guard")
    assert created.ticket
    user = (await env.register(created.ticket)).user
    assert user is not None
    env.settings = replace(env.settings, allowed_tenant_keys=("tk_allowed",))
    assert (await env.sign_in("ou_guard")).outcome is Outcome.TENANT_NOT_ALLOWED
    assert (await env.sign_in("ou_guard", tenant_key="tk_allowed")).outcome is Outcome.SIGNED_IN

    with Session(env.engine) as db:
        db.execute(sa.update(User).where(User.id == user.id).values(is_active=False))
        db.commit()
    assert (await env.sign_in("ou_guard", tenant_key="tk_allowed")).outcome is Outcome.ACCOUNT_DISABLED


async def test_unlink_never_removes_the_last_way_in(env: Env) -> None:
    created = await env.sign_in("ou_only")
    assert created.ticket
    external = (await env.register(created.ticket)).user
    assert external is not None
    (only,) = _identities(env, "ou_only")
    async with env.sessions() as db:
        with pytest.raises(UnlinkRefused) as caught:
            await unlink_identity(db, external.id, only.id)
    assert caught.value.reason == "last_sign_in_method"

    local_id, _, _ = env.local_user()
    assert (await env.sign_in("ou_extra", intent="link", user_id=local_id)).outcome is Outcome.LINKED
    (extra,) = _identities(env, "ou_extra")
    async with env.sessions() as db:
        listed = await list_identities(db, local_id)
    assert listed["password"] is True and [item["id"] for item in listed["identities"]] == [extra.id]
    assert "subject" not in listed["identities"][0]

    async with env.sessions() as db:
        with pytest.raises(UnlinkRefused) as caught:
            await unlink_identity(db, local_id, only.id)  # someone else's
    assert caught.value.reason == "not_found"
    async with env.sessions() as db:
        await unlink_identity(db, local_id, extra.id)
    assert _identities(env, "ou_extra") == []
    assert env.scalar(sa.select(User.account_kind).where(User.id == local_id)) == UserAccountKind.LOCAL.value


async def test_store_outage_issues_no_ticket_and_no_account(env: Env) -> None:
    class Down(MemoryStore):
        async def put(self, key: str, value: str, ttl: int) -> bool:
            if key.startswith("web_login:feishu:ticket:"):
                raise FlowStoreUnavailable("down")
            return await super().put(key, value, ttl)

    env.store = FlowStore(Down())
    assert (await env.sign_in("ou_down")).outcome is Outcome.UNAVAILABLE
    assert _identities(env, "ou_down") == []


@pytest.fixture
def settings_rows(bootstrapped_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    import base64

    config = AppConfig.model_validate(
        {
            "authentication": {"feishu": {"registration": "approval"}},
            "channels": {"control": {"secret_encryption_key": [base64.urlsafe_b64encode(bytes(range(32))).decode()]}},
        }
    )
    monkeypatch.setattr(feishu_settings, "get_app_config", lambda: config)
    yield
    with Session(bootstrapped_engine) as db:
        db.execute(sa.delete(SystemSettings).where(SystemSettings.name.startswith(feishu_settings.SETTING_PREFIX)))
        db.commit()


def test_admin_settings_are_validated_encrypted_and_locked(bootstrapped_engine: Engine, settings_rows: None) -> None:
    app_id = "cli_" + uuid4().hex[:12]
    with Session(bootstrapped_engine) as db:
        with pytest.raises(FeishuSettingsError, match="needs the App ID"):
            feishu_settings.save_admin_settings(db, {"enabled": True, "app_id": app_id})
        db.rollback()
        with pytest.raises(FeishuSettingsError, match="deployment configuration"):
            feishu_settings.save_admin_settings(db, {"registration": "open"})
        db.rollback()
        with pytest.raises(FeishuSettingsError, match="redirect_uri"):
            feishu_settings.save_admin_settings(db, {"redirect_uri": "http://evil.test/cb"})
        db.rollback()
        saved = feishu_settings.save_admin_settings(db, {"enabled": True, "app_id": app_id, "app_secret": "it-admin-secret", "redirect_uri": REDIRECT, "allowed_tenant_keys": ["tk_a"]})
        db.commit()
    assert saved.ready and saved.admin_view()["locked"] == ["registration"]

    with Session(bootstrapped_engine) as reader:
        rows = dict(reader.execute(sa.select(SystemSettings.name, SystemSettings.value).where(SystemSettings.name.startswith("auth.feishu."))).tuples().all())
        loaded = feishu_settings.load_feishu_settings_sync(reader)
    assert "it-admin-secret" not in rows["auth.feishu.app_secret"]
    assert (loaded.app_secret, loaded.allowed_tenant_keys, loaded.registration) == ("it-admin-secret", ("tk_a",), RegistrationMode.APPROVAL)
    assert "it-admin-secret" not in str(loaded.admin_view())

    with Session(bootstrapped_engine) as db:
        with pytest.raises(FeishuSettingsError, match="matching App Secret"):
            feishu_settings.save_admin_settings(db, {"app_id": "cli_other"})
        db.rollback()
        with pytest.raises(FeishuSettingsError, match="needs the App ID"):
            feishu_settings.save_admin_settings(db, {}, clear_app_secret=True)
        db.rollback()
        cleared = feishu_settings.save_admin_settings(db, {"enabled": False}, clear_app_secret=True)
        db.commit()
    assert (cleared.enabled, cleared.app_secret, cleared.admin_view()["app_secret_set"]) == (False, "", False)


def test_admin_routes_manage_settings_and_the_queue(bootstrapped_engine: Engine, settings_rows: None, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from api.db.db_models import get_db
    from api.db.services.user_service import UserService
    from common import settings

    repo = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo / "admin/server"))
    monkeypatch.setattr(settings, "SECRET_KEY", "owned-admin-web-login-secret")
    auth = importlib.import_module("auth")
    routes = importlib.import_module("routes")
    sessions = sessionmaker(bootstrapped_engine, expire_on_commit=False)
    monkeypatch.setattr(auth, "SessionLocal", sessions)
    admin_id = uuid4().hex
    with sessions() as db:
        UserService.save(
            db, id=admin_id, email=admin_id + "@example.invalid", nickname="login-admin", password="scratch-admin-password", is_superuser=True, is_active=True, access_token="active", status="1"
        )
        db.add(LoginRegistrationRequest(provider="feishu", issuer="cli_admin_" + admin_id[:8], subject="ou_admin_queue", display_name="Queued person", state="pending", requested_at=sa.func.now()))
        db.commit()

    def get_scratch_db() -> Iterator[Session]:
        with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(routes.admin_router, prefix="/api/v1/admin")
    app.dependency_overrides[get_db] = get_scratch_db
    headers = {"Authorization": "Bearer " + auth.admin_manager.create_access_token(data={"sub": admin_id})}

    with TestClient(app) as client:
        assert client.get("/api/v1/admin/auth/feishu").status_code == 401
        put = client.put(
            "/api/v1/admin/auth/feishu",
            headers=headers,
            json={"enabled": True, "app_id": "cli_admin_route", "app_secret": "admin-route-secret", "redirect_uri": REDIRECT},
        ).json()
        assert put["code"] == 0 and put["data"]["ready"] is True and put["data"]["app_secret_set"] is True
        assert client.put("/api/v1/admin/auth/feishu", headers=headers, json={"registration": "open"}).json()["code"] == 400
        assert client.put("/api/v1/admin/auth/feishu", headers=headers, json={"unknown": 1}).status_code == 422
        shown = client.get("/api/v1/admin/auth/feishu", headers=headers)
        assert "admin-route-secret" not in shown.text and shown.json()["data"]["locked"] == ["registration"]

        variables = client.get("/api/v1/admin/variables", headers=headers)
        secret_rows = [row for row in variables.json()["data"] if row["name"] == "auth.feishu.app_secret"]
        assert secret_rows == [{"name": "auth.feishu.app_secret", "setting_type": "config", "data_type": "json", "value": ""}]
        refused = client.put("/api/v1/admin/variables", headers=headers, json={"var_name": "auth.feishu.enabled", "var_value": "false"}).json()
        assert refused["code"] != 0
        with sessions() as reader:
            assert reader.get(SystemSettings, "auth.feishu.enabled").value == "true"

        queue = client.get("/api/v1/admin/auth/registration-requests", headers=headers).json()["data"]
        (row,) = [item for item in queue["items"] if item["subject"] == "ou_admin_queue"]
        rejected = client.post(f"/api/v1/admin/auth/registration-requests/{row['id']}/reject", headers=headers).json()
        assert (rejected["code"], rejected["data"]["state"], rejected["data"]["decided_by"]) == (0, "rejected", admin_id)
        assert client.post(f"/api/v1/admin/auth/registration-requests/{row['id']}/reject", headers=headers).json()["code"] == 409
        approved = client.post(f"/api/v1/admin/auth/registration-requests/{row['id']}/approve", headers=headers).json()
        assert approved["code"] == 0 and approved["data"]["state"] == "approved" and approved["data"]["user_id"]
        assert client.post("/api/v1/admin/auth/registration-requests/" + "0" * 32 + "/approve", headers=headers).json()["code"] == 404
    with sessions() as reader:
        user = reader.get(User, approved["data"]["user_id"])
        assert user is not None and (user.account_kind, user.email, user.nickname) == ("external", None, "Queued person")
