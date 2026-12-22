"""Operator-side Docker adapter. Not imported by the API. No user-supplied command line."""

import asyncio
from contextlib import suppress
import re
import shutil
import tempfile
from pathlib import Path
from typing import Literal

from agent.sandbox.studio.protocol import LIMIT, Launch, Profile, Toolchain

# Empty private mounts for each invocation. Even verification cannot read the source package.
LIMITS = (
    "--pull=never",
    "--read-only",
    "--network",
    "none",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--pids-limit=128",
    "--memory=1536m",
    "--memory-swap=1536m",
    "--cpus=2",
    "--ulimit=core=0:0",
    "--ulimit=nofile=768:768",
    "--ulimit=fsize=268435456:268435456",
    "--ipc=private",
    "--shm-size=128m",
    "--tmpfs=/tmp:rw,nosuid,noexec,nodev,size=512m,mode=1777",
    "--tmpfs=/out:rw,nosuid,noexec,nodev,size=24m,uid=65532,gid=65532,mode=0700",
    "--user",
    "65532:65532",
    "-e",
    "HOME=/tmp",
    "-e",
    "XDG_CONFIG_HOME=/tmp/config",
    "-e",
    "XDG_CACHE_HOME=/tmp/cache",
    "--log-driver=none",
)
LABEL = "cairvo.studio.registry"
Stage = Literal["probe", "run", "verify"]


class Unavailable(Exception):
    pass


async def _read(stdout: asyncio.StreamReader, limit: int) -> bytes:
    result = bytearray()
    while chunk := await stdout.read(65536):
        result.extend(chunk)
        if len(result) > limit:
            raise Unavailable
    return bytes(result)


async def _feed(process: asyncio.subprocess.Process, data: bytes) -> None:
    if process.stdin:
        process.stdin.write(data)
        await process.stdin.drain()
        process.stdin.close()


async def execute(args: list[str], home: Path, data: bytes | None = None, limit: int = 8192) -> bytes:
    """Explicit environment, binary output limit, no shell, no program logs to the host."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin"},
        cwd=home,
    )
    try:
        if proc.stdout is None:
            raise Unavailable
        async with asyncio.TaskGroup() as tasks:
            if data is not None:
                tasks.create_task(_feed(proc, data))
            response = tasks.create_task(_read(proc.stdout, limit))
        if await proc.wait() != 0:
            raise Unavailable
        return response.result()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()


def stage_input(root: Path, grant: Launch) -> Path:
    # Mount this leaf only. The worker owns the private parent. Neither symlinks nor
    # caller-specified mount locations are accepted. Re-parse before writing any paths.
    launch = Launch.model_validate_json(grant.model_dump_json())
    path = Path(tempfile.mkdtemp(prefix="input-", dir=root))
    try:
        package = path / "package"
        scripts = package / "scripts"
        scripts.mkdir(parents=True)
        for name, source in launch.files.items():
            item = package / name
            item.write_bytes(source.encode())
            item.chmod(0o444)
        spec = path / "spec.json"
        spec.write_bytes(launch.spec.model_dump_json().encode())
        spec.chmod(0o444)
        for folder in (scripts, package, path):
            folder.chmod(0o755)
        return path
    except BaseException:
        shutil.rmtree(path)
        raise


class Docker:
    def __init__(self, root: Path, registry: str, endpoint: str, image: str) -> None:
        binary = shutil.which("docker")
        if not binary or not re.fullmatch(r"sha256:[a-f0-9]{64}", image) or not re.fullmatch(r"[a-f0-9]{32}", registry):
            raise Unavailable
        if not endpoint.startswith("unix:///") or not Path(endpoint[7:]).is_socket() or any(c in str(root) for c in ',"\r\n'):
            raise Unavailable
        self.root = root
        self.image = image
        self.home = root / "empty"
        self.home.mkdir(mode=0o700, exist_ok=True)
        if self.home.is_symlink() or any(self.home.iterdir()):
            raise Unavailable
        self.label = f"{LABEL}={registry}"
        self.prefix = [binary, "--config", str(self.home), "--host", endpoint]

    async def _cli(self, *args: str) -> bytes:
        async with asyncio.timeout(8):
            return await execute([*self.prefix, *args], self.home)

    async def reap(self) -> None:
        ids = (await self._cli("ps", "-a", "--no-trunc", "-q", "--filter", f"label={self.label}")).decode().split()
        for cid in ids:
            if not re.fullmatch("[a-f0-9]{64}", cid):
                raise Unavailable
            await self._cli("rm", "-f", "-v", cid)

    def clean_inputs(self) -> None:
        for path in self.root.glob("input-*"):
            if re.fullmatch(r"input-[a-z0-9_]{8}", path.name) and path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)

    async def _invoke(self, stage: Stage, profile: Profile, *, source: Path | None = None, candidate: bytes | None = None) -> bytes:
        command = ["create", *LIMITS, "--label", self.label]
        if source:
            command.extend(["--mount", f"type=bind,source={source},target=/input,readonly,bind-recursive=disabled"])
        if candidate is not None:
            command.append("--interactive")
        cid = ""
        try:
            cid = (await self._cli(*command, self.image, stage, profile)).decode().strip()
            if not re.fullmatch("[a-f0-9]{64}", cid):
                raise Unavailable
            start = ["start", "--attach"]
            if candidate is not None:
                start.append("--interactive")
            data = await execute([*self.prefix, *start, cid], self.home, candidate, 8192 if stage == "probe" else LIMIT)
            if not data:
                raise Unavailable
            return data
        finally:
            if re.fullmatch("[a-f0-9]{64}", cid):
                await self._cli("rm", "-f", "-v", cid)
            else:
                await self.reap()

    async def probe(self) -> Toolchain:
        await self.reap()
        await asyncio.to_thread(self.clean_inputs)
        async with asyncio.timeout(20):
            return Toolchain.model_validate_json(await self._invoke("probe", "python"))

    async def render(self, launch: Launch) -> bytes:
        preparation = asyncio.create_task(asyncio.to_thread(stage_input, self.root, launch))
        try:
            path = await asyncio.shield(preparation)
            return await self._invoke("run", launch.approval.case.profile, source=path)
        finally:
            if not preparation.cancelled():
                path = await preparation
                await asyncio.to_thread(shutil.rmtree, path)

    async def verify(self, profile: Profile, candidate: bytes) -> bytes:
        if not 0 < len(candidate) <= LIMIT:
            raise Unavailable
        return await self._invoke("verify", profile, candidate=candidate)
