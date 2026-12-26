"""Build the pilot from the configuration of the process. A missing part stops it here, and nothing has a default."""

from __future__ import annotations

import base64
from datetime import timedelta

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from starlette.types import ASGIApp, Receive, Scope, Send

from api.run_platform.commands import ROOT
from api.run_platform.tickets import KeyMaterial, Keyring
from api.run_platform.tools import Action, ToolPolicy, Tools
from common.app_config import AppConfigError, RunPlatformConfig, RunToolConfig, get_app_config


def generation_of(config: RunPlatformConfig) -> str:
    """The processes behind the API need only this, so they can finish their work after the API was switched off."""
    if not config.generation:
        raise AppConfigError("run_platform.generation is required")
    return config.generation


def _policy(declared: RunToolConfig) -> ToolPolicy:
    if (given := declared.action) is None:
        return ToolPolicy(declared.server_id, declared.tool, "read", "reusable", address=declared.address)
    action = Action(
        account=given.account,
        operation=given.operation,
        lookup=given.lookup,
        reference=given.reference,
        key=given.key,
        key_argument=given.key_argument,
        refusals=given.refusals,
        idempotent=timedelta(seconds=given.idempotent_seconds) if given.idempotent_seconds else None,
        approval=given.approval,
    )
    return ToolPolicy(declared.server_id, declared.tool, "side_effect", "single_use", action, declared.address)


def declared_tools(config: RunPlatformConfig) -> Tools:
    """There is no approval service yet, so every graph that uses an action is refused."""
    return Tools([_policy(declared) for declared in config.tools])


def _material(secret: bytes) -> KeyMaterial:
    """Two independent keys from one secret, so that an operator has only one of them to keep."""

    def derived(purpose: bytes) -> bytes:
        return HKDF(SHA256(), 32, salt=None, info=b"multirag/run-platform/" + purpose).derive(secret)

    return KeyMaterial(Fernet(base64.urlsafe_b64encode(derived(b"seal"))), derived(b"digest"))


def create_pilot() -> ASGIApp | None:
    """The API of the pilot, or None while it is disabled."""
    settings = get_app_config()
    config = settings.run_platform
    if not config.enabled:
        return None
    from api.db.db_models import async_session_factory
    from api.db.services.canvas_run_access import authenticate_web
    from api.run_platform.http import create_admission_app
    from api.run_platform.live import Live

    if async_session_factory is None:
        raise AppConfigError("run_platform needs the asynchronous PostgreSQL driver")
    ring = Keyring(generation_of(config), config.active_key_id, {name: _material(secret) for name, secret in config.secrets().items()}, canonical_version=2)
    live = Live(async_session_factory, settings.redis, ring.generation)
    return create_admission_app(ring, authenticate_web, declared_tools(config), config.agents, live)


class PilotMiddleware:
    """Answer the pilot's paths before the general CORS and cookie sessions, which would open them to other sites."""

    def __init__(self, app: ASGIApp, pilot: ASGIApp) -> None:
        self._app = app
        self._pilot = pilot

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        ours = scope["type"] == "http" and (scope["path"] == ROOT or scope["path"].startswith(ROOT + "/"))
        await (self._pilot if ours else self._app)(scope, receive, send)
