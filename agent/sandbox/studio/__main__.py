"""Run one dedicated, opt-in Studio evaluator. No network listener or API process Docker bridge."""

import argparse
import asyncio
import fcntl
import os
import socket
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import uvicorn

from agent.sandbox.studio.engine import Docker
from agent.sandbox.studio.journal import Journal
from agent.sandbox.studio.protocol import Environment, Permit, Provider
from agent.sandbox.studio.server import app_for
from agent.sandbox.studio.worker import Worker


@contextmanager
def reserve(root: Path) -> Iterator[Path]:
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("Choose a dedicated absolute path")
    root.mkdir(mode=0o700, exist_ok=True)
    root = root.resolve(strict=True)
    if root.stat().st_uid != os.getuid() or stat.S_IMODE(root.stat().st_mode) != 0o700:
        raise ValueError("Worker root must be private")
    marker = root / ".studio-render-v1"
    if not marker.exists() and any(root.iterdir()):
        raise ValueError("Choose a new directory")
    with marker.open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        target = root / "render.sock"
        if target.is_socket() and not target.is_symlink():
            target.unlink()
        if target.exists() or target.is_symlink() or len(os.fsencode(target)) > 100:
            raise ValueError("Choose a short dedicated socket path")
        yield target


async def serve(target: Path, engine: str, image: str, allowed: list[Permit]) -> None:
    state = target.parent / "private"
    state.mkdir(mode=0o700, exist_ok=True)
    journal = Journal(state)
    adapter = Docker(state, journal.identity, engine, image)
    env = Environment(image=image, registry=journal.identity, tools=await adapter.probe())
    worker = Worker(Provider(environment=env, allowed=allowed), journal, adapter)
    config = uvicorn.Config(
        app_for(worker),
        workers=1,
        access_log=False,
        log_level="warning",
        loop="asyncio",
        ws="none",
        proxy_headers=False,
        server_header=False,
        limit_concurrency=24,
        timeout_keep_alive=2,
        timeout_graceful_shutdown=15,
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(target))
        target.chmod(0o600)
        try:
            await uvicorn.Server(config).serve(sockets=[server])
        finally:
            target.unlink(missing_ok=True)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--engine", required=True, help="Local unix:/// Docker endpoint")
    p.add_argument("--image", required=True, help="Full reviewed sha256 image ID")
    p.add_argument("--allow-python", action="append", default=[], metavar="DIGEST")
    p.add_argument("--allow-remotion", action="append", default=[], metavar="DIGEST")
    opts = p.parse_args()
    allowed = [Permit(profile="python", digest=d) for d in opts.allow_python] + [Permit(profile="remotion", digest=d) for d in opts.allow_remotion]
    if not 1 <= len(allowed) <= 32 or len({a.digest for a in allowed}) != len(allowed):
        p.error("Specify 1–32 distinct reviewed package digests")
    os.umask(0o077)
    with reserve(opts.root) as target:
        asyncio.run(serve(target, opts.engine, opts.image, allowed))


if __name__ == "__main__":
    main()
