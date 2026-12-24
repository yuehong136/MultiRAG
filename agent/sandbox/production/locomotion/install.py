"""Install already downloaded official sources and model under an operator-owned runtime root."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

TAG = "Kimodo-SOMA-RP-v1.2"
REV = "e1c219c99b4b94ba48be1fb6a1cbc64ecee4c954"
SNAPSHOT = "0e3c89024d896064b6851201373f7834784a386b"
WEIGHTS = "fdcef624140a12c0a4840192ce0b75cafb4e73228a893da3864b4a990d3e919e"
FILES = "453db2d7758780be175cf2d48f754d779458f609054e5535edec009527173180"
PACKAGE = "03e074877a6f5c8ec0231de4edb15fb07281617b98d08d4281569bdfae0292e7"
HOME = Path(__file__).resolve().parent
# PyTorch publishes different CPU builds per platform, so each verified one has its own hashed resolution.
LOCKS = {("darwin", "arm64"): "requirements.lock", ("linux", "x86_64"): "linux-x86_64.lock"}


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def manifest(path: Path) -> str:
    entries = {}
    for f in path.rglob("*"):
        if f.is_symlink():
            raise ValueError("Link in motion package")
        if f.is_file():
            entries[f.relative_to(path).as_posix()] = checksum(f)
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def lock() -> Path:
    name = LOCKS.get((sys.platform, platform.machine()))
    if not name:
        raise ValueError("No verified motion runtime for this platform")
    return HOME / name


def marker() -> bytes:
    return "\n".join((REV, SNAPSHOT, WEIGHTS, PACKAGE, FILES, checksum(lock()))).encode()


def verified(path: Path) -> bool:
    return not path.is_symlink() and manifest(path / "code") == PACKAGE and manifest(path / TAG) == FILES


def runtime(root: Path, *, verify: bool = False) -> bool:
    base = root / "locomotion"
    env = root / "inference"
    try:
        if not root.is_absolute() or any(p.is_symlink() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o022 for p in (root, base, env)):
            return False
        torch = list((env / "lib").glob("python*/site-packages/torch-*.dist-info"))
        stamp = base / "release"
        return bool(
            (env / "bin/python").resolve(strict=True) == (root / "runtime/bin/python").resolve(strict=True)
            and (env / "pyvenv.cfg").is_file()
            and len(torch) == 1
            and (f"torch=={torch[0].name[6:-10]}" in lock().read_text().split())
            and not stamp.is_symlink()
            and stamp.stat().st_size < 1024
            and stamp.read_bytes() == marker()
            and (base / TAG / "model.safetensors").stat().st_size == 1133177724
            and (not verify or verified(base))
        )
    except (OSError, RuntimeError, ValueError):
        return False


def install(root: Path, git: Path, weights: Path) -> None:
    release = marker()
    destination = root / "locomotion"
    if destination.exists() or destination.is_symlink():
        if runtime(root, verify=True):
            return
        raise ValueError("Install into a fresh operator-owned directory")
    with TemporaryDirectory(dir=root) as name:
        folder = Path(name)
        with subprocess.Popen(["git", "--no-replace-objects", "archive", "--format=tar", REV, "kimodo", "LICENSE", "ATTRIBUTIONS.MD"], cwd=git, stdout=subprocess.PIPE) as proc:
            if not proc.stdout:
                raise ValueError("Missing git archive")
            with tarfile.open(fileobj=proc.stdout, mode="r|") as src:
                for f in src:
                    if not f.isfile() or (f.name not in ("LICENSE", "ATTRIBUTIONS.MD") and not f.name.endswith(".py") and not f.name.startswith("kimodo/assets/skeletons/somaskel")):
                        continue
                    if Path(f.name).is_absolute() or ".." in Path(f.name).parts or f.size > 64 << 20:
                        raise ValueError("Unexpected entry")
                    stream = src.extractfile(f)
                    if not stream:
                        raise ValueError("Empty file")
                    data = stream.read()
                    if f.name == "kimodo/skeleton/kinematics.py":
                        # TorchScript was removed from torch 2.16. Same functions in eager mode.
                        if data.count(b"@torch.jit.script\n") != 2:
                            raise ValueError("Unexpected kinematics source")
                        data = data.replace(b"@torch.jit.script\n", b"")
                    out = folder / "code" / f.name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(data)
            if proc.wait() != 0:
                raise ValueError("Missing revision")
        for item in ("config.yaml", "stats", "model.safetensors", "README.md", "LICENSE"):
            target = folder / TAG / item
            target.parent.mkdir(parents=True, exist_ok=True)
            if item == "stats":
                shutil.copytree(weights / item, target, symlinks=True)
            else:
                shutil.copyfile(weights / item, target)
        if not verified(folder):
            raise ValueError("Model or package digest mismatch")
        (folder / "release").write_bytes(release)
        folder.rename(destination)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("git", type=Path)
    parser.add_argument("weights", type=Path)
    args = parser.parse_args()
    install(args.root, args.git, args.weights)
    if not runtime(args.root, verify=True):
        raise SystemExit("Check the separately installed inference environment")
    print(TAG, REV, SNAPSHOT)
