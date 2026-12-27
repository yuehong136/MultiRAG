"""Keep the SDK, lock and deployed Infinity server on the same release."""

import tomllib
from importlib.metadata import version
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.version import Version


def test_infinity_sdk_lock_runtime_and_compose_match() -> None:
    root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    config = tomllib.loads((root / "docker/infinity_conf.toml").read_text(encoding="utf-8"))
    requirement = next(Requirement(item) for item in project["project"]["dependencies"] if Requirement(item).name == "infinity-sdk")
    locked = next(package for package in lock["package"] if package["name"] == "infinity-sdk")
    assert len(requirement.specifier) == 1
    assert next(iter(requirement.specifier)).operator == "=="
    assert Version(config["general"]["version"]) == Version(locked["version"]) == Version(version("infinity-sdk"))
    assert requirement.specifier.contains(locked["version"], prereleases=True)

    compose = yaml.safe_load((root / "docker/docker-compose-base.yml").read_text(encoding="utf-8"))
    service = compose["services"]["infinity"]
    assert service["platform"] == "linux/amd64"
    image = service["image"]
    assert image == f"infiniflow/infinity:v{locked['version']}-x64-v3"
    assert f"'ci-go-afterdcf-infinity': '{image}'" in (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
