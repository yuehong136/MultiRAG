"""The isolated exchange runner cannot accept a provider executable or inherit the service environment."""

import sys
from pathlib import Path

import pytest

from agent.sandbox.interchange import runner


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_worker_has_no_host_or_model_parameters(platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "app"
    work = tmp_path / "take"
    work.mkdir()
    for name in ("runtime", "exchange"):
        folder = root / name / "bin"
        folder.mkdir(parents=True)
        (folder / "python").symlink_to(sys.executable)
        (folder.parent / "pyvenv.cfg").touch()
    monkeypatch.setattr(runner.policy, "compatible", lambda _: True)
    monkeypatch.setattr(runner.shutil, "which", lambda binary: "/usr/bin/" + binary)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("DB_PASSWORD", "secret")
    assert not runner.available(root)
    adapter = root / "exchange/lib/python3.13/site-packages/dcc_mcp_blender/skills/blender-rigging/scripts/inspect_armature.py"
    adapter.parent.mkdir(parents=True)
    adapter.touch()
    for step in runner.STEPS:
        args, env = runner.command(root, work, step)
        env_name = "runtime" if step == "extract" else "exchange"
        assert args[-6:] == [str(root / env_name / "bin/python"), "-I", "-B", "-u", str(runner.HOME / "worker.py"), step]
        assert "DB_PASSWORD" not in env
        assert env["HOME"] == env["TMPDIR"] == str(work.resolve())
        if platform == "linux":
            assert str(root / "exchange") in args
            assert "--unshare-all" in args and args[args.index("--bind") + 1] == str(work.resolve())
        else:
            assert f"LAB={root / 'exchange'}" in args
            assert str(runner.policy.HOME / "macos.sb") in args
        assert not any(name in " ".join(args) for name in ("spec.json", "SKILL.md", "assets/"))
    with pytest.raises(ValueError):
        runner.command(root, work, "../../unauthorized.py")
    alias = tmp_path / "alias"
    alias.symlink_to(work, target_is_directory=True)
    with pytest.raises(ValueError):
        runner.command(root, alias, "compose")
    (root / "exchange").chmod(0o777)
    assert not runner.available(root)
