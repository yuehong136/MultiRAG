"""Local constrained inference. No prompt, scene, project identifiers, model paths or credentials on stdin."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ..policy import digest
from ..runner import confine, exclusive
from .install import HOME, runtime

Json = dict[str, Any]


def command(root: Path, output: Path) -> tuple[list[str], dict[str, str]]:
    package = root / "locomotion"
    venv = root / "inference"
    python = venv / "bin/python"
    exe = python.resolve(strict=True)
    code = HOME / "infer.py"
    params = {"VENV": venv, "PYTHON": exe, "PYHOME": exe.parent.parent, "UPSTREAM": package, "MODEL": code, "CODE": HOME, "SPEC": code, "LAB": venv, "OUT": output}
    env = {
        "HOME": str(output),
        "TMPDIR": str(output),
        "LANG": "en_US.UTF-8",
        "PATH": "/usr/bin:/bin",
        "HF_HUB_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "TOKENIZERS_PARALLELISM": "false",
        "OMP_NUM_THREADS": "5",
        "OPENBLAS_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
    }
    return confine([str(python), "-I", "-B", "-u", str(code), str(package)], env, params)


def read(path: Path) -> Json:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise ValueError("Invalid sample")
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("Invalid response")
    return value


async def sample(root: Path, run: Path, config: dict[str, int], scope: str) -> Json:
    """One deterministic, replayable numeric sample for the authorized take."""
    if run.parent.parent != root or run.is_symlink() or not await asyncio.to_thread(runtime, root, verify=True):
        raise ValueError("Unavailable inference worker")
    cache = run / "gait.json"
    identity = digest({"config": config, "scope": scope})
    with exclusive(root / "locomotion"):
        if cache.exists():
            saved = read(cache)
            if saved["identity"] != identity or saved["digest"] != digest(saved["joints"]):
                raise ValueError("Changed sample")
            return dict(saved["joints"])
        with TemporaryDirectory(dir=run) as folder:
            path = Path(folder)
            cmd, env = command(root, path)
            child = await asyncio.create_subprocess_exec(*cmd, cwd=path, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(60):
                    await child.communicate(json.dumps(config).encode())
                if child.returncode:
                    raise ValueError("Motion generation failed")
            finally:
                if child.returncode is None:
                    child.kill()
                    await child.wait()
            value = read(path / "sample.json")
            tmp = path / "verified.json"
            tmp.write_bytes(json.dumps({"identity": identity, "joints": value, "digest": digest(value)}, separators=(",", ":"), allow_nan=False).encode())
            os.replace(tmp, cache)
            return value
