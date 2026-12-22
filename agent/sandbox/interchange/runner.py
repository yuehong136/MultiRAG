"""Run Blender and OpenUSD in distinct disposable, network-denied processes."""

import asyncio
import os
import shutil
import signal
import sys
from contextlib import suppress
from pathlib import Path

from agent.sandbox.production import policy

HOME = Path(__file__).resolve().parent
ENGINE = policy.HOME / "engine"
STEPS = ("extract", "compose", "restore", "verify", "assemble", "reopen")


class InvalidSkin(ValueError):
    """An isolated native readback rejected the binding."""


def available(root: Path) -> bool:
    app = root / "exchange"
    return (
        policy.compatible(root)
        and not app.is_symlink()
        and (app / "bin/python").is_file()
        and any(app.glob("lib/python*/site-packages/dcc_mcp_blender/skills/blender-rigging/scripts/inspect_armature.py"))
        and (app / "bin/python").resolve() == (root / "runtime/bin/python").resolve()
        and (app / "pyvenv.cfg").is_file()
        and app.stat().st_uid == os.geteuid()
        and not app.stat().st_mode & 0o022
    )


def fingerprint() -> str:
    files = [HOME / "requirements.lock", *sorted(HOME.glob("*.py"))]
    return policy.digest({"blender": policy.build(), "interchange": {p.name: policy.file_digest(p) for p in files}})


def command(root: Path, work: Path, step: str) -> tuple[list[str], dict[str, str]]:
    if step not in STEPS or not available(root) or work.is_symlink() or not work.is_dir():
        raise ValueError("Unavailable scene exchange")
    venv = root / ("runtime" if step == "extract" else "exchange")
    python = venv / "bin/python"
    exe = python.resolve(strict=True)
    base = exe.parent.parent
    work = work.resolve(strict=True)
    env = {"LANG": "en_US.UTF-8", "HOME": str(work), "TMPDIR": str(work), "BLENDER_USER_RESOURCES": str(work / "user"), "PATH": "/usr/bin:/bin", "PXR_WORK_THREAD_LIMIT": "3", "RAYON_NUM_THREADS": "3"}
    entry = [str(python), "-I", "-B", "-u", str(HOME / "worker.py"), step]
    if sys.platform == "darwin":
        args = ["/usr/bin/sandbox-exec"]
        for key, value in {
            "VENV": venv,
            "LAB": root / "exchange",
            "UPSTREAM": ENGINE if step == "extract" else venv,
            "PYHOME": base,
            "PYTHON": exe,
            "CODE": HOME,
            "SPEC": HOME / "worker.py",
            "MODEL": HOME / "worker.py",
            "OUT": work,
        }.items():
            args.extend(["-D", f"{key}={value}"])
        return [*args, "-f", str(policy.HOME / "macos.sb"), *entry], env
    if sys.platform == "linux" and (bwrap := shutil.which("bwrap")):
        args = [bwrap, "--die-with-parent", "--new-session", "--unshare-all", "--cap-drop", "ALL", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
        for path in (Path("/usr"), Path("/lib"), Path("/lib64"), Path("/etc/ld.so.cache"), venv, base, HOME):
            if path.exists() and path != Path("/"):
                args.extend(["--ro-bind", str(path), str(path)])
        if step == "extract":
            for location in (ENGINE, root / "exchange"):
                args.extend(["--ro-bind", str(location), str(location)])
        return [*args, "--bind", str(work), str(work), "--chdir", str(work), "--", *entry], env
    raise ValueError("Isolation required")


async def invoke(root: Path, work: Path, step: str) -> None:
    cmd, env = command(root, work, step)
    async with asyncio.timeout(180):
        child = await asyncio.create_subprocess_exec(*cmd, cwd=work, env=env, stdin=-3, stdout=-3, stderr=-3, start_new_session=True)
        try:
            code = await child.wait()
        finally:
            if child.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                await child.wait()
        if step == "extract" and code == os.EX_DATAERR:
            raise InvalidSkin
        if code:
            raise ValueError(f"Scene validation failed in {step}")
