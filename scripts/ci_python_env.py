"""Install the locked Python environment on a hosted CI runner.

uv.lock names a mirror that hosted runners reach slowly, and torch's CUDA build,
whose libraries are two thirds of the download and useless without a GPU. This takes
the same files from PyPI, still checked against the hashes in uv.lock, and torch's CPU
build of the locked version. Production images and local checkouts use uv.lock as is.
"""

import argparse
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "uv.lock"
CPU_TORCH = ROOT / ".github/requirements/torch-cpu.txt"
# The mirror keeps PyPI's own file layout below this prefix.
MIRROR = "https://mirrors.aliyun.com/pypi/packages/"
PYPI = "https://files.pythonhosted.org/packages/"


def gpu_packages(lock: dict[str, Any]) -> list[str]:
    """torch itself, and the libraries only its Linux CUDA build depends on."""
    torch = next(package for package in lock["package"] if package["name"] == "torch")
    return ["torch", *sorted({item["name"] for item in torch["dependencies"] if "sys_platform == 'linux'" in item.get("marker", "")})]


def check_cpu_torch(lock: dict[str, Any], requirements: str) -> None:
    locked = next(package["version"] for package in lock["package"] if package["name"] == "torch")
    builds = set(re.findall(r"/torch-([0-9.]+)%2Bcpu-", requirements))
    if builds != {locked}:
        raise ValueError(f"{CPU_TORCH.name} has torch {sorted(builds)}, uv.lock has {locked}: update the CPU wheels and their hashes")


def install(python: str, groups: list[str]) -> None:
    original = LOCK.read_bytes()
    lock = tomllib.loads(original.decode())
    check_cpu_torch(lock, CPU_TORCH.read_text(encoding="utf-8"))
    sync = ["uv", "sync", "--python", python, "--frozen", *(f"--group={group}" for group in groups), *(f"--no-install-package={name}" for name in gpu_packages(lock))]
    try:
        LOCK.write_bytes(original.replace(MIRROR.encode(), PYPI.encode()))
        subprocess.run(sync, cwd=ROOT, check=True)
    finally:
        LOCK.write_bytes(original)
    # The overrides in pyproject.toml are ranges, which hash mode rejects.
    subprocess.run(["uv", "pip", "install", "--no-config", "--no-deps", "--require-hashes", "-r", str(CPU_TORCH)], cwd=ROOT, check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True)
    parser.add_argument("--group", action="append", default=[], dest="groups")
    args = parser.parse_args()
    for attempt in range(1, 4):
        try:
            install(args.python, args.groups)
            return 0
        except subprocess.CalledProcessError as error:
            print(f"Dependency sync failed (attempt {attempt}): exit {error.returncode}", file=sys.stderr, flush=True)
            if attempt < 3:
                time.sleep(15)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
