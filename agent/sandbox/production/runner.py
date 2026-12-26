"""An MCP invocation can select an approved stage only. No script bytes or paths cross the tool boundary."""

import asyncio
import json
import os
import shutil
import sys
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import lab as upstream_lab
from .install_lab import DISTRIBUTION
from .policy import HOME, MAX_FRAMES, STEPS, asset_file, compatible, guide, digest, file_digest, receipt_file, valid_identity, worn

Json = dict[str, Any]
Progress = Callable[[float, float | None, str | None], Awaitable[None]]
OUTPUTS = {"build_character": "Rig.blend", "animate_scene": "Scene.blend", "export_scene": "Scene.glb"}


def isolate(root: Path, spec: Path, output: Path, step: str, *, official: bool = True) -> tuple[list[str], dict[str, str]]:
    if step not in STEPS:
        raise ValueError("Unsupported step")
    venv = root / "runtime"
    python = venv / "bin/python"
    exe = python.resolve(strict=True)
    pyhome = exe.parent.parent
    code = HOME / "engine"
    request = json.loads(spec.read_bytes())
    model = asset_file(root, request["asset"])
    if "dressed" in request:
        model = worn(spec.parent, request["dressed"])
    lab = root / "lab"
    upstream = root / DISTRIBUTION
    env = {"LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin", "HOME": str(output), "TMPDIR": str(output), "BLENDER_USER_RESOURCES": str(output / "user")}
    command = [str(python), "-I", "-B", "-u", str(code / "execute.py"), step, str(model), str(spec)]
    if official:
        command = [str(lab / "bin/python"), "-I", "-B", "-u", str(code / "lab_stdio.py"), str(upstream), str(python), step, str(model), str(spec)]
    params = {"LAB": lab, "UPSTREAM": upstream, "VENV": venv, "PYTHON": exe, "PYHOME": pyhome, "CODE": code, "MODEL": model, "SPEC": spec, "OUT": output}
    return confine(command, env, params)


def confine(command: list[str], env: dict[str, str], params: dict[str, Path]) -> tuple[list[str], dict[str, str]]:
    """Internal fixed executables only. One writable scratch folder, no network."""
    output = params["OUT"]
    if sys.platform == "darwin":
        prefix = ["/usr/bin/sandbox-exec"]
        for key, file in params.items():
            prefix.extend(["-D", f"{key}={file}"])
        return [*prefix, "-f", str(HOME / "macos.sb"), *command], env
    if sys.platform == "linux" and (binary := shutil.which("bwrap")):
        prefix = [binary, "--die-with-parent", "--new-session", "--unshare-all", "--cap-drop", "ALL", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for path in (Path("/usr"), Path("/lib"), Path("/lib64"), Path("/etc/ld.so.cache"), *dict.fromkeys(params[k] for k in ("PYHOME", "VENV", "LAB", "UPSTREAM", "CODE", "MODEL", "SPEC"))):
            if path.exists() and path != Path("/"):
                prefix.extend(["--ro-bind", str(path), str(path)])
        return [*prefix, "--bind", str(output), str(output), "--chdir", str(output), "--", *command], env
    raise ValueError("No isolation provider")


@contextmanager
def exclusive(root: Path) -> Iterator[None]:
    import fcntl

    with (root / ".render.lock").open("a+b") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class Runner:
    def __init__(self, path: Path) -> None:
        self.spec_path = path / "spec.json"
        if self.spec_path.stat().st_size > 131072 or self.spec_path.is_symlink():
            raise ValueError("Invalid request")
        self.spec = json.loads(self.spec_path.read_bytes())
        self.root = path.parent.parent
        if not valid_identity(self.spec) or not compatible(self.root) or self.spec["run"] != path.name or not 1 <= self.spec["source"]["frames"] <= MAX_FRAMES:
            raise ValueError("Unverified engine")
        self.check_inputs()
        self.scope = digest(self.spec)
        self.work = path / "output"
        self.work.mkdir(mode=0o700, exist_ok=True)
        if self.work.is_symlink():
            raise ValueError("Invalid workspace")
        self.total = self.spec["source"]["frames"]

    def check_inputs(self) -> None:
        asset_file(self.root, self.spec["asset"])
        if "dressed" in self.spec:
            worn(self.spec_path.parent, self.spec["dressed"])
        elif self.spec["purpose"] == "production" and self.spec["source"]["look"].get("surfaces"):
            raise ValueError("Missing pictures")
        for method in self.spec["methods"]:
            guide(self.spec_path.parent, method)

    def proof(self, step: str) -> str:
        if step == "render_frames":
            return digest({str(i): file_digest(self.work / f"frames/{i:04d}.jpg") for i in range(self.total)})
        return file_digest(self.work / OUTPUTS[step])

    def completed(self, step: str) -> Json | None:
        marker = self.spec_path.parent / (step + ".ok")
        if not marker.is_file():
            return None
        data = receipt_file(marker)
        if data["scope"] != self.scope or data["digest"] != self.proof(step):
            raise ValueError("Output has changed")
        return data

    def status(self) -> Json:
        stages = [name for name in STEPS if (self.spec_path.parent / (name + ".ok")).is_file()]
        return {"steps": stages, "done": self.progress(), "frames": self.total}

    def progress(self) -> int:
        path = self.work / "progress.json"
        return int(receipt_file(path)["done"]) if path.exists() else 0

    async def execute(self, step: str, notify: Progress) -> Json:
        if self.spec["purpose"] != "production" or step not in STEPS or not valid_identity(self.spec) or digest(json.loads(self.spec_path.read_bytes())) != self.scope or not compatible(self.root):
            raise ValueError("No authorization")
        self.check_inputs()
        with exclusive(self.root):
            for prior in STEPS[: STEPS.index(step)]:
                if not self.completed(prior):
                    raise ValueError("Missing prerequisite")
            if data := self.completed(step):
                return {**data, "replayed": True}
            command, env = isolate(self.root, self.spec_path, self.work, step)
            await notify(0, self.total, step)
            async with asyncio.timeout(815 if step == "render_frames" else 110), asyncio.TaskGroup() as group:
                call = group.create_task(upstream_lab.run(command, env, self.work, step, self.spec["profile"]["prefix"] + "_Rig"))
                last = 0
                while not call.done():
                    await asyncio.wait({call}, timeout=0.65)
                    if step == "render_frames" and (done := self.progress()) > last:
                        await notify(done, self.total, step)
                        last = done
            data = {"scope": self.scope, "digest": self.proof(step), "receipt": receipt_file(self.work / (step + ".json")), "lab": call.result()}
            marker = self.spec_path.parent / (step + ".ok")
            temp = marker.with_suffix(".tmp")
            temp.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
            os.replace(temp, marker)
            await notify(self.total, self.total, step)
            return {**data, "replayed": False}
