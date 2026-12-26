"""Shared, fail-closed inputs for an operator-owned Blender installation."""

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from .install_lab import DISTRIBUTION

HOME = Path(__file__).resolve().parent
VERSION = "1.0.0"
STEPS = ("build_character", "animate_scene", "render_frames", "export_scene")
MAX_FRAMES = 144
DEADLINE = 1200
Json = dict[str, Any]


def engine_version(lock: Path) -> str:
    """Use the reproducible worker resolution as the single version source.
    A host without the optional lock can still serve other API features.
    """
    try:
        entries = re.findall(r"^bpy==(\d+\.\d+\.\d+)(?=\s|$)", lock.read_text(encoding="utf8"), re.MULTILINE)
    except OSError:
        return ""
    return entries[0] if len(entries) == 1 else ""


ENGINE = engine_version(HOME / "requirements.lock")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def digest(obj: Json) -> str:
    return sha(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def skill_digest(body: bytes) -> str:
    return sha(f"SKILL.md\0{sha(body)}\0{len(body)}\n".encode())


def build() -> str:
    files = [
        HOME / "requirements.lock",
        HOME / "lab.lock",
        HOME / "macos.sb",
        *sorted((HOME / "engine").glob("*.py")),
        *sorted(HOME.glob("*.py")),
        *sorted((HOME / "locomotion").glob("*.py")),
        *sorted((HOME / "locomotion").glob("*.lock")),
    ]
    return digest({p.relative_to(HOME).as_posix(): file_digest(p) for p in files})


def compatible(root: Path) -> bool:
    if not root.is_absolute() or not root.is_dir() or os.name != "posix":
        return False
    if root.stat().st_uid != os.geteuid() or root.stat().st_mode & 0o022:
        return False
    if sys.platform == "darwin":
        if not Path("/usr/bin/sandbox-exec").is_file():
            return False
    elif not (sys.platform == "linux" and shutil.which("bwrap")):
        return False
    python = root / "runtime/bin/python"
    if (
        not ENGINE
        or not (root / DISTRIBUTION / "blmcp/__init__.py").is_file()
        or not (root / DISTRIBUTION / "blender_mcp_addon/__init__.py").is_file()
        or (root / "lab/bin/python").resolve() != python.resolve()
    ):
        return False
    # Do not offer a paid planning call when the background interpreter is
    # clearly out of sync. The sandbox checks bpy.app.version again on use.
    runtimes = list((root / "runtime/lib").glob("python*/site-packages/bpy-*.dist-info"))
    return python.is_file() and (root / "runtime/pyvenv.cfg").is_file() and len(runtimes) == 1 and runtimes[0].name == f"bpy-{ENGINE}.dist-info" and (runtimes[0] / "METADATA").is_file()


def receipt_file(path: Path) -> Json:
    if path.stat().st_size > 32768 or path.is_symlink():
        raise ValueError("Invalid receipt")
    result = json.loads(path.read_bytes())
    if not isinstance(result, dict):
        raise ValueError("Invalid receipt")
    return result


def valid_identity(spec: Json) -> bool:
    methods = spec.get("methods")
    profile = spec.get("profile", {})
    if not isinstance(methods, list) or not 1 <= len(methods) <= 4 or not isinstance(profile, dict):
        return False
    return bool(
        all(
            isinstance(item, dict)
            and re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", item.get("name", ""))
            and len(item["name"]) <= 64
            and 0 < len(item.get("version", "")) <= 128
            and re.fullmatch("[a-f0-9]{64}", item.get("digest", ""))
            for item in methods
        )
        and len({item["name"] for item in methods}) == len(methods)
        and spec.get("build") == build()
        and re.fullmatch("[a-f0-9]{64}", spec.get("asset", ""))
        and re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,20}", profile.get("prefix", ""))
        and re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,30}", profile.get("probe", ""))
        and re.fullmatch("[a-z][a-z0-9-]{0,47}/[1-9][0-9]{0,5}", profile.get("rig", ""))
        and profile["rig"] == spec.get("source", profile).get("rig")
        and ENGINE
        and spec.get("engine") == ENGINE
    )


def asset_file(root: Path, digest: str) -> Path:
    assets = root / "assets"
    if not re.fullmatch("[a-f0-9]{64}", digest) or assets.is_symlink():
        raise ValueError("Unapproved asset")
    path = assets / (digest + ".glb")
    if path.is_symlink() or not path.is_file() or not 20 <= path.stat().st_size <= 64 << 20 or file_digest(path) != digest:
        raise ValueError("Changed asset")
    return path


def worn(folder: Path, digest: str) -> Path:
    """The registered figure with this run's approved pictures. Built by the host, never an upload."""
    path = folder / "model.glb"
    if not re.fullmatch("[a-f0-9]{64}", digest) or path.is_symlink() or not path.is_file() or not 20 <= path.stat().st_size <= 128 << 20 or file_digest(path) != digest:
        raise ValueError("Changed figure")
    return path


def guide(folder: Path, item: Json) -> bytes:
    key = item["digest"]
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("Unexpected Skill")
    source = folder / (key + ".md")
    if source.is_symlink() or not source.is_file() or source.stat().st_size > 16384:
        raise ValueError("Missing Skill")
    data = source.read_bytes()
    if skill_digest(data) != key:
        raise ValueError("Changed Skill")
    return data
