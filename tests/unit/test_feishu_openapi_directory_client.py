"""Wire contract of the EIM-I4 directory client over plain HTTPS (EIM-ADR-30)."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from api.identity.providers.contracts import (
    FeishuClientFailure,
    FeishuDirectoryClientError,
    FeishuDomain,
    FeishuProviderCredential,
)
from api.identity.providers.feishu_openapi import FeishuOpenApiDirectoryClient

_TOKEN = "tenant-token-test"


def _credential(*, domain: FeishuDomain = FeishuDomain.FEISHU) -> FeishuProviderCredential:
    return FeishuProviderCredential(
        provider_account_id="provider-account-test",
        app_id="cli_test",
        app_secret="app-secret-test",
        credential_generation=3,
        domain=domain,
    )


def _user_payload() -> dict[str, Any]:
    return {
        "code": 0,
        "msg": "success",
        "data": {
            "user": {
                "open_id": "ou_test",
                "union_id": "on_test",
                "user_id": "user_test",
                "employee_no": "",
                "name": "",
                "status": {
                    "is_frozen": False,
                    "is_resigned": False,
                    "is_activated": True,
                    "is_exited": False,
                    "is_unjoin": False,
                },
            }
        },
    }


def _answering(payload: object, *, status_code: int = 200) -> FeishuOpenApiDirectoryClient:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status_code, json=payload)

    return FeishuOpenApiDirectoryClient(transport=httpx.MockTransport(handler))


def _raw(content: bytes, *, status_code: int) -> FeishuOpenApiDirectoryClient:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status_code, content=content, headers={"Content-Type": "text/html"})

    return FeishuOpenApiDirectoryClient(transport=httpx.MockTransport(handler))


async def _get_user(client: FeishuOpenApiDirectoryClient, identifier: str = "ou_test") -> object:
    return await client.get_user(
        _credential(),
        tenant_access_token=_TOKEN,
        identifier_type="open_id",
        identifier_value=identifier,
    )


def test_importing_the_identity_providers_loads_no_sdk_and_installs_no_loop() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import asyncio
import sys
asyncio.set_event_loop(None)
import httpx
import api.identity.providers
from api.identity.providers.contracts import FeishuDomain, FeishuProviderCredential
from api.identity.providers.feishu_openapi import FeishuOpenApiDirectoryClient

def handler(request):
    return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 60})

client = FeishuOpenApiDirectoryClient(transport=httpx.MockTransport(handler))
credential = FeishuProviderCredential(
    provider_account_id="a", app_id="cli_test", app_secret="s", credential_generation=1, domain=FeishuDomain.FEISHU
)
assert asyncio.run(client.fetch_tenant_token(credential)).expires_in_seconds == 60
assert not any(name == 'lark_oapi' or name.startswith('lark_oapi.') for name in sys.modules)
try:
    loop = asyncio.get_event_loop()
except RuntimeError:
    loop = None
assert loop is None
print('clean')
""",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "clean"


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_client_rejects_non_finite_or_non_positive_timeout(timeout: float) -> None:
    with pytest.raises(ValueError, match="provider timeout must be positive"):
        FeishuOpenApiDirectoryClient(timeout_seconds=timeout)


async def test_token_tenant_and_contact_calls_follow_the_open_platform_wire() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(200, json={"code": 0, "msg": "success", "tenant_access_token": _TOKEN, "expire": 7200})
        if request.url.path == "/open-apis/tenant/v2/tenant/query":
            return httpx.Response(200, json={"code": 0, "msg": "success", "data": {"tenant": {"tenant_key": "tenant-key-test"}}})
        return httpx.Response(200, json=_user_payload())

    client = FeishuOpenApiDirectoryClient(timeout_seconds=2.0, transport=httpx.MockTransport(handler))
    credential = _credential()

    token = await client.fetch_tenant_token(credential)
    tenant = await client.get_tenant(credential, tenant_access_token=_TOKEN)
    user = await client.get_user(
        credential,
        tenant_access_token=_TOKEN,
        identifier_type="open_id",
        identifier_value="ou_a/b c",
    )

    assert (token.http_status, token.code, token.tenant_access_token, token.expires_in_seconds) == (200, 0, _TOKEN, 7200)
    assert (tenant.http_status, tenant.code, tenant.tenant_key) == (200, 0, "tenant-key-test")
    assert user.user is not None
    assert (user.user.user_id, user.user.open_id, user.user.union_id) == ("user_test", "ou_test", "on_test")
    assert (user.user.employee_no, user.user.display_name) == (None, None)
    assert (user.user.is_activated, user.user.is_frozen, user.user.is_resigned, user.user.is_exited, user.user.is_unjoin) == (True, False, False, False, False)

    assert [(request.method, request.url.scheme, request.url.host) for request in seen] == [
        ("POST", "https", "open.feishu.cn"),
        ("GET", "https", "open.feishu.cn"),
        ("GET", "https", "open.feishu.cn"),
    ]
    assert [request.url.raw_path for request in seen] == [
        b"/open-apis/auth/v3/tenant_access_token/internal",
        b"/open-apis/tenant/v2/tenant/query",
        b"/open-apis/contact/v3/users/ou_a%2Fb%20c?user_id_type=open_id",
    ]
    assert json.loads(seen[0].content) == {"app_id": "cli_test", "app_secret": "app-secret-test"}
    assert "Authorization" not in seen[0].headers
    assert [request.headers.get("Authorization") for request in seen[1:]] == [f"Bearer {_TOKEN}"] * 2
    assert {request.headers["User-Agent"] for request in seen} == {"multirag-eim-i4"}
    assert seen[1].content == b""
    assert seen[2].content == b""
    assert seen[0].extensions["timeout"] == {"connect": 2.0, "read": 2.0, "write": 2.0, "pool": 2.0}


async def test_display_name_and_employee_number_pass_through_when_present() -> None:
    payload = _user_payload()
    payload["data"]["user"].update({"employee_no": "EMP-1", "name": "Display Test"})

    response = await _answering(payload).get_user(
        _credential(),
        tenant_access_token=_TOKEN,
        identifier_type="open_id",
        identifier_value="ou_test",
    )

    assert response.user is not None
    assert (response.user.employee_no, response.user.display_name) == ("EMP-1", "Display Test")


async def test_auth_v3_rejects_the_nested_data_shape() -> None:
    client = _answering({"code": 0, "msg": "success", "data": {"tenant_access_token": "nested-token-must-not-pass", "expire": 7200}})

    with pytest.raises(FeishuDirectoryClientError) as caught:
        await client.fetch_tenant_token(_credential())

    assert caught.value.failure is FeishuClientFailure.RESPONSE_INVALID
    assert "nested-token-must-not-pass" not in str(caught.value)


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "msg": "success", "expire": 7200},
        {"code": 0, "msg": "success", "tenant_access_token": None, "expire": 7200},
        {"code": 0, "msg": "success", "tenant_access_token": 7, "expire": 7200},
        {"code": 0, "msg": "success", "tenant_access_token": "", "expire": 7200},
        {"code": 0, "msg": "success", "tenant_access_token": "x" * 16_385, "expire": 7200},
        {"code": 0, "msg": "success", "tenant_access_token": "sensitive-token"},
        {"code": 0, "msg": "success", "tenant_access_token": "sensitive-token", "expire": True},
        {"code": 0, "msg": "success", "tenant_access_token": "sensitive-token", "expire": "7200"},
        {"code": 0, "msg": "success", "tenant_access_token": "sensitive-token", "expire": 0},
        {"code": 0, "msg": "success", "tenant_access_token": "sensitive-token", "expire": 86_401},
    ],
)
async def test_auth_v3_rejects_malformed_top_level_success_shape(payload: dict[str, Any]) -> None:
    with pytest.raises(FeishuDirectoryClientError) as caught:
        await _answering(payload).fetch_tenant_token(_credential())

    assert caught.value.failure is FeishuClientFailure.RESPONSE_INVALID
    assert "sensitive-token" not in str(caught.value)


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "msg": "success", "data": {"tenant": {}}},
        {"code": 0, "msg": "success", "data": {"tenant": {"tenant_key": ""}}},
        {"code": 0, "msg": "success", "data": {"tenant": {"tenant_key": 7}}},
        {"code": 0, "msg": "success", "data": {"tenant": "tenant-key-test"}},
        {"code": 0, "msg": "success", "data": None},
        {"code": 0, "msg": "success"},
    ],
)
async def test_tenant_query_requires_a_tenant_key(payload: dict[str, Any]) -> None:
    with pytest.raises(FeishuDirectoryClientError) as caught:
        await _answering(payload).get_tenant(_credential(), tenant_access_token=_TOKEN)

    assert caught.value.failure is FeishuClientFailure.RESPONSE_INVALID


@pytest.mark.parametrize(
    "mutation",
    [
        lambda payload: payload["data"]["user"].__setitem__("user_id", 7),
        lambda payload: payload["data"]["user"].pop("user_id"),
        lambda payload: payload["data"]["user"].__setitem__("open_id", 7),
        lambda payload: payload["data"]["user"].__setitem__("name", "x" * 513),
        lambda payload: payload["data"]["user"].__setitem__("status", "active"),
        lambda payload: payload["data"]["user"]["status"].__setitem__("is_frozen", 0),
        lambda payload: payload["data"]["user"]["status"].pop("is_unjoin"),
        lambda payload: payload["data"].__setitem__("user", None),
    ],
)
async def test_contact_response_rejects_non_string_or_incomplete_primitives(
    mutation: Callable[[dict[str, Any]], object],
) -> None:
    payload = _user_payload()
    mutation(payload)

    with pytest.raises(FeishuDirectoryClientError) as caught:
        await _get_user(_answering(payload))

    assert caught.value.failure is FeishuClientFailure.RESPONSE_INVALID
    assert "ou_test" not in str(caught.value)


async def test_non_success_http_with_zero_business_code_preserves_all_three_envelopes() -> None:
    client = _answering({"code": 0, "msg": "rate limited"}, status_code=429)

    token = await client.fetch_tenant_token(_credential())
    tenant = await client.get_tenant(_credential(), tenant_access_token=_TOKEN)
    user = await client.get_user(_credential(), tenant_access_token=_TOKEN, identifier_type="open_id", identifier_value="ou_test")

    assert (token.http_status, token.code, token.tenant_access_token) == (429, 0, None)
    assert (tenant.http_status, tenant.code, tenant.tenant_key) == (429, 0, None)
    assert (user.http_status, user.code, user.user) == (429, 0, None)


async def test_business_errors_come_back_as_envelopes_without_body_fields() -> None:
    client = _answering({"code": 99991663, "msg": "invalid token", "tenant_access_token": "leaked", "expire": 7200})

    token = await client.fetch_tenant_token(_credential())
    tenant = await client.get_tenant(_credential(), tenant_access_token=_TOKEN)

    assert (token.http_status, token.code, token.tenant_access_token, token.expires_in_seconds) == (200, 99991663, None, None)
    assert (tenant.http_status, tenant.code, tenant.tenant_key) == (200, 99991663, None)


@pytest.mark.parametrize(
    ("status_code", "failure"),
    [
        (502, FeishuClientFailure.TRANSPORT),
        (503, FeishuClientFailure.TRANSPORT),
        (200, FeishuClientFailure.RESPONSE_INVALID),
        (404, FeishuClientFailure.RESPONSE_INVALID),
    ],
)
async def test_a_body_that_is_not_json_is_an_outage_only_on_server_errors(status_code: int, failure: FeishuClientFailure) -> None:
    with pytest.raises(FeishuDirectoryClientError) as caught:
        await _raw(b"<html>bad gateway</html>", status_code=status_code).fetch_tenant_token(_credential())

    assert caught.value.failure is failure


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "ok",
        {"msg": "no code"},
        {"code": "0", "msg": "success"},
        {"code": False, "msg": "success"},
        {"code": 0.0, "msg": "success"},
    ],
)
async def test_the_envelope_needs_an_object_with_an_integer_code(payload: object) -> None:
    with pytest.raises(FeishuDirectoryClientError) as caught:
        await _answering(payload).get_tenant(_credential(), tenant_access_token=_TOKEN)

    assert caught.value.failure is FeishuClientFailure.RESPONSE_INVALID


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("connect failed"),
        httpx.ReadTimeout("read timed out"),
        httpx.RemoteProtocolError("server hung up"),
    ],
)
async def test_transport_errors_are_reported_without_the_request_url(error: httpx.HTTPError) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        error.request = request
        raise error

    client = FeishuOpenApiDirectoryClient(transport=httpx.MockTransport(handler))

    with pytest.raises(FeishuDirectoryClientError) as caught:
        await _get_user(client, "ou_private_test")

    assert caught.value.failure is FeishuClientFailure.TRANSPORT
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True
    assert "ou_private_test" not in str(caught.value)


async def test_lark_domain_goes_to_the_lark_host_without_exposing_the_secret() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, json={"code": 0, "tenant_access_token": _TOKEN, "expire": 7200})

    client = FeishuOpenApiDirectoryClient(transport=httpx.MockTransport(handler))
    credential = _credential(domain=FeishuDomain.LARK)

    await client.fetch_tenant_token(credential)

    assert hosts == ["open.larksuite.com"]
    assert "app-secret-test" not in repr(credential)
    assert "app-secret-test" not in repr(client)
