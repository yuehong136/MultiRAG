"""Shared, fail-closed inputs for an operator-owned Blender installation."""

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any
from .install_lab import COMMIT

HOME = Path(__file__).resolve().parent
SCRIPT = HOME / "skills" / "lan-performance" / "SKILL.md"
FIGURE = "85d32a80cdf3f35c09e657d19e76a9ea401c34b8bf18ff30e8775915b2dbfeef"
SKILL = "lan-performance"
VERSION = "1.0.0"
ENGINE = "5.3.1"
STEPS = ("build_character", "animate_scene", "render_frames", "export_scene")
MAX_FRAMES = 144
DEADLINE = 1200
Json = dict[str, Any]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def digest(obj: Json) -> str:
    return sha(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())


def skill_digest() -> str:
    body = SCRIPT.read_bytes()
    return sha(f"SKILL.md\0{sha(body)}\0{len(body)}\n".encode())


def build() -> str:
    files = [HOME / "requirements.lock", HOME / "lab.lock", HOME / "macos.sb", *sorted((HOME / "engine").glob("*.py")), *sorted(HOME.glob("*.py"))]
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
    model = root / "Lan.glb"
    python = root / "runtime/bin/python"
    if (
        not (root / ("lab-" + COMMIT) / "blmcp/__init__.py").is_file()
        or not (root / ("lab-" + COMMIT) / "blender_mcp_addon/__init__.py").is_file()
        or (root / "lab/bin/python").resolve() != python.resolve()
    ):
        return False
    return python.is_file() and (root / "runtime/pyvenv.cfg").is_file() and model.is_file() and model.stat().st_size == 4239092 and file_digest(model) == FIGURE


def receipt_file(path: Path) -> Json:
    if path.stat().st_size > 32768 or path.is_symlink():
        raise ValueError("Invalid receipt")
    result = json.loads(path.read_bytes())
    if not isinstance(result, dict):
        raise ValueError("Invalid receipt")
    return result


def valid_identity(spec: Json) -> bool:
    return spec["skill"] == skill_digest() and spec["build"] == build() and spec["asset"] == FIGURE and spec["engine"] == ENGINE
