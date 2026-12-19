"""Feishu web sign-in and sign-in method management (EIM-ADR-29).

Every business answer is HTTP 200 with ``retcode`` 0 and ``data.outcome``;
the sign-in page renders the outcome. A web session, when one is issued,
travels in the ``Authorization`` header exactly as password login does.
"""

from __future__ import annotations

import logging
from base64 import b64decode
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps import create_session_token
from api.db.db_models import get_async_db
from api.identity.principal import AuthenticationSource, Principal
from api.identity_adapters.web_login import LazyEnterpriseWebLogin
from api.utils.api_utils import async_current_user, get_json_result
from api.utils.crypt import decrypt
from api.web_login.enterprise import EnterpriseLogin
from api.web_login.feishu_oauth import FeishuOAuthClient
from api.web_login.feishu_settings import load_feishu_settings
from api.web_login.flow_store import FlowStore
from api.web_login.service import (
    UnlinkRefused,
    WebLoginResult,
    client_address_key,
    complete_flow,
    link_with_password,
    list_identities,
    register_with_ticket,
    start_flow,
    unlink_identity,
)
from common import settings
from common.connection_utils import construct_response
from common.constants import RetCode

logger = logging.getLogger(__name__)

router = APIRouter()

_Token = Annotated[str, StringConstraints(min_length=16, max_length=256, pattern=r"^[A-Za-z0-9_-]+$")]


class FeishuStartRequest(BaseModel):
    """How the page will get its code; without a body, the authorize redirect."""

    model_config = ConfigDict(extra="forbid")

    # ``tt.requestAccess`` inside the Feishu client instead of the authorize page.
    in_client: StrictBool = False


class FeishuCompleteRequest(BaseModel):
    """What the callback page read from its URL, plus its flow secret."""

    model_config = ConfigDict(extra="forbid")

    state: _Token
    flow_secret: _Token
    code: Annotated[str, StringConstraints(min_length=1, max_length=512)] | None = None
    error: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class FeishuTicketRequest(BaseModel):
    """A ticket from an ``account_not_found``-style answer."""

    model_config = ConfigDict(extra="forbid")

    ticket: _Token


class FeishuLinkRequest(FeishuTicketRequest):
    """Prove ownership of an existing password account (RSA-encrypted password)."""

    email: Annotated[str, StringConstraints(min_length=3, max_length=255)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


def _client() -> FeishuOAuthClient:
    return FeishuOAuthClient()


_ENTERPRISE = LazyEnterpriseWebLogin()


def _enterprise() -> EnterpriseLogin:
    return _ENTERPRISE


def _store() -> FlowStore:
    return FlowStore()


def _answer(result: WebLoginResult, *, issue_session: bool = True) -> Response:
    if issue_session and result.user is not None:
        return construct_response(data=result.payload(), auth=create_session_token(result.user.id, marker=result.user.access_token))
    return get_json_result(data=result.payload())


def _require_web_session(user: Principal) -> Response | None:
    if user.authentication.source is not AuthenticationSource.WEB_SESSION:
        return get_json_result(data=False, retcode=RetCode.FORBIDDEN, retmsg="Sign-in methods can only be managed from a web session")
    return None


# Not under /auth/login/: user_api registers /auth/login/{channel} first and
# that pattern would swallow this path.
@router.get("/auth/login-options", summary="登录页可用的登录方式")
async def login_options(db: AsyncSession = Depends(get_async_db)) -> Response:
    """Tell the sign-in page which methods to render; no secrets, no auth."""

    feishu = await load_feishu_settings(db)
    await db.rollback()
    sso = [{"channel": channel, "display_name": config.get("display_name", channel.title()), "icon": config.get("icon", "sso")} for channel, config in settings.OAUTH_CONFIG.items()]
    return get_json_result(
        data={
            "password": {"enabled": not settings.DISABLE_PASSWORD_LOGIN, "registration": bool(settings.REGISTER_ENABLED)},
            "feishu": {"enabled": feishu.ready, "domain": feishu.domain.value, "registration": feishu.registration.value},
            "sso": sso,
        }
    )


@router.post("/auth/feishu/start", summary="发起飞书登录")
async def feishu_start(
    http: Request,
    request: FeishuStartRequest | None = None,
    db: AsyncSession = Depends(get_async_db),
    store: FlowStore = Depends(_store),
) -> Response:
    """Return the consent URL (or the in-client ``state``) and a flow secret the browser keeps."""

    # Behind a reverse proxy this is the forwarded client only when uvicorn
    # trusts the proxy (FORWARDED_ALLOW_IPS); see api/web_login/README.md.
    client = client_address_key(http.client.host if http.client is not None else None)
    blocked, data = await start_flow(db, store, intent="login", client=client, in_client=request is not None and request.in_client)
    await db.rollback()
    if blocked is not None:
        return get_json_result(data={"outcome": blocked.value})
    return get_json_result(data=data)


@router.post("/auth/feishu/complete", summary="完成飞书登录")
async def feishu_complete(
    request: FeishuCompleteRequest,
    db: AsyncSession = Depends(get_async_db),
    store: FlowStore = Depends(_store),
    client: FeishuOAuthClient = Depends(_client),
    enterprise: EnterpriseLogin = Depends(_enterprise),
) -> Response:
    if request.code is None and request.error is None:
        return get_json_result(data=False, retcode=RetCode.ARGUMENT_ERROR, retmsg="code or error is required")
    result = await complete_flow(db, store, client, intent="login", state=request.state, flow_secret=request.flow_secret, code=request.code, error=request.error, enterprise=enterprise)
    return _answer(result)


@router.post("/auth/feishu/register", summary="用飞书账号注册")
async def feishu_register(
    request: FeishuTicketRequest,
    db: AsyncSession = Depends(get_async_db),
    store: FlowStore = Depends(_store),
    enterprise: EnterpriseLogin = Depends(_enterprise),
) -> Response:
    """Open registration signs in at once; approval files a request."""

    return _answer(await register_with_ticket(db, store, request.ticket, enterprise=enterprise))


@router.post("/auth/feishu/link", summary="关联已有账号并登录")
async def feishu_link(
    request: FeishuLinkRequest,
    db: AsyncSession = Depends(get_async_db),
    store: FlowStore = Depends(_store),
    enterprise: EnterpriseLogin = Depends(_enterprise),
) -> Response:
    if settings.DISABLE_PASSWORD_LOGIN:
        return get_json_result(data=False, retcode=RetCode.FORBIDDEN, retmsg="Password login is disabled")
    try:
        password = b64decode(decrypt(request.password)).decode("utf-8")
    except Exception:
        return get_json_result(data=False, retcode=RetCode.ARGUMENT_ERROR, retmsg="Fail to decrypt password")
    return _answer(await link_with_password(db, store, request.ticket, email=request.email.strip(), password=password, enterprise=enterprise))


@router.get("/users/me/login-identities", summary="我的登录方式")
async def my_login_identities(
    user: Principal = Depends(async_current_user),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    if (refused := _require_web_session(user)) is not None:
        return refused
    data = await list_identities(db, user.id)
    await db.rollback()
    return get_json_result(data=data)


@router.post("/users/me/login-identities/feishu/start", summary="发起关联飞书账号")
async def my_feishu_link_start(
    request: FeishuStartRequest | None = None,
    user: Principal = Depends(async_current_user),
    db: AsyncSession = Depends(get_async_db),
    store: FlowStore = Depends(_store),
) -> Response:
    if (refused := _require_web_session(user)) is not None:
        return refused
    blocked, data = await start_flow(db, store, intent="link", client=f"user:{user.id}", user_id=user.id, in_client=request is not None and request.in_client)
    await db.rollback()
    if blocked is not None:
        return get_json_result(data={"outcome": blocked.value})
    return get_json_result(data=data)


@router.post("/users/me/login-identities/feishu/complete", summary="完成关联飞书账号")
async def my_feishu_link_complete(
    request: FeishuCompleteRequest,
    user: Principal = Depends(async_current_user),
    db: AsyncSession = Depends(get_async_db),
    store: FlowStore = Depends(_store),
    client: FeishuOAuthClient = Depends(_client),
    enterprise: EnterpriseLogin = Depends(_enterprise),
) -> Response:
    if (refused := _require_web_session(user)) is not None:
        return refused
    if request.code is None and request.error is None:
        return get_json_result(data=False, retcode=RetCode.ARGUMENT_ERROR, retmsg="code or error is required")
    result = await complete_flow(
        db,
        store,
        client,
        intent="link",
        state=request.state,
        flow_secret=request.flow_secret,
        code=request.code,
        error=request.error,
        current_user_id=user.id,
        enterprise=enterprise,
    )
    return _answer(result, issue_session=False)


@router.delete("/users/me/login-identities/{identity_id}", summary="解除登录方式")
async def my_login_identity_unlink(
    identity_id: Annotated[str, Path(min_length=1, max_length=32)],
    user: Principal = Depends(async_current_user),
    db: AsyncSession = Depends(get_async_db),
) -> Response:
    if (refused := _require_web_session(user)) is not None:
        return refused
    try:
        await unlink_identity(db, user.id, identity_id)
    except UnlinkRefused as exc:
        if exc.reason == "not_found":
            return get_json_result(data=False, retcode=RetCode.NOT_FOUND, retmsg="Sign-in method not found")
        retmsg = "Your organisation manages this sign-in method" if exc.reason == "managed_by_organisation" else "This is the account's last sign-in method"
        return get_json_result(data={"outcome": exc.reason}, retcode=RetCode.OPERATING_ERROR, retmsg=retmsg)
    return get_json_result(data={"outcome": "unlinked"})
