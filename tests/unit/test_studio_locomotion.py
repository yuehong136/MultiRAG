"""Contract tests. The optional local proof runs the installed, isolated Kimodo without a mocked model."""

import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agent.sandbox.production import policy
from agent.sandbox.production.locomotion import install, worker

MAC = ("darwin", "arm64")
LINUX = ("linux", "x86_64")


def host(monkeypatch: pytest.MonkeyPatch, system: str, machine: str) -> None:
    monkeypatch.setattr(install.sys, "platform", system)
    monkeypatch.setattr(install.platform, "machine", lambda: machine)


@pytest.mark.parametrize(("target", "name"), [(MAC, "requirements.lock"), (LINUX, "linux-x86_64.lock")])
def test_each_verified_platform_has_its_own_resolution(monkeypatch: pytest.MonkeyPatch, target: tuple[str, str], name: str) -> None:
    host(monkeypatch, *target)
    assert install.lock() == install.HOME / name
    assert install.marker().decode().split("\n") == [install.REV, install.SNAPSHOT, install.WEIGHTS, install.PACKAGE, install.FILES, install.checksum(install.HOME / name)]


@pytest.mark.parametrize("target", [("linux", "aarch64"), ("darwin", "x86_64"), ("win32", "AMD64"), ("linux", "")])
def test_unverified_platform_is_refused_before_anything_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: tuple[str, str]) -> None:
    host(monkeypatch, *target)
    for call in (install.lock, install.marker, lambda: install.install(tmp_path, tmp_path, tmp_path)):
        with pytest.raises(ValueError, match="platform"):
            call()
    assert not list(tmp_path.iterdir())


def test_resolutions_differ_only_in_the_cpu_torch_build() -> None:
    def pins(name: str) -> dict[str, str]:
        text = (install.HOME / name).read_text(encoding="utf8")
        entries = re.split(r"^(?=[a-z0-9])", text, flags=re.MULTILINE)[1:]
        assert all("--hash=sha256:" in entry for entry in entries)
        return dict(entry.split()[0].split("==") for entry in entries)

    mac, linux = (pins(install.LOCKS[target]) for target in (MAC, LINUX))
    assert {path.name for path in install.HOME.glob("*.lock")} == set(install.LOCKS.values())
    assert linux == {**mac, "torch": mac["torch"] + "+cpu"}
    assert not [name for name in linux if re.match("nvidia|cuda|triton", name)]


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file ownership")
def test_runtime_accepts_only_the_torch_build_and_marker_of_its_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path.chmod(0o700)
    base = tmp_path / "locomotion"
    packages = tmp_path / "inference/lib/python3.13/site-packages"
    for folder in (base / install.TAG, packages, tmp_path / "inference/bin", tmp_path / "runtime/bin"):
        folder.mkdir(mode=0o700, parents=True)
    (tmp_path / "inference").chmod(0o700)
    base.chmod(0o700)
    (tmp_path / "runtime/bin/python").touch()
    (tmp_path / "inference/bin/python").symlink_to(tmp_path / "runtime/bin/python")
    (tmp_path / "inference/pyvenv.cfg").touch()
    with (base / install.TAG / "model.safetensors").open("wb") as weights:
        weights.truncate(1133177724)
    version = next(word[7:] for word in (install.HOME / "requirements.lock").read_text(encoding="utf8").split() if word.startswith("torch=="))
    builds = {MAC: packages / f"torch-{version}.dist-info", LINUX: packages / f"torch-{version}+cpu.dist-info"}
    for target, other in ((MAC, LINUX), (LINUX, MAC)):
        host(monkeypatch, *target)
        (base / "release").write_bytes(install.marker())
        builds[target].mkdir()
        assert install.runtime(tmp_path)
        assert not install.runtime(tmp_path, verify=True)
        host(monkeypatch, *other)
        assert not install.runtime(tmp_path)
        host(monkeypatch, "linux", "aarch64")
        assert not install.runtime(tmp_path)
        host(monkeypatch, *target)
        builds[target].rename(builds[other])
        assert not install.runtime(tmp_path)
        builds[other].rmdir()


def test_engine_digest_covers_every_motion_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "production"
    shutil.copytree(policy.HOME, home, ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setattr(policy, "HOME", home)
    seen = {policy.build()}
    locks = sorted((home / "locomotion").glob("*.lock"))
    assert len(locks) == len(install.LOCKS)
    for path in [*locks, home / "locomotion/another.lock"]:
        with path.open("ab") as stream:
            stream.write(b"# changed\n")
        seen.add(policy.build())
    assert len(seen) == len(locks) + 2


def test_incomplete_or_modified_motion_package_is_not_advertised(tmp_path: Path) -> None:
    assert not install.runtime(tmp_path)
    assert not install.runtime(Path("."))
    (tmp_path / "code").mkdir()
    (tmp_path / install.TAG).mkdir()
    assert not install.verified(tmp_path)
    (tmp_path / "code" / "link.py").symlink_to(tmp_path / "release")
    with pytest.raises(ValueError):
        install.verified(tmp_path)
    for data in [b"[]", b"{}" * 33000]:
        path = tmp_path / "sample.json"
        path.write_bytes(data)
        with pytest.raises(ValueError):
            worker.read(path)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("STUDIO_KIMODO_ROOT"), reason="requires operator-installed, isolated Kimodo runtime")
async def test_real_soma_clip_replay_and_tamper_guard() -> None:
    root = Path(os.environ["STUDIO_KIMODO_ROOT"]).resolve()
    assert install.runtime(root, verify=True)
    with TemporaryDirectory(dir=root / "runs") as folder:
        path = Path(folder)
        command, env = worker.command(root, path)
        assert not (set(env) & {"PYTHONPATH", "OPENAI_API_KEY", "HF_TOKEN"})
        assert env["HF_HUB_OFFLINE"] == "1" and "-I" in command
        config = {"samples": 90, "cm": 78, "seed": 371, "right": 0}
        value = await worker.sample(root, path, config, "motion")
        assert len(value["samples"]) == 90
        assert all(len(row) == 51 and 810 < row[1] < 1160 for row in value["samples"])
        assert value["samples"][-1][2] - value["samples"][0][2] > 400
        stamp = path / "gait.json"
        before = stamp.stat().st_mtime_ns
        assert await worker.sample(root, path, config, "motion") == value
        assert stamp.stat().st_mtime_ns == before
        for scope, seed in [("changed", 371), ("motion", 372)]:
            with pytest.raises(ValueError):
                await worker.sample(root, path, {**config, "seed": seed}, scope)
        damaged = worker.read(stamp)
        damaged["joints"]["samples"][0][0] += 1
        stamp.write_text(json.dumps(damaged))
        with pytest.raises(ValueError):
            await worker.sample(root, path, config, "motion")
