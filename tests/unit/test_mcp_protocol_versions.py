from pathlib import Path

import pytest
from mcp_types.version import (
    HANDSHAKE_PROTOCOL_VERSIONS,
    MODERN_PROTOCOL_VERSIONS,
)

from mcp.client import Client
from scripts.check_mcp_compat import (
    EXPECTED_HANDSHAKE_PROTOCOL_VERSIONS,
    EXPECTED_MODERN_PROTOCOL_VERSIONS,
    checked_runtime,
)


@pytest.mark.parametrize(("name", "pair"), [("mcp", "mcp-types"), ("fastmcp", "fastmcp-slim")])
def test_check_runtime_rejects_stale_install_and_diverging_builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, pair: str) -> None:
    versions = {"fastmcp": "4.9.0", "fastmcp-slim": "4.9.0", "mcp": "2.9.0", "mcp-types": "2.9.0"}
    monkeypatch.setattr("scripts.check_mcp_compat.metadata.version", versions.__getitem__)
    lock = tmp_path / "uv.lock"

    def resolve() -> None:
        lock.write_text("".join(f'[[package]]\nname = "{k}"\nversion = "{v}"\n' for k, v in versions.items()), encoding="utf-8")

    resolve()
    assert checked_runtime(lock) == versions
    versions[pair] = "1.0.0"
    with pytest.raises(RuntimeError, match=rf"{pair} .* does not match"):
        checked_runtime(lock)
    resolve()
    with pytest.raises(RuntimeError, match=f"mismatched {name} and {pair}"):
        checked_runtime(lock)


def test_compatibility_matrix_reviews_every_sdk_protocol_revision() -> None:
    assert HANDSHAKE_PROTOCOL_VERSIONS == EXPECTED_HANDSHAKE_PROTOCOL_VERSIONS
    assert MODERN_PROTOCOL_VERSIONS == EXPECTED_MODERN_PROTOCOL_VERSIONS


@pytest.mark.parametrize("version", EXPECTED_HANDSHAKE_PROTOCOL_VERSIONS)
def test_sdk_requires_legacy_mode_instead_of_pinning_handshake_revision(
    version: str,
) -> None:
    with pytest.raises(ValueError, match="use mode='legacy'"):
        Client("http://127.0.0.1:1/mcp", mode=version)


@pytest.mark.parametrize("version", EXPECTED_MODERN_PROTOCOL_VERSIONS)
def test_sdk_accepts_exact_modern_revision_pin(version: str) -> None:
    assert Client("http://127.0.0.1:1/mcp", mode=version).mode == version


def test_sdk_rejects_unknown_protocol_revision_pin() -> None:
    with pytest.raises(ValueError, match="mode must be"):
        Client("http://127.0.0.1:1/mcp", mode="2099-01-01")
