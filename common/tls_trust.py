"""Operator-supplied CA bundles for outbound TLS, without touching global trust.

Deployments behind a TLS-inspecting proxy, or calling a private CA, point one
integration at a PEM bundle. The bundle is read once through a validated file
descriptor: an absolute, non-symlink, regular file of at most 1 MiB that, on
POSIX, only root or the process owner can write. Error messages name the
configuration key but never the path or the file content.

Callers choose how to trust it: ``isolated_context`` trusts the bundle alone,
``extended_default_context`` adds it to httpx's bundled roots (certifi).
Neither reads or changes ``SSL_CERT_FILE``, ``SSL_CERT_DIR`` or the system store.
"""

from __future__ import annotations

import os
import ssl
import stat
from pathlib import Path

import httpx

from common.app_config import AppConfigError

MAX_CA_BUNDLE_BYTES = 1_048_576


def _effective_user_id() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise AppConfigError("TLS CA bundle ownership cannot be verified")
    return int(getter())


def _trusted_ca_bundle_owner(file_owner_id: int) -> bool:
    return file_owner_id in {0, _effective_user_id()}


def read_ca_bundle(ca_bundle_file: str, *, label: str) -> str:
    """Return the PEM text of the bundle; ``label`` names the config key in errors."""

    path = Path(ca_bundle_file)
    if not ca_bundle_file or not path.is_absolute() or path.is_symlink():
        raise AppConfigError(f"{label} TLS CA bundle is invalid")
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise AppConfigError(f"{label} TLS CA bundle is unavailable") from None
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0 or metadata.st_size > MAX_CA_BUNDLE_BYTES:
            raise AppConfigError(f"{label} TLS CA bundle is invalid")
        if os.name != "nt":
            mode = stat.S_IMODE(metadata.st_mode)
            try:
                trusted_owner = _trusted_ca_bundle_owner(metadata.st_uid)
            except AppConfigError:
                raise AppConfigError(f"{label} TLS CA bundle ownership cannot be verified") from None
            if mode & 0o022 or not trusted_owner:
                raise AppConfigError(f"{label} TLS CA bundle permissions or ownership permit an untrusted principal")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(MAX_CA_BUNDLE_BYTES + 1)
        if len(raw) > MAX_CA_BUNDLE_BYTES:
            raise AppConfigError(f"{label} TLS CA bundle is invalid")
    except OSError:
        raise AppConfigError(f"{label} TLS CA bundle is unavailable") from None
    finally:
        os.close(descriptor)
    try:
        return raw.decode("ascii")
    except UnicodeError:
        raise AppConfigError(f"{label} TLS CA bundle is invalid") from None


def isolated_context(ca_bundle_file: str, *, label: str) -> ssl.SSLContext:
    """Trust only the bundle's certificates (hostname checks on, TLS 1.2+)."""

    pem = read_ca_bundle(ca_bundle_file, label=label)
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = True
        context.load_verify_locations(cadata=pem)
    except (ValueError, ssl.SSLError):
        raise AppConfigError(f"{label} TLS CA bundle is invalid") from None
    return context


def extended_default_context(ca_bundle_file: str, *, label: str) -> ssl.SSLContext:
    """Trust httpx's bundled roots (certifi) plus the bundle's certificates."""

    pem = read_ca_bundle(ca_bundle_file, label=label)
    # What httpx builds for ``verify=True``, minus the SSL_CERT_* environment.
    context = httpx.create_ssl_context(trust_env=False)
    try:
        context.load_verify_locations(cadata=pem)
    except (ValueError, ssl.SSLError):
        raise AppConfigError(f"{label} TLS CA bundle is invalid") from None
    return context
