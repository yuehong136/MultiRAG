"""Basic Feishu web sign-in: OAuth client, settings, one-time flow (EIM-ADR-29).

Everything here runs without a database or Redis: the OAuth endpoints are an
``httpx.MockTransport``, Redis is an in-memory ``OneTimeStore`` and the DB
resolution step is replaced by a recorder. Account resolution itself is
covered by ``tests/integration/test_web_login_feishu.py``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import ssl
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import UserAccountKind
from api.db.db_models import User
from api.web_login import feishu_oauth, feishu_settings, service
from api.web_login.enterprise import EnterpriseSignIn, EnterpriseStatus, FeishuSignInProof
from api.web_login.feishu_oauth import FeishuOAuthClient, FeishuOAuthError, FeishuOAuthFailure, authorize_url, new_pkce_pair
from api.web_login.feishu_settings import (
    FeishuDomain,
    FeishuLoginSettings,
    FeishuSettingsError,
    RegistrationMode,
    encrypt_app_secret,
    resolve_settings,
)
from api.web_login.flow_store import TICKET_MAX_PASSWORD_ATTEMPTS, FlowStore, FlowStoreUnavailable, LoginFlow, PendingAccount, digest
from api.web_login.service import Outcome, WebLoginResult, client_address_key, complete_flow, link_with_password, register_with_ticket, start_flow
from common.app_config import AppConfig
from common.constants import StatusEnum

APP_ID = "cli_unit_fixture"
APP_SECRET = "unit-fixture-app-secret"
REDIRECT = "https://cairvo.test/auth/feishu/callback"
SETTINGS = FeishuLoginSettings(enabled=True, app_id=APP_ID, app_secret=APP_SECRET, redirect_uri=REDIRECT)
CLIENT = "address:192.0.2.10"
CODE = "unit-fixture-authorization-code"


def _key() -> str:
    return base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")


def _other_key() -> str:
    return base64.urlsafe_b64encode(bytes(range(1, 33))).decode("ascii")


def _config(monkeypatch: pytest.MonkeyPatch, *, feishu: dict[str, Any] | None = None, keys: list[str] | None = None) -> None:
    config = AppConfig.model_validate(
        {
            "authentication": {"feishu": feishu or {}},
            "channels": {"control": {"secret_encryption_key": keys if keys is not None else [_key()]}},
        }
    )
    monkeypatch.setattr(feishu_settings, "get_app_config", lambda: config)


class MemoryStore:
    """In-memory ``OneTimeStore`` with Redis' NX and GETDEL semantics.

    Counters (``bump``) live apart from records, so tests can look at the
    records alone; in Redis both are just keys.
    """

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.counters: dict[str, int] = {}
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise FlowStoreUnavailable("down")

    async def put(self, key: str, value: str, ttl: int) -> bool:
        self._check()
        if key in self.values:
            return False
        self.values[key] = value
        return True

    async def take(self, key: str) -> str | None:
        self._check()
        return self.values.pop(key, None)

    async def peek(self, key: str) -> str | None:
        self._check()
        return self.values.get(key)

    async def discard(self, *keys: str) -> None:
        self._check()
        for key in keys:
            self.values.pop(key, None)
            self.counters.pop(key, None)

    async def bump(self, key: str, ttl: int) -> int:
        self._check()
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]


def _feishu(
    *,
    token: tuple[int, dict[str, Any]] = (200, {"code": 0, "access_token": "u-unit-token", "token_type": "Bearer", "expires_in": 7200}),
    profile: tuple[int, dict[str, Any]] | None = None,
    calls: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    profile = profile or (
        200,
        {"code": 0, "msg": "success", "data": {"open_id": "ou_unit", "union_id": "on_unit", "tenant_key": "tk_unit", "name": "Unit Person", "avatar_url": "https://cdn.test/a.png"}},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        if request.url.path in {"/oauth/v3/token", "/open-apis/authen/v2/oauth/token"}:
            return httpx.Response(token[0], json=token[1])
        if request.url.path == "/open-apis/authen/v1/user_info":
            return httpx.Response(profile[0], json=profile[1])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------- OAuth client


def test_pkce_pair_is_an_s256_challenge_of_a_long_verifier() -> None:
    pair = new_pkce_pair()
    expected = base64.urlsafe_b64encode(hashlib.sha256(pair.verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    assert 43 <= len(pair.verifier) <= 128
    assert pair.challenge == expected
    assert pair.verifier not in repr(pair)


@pytest.mark.parametrize(("domain", "host"), [(FeishuDomain.FEISHU, "accounts.feishu.cn"), (FeishuDomain.LARK, "accounts.larksuite.com")])
def test_authorize_url_carries_pkce_and_requests_no_extra_scope(domain: FeishuDomain, host: str) -> None:
    url = urlsplit(authorize_url(replace(SETTINGS, domain=domain), state="state-value", code_challenge="challenge-value"))
    query = parse_qs(url.query)
    assert (url.scheme, url.netloc, url.path) == ("https", host, "/open-apis/authen/v1/authorize")
    assert query == {
        "client_id": [APP_ID],
        "response_type": ["code"],
        "redirect_uri": [REDIRECT],
        "state": ["state-value"],
        "code_challenge": ["challenge-value"],
        "code_challenge_method": ["S256"],
    }


async def test_v3_exchange_posts_a_form_with_body_credentials_only() -> None:
    calls: list[httpx.Request] = []
    client = FeishuOAuthClient(transport=_feishu(calls=calls))
    v3 = replace(SETTINGS, token_endpoint_version="v3")
    assert await client.exchange_code(v3, code=CODE, code_verifier="verifier-value") == "u-unit-token"
    (request,) = calls
    assert str(request.url) == "https://accounts.feishu.cn/oauth/v3/token"
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert "authorization" not in request.headers  # Basic auth plus body credentials is 20070
    assert parse_qs(request.content.decode()) == {
        "grant_type": ["authorization_code"],
        "client_id": [APP_ID],
        "client_secret": [APP_SECRET],
        "code": [CODE],
        "redirect_uri": [REDIRECT],
        "code_verifier": ["verifier-value"],
    }


async def test_v2_exchange_posts_json_to_the_open_platform_host() -> None:
    # v2 is the default: Feishu's authorize page pairs PKCE with v2 only for now
    # (v3 answers 20049 to a code_verifier).
    assert SETTINGS.token_endpoint_version == "v2"
    calls: list[httpx.Request] = []
    client = FeishuOAuthClient(transport=_feishu(calls=calls))
    await client.exchange_code(replace(SETTINGS, domain=FeishuDomain.LARK), code=CODE, code_verifier="verifier-value")
    (request,) = calls
    assert str(request.url) == "https://open.larksuite.com/open-apis/authen/v2/oauth/token"
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "grant_type": "authorization_code",
        "client_id": APP_ID,
        "client_secret": APP_SECRET,
        "code": CODE,
        "redirect_uri": REDIRECT,
        "code_verifier": "verifier-value",
    }


@pytest.mark.parametrize("version", ["v2", "v3"])
async def test_an_in_client_code_is_exchanged_without_redirect_or_verifier(version: Literal["v2", "v3"]) -> None:
    # A tt.requestAccess code came with no redirect and no PKCE; Feishu's
    # in-client guide sends only these four fields.
    calls: list[httpx.Request] = []
    client = FeishuOAuthClient(transport=_feishu(calls=calls))
    assert await client.exchange_code(replace(SETTINGS, token_endpoint_version=version), code=CODE, code_verifier=None) == "u-unit-token"
    (request,) = calls
    sent = json.loads(request.content) if version == "v2" else {name: value for name, (value,) in parse_qs(request.content.decode()).items()}
    assert sent == {"grant_type": "authorization_code", "client_id": APP_ID, "client_secret": APP_SECRET, "code": CODE}


@pytest.mark.parametrize(
    ("status", "code", "failure"),
    [
        (400, 20003, FeishuOAuthFailure.EXPIRED),
        (400, 20004, FeishuOAuthFailure.EXPIRED),
        (400, 20065, FeishuOAuthFailure.EXPIRED),
        (400, 20010, FeishuOAuthFailure.NOT_IN_APP_SCOPE),
        (400, 20008, FeishuOAuthFailure.ACCOUNT_UNAVAILABLE),
        (400, 20066, FeishuOAuthFailure.ACCOUNT_UNAVAILABLE),
        (500, 20050, FeishuOAuthFailure.UNAVAILABLE),
        (503, 20072, FeishuOAuthFailure.UNAVAILABLE),
        (400, 20002, FeishuOAuthFailure.MISCONFIGURED),
        (400, 20049, FeishuOAuthFailure.MISCONFIGURED),
        (400, 20071, FeishuOAuthFailure.MISCONFIGURED),
    ],
)
async def test_token_errors_map_to_page_level_failures(status: int, code: int, failure: FeishuOAuthFailure) -> None:
    body = {"code": code, "error": "invalid_grant", "error_description": "described"}
    client = FeishuOAuthClient(transport=_feishu(token=(status, body)))
    with pytest.raises(FeishuOAuthError) as caught:
        await client.exchange_code(SETTINGS, code=CODE, code_verifier="verifier-value")
    assert (caught.value.failure, caught.value.code, caught.value.stage) == (failure, code, "token")


async def test_unreachable_provider_is_unavailable_and_leaks_nothing(caplog: pytest.LogCaptureFixture) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url} with {request.content!r}", request=request)

    client = FeishuOAuthClient(transport=httpx.MockTransport(refuse))
    with caplog.at_level(logging.DEBUG), pytest.raises(FeishuOAuthError) as caught:
        await client.exchange_code(SETTINGS, code=CODE, code_verifier="verifier-value")
    assert caught.value.failure is FeishuOAuthFailure.UNAVAILABLE
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    for text in (str(caught.value), caplog.text):
        assert CODE not in text and APP_SECRET not in text and "verifier-value" not in text


def _write_ca(path: Path) -> Path:
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Unit Inspecting Proxy CA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return path


async def test_extra_ca_bundle_is_added_to_default_trust_for_feishu_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    feishu_oauth._tls_verify.cache_clear()
    bundle = _write_ca(tmp_path / "proxy-ca.pem")
    seen: list[Any] = []
    real_client = httpx.AsyncClient

    def recording_client(**kwargs: Any) -> httpx.AsyncClient:
        seen.append(kwargs["verify"])
        return real_client(**kwargs)

    monkeypatch.setattr(feishu_oauth.httpx, "AsyncClient", recording_client)
    client = FeishuOAuthClient(transport=_feishu())
    await client.exchange_code(SETTINGS, code=CODE, code_verifier="verifier-value")
    await client.exchange_code(replace(SETTINGS, extra_ca_bundle_file=str(bundle)), code=CODE, code_verifier="verifier-value")

    assert seen[0] is True
    context = seen[1]
    assert isinstance(context, ssl.SSLContext) and context.check_hostname and context.verify_mode is ssl.CERT_REQUIRED
    subjects = {value for cert in context.get_ca_certs() for rdn in cert["subject"] for key, value in rdn if key == "commonName"}
    assert "Unit Inspecting Proxy CA" in subjects and len(subjects) > 1


async def test_an_unusable_extra_ca_bundle_is_misconfigured_without_naming_the_path(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    feishu_oauth._tls_verify.cache_clear()
    bundle = tmp_path / "proxy-ca.pem"
    bundle.write_text("not a certificate", encoding="ascii")
    calls: list[httpx.Request] = []

    client = FeishuOAuthClient(transport=_feishu(calls=calls))
    with caplog.at_level(logging.WARNING), pytest.raises(FeishuOAuthError) as caught:
        await client.exchange_code(replace(SETTINGS, extra_ca_bundle_file=str(bundle)), code=CODE, code_verifier="verifier-value")

    assert (caught.value.failure, caught.value.stage) == (FeishuOAuthFailure.MISCONFIGURED, "token")
    assert calls == []
    assert "web_login_event=tls_ca_invalid" in caplog.text and str(bundle) not in caplog.text


async def test_profile_needs_an_open_id_and_keeps_only_safe_fields() -> None:
    profile = (
        200,
        {"code": 0, "data": {"open_id": "ou_x", "name": "  ", "en_name": "Unit", "avatar_url": "http://cdn.test/a.png", "avatar_middle": "https://cdn.test/m.png", "tenant_key": "t" * 129}},
    )
    result = await FeishuOAuthClient(transport=_feishu(profile=profile)).fetch_profile(SETTINGS, "u-token")
    assert (result.open_id, result.name, result.avatar_url, result.tenant_key, result.union_id) == ("ou_x", "Unit", "https://cdn.test/m.png", None, None)

    missing = (200, {"code": 0, "data": {"name": "No subject"}})
    with pytest.raises(FeishuOAuthError) as caught:
        await FeishuOAuthClient(transport=_feishu(profile=missing)).fetch_profile(SETTINGS, "u-token")
    assert caught.value.failure is FeishuOAuthFailure.MISCONFIGURED

    resigned = (400, {"code": 20021, "msg": "user resigned"})
    with pytest.raises(FeishuOAuthError) as caught:
        await FeishuOAuthClient(transport=_feishu(profile=resigned)).fetch_profile(SETTINGS, "u-token")
    assert (caught.value.failure, caught.value.stage) == (FeishuOAuthFailure.ACCOUNT_UNAVAILABLE, "profile")


# ------------------------------------------------------------------- settings


def test_defaults_are_closed_until_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch)
    resolved = resolve_settings({})
    assert (resolved.enabled, resolved.ready, resolved.registration, resolved.domain, resolved.locked) == (False, False, RegistrationMode.APPROVAL, FeishuDomain.FEISHU, frozenset())
    assert (resolved.token_endpoint_version, resolved.extra_ca_bundle_file) == ("v2", "")


def test_deployment_fields_win_and_lock_the_console(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, feishu={"app_id": "cli_deployed", "app_secret": "deployed-secret", "registration": "open", "allowed_tenant_keys": []})
    rows = {
        "auth.feishu.app_id": "cli_stored",
        "auth.feishu.registration": "closed",
        "auth.feishu.enabled": "true",
        "auth.feishu.redirect_uri": REDIRECT,
    }
    resolved = resolve_settings(rows)
    assert (resolved.app_id, resolved.app_secret, resolved.registration) == ("cli_deployed", "deployed-secret", RegistrationMode.OPEN)
    assert (resolved.enabled, resolved.redirect_uri, resolved.ready) == (True, REDIRECT, True)
    assert resolved.locked == {"app_id", "app_secret", "registration", "allowed_tenant_keys"}
    view = resolved.admin_view()
    assert "deployed-secret" not in json.dumps(view) and view["app_secret_set"] is True
    assert "deployed-secret" not in repr(resolved)


def test_extra_ca_bundle_is_a_deployment_only_absolute_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="canonical absolute path"):
        AppConfig.model_validate({"authentication": {"feishu": {"extra_ca_bundle_file": "proxy-ca.pem"}}})

    bundle = str(tmp_path / "proxy-ca.pem")
    _config(monkeypatch, feishu={"extra_ca_bundle_file": bundle})
    settings = resolve_settings({"auth.feishu.extra_ca_bundle_file": json.dumps("/elsewhere.pem")})
    assert settings.extra_ca_bundle_file == bundle
    assert "extra_ca_bundle_file" not in settings.admin_view() and not settings.locked


def test_stored_secret_round_trips_and_survives_key_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch)
    stored = encrypt_app_secret("stored-secret")
    assert "stored-secret" not in stored
    rows = {"auth.feishu.app_secret": stored}
    assert resolve_settings(rows).app_secret == "stored-secret"

    _config(monkeypatch, keys=[_other_key(), _key()])  # new active key, old one retired behind it
    assert resolve_settings(rows).app_secret == "stored-secret"

    _config(monkeypatch, keys=[_other_key()])  # old key dropped: unreadable, so not ready
    resolved = resolve_settings(rows)
    assert (resolved.app_secret, resolved.secret_unreadable) == ("", True)


def test_secret_bound_to_its_boundary_cannot_be_replayed_from_a_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    from common.channel_secret_crypto import ChannelSecretCipher

    _config(monkeypatch)
    cipher = ChannelSecretCipher.from_base64_key(_key())
    foreign = cipher.encrypt(tenant_id="tenant", channel_id="channel", values={"app_secret": "channel-secret"})
    rows = {"auth.feishu.app_secret": json.dumps({"key_id": foreign.key_id, "ciphertext": foreign.ciphertext})}
    assert resolve_settings(rows).secret_unreadable is True


def test_malformed_or_unsafe_rows_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch)
    assert resolve_settings({"auth.feishu.enabled": "yes", "auth.feishu.registration": "everyone"}).registration is RegistrationMode.APPROVAL
    unsafe = resolve_settings({"auth.feishu.enabled": "true", "auth.feishu.app_id": APP_ID, "auth.feishu.redirect_uri": "http://evil.test/cb"})
    assert (unsafe.enabled, unsafe.app_id, unsafe.redirect_uri) == (False, "", "")


def test_saving_a_secret_needs_the_key_ring(monkeypatch: pytest.MonkeyPatch) -> None:
    _config(monkeypatch, keys=[])
    with pytest.raises(FeishuSettingsError, match="secret_encryption_key"):
        encrypt_app_secret("value")


# --------------------------------------------------------------- one-time flow


class Recorder:
    def __init__(self) -> None:
        self.accounts: list[tuple[str, PendingAccount, str | None]] = []

    async def login(self, db: AsyncSession, store: FlowStore, settings: FeishuLoginSettings, account: PendingAccount) -> WebLoginResult:
        self.accounts.append(("login", account, None))
        return WebLoginResult(Outcome.ACCOUNT_NOT_FOUND)

    async def link(self, db: AsyncSession, account: PendingAccount, user_id: str) -> WebLoginResult:
        self.accounts.append(("link", account, user_id))
        return WebLoginResult(Outcome.LINKED)


@pytest.fixture
def flow_env(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryStore, Recorder, Callable[[FeishuLoginSettings], None]]:
    memory = MemoryStore()
    recorder = Recorder()
    current = {"settings": SETTINGS}

    async def load(db: AsyncSession) -> FeishuLoginSettings:
        return current["settings"]

    monkeypatch.setattr(service, "load_feishu_settings", load)
    monkeypatch.setattr(service, "resolve_login", recorder.login)
    monkeypatch.setattr(service, "link_to_user", recorder.link)
    return memory, recorder, lambda settings: current.__setitem__("settings", settings)


async def _start(memory: MemoryStore, *, intent: Literal["login", "link"] = "login", user_id: str | None = None, in_client: bool = False) -> tuple[str, str]:
    blocked, data = await start_flow(AsyncSession(), FlowStore(memory), intent=intent, client=CLIENT, user_id=user_id, in_client=in_client)
    assert blocked is None
    state = data["state"] if in_client else parse_qs(urlsplit(data["authorize_url"]).query)["state"][0]
    return state, data["flow_secret"]


async def _complete(memory: MemoryStore, state: str, secret: str, *, transport: httpx.MockTransport | None = None, **kwargs: Any) -> WebLoginResult:
    options: dict[str, Any] = {"intent": "login", "code": CODE, "error": None, "current_user_id": None} | kwargs
    return await complete_flow(AsyncSession(), FlowStore(memory), FeishuOAuthClient(transport=transport or _feishu()), state=state, flow_secret=secret, **options)


async def test_start_keeps_only_digests_of_browser_secrets(flow_env: Any) -> None:
    memory, _, _ = flow_env
    state, secret = await _start(memory)
    (key,) = memory.values
    assert key == f"web_login:feishu:flow:{digest(state)}"
    stored = memory.values[key]
    assert state not in stored and secret not in stored and digest(secret) in stored


async def test_an_in_client_start_hands_out_state_and_app_id_without_pkce(flow_env: Any, caplog: pytest.LogCaptureFixture) -> None:
    memory, _, _ = flow_env
    with caplog.at_level(logging.INFO, logger=service.logger.name):
        blocked, data = await start_flow(AsyncSession(), FlowStore(memory), intent="login", client=CLIENT, in_client=True)
    # Operators see which kind started; the log carries no state or secret.
    assert "web_login_event=flow_started provider=feishu intent=login kind=in_client" in caplog.text
    assert data["state"] not in caplog.text and data["flow_secret"] not in caplog.text
    assert blocked is None
    assert set(data) == {"state", "app_id", "flow_secret", "expires_in"} and data["app_id"] == APP_ID
    (stored,) = memory.values.values()
    assert data["state"] not in stored and data["flow_secret"] not in stored
    record = json.loads(stored)
    assert (record["kind"], record["code_verifier"]) == ("in_client", None)


@pytest.mark.parametrize("in_client", [False, True])
async def test_the_stored_flow_kind_picks_the_exchange(flow_env: Any, in_client: bool) -> None:
    # complete takes no kind from the browser: the record start wrote decides.
    memory, recorder, _ = flow_env
    state, secret = await _start(memory, in_client=in_client)
    calls: list[httpx.Request] = []
    assert (await _complete(memory, state, secret, transport=_feishu(calls=calls))).outcome is Outcome.ACCOUNT_NOT_FOUND
    sent = json.loads(calls[0].content)
    assert {"redirect_uri", "code_verifier"} & set(sent) == (set() if in_client else {"redirect_uri", "code_verifier"})
    assert [account.subject for _, account, _ in recorder.accounts] == ["ou_unit"]


def test_a_flow_keeps_a_verifier_exactly_when_it_redirects() -> None:
    fields: dict[str, Any] = {"intent": "login", "flow_secret_digest": "d", "app_id": APP_ID, "redirect_uri": REDIRECT}
    with pytest.raises(ValueError):
        LoginFlow(code_verifier=None, **fields)
    with pytest.raises(ValueError):
        LoginFlow(code_verifier="verifier-value", kind="in_client", **fields)


async def test_flow_records_without_a_kind_read_as_redirect_flows() -> None:
    # Records written before in-client sign-in existed live out their TTL.
    memory = MemoryStore()
    store = FlowStore(memory)
    written = {"intent": "login", "code_verifier": "verifier-value", "flow_secret_digest": "d", "app_id": APP_ID, "redirect_uri": REDIRECT, "user_id": None}
    memory.values[f"web_login:feishu:flow:{digest('old-state')}"] = json.dumps(written)
    flow = await store.take_flow("old-state")
    assert flow is not None and (flow.kind, flow.code_verifier) == ("redirect", "verifier-value")
    memory.values[f"web_login:feishu:flow:{digest('mixed-state')}"] = json.dumps(written | {"kind": "in_client"})
    assert await store.take_flow("mixed-state") is None


_WRITTEN_FLOW: dict[str, Any] = {
    "intent": "login",
    "code_verifier": "verifier-value",
    "flow_secret_digest": "d",
    "app_id": APP_ID,
    "redirect_uri": REDIRECT,
    "user_id": None,
    "kind": "redirect",
}


@pytest.mark.parametrize(
    "record",
    [
        pytest.param(json.dumps(_WRITTEN_FLOW | {"intent": 5}), id="wrong-type"),
        pytest.param(json.dumps(_WRITTEN_FLOW | {"code_verifier": ["verifier-value"]}), id="verifier-not-a-string"),
        pytest.param(json.dumps(_WRITTEN_FLOW | {"kind": "popup"}), id="unknown-kind"),
        pytest.param(json.dumps(_WRITTEN_FLOW | {"scopes": []}), id="unknown-field"),
        pytest.param(json.dumps({k: v for k, v in _WRITTEN_FLOW.items() if k != "app_id"}), id="missing-field"),
        pytest.param(json.dumps([_WRITTEN_FLOW]), id="not-an-object"),
        pytest.param("{", id="broken-json"),
    ],
)
async def test_a_flow_record_that_does_not_decode_is_consumed_as_no_flow(record: str) -> None:
    memory = MemoryStore()
    memory.values[f"web_login:feishu:flow:{digest('odd-state')}"] = record
    assert await FlowStore(memory).take_flow("odd-state") is None
    assert memory.values == {}


async def test_complete_answers_expired_for_a_flow_record_that_does_not_decode(flow_env: Any) -> None:
    memory, recorder, _ = flow_env
    state, secret = await _start(memory)
    (key,) = memory.values
    memory.values[key] = json.dumps(json.loads(memory.values[key]) | {"intent": 5})
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    result = await _complete(memory, state, secret, transport=httpx.MockTransport(handler))
    assert result.outcome is Outcome.EXPIRED
    assert calls == [] and recorder.accounts == [] and memory.values == {}


async def test_a_flow_completes_once_with_an_app_scoped_account(flow_env: Any) -> None:
    memory, recorder, _ = flow_env
    state, secret = await _start(memory)
    assert (await _complete(memory, state, secret)).outcome is Outcome.ACCOUNT_NOT_FOUND
    ((intent, account, _),) = recorder.accounts
    assert (intent, account.provider, account.issuer, account.subject, account.tenant_key) == ("login", "feishu", APP_ID, "ou_unit", "tk_unit")
    assert (await _complete(memory, state, secret)).outcome is Outcome.EXPIRED


@pytest.mark.parametrize(
    "tamper",
    [
        {"flow_secret": "x" * 43},
        {"intent": "link", "current_user_id": "user-1"},
    ],
)
async def test_a_flow_from_another_browser_or_purpose_is_refused_before_any_exchange(flow_env: Any, tamper: dict[str, Any]) -> None:
    memory, recorder, _ = flow_env
    state, secret = await _start(memory)
    calls: list[httpx.Request] = []
    result = await _complete(memory, state, tamper.pop("flow_secret", secret), transport=_feishu(calls=calls), **tamper)
    assert result.outcome is Outcome.EXPIRED
    assert calls == [] and recorder.accounts == []


async def test_a_link_flow_belongs_to_the_user_who_started_it(flow_env: Any) -> None:
    memory, recorder, _ = flow_env
    state, secret = await _start(memory, intent="link", user_id="user-1")
    assert (await _complete(memory, state, secret, intent="link", current_user_id="user-2")).outcome is Outcome.EXPIRED
    state, secret = await _start(memory, intent="link", user_id="user-1")
    assert (await _complete(memory, state, secret, intent="link", current_user_id="user-1")).outcome is Outcome.LINKED
    assert recorder.accounts[0][0::2] == ("link", "user-1")


async def test_changing_the_app_mid_flow_expires_it(flow_env: Any) -> None:
    memory, _, set_settings = flow_env
    state, secret = await _start(memory)
    set_settings(replace(SETTINGS, app_id="cli_other"))
    assert (await _complete(memory, state, secret)).outcome is Outcome.EXPIRED


async def test_denied_consent_consumes_the_flow_without_an_exchange(flow_env: Any) -> None:
    memory, _, _ = flow_env
    state, secret = await _start(memory)
    calls: list[httpx.Request] = []
    assert (await _complete(memory, state, secret, code=None, error="access_denied", transport=_feishu(calls=calls))).outcome is Outcome.ACCESS_DENIED
    assert calls == [] and memory.values == {}


@pytest.mark.parametrize(
    ("code", "outcome"),
    [(20010, Outcome.NOT_IN_APP_SCOPE), (20065, Outcome.EXPIRED), (20066, Outcome.PROVIDER_ACCOUNT_UNAVAILABLE), (20002, Outcome.MISCONFIGURED)],
)
async def test_provider_refusals_become_outcomes(flow_env: Any, code: int, outcome: Outcome) -> None:
    memory, recorder, _ = flow_env
    state, secret = await _start(memory)
    assert (await _complete(memory, state, secret, transport=_feishu(token=(400, {"code": code})))).outcome is outcome
    assert recorder.accounts == []


async def test_tenant_allowlist_is_checked_before_any_account_lookup(flow_env: Any) -> None:
    memory, recorder, set_settings = flow_env
    set_settings(replace(SETTINGS, allowed_tenant_keys=("tk_other",)))
    state, secret = await _start(memory)
    result = await _complete(memory, state, secret)
    assert result.outcome is Outcome.TENANT_NOT_ALLOWED
    # The page needs the organisation to tell an admin what to allow.
    assert result.payload() == {"outcome": "tenant_not_allowed", "profile": {"name": "Unit Person", "avatar_url": "https://cdn.test/a.png", "tenant_key": "tk_unit"}}
    assert recorder.accounts == []


class _PasswordSession(AsyncSession):
    """Answers the password lookup with a fixed user; nothing reaches a database."""

    def __init__(self, user: User | None) -> None:
        super().__init__()
        self._user = user

    async def run_sync(self, fn: Any, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        return self._user

    async def rollback(self) -> None:
        return None


_TICKET_ACCOUNT = PendingAccount(provider="feishu", issuer=APP_ID, subject="ou_unit", union_id=None, tenant_key="tk_unit", display_name="Unit Person", avatar_url=None)


async def test_registering_rechecks_the_allowed_organisations(flow_env: Any) -> None:
    # The ticket was issued while the organisation was allowed; the admin has
    # since narrowed the list. Open registration must not create the account.
    memory, recorder, set_settings = flow_env
    set_settings(replace(SETTINGS, registration=RegistrationMode.OPEN, allowed_tenant_keys=("tk_other",)))
    store = FlowStore(memory)
    ticket = await store.issue_ticket(_TICKET_ACCOUNT)
    result = await register_with_ticket(AsyncSession(), store, ticket)
    assert result.outcome is Outcome.TENANT_NOT_ALLOWED and result.user is None
    assert await store.peek_ticket(ticket) is None and recorder.accounts == []


async def test_linking_with_a_password_rechecks_the_allowed_organisations(flow_env: Any) -> None:
    memory, recorder, set_settings = flow_env
    set_settings(replace(SETTINGS, allowed_tenant_keys=("tk_other",)))
    store = FlowStore(memory)
    ticket = await store.issue_ticket(_TICKET_ACCOUNT)
    owner = User(id="u" * 32, email="owner@example.com", status=StatusEnum.VALID.value, is_active=True, account_kind=UserAccountKind.LOCAL.value)
    result = await link_with_password(_PasswordSession(owner), store, ticket, email="owner@example.com", password="password-value")
    assert result.outcome is Outcome.TENANT_NOT_ALLOWED and result.user is None
    assert recorder.accounts == []


@pytest.mark.parametrize(
    ("host", "key"),
    [
        ("192.0.2.10", "address:192.0.2.10"),
        ("2001:db8:1:2:3:4:5:6", "address:2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff::1", "address:2001:db8:1:2::/64"),
        ("::ffff:192.0.2.10", "address:192.0.2.10"),
        ("testclient", "address:unknown"),
        (None, "address:unknown"),
    ],
)
def test_client_addresses_count_per_ipv4_host_or_ipv6_64(host: str | None, key: str) -> None:
    assert client_address_key(host) == key


async def test_starts_past_the_per_minute_limit_store_no_flow(flow_env: Any, caplog: pytest.LogCaptureFixture) -> None:
    memory, _, set_settings = flow_env
    set_settings(replace(SETTINGS, start_limit_per_minute=2))
    store = FlowStore(memory)
    for _ in range(2):
        assert (await start_flow(AsyncSession(), store, intent="login", client=CLIENT))[0] is None
    with caplog.at_level(logging.WARNING, logger=service.logger.name):
        assert (await start_flow(AsyncSession(), store, intent="login", client=CLIENT)) == (Outcome.UNAVAILABLE, {})
    assert "web_login_event=start_limited provider=feishu intent=login" in caplog.text
    assert len(memory.values) == 2
    # The counter is keyed by a digest, never the address itself.
    assert memory.counters and all(CLIENT not in key for key in memory.counters)
    # Another address, or a signed-in user linking, counts on its own.
    assert (await start_flow(AsyncSession(), store, intent="login", client="address:192.0.2.11"))[0] is None
    assert (await start_flow(AsyncSession(), store, intent="link", client="user:" + "u" * 32, user_id="u" * 32))[0] is None


async def test_a_zero_start_limit_counts_nothing(flow_env: Any) -> None:
    memory, _, set_settings = flow_env
    set_settings(replace(SETTINGS, start_limit_per_minute=0))
    for _ in range(3):
        assert (await start_flow(AsyncSession(), FlowStore(memory), intent="login", client=CLIENT))[0] is None
    assert memory.counters == {} and len(memory.values) == 3


async def test_disabled_misconfigured_and_store_outage_are_explicit(flow_env: Any) -> None:
    memory, _, set_settings = flow_env
    set_settings(replace(SETTINGS, enabled=False))
    assert (await start_flow(AsyncSession(), FlowStore(memory), intent="login", client=CLIENT))[0] is Outcome.DISABLED
    set_settings(replace(SETTINGS, app_secret=""))
    assert (await start_flow(AsyncSession(), FlowStore(memory), intent="login", client=CLIENT))[0] is Outcome.MISCONFIGURED
    set_settings(SETTINGS)
    memory.down = True
    assert (await start_flow(AsyncSession(), FlowStore(memory), intent="login", client=CLIENT))[0] is Outcome.UNAVAILABLE
    assert (await _complete(memory, "s" * 43, "f" * 43)).outcome is Outcome.UNAVAILABLE


async def test_a_ticket_survives_a_few_wrong_passwords_then_burns() -> None:
    memory = MemoryStore()
    store = FlowStore(memory)
    account = PendingAccount(provider="feishu", issuer=APP_ID, subject="ou_unit", union_id=None, tenant_key=None, display_name=None, avatar_url=None)
    ticket = await store.issue_ticket(account)
    assert ticket not in json.dumps(memory.values)
    for _ in range(TICKET_MAX_PASSWORD_ATTEMPTS - 1):
        assert await store.record_failed_password(ticket) is True
        assert await store.peek_ticket(ticket) == account
    assert await store.record_failed_password(ticket) is False
    assert await store.peek_ticket(ticket) is None and memory.values == {}

    again = await store.issue_ticket(account)
    assert await store.take_ticket(again) == account
    assert await store.take_ticket(again) is None


@pytest.mark.parametrize("change", [{"subject": 5}, {"display_name": ["x"]}, {"scopes": []}], ids=["wrong-type", "name-not-a-string", "unknown-field"])
async def test_a_ticket_record_that_does_not_decode_reads_as_no_ticket(change: dict[str, Any]) -> None:
    memory = MemoryStore()
    store = FlowStore(memory)
    account = PendingAccount(provider="feishu", issuer=APP_ID, subject="ou_unit", union_id=None, tenant_key=None, display_name="测试用户", avatar_url="https://example.com/a.png")
    ticket = await store.issue_ticket(account)
    assert await store.peek_ticket(ticket) == account
    (key,) = memory.values
    memory.values[key] = json.dumps(json.loads(memory.values[key]) | change)
    assert await store.peek_ticket(ticket) is None
    assert await store.take_ticket(ticket) is None and memory.values == {}


# ------------------------------------------------- enterprise connection (EIM-ADR-29 point 5)


class FakeEnterprise:
    """An enterprise connection that answers from a script and records what it was asked."""

    def __init__(self, *answers: EnterpriseSignIn) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[FeishuSignInProof, str | None]] = []

    async def sign_in(self, proof: FeishuSignInProof, *, authenticated_user_id: str | None = None) -> EnterpriseSignIn:
        self.calls.append((proof, authenticated_user_id))
        return self.answers.pop(0)


@pytest.fixture
def entered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Accounts the service took into their workspace, and whether it signed them in."""

    calls: list[tuple[str, bool]] = []

    async def enter(db: AsyncSession, user_id: str, *, sign_in: bool) -> User | None:
        calls.append((user_id, sign_in))
        return None if user_id == "disabled-user" else User(id=user_id, nickname="Org Person")

    monkeypatch.setattr(service, "_enter_workspace", enter)
    return calls


async def test_an_enterprise_connection_decides_before_the_basic_tier(flow_env: Any, entered: list[tuple[str, bool]]) -> None:
    memory, recorder, set_settings = flow_env
    # Neither the allowed organisations nor the registration mode apply to a routed organisation.
    set_settings(replace(SETTINGS, allowed_tenant_keys=("tk_other",), registration=RegistrationMode.CLOSED))
    enterprise = FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.SIGNED_IN, user_id="org-user", account_created=True))
    state, secret = await _start(memory)

    result = await _complete(memory, state, secret, enterprise=enterprise)

    assert (result.outcome, result.account_created) == (Outcome.SIGNED_IN, True)
    assert result.user is not None and result.user.id == "org-user"
    assert entered == [("org-user", True)] and recorder.accounts == []
    ((proof, authenticated),) = enterprise.calls
    assert (proof.provider, proof.app_id, proof.open_id, proof.tenant_key, proof.union_id, proof.display_name) == ("feishu", APP_ID, "ou_unit", "tk_unit", "on_unit", "Unit Person")
    assert authenticated is None


async def test_an_unrouted_organisation_keeps_the_basic_tier(flow_env: Any, entered: list[tuple[str, bool]]) -> None:
    memory, recorder, set_settings = flow_env
    state, secret = await _start(memory)
    assert (await _complete(memory, state, secret, enterprise=FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.NOT_ROUTED)))).outcome is Outcome.ACCOUNT_NOT_FOUND
    assert [intent for intent, _, _ in recorder.accounts] == ["login"]

    set_settings(replace(SETTINGS, allowed_tenant_keys=("tk_other",)))
    state, secret = await _start(memory)
    assert (await _complete(memory, state, secret, enterprise=FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.NOT_ROUTED)))).outcome is Outcome.TENANT_NOT_ALLOWED
    assert len(recorder.accounts) == 1 and entered == []


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (EnterpriseStatus.NOT_PROVISIONED, Outcome.NOT_PROVISIONED),
        (EnterpriseStatus.NOT_A_MEMBER, Outcome.NOT_A_MEMBER),
        (EnterpriseStatus.DIRECTORY_INACTIVE, Outcome.DIRECTORY_INACTIVE),
        (EnterpriseStatus.NOT_IN_APP_SCOPE, Outcome.NOT_IN_APP_SCOPE),
        (EnterpriseStatus.ACCOUNT_DISABLED, Outcome.ACCOUNT_DISABLED),
        (EnterpriseStatus.IDENTITY_CONFLICT, Outcome.IDENTITY_CONFLICT),
        (EnterpriseStatus.UNAVAILABLE, Outcome.UNAVAILABLE),
        (EnterpriseStatus.CONNECTION_UNAVAILABLE, Outcome.ENTERPRISE_UNAVAILABLE),
    ],
)
async def test_enterprise_refusals_become_outcomes_without_a_session(flow_env: Any, entered: list[tuple[str, bool]], status: EnterpriseStatus, outcome: Outcome) -> None:
    memory, recorder, _ = flow_env
    state, secret = await _start(memory)

    result = await _complete(memory, state, secret, enterprise=FakeEnterprise(EnterpriseSignIn(status)))

    assert (result.outcome, result.user, result.ticket) == (outcome, None, None)
    # The page names the person so an admin knows whom to set up.
    assert result.payload() == {"outcome": outcome.value, "profile": {"name": "Unit Person", "avatar_url": "https://cdn.test/a.png", "tenant_key": "tk_unit"}}
    assert entered == [] and recorder.accounts == [] and memory.values == {}


async def test_link_required_hands_out_a_ticket_for_a_password_link_only(flow_env: Any, entered: list[tuple[str, bool]]) -> None:
    memory, _, _ = flow_env
    state, secret = await _start(memory)

    result = await _complete(memory, state, secret, enterprise=FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.LINK_REQUIRED)))

    assert (result.outcome, result.registration) == (Outcome.LINK_REQUIRED, RegistrationMode.CLOSED)
    assert result.ticket is not None
    account = await FlowStore(memory).peek_ticket(result.ticket)
    assert account is not None and account.subject == "ou_unit"
    assert entered == []


async def test_a_link_flow_links_the_signed_in_user_through_the_connection(flow_env: Any, entered: list[tuple[str, bool]]) -> None:
    memory, recorder, _ = flow_env
    enterprise = FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.SIGNED_IN, user_id="user-1"), EnterpriseSignIn(EnterpriseStatus.IDENTITY_CONFLICT))

    state, secret = await _start(memory, intent="link", user_id="user-1")
    linked = await _complete(memory, state, secret, intent="link", current_user_id="user-1", enterprise=enterprise)
    state, secret = await _start(memory, intent="link", user_id="user-1")
    in_use = await _complete(memory, state, secret, intent="link", current_user_id="user-1", enterprise=enterprise)

    # Linking keeps the current session: no new one, no sign-in recorded.
    assert (linked.outcome, linked.user) == (Outcome.LINKED, None)
    assert entered == [("user-1", False)]
    assert in_use.outcome is Outcome.IDENTITY_IN_USE
    assert [authenticated for _, authenticated in enterprise.calls] == ["user-1", "user-1"]
    assert recorder.accounts == []


async def test_an_account_disabled_after_the_connection_answered_gets_no_session(flow_env: Any, entered: list[tuple[str, bool]]) -> None:
    memory, _, _ = flow_env
    state, secret = await _start(memory)

    result = await _complete(memory, state, secret, enterprise=FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.SIGNED_IN, user_id="disabled-user")))

    assert (result.outcome, result.user) == (Outcome.ACCOUNT_DISABLED, None)


async def test_registering_with_a_ticket_asks_the_connection_first(flow_env: Any, entered: list[tuple[str, bool]]) -> None:
    memory, _, set_settings = flow_env
    set_settings(replace(SETTINGS, registration=RegistrationMode.CLOSED))
    store = FlowStore(memory)
    account = PendingAccount(provider="feishu", issuer=APP_ID, subject="ou_unit", union_id=None, tenant_key="tk_unit", display_name="Unit Person", avatar_url=None)

    ticket = await store.issue_ticket(account)
    kept = await register_with_ticket(AsyncSession(), store, ticket, enterprise=FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.LINK_REQUIRED)))
    # The same ticket still links an existing account with its password.
    assert (kept.outcome, kept.ticket) == (Outcome.LINK_REQUIRED, ticket)
    assert await store.peek_ticket(ticket) == account

    created = await register_with_ticket(AsyncSession(), store, ticket, enterprise=FakeEnterprise(EnterpriseSignIn(EnterpriseStatus.SIGNED_IN, user_id="org-user", account_created=True)))
    assert (created.outcome, created.account_created) == (Outcome.SIGNED_IN, True)
    assert await store.peek_ticket(ticket) is None
    assert entered == [("org-user", True)]
