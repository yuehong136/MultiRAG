"""Langfuse credential operations for the canonical RESTful routes."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any, TypedDict
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.services.langfuse_service import TenantLangfuseService
from api.utils.web_utils import validate_outbound_url
from common.app_config import get_app_config
from common.ssrf_guard import assert_host_is_safe


class LangfuseKeys(TypedDict):
    tenant_id: str
    secret_key: str
    public_key: str
    host: str


class LangfuseCredentialError(ValueError):
    """Raised when Langfuse credentials are missing, unsafe, or invalid."""


class LangfuseNotConfigured(LangfuseCredentialError):
    """No credentials have been set for this tenant."""


class LangfuseRemoteError(RuntimeError):
    """Raised when Langfuse returns a typed API error during validation."""


def _credential_payload(tenant_id: str, secret_key: str, public_key: str, host: str) -> LangfuseKeys:
    if not all(value.strip() for value in (secret_key, public_key, host)):
        raise LangfuseCredentialError("Missing required fields")
    if len(secret_key) > 2048 or len(public_key) > 2048 or ":" in public_key:
        raise LangfuseCredentialError("Invalid Langfuse keys")
    return {
        "tenant_id": tenant_id,
        "secret_key": secret_key,
        "public_key": public_key,
        "host": host,
    }


def _validate_host(host: str) -> tuple[httpx.URL, dict[str, str], dict[str, str]]:
    try:
        parsed = urlsplit(host)
        allowed_hosts = get_app_config().observability.langfuse_allowed_hosts
        if len(host) > 128 or host != host.strip() or parsed.username is not None or parsed.query or parsed.fragment or "\\" in host:
            raise ValueError
        if parsed.scheme != "https" and not allowed_hosts:
            raise ValueError
        target = httpx.URL(host.rstrip("/") + "/api/public/projects")
        if not parsed.hostname or target.host != parsed.hostname:
            raise ValueError
        headers = {"Host": target.netloc.decode("ascii"), "Accept-Encoding": "identity"}
        if allowed_hosts:
            # Explicitly configured self-hosted services may use private DNS.
            validate_outbound_url(host, allowed_hosts)
            return target, headers, {}
        # Connect to exactly the checked IP, retaining the hostname for TLS.
        hostname = target.raw_host.decode("ascii")
        address = assert_host_is_safe(hostname)
        return target.copy_with(host=address), headers, {"sni_hostname": hostname}
    except (ValueError, httpx.InvalidURL) as exc:
        raise LangfuseCredentialError("Invalid Langfuse host") from exc


def _load_credentials_info(credentials: LangfuseKeys) -> dict[str, str]:
    host, public, secret = credentials["host"], credentials["public_key"], credentials["secret_key"]
    basic = base64.b64encode(f"{public}:{secret}".encode()).decode("ascii")
    if not public or not secret or any(key in host for key in (secret, public, basic)):
        raise LangfuseCredentialError("Invalid Langfuse keys loaded")

    target, headers, extensions = _validate_host(host)

    # The tracing SDK caches clients by public key. Verify each submitted
    # key pair directly so a rotation cannot re-use a previous secret.
    try:
        with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
            with client.stream("GET", target, headers=headers, extensions=extensions, auth=(public, secret)) as response:
                if response.status_code in (401, 403):
                    raise LangfuseCredentialError("Invalid Langfuse keys loaded")
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity") != "identity":
                    raise LangfuseRemoteError("Invalid Langfuse project response")
                body = bytearray()
                for part in response.iter_bytes(chunk_size=65536):
                    body.extend(part)
                    if len(body) > 1 << 20:
                        raise LangfuseRemoteError("Invalid Langfuse project response")
        project = json.loads(body)["data"][0]
        project_id, name = project["id"], project["name"]
        if not all(isinstance(value, str) and value.strip() and not any(key in value for key in (secret, public, basic)) for value in (project_id, name)):
            raise LangfuseRemoteError("Invalid Langfuse project response")
    except LangfuseCredentialError:
        raise
    except Exception as exc:
        raise LangfuseRemoteError("Unable to verify Langfuse project") from exc
    return {"tenant_id": credentials["tenant_id"], "host": host, "project_id": project_id, "project_name": name}


def _save_credentials(db: Session, credentials: LangfuseKeys) -> None:
    tenant_id = credentials["tenant_id"]
    entry = TenantLangfuseService.filter_by_tenant(db, tenant_id=tenant_id)
    if entry:
        TenantLangfuseService.update_by_tenant(db, tenant_id=tenant_id, langfuse_keys=credentials)
    else:
        TenantLangfuseService.save(db, **credentials)


def _find_credentials(db: Session, tenant_id: str) -> LangfuseKeys:
    entry = TenantLangfuseService.filter_by_tenant_with_info(db, tenant_id=tenant_id)
    if not entry:
        raise LangfuseNotConfigured("Have not record any Langfuse keys.")
    return entry


def _delete_credentials(db: Session, tenant_id: str) -> None:
    if not TenantLangfuseService.delete_by_tenant_id(db, tenant_id):
        raise LangfuseNotConfigured("Have not record any Langfuse keys.")


async def set_credentials(
    db: AsyncSession,
    tenant_id: str,
    secret_key: str,
    public_key: str,
    host: str,
) -> dict[str, str]:
    credentials = _credential_payload(tenant_id, secret_key, public_key, host)
    await asyncio.to_thread(_load_credentials_info, credentials)
    await db.run_sync(lambda session: _save_credentials(session, credentials))  # TODO(async-phase4)
    return {"tenant_id": tenant_id, "host": host}


async def get_credentials(db: AsyncSession, tenant_id: str) -> dict[str, Any]:
    credentials = await db.run_sync(lambda session: _find_credentials(session, tenant_id))  # TODO(async-phase4)
    return await asyncio.to_thread(_load_credentials_info, credentials)


async def delete_credentials(db: AsyncSession, tenant_id: str) -> bool:
    await db.run_sync(lambda session: _delete_credentials(session, tenant_id))  # TODO(async-phase4)
    return True
