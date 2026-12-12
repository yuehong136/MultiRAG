"""Supervisor-owned Node gateway. The HTTP API never launches a transport."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path

LOGGER = logging.getLogger(__name__)


def gateway_credentials(tenant_id: str, channel_id: str, binding_id: str, generation: int) -> dict[str, str]:
    """Issue a worker only the capability for its current generation."""
    key = os.environ.get("WHATSAPP_GATEWAY_TOKEN", "")
    if len(key) < 32 or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("WHATSAPP_GATEWAY_NOT_CONFIGURED")
    scope = json.dumps(["whatsapp", tenant_id, channel_id, binding_id, generation], separators=(",", ":"))
    session_key = hashlib.sha256(scope.encode()).hexdigest()
    return {"session_key": session_key, "gateway_token": hmac.new(key.encode(), session_key.encode(), "sha256").hexdigest()}


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


def _gateway_dir() -> Path:
    return Path(__file__).resolve().parent / "gateway-node"


def _default_gateway_command() -> list[str]:
    raw = os.getenv("WHATSAPP_GATEWAY_COMMAND", "").strip()
    if raw:
        return shlex.split(raw)
    node = shutil.which("node")
    return [node, "index.js"] if node else []


@dataclass(frozen=True, slots=True)
class WhatsAppGatewayConfig:
    command: list[str]
    cwd: str
    enabled: bool


class WhatsAppGatewayRuntime:
    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    def _config(self) -> WhatsAppGatewayConfig:
        return WhatsAppGatewayConfig(
            command=_default_gateway_command(),
            cwd=os.getenv("WHATSAPP_GATEWAY_WORKDIR", "").strip() or str(_gateway_dir()),
            enabled=_env_flag("WHATSAPP_GATEWAY_ENABLED", True),
        )

    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def sync(self, enabled: bool) -> None:
        async with self._lock:
            if not enabled:
                await self._stop_locked()
                return
            cfg = self._config()
            if not cfg.enabled:
                await self._stop_locked()
            elif not self.is_running():
                await self._ensure_dependencies(cfg)
                await self._start_locked(cfg)

    async def _ensure_dependencies(self, cfg: WhatsAppGatewayConfig) -> None:
        # Deployment provisions the reviewed lock. Never run npm lifecycle
        # scripts or mutate the installed application during reconciliation.
        if not cfg.command or (not os.getenv("WHATSAPP_GATEWAY_COMMAND") and not (Path(cfg.cwd) / "node_modules").is_dir()):
            raise RuntimeError("WHATSAPP_GATEWAY_DEPENDENCIES_MISSING")

    async def _start_locked(self, cfg: WhatsAppGatewayConfig) -> None:
        # Do not forward the control token, database credentials or API keyring.
        allowed = {"PATH", "HOME", "USERPROFILE", "SystemRoot", "TMPDIR", "TEMP", "WHATSAPP_GATEWAY_DATA_DIR", "WHATSAPP_GATEWAY_HOST", "WHATSAPP_GATEWAY_PORT", "WHATSAPP_GATEWAY_TOKEN"}
        env = {key: value for key, value in os.environ.items() if key in allowed}
        if not env.get("WHATSAPP_GATEWAY_TOKEN"):
            raise RuntimeError("WHATSAPP_GATEWAY_NOT_CONFIGURED")
        self._process = await asyncio.create_subprocess_exec(*cfg.command, cwd=cfg.cwd, env=env)
        LOGGER.info("channel_supervisor_event=whatsapp_gateway_started pid=%d", self._process.pid)

    async def _stop_locked(self) -> None:
        proc = self._process
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=10)
            except ProcessLookupError:
                await proc.wait()
            except TimeoutError:
                proc.kill()
                await proc.wait()
        self._process = None
        LOGGER.info("channel_supervisor_event=whatsapp_gateway_stopped exit=%s", proc.returncode)


_gateway_runtime = WhatsAppGatewayRuntime()


async def sync_whatsapp_gateway(enabled: bool) -> None:
    await _gateway_runtime.sync(enabled)
