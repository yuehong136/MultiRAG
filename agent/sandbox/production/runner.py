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

from .policy import HOME, MAX_FRAMES, STEPS, compatible, digest, file_digest, receipt_file, valid_identity

Json = dict[str, Any]
Progress = Callable[[float, float | None, str | None], Awaitable[None]]
OUTPUTS = {"build_character": "Rig.blend", "animate_scene": "Lan.blend", "export_scene": "Lan.glb"}


def isolate(root: Path, spec: Path, output: Path, step: str) -> tuple[list[str], dict[str, str]]:
    if step not in STEPS:
        raise ValueError("Unsupported step")
    venv = root / "runtime"
    python = venv / "bin/python"
    exe = python.resolve(strict=True)
    pyhome = exe.parent.parent
    code = HOME / "engine"
    model = root / "Lan.glb"
    env = {"LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin", "HOME": str(output), "TMPDIR": str(output), "BLENDER_USER_RESOURCES": str(output / "user")}
    command = [str(python), "-I", "-B", "-u", str(code / "execute.py"), step, str(model), str(spec)]
    if sys.platform == "darwin":
        params = {"VENV": venv, "PYTHON": exe, "PYHOME": pyhome, "CODE": code, "MODEL": model, "SPEC": spec, "OUT": output}
        prefix = ["/usr/bin/sandbox-exec"]
        for key, file in params.items():
            prefix.extend(["-D", f"{key}={file}"])
        return [*prefix, "-f", str(HOME / "macos.sb"), *command], env
    if sys.platform == "linux" and (binary := shutil.which("bwrap")):
        prefix = [binary, "--die-with-parent", "--new-session", "--unshare-all", "--cap-drop", "ALL", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for path in (Path("/usr"), Path("/lib"), Path("/lib64"), Path("/etc/ld.so.cache"), pyhome, venv, code, model, spec):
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
        self.scope = digest(self.spec)
        self.work = path / "output"
        self.work.mkdir(mode=0o700, exist_ok=True)
        if self.work.is_symlink():
            raise ValueError("Invalid workspace")
        self.total = self.spec["source"]["frames"]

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
        with exclusive(self.root):
            for prior in STEPS[: STEPS.index(step)]:
                if not self.completed(prior):
                    raise ValueError("Missing prerequisite")
            if data := self.completed(step):
                return {**data, "replayed": True}
            command, env = isolate(self.root, self.spec_path, self.work, step)
            await notify(0, self.total, step)
            process = await asyncio.create_subprocess_exec(*command, env=env, cwd=self.work, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(780 if step == "render_frames" else 100):
                    last = 0
                    while process.returncode is None:
                        try:
                            await asyncio.wait_for(process.wait(), timeout=0.65)
                        except TimeoutError:
                            if step == "render_frames" and (done := self.progress()) > last:
                                await notify(done, self.total, step)
                                last = done
                if process.returncode != 0:
                    raise RuntimeError("Blender did not produce an approved result")
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            data = {"scope": self.scope, "digest": self.proof(step), "receipt": receipt_file(self.work / (step + ".json"))}
            marker = self.spec_path.parent / (step + ".ok")
            temp = marker.with_suffix(".tmp")
            temp.write_text(json.dumps(data, allow_nan=False), encoding="utf8")
            os.replace(temp, marker)
            await notify(self.total, self.total, step)
            return {**data, "replayed": False}
