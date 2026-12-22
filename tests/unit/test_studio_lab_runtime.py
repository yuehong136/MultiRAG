"""Changing a reviewed Blender resolution does not require editing application code."""

from pathlib import Path

import pytest

from agent.sandbox.production import install_lab, policy


def test_resolution_is_unambiguous_and_runtime_tracks_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "requirements.lock"
    assert not policy.engine_version(lock)
    lock.write_text("bpy>=5.3.1\n")
    assert not policy.engine_version(lock)
    lock.write_text("bpy==5.3.1\nbpy==5.4.0\n")
    assert not policy.engine_version(lock)
    lock.write_text("other-bpy==1.2.3\nbpy==5.4.0\n")
    assert policy.engine_version(lock) == "5.4.0"
    assert policy.ENGINE

    monkeypatch.setattr(policy.sys, "platform", "linux")
    monkeypatch.setattr(policy.shutil, "which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setattr(policy, "ENGINE", policy.engine_version(lock))
    for file in ["runtime/bin/python", "runtime/pyvenv.cfg", *(install_lab.DISTRIBUTION + "/" + pkg + "/__init__.py" for pkg in ("blmcp", "blender_mcp_addon"))]:
        p = tmp_path / file
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    lab = tmp_path / "lab/bin/python"
    lab.parent.mkdir(parents=True)
    lab.symlink_to(tmp_path / "runtime/bin/python")
    packages = tmp_path / "runtime/lib/python3.13/site-packages"
    wrong = packages / "bpy-5.3.1.dist-info"
    wrong.mkdir(parents=True)
    (wrong / "METADATA").touch()
    assert not policy.compatible(tmp_path)
    wrong.rename(packages / "bpy-5.4.0.dist-info")
    assert policy.compatible(tmp_path)
    wrong.mkdir()
    assert not policy.compatible(tmp_path)


def test_installed_copy_uses_sdk2_stdio_and_keeps_bundled_documents(tmp_path: Path) -> None:
    entry = tmp_path / "__init__.py"
    code = """from mcp.server.fastmcp import FastMCP
_USE_HTTP_SUPPORT = True
def main():
    mcp = FastMCP("blender-mcp")
    transport = "stdio"
    if _USE_HTTP_SUPPORT and transport == "http":
        raise RuntimeError
    mcp.run(transport=transport)
"""
    entry.write_text(code)
    tools = tmp_path / "tools"
    tools.mkdir()
    method = tools / "example.py"
    method.write_text(
        "from mcp.server.fastmcp import FastMCP, Image\nfrom mcp.types import ToolAnnotations\ndef register(mcp: FastMCP):\n    return ToolAnnotations(destructiveHint=True, readOnlyHint=False)\n"
    )
    data = tmp_path / "data"
    data.mkdir()
    example = data / "example.py"
    example.write_text(code)
    install_lab.migrate(tmp_path)
    assert "mcp.server.fastmcp" not in entry.read_text()
    assert "MCPServer(" in entry.read_text()
    assert "_USE_HTTP_SUPPORT = False" in entry.read_text() and "raise RuntimeError" not in entry.read_text()
    assert "MCPServer, Image" in method.read_text() and "from mcp_types import ToolAnnotations" in method.read_text()
    assert "destructive_hint=True, read_only_hint=False" in method.read_text()
    assert example.read_text() == code
    entry.write_text(code.replace('transport == "http"', 'transport == "other"'))
    with pytest.raises(ValueError, match="Review the upstream"):
        install_lab.migrate(tmp_path)
