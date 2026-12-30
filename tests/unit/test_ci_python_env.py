"""Hosted CI installs the locked packages, with torch's CPU build of the same version."""

import subprocess
import tomllib
from pathlib import Path

import pytest

from scripts import ci_python_env as env


def test_the_cpu_wheels_match_the_locked_torch() -> None:
    lock = tomllib.loads(env.LOCK.read_text(encoding="utf-8"))
    requirements = env.CPU_TORCH.read_text(encoding="utf-8")
    env.check_cpu_torch(lock, requirements)
    assert requirements.count("--hash=sha256:") == requirements.count("torch @ ")
    next(package for package in lock["package"] if package["name"] == "torch")["version"] = "99.0.0"
    with pytest.raises(ValueError, match=r"uv\.lock has 99\.0\.0"):
        env.check_cpu_torch(lock, requirements)


def test_only_libraries_of_the_linux_gpu_build_are_left_out() -> None:
    names = env.gpu_packages(tomllib.loads(env.LOCK.read_text(encoding="utf-8")))
    assert names[0] == "torch" and len(names) > 10
    assert all(name.startswith("nvidia-") or name in {"torch", "triton"} for name in names)


@pytest.mark.parametrize("failed", [False, True])
def test_the_lock_is_restored_after_the_download_source_changed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failed: bool) -> None:
    lock = tmp_path / "uv.lock"
    original = env.LOCK.read_bytes()
    lock.write_bytes(original)
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        if command[1] == "sync":
            assert env.MIRROR.encode() not in lock.read_bytes()
            if failed:
                raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(env, "LOCK", lock)
    monkeypatch.setattr(env.subprocess, "run", run)
    if failed:
        with pytest.raises(subprocess.CalledProcessError):
            env.install("3.12", ["dev"])
    else:
        env.install("3.12", ["dev"])
        assert "--require-hashes" in commands[1]
    assert lock.read_bytes() == original
    assert "--frozen" in commands[0] and "--group=dev" in commands[0]
