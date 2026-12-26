"""Connect Studio's durable jobs to a per-take modern MCP server over stdio."""

import asyncio
import json
import os
import re
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import Client, StdioServerParameters, Tool
from mcp.client.caching import CacheConfig
from mcp.extensions.skills.client import SkillsClientExtension
from mcp.shared.dispatcher import ProgressFnT
from mcp_types import LATEST_PROTOCOL_VERSION

from .choreography import TOOLS
from .policy import HOME, STEPS, VERSION, Json, compatible, digest, guide, sha, skill_digest, valid_identity, worn

PROPOSALS = ("stage_performance", "draft_motion")
INSPECT = ("inspect_scene", "job_status")


class Unavailable(Exception):
    """Only a fixed code crosses the API boundary."""


def _private(parent: Path, name: str) -> Path:
    folder = parent / name
    folder.mkdir(exist_ok=True, mode=0o700)
    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.geteuid() or folder.stat().st_mode & 0o077:
        raise Unavailable
    return folder


def prepare(root: Path, spec: Json, guides: dict[str, bytes], model: bytes | None = None) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", spec["run"]) or not valid_identity(spec) or not compatible(root):
        raise Unavailable
    run = _private(_private(root.resolve(), "runs"), spec["run"])
    if set(guides) != {m["name"] for m in spec["methods"]}:
        raise Unavailable
    for item in spec["methods"]:
        data = guides[item["name"]]
        if len(data) > 16384 or skill_digest(data) != item["digest"]:
            raise Unavailable
        file = run / (item["digest"] + ".md")
        if file.is_symlink():
            raise Unavailable
        if not file.exists():
            with file.open("xb") as stream:
                stream.write(data)
        elif guide(run, item) != data:
            raise Unavailable
    if (sha(model) if model else None) != spec.get("dressed"):
        raise Unavailable
    if model:
        figure = run / "model.glb"
        if figure.is_symlink():
            raise Unavailable
        if not figure.exists():
            partial = figure.with_suffix(".tmp")
            partial.write_bytes(model)
            partial.replace(figure)
        try:
            worn(run, spec["dressed"])
        except ValueError:
            raise Unavailable from None
    manifest = run / "spec.json"
    encoded = json.dumps(spec, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > 131072 or manifest.is_symlink():
        raise Unavailable
    if manifest.exists():
        if manifest.stat().st_size != len(encoded) or manifest.read_bytes() != encoded:
            raise Unavailable
    else:
        partial = manifest.with_suffix(".tmp")
        partial.write_bytes(encoded)
        partial.replace(manifest)
    return run


def discard(root: Path, run: str) -> None:
    if root.is_absolute() and re.fullmatch(r"[a-f0-9]{32}", run) and not (root / "runs").is_symlink():
        item = root / "runs" / run
        if item.is_dir() and not item.is_symlink():
            shutil.rmtree(item)


class Session:
    """Verify skill bytes, schemas, execution scope and receipts before each promotion."""

    def __init__(self, client: Client, spec: Json, path: Path) -> None:
        self.client = client
        self.spec = spec
        self.path = path
        self.tools: dict[str, Tool] = {}
        self.calls: list[str] = []
        self.instructions: dict[str, str] = {}
        self.scene: Json = {}

    def trace(self, name: str | None = None) -> Json:
        methods = self.spec["methods"]
        selected = next((m for m in methods if m["name"] == name or (not name and len(methods) == 1)), None)
        if not selected:
            raise Unavailable
        return {
            "protocol": self.client.protocol_version,
            "skill": selected["name"],
            "version": selected["version"],
            "digest": selected["digest"],
            "considered": [m["name"] for m in methods],
            "engine": self.spec["engine"],
            "build": self.spec["build"],
            "asset": self.spec["asset"],
            "calls": list(self.calls),
        }

    async def discover(self) -> None:
        if self.client.protocol_version != LATEST_PROTOCOL_VERSION or not self.client.server_info or self.client.server_info.version != VERSION:
            raise Unavailable
        reader = self.client.extension(SkillsClientExtension)
        listed = (await reader.list_skills()).skills
        methods = {f"skill://{m['name']}/SKILL.md": m for m in self.spec["methods"]}
        if len(listed) != len(methods) or {item.uri for item in listed} != methods.keys():
            raise Unavailable
        self.calls.append("skills/list")
        for uri, method in methods.items():
            selected = (await reader.get_skill(uri)).skill
            approved = await reader.read_file(selected)
            if selected.uri != uri or approved.content != guide(self.path, method) or not valid_identity(self.spec):
                raise Unavailable
            self.instructions[method["name"]] = approved.content.decode()
            self.calls.extend(["skills/get", "resources/read"])
        expected: tuple[str, ...] = PROPOSALS if self.spec["purpose"] == "plan" else STEPS
        if self.spec.get("intent"):
            if self.spec["purpose"] != "plan" or self.spec["intent"] not in TOOLS:
                raise Unavailable
            expected = (TOOLS[self.spec["intent"]],)
        for tool in (await self.client.list_tools()).tools:
            hints = tool.annotations
            if (
                not tool.output_schema
                or not hints
                or hints.open_world_hint is not False
                or hints.destructive_hint is not False
                or not hints.idempotent_hint
                or hints.read_only_hint != (tool.name not in STEPS)
            ):
                raise Unavailable
            if (tool.meta or {}).get("fastmcp", {}).get("version") != VERSION or tool.name in self.tools:
                raise Unavailable
            self.tools[tool.name] = tool
        if set(self.tools) != set(expected + INSPECT):
            raise Unavailable
        self.calls.append("tools/list")
        self.scene = await self.call("inspect_scene")
        if self.scene.get("source") != digest(self.spec["source"]) or any(self.scene.get(k) != self.spec[k] for k in ("asset", "methods", "engine", "build", "purpose", "format")):
            raise Unavailable

    async def call(self, name: str, args: Json | None = None, progress: ProgressFnT | None = None) -> Json:
        if name not in self.tools:
            raise Unavailable
        try:
            response = await self.client.call_tool(name, arguments=args or {}, progress_callback=progress, read_timeout_seconds=870 if name == "render_frames" else 120)
        except Exception as exc:
            # Normalize transport/protocol failures at the private process boundary.
            # Cancellation continues to propagate as a BaseException.
            raise Unavailable from exc
        value = response.structured_content
        if response.is_error or not value or value.get("run") != self.spec["run"] or value.get("stage") != name or not isinstance(value.get("result"), dict):
            raise Unavailable
        result = value["result"]
        if name in STEPS and (result.get("scope") != digest(self.spec) or not re.fullmatch("[0-9a-f]{64}", result.get("digest", ""))):
            raise Unavailable
        self.calls.append(name)
        return result


@asynccontextmanager
async def connect(root: Path, spec: Json, guides: dict[str, bytes], model: bytes | None = None) -> AsyncIterator[Session]:
    problem: Exception | None = None
    try:
        path = await asyncio.to_thread(prepare, root, spec, guides, model)
        server = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-B", str(HOME / "bridge.py")],
            cwd=path,
            env={"HOME": str(path), "TMPDIR": str(path), "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin", "FASTMCP_LOG_LEVEL": "CRITICAL", "FASTMCP_ENABLE_RICH_LOGGING": "false"},
        )
        async with Client(
            server,
            extensions=[SkillsClientExtension()],
            mode="auto",
            read_timeout_seconds=18,
            cache=CacheConfig(partition=spec["run"], target_id=spec["build"]),
            validate_tool_results=True,
        ) as client:
            session = Session(client, spec, path)
            await session.discover()
            try:
                yield session
            except Exception as exc:
                # Do not let a transport TaskGroup turn a domain failure into an ExceptionGroup.
                problem = exc
    except Exception as exc:
        raise Unavailable from exc
    if problem:
        raise problem
