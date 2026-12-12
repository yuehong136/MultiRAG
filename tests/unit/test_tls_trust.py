"""Operator-supplied CA bundles (common.tls_trust).

The POSIX ownership and symlink checks are exercised through the MCP
delegation loader in ``test_mcp_delegation_runtime.py``; this file covers what
both trust modes share and how they differ.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from common import tls_trust
from common.app_config import AppConfigError

LABEL = "unit.fixture"


def _ca_pem(common_name: str) -> str:
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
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
    return certificate.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _subjects(certificates: list[Any]) -> set[str]:
    return {value for certificate in certificates for rdn in certificate["subject"] for key, value in rdn if key == "commonName"}


def test_extended_context_keeps_the_default_roots_and_adds_the_bundle(tmp_path: Path) -> None:
    bundle = tmp_path / "corporate.pem"
    bundle.write_text(_ca_pem("Unit Corporate CA"), encoding="ascii")

    context = tls_trust.extended_default_context(str(bundle), label=LABEL)
    certificates = context.get_ca_certs()

    assert "Unit Corporate CA" in _subjects(certificates)
    assert len(certificates) > 1
    assert context.check_hostname is True


def test_isolated_context_trusts_the_bundle_alone(tmp_path: Path) -> None:
    bundle = tmp_path / "private.pem"
    bundle.write_text(_ca_pem("Unit Private CA"), encoding="ascii")

    context = tls_trust.isolated_context(str(bundle), label=LABEL)

    assert _subjects(context.get_ca_certs()) == {"Unit Private CA"}
    assert context.check_hostname is True


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "unavailable"),
        (b"", "invalid"),
        (b"not a certificate", "invalid"),
        ("证书".encode(), "invalid"),
    ],
)
def test_unusable_bundles_fail_without_naming_the_path(tmp_path: Path, content: bytes | None, reason: str) -> None:
    bundle = tmp_path / "bundle.pem"
    if content is not None:
        bundle.write_bytes(content)

    for build in (tls_trust.extended_default_context, tls_trust.isolated_context):
        with pytest.raises(AppConfigError, match=f"^{LABEL} TLS CA bundle is {reason}$") as raised:
            build(str(bundle), label=LABEL)
        assert str(bundle) not in str(raised.value)
        assert raised.value.__cause__ is None


def test_relative_or_empty_paths_are_refused(tmp_path: Path) -> None:
    for path in ("", "relative.pem"):
        with pytest.raises(AppConfigError, match="is invalid"):
            tls_trust.read_ca_bundle(path, label=LABEL)
