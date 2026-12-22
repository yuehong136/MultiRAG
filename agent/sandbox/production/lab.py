"""The Lab process is private. All tool names and arguments below are chosen by the host."""

import json
import shutil
from pathlib import Path

from mcp import Client, StdioServerParameters
from mcp_types import LATEST_PROTOCOL_VERSION

from .install_lab import COMMIT
from .policy import MAX_FRAMES, Json, file_digest, receipt_file

RECIPE = "from execute import authorized\nresult=authorized()"
REQUIRED = {"execute_blender_code", "get_blendfile_summary_datablocks", "get_object_detail_summary", "render_viewport_to_path", "search_api_docs", "search_manual_docs"}


async def _once(command: list[str], env: dict[str, str], folder: Path, step: str, armature: str) -> Json:
    server = StdioServerParameters(command=command[0], args=command[1:], cwd=folder, env=env)
    calls: list[str] = []
    async with Client(server, mode="auto", read_timeout_seconds=45, validate_tool_results=True) as client:
        if not client.server_info or client.server_info.name != "blender-mcp" or client.protocol_version != LATEST_PROTOCOL_VERSION:
            raise RuntimeError("Unexpected upstream")
        tools = {item.name for item in (await client.list_tools()).tools}
        if not tools >= REQUIRED:
            raise RuntimeError("Incompatible Blender Lab revision")

        async def checked(name: str, /, **args: str) -> Json:
            reply = await client.call_tool(name, args, read_timeout_seconds=800 if step == "render_frames" else 95)
            data = reply.structured_content
            if reply.is_error or not data or data.get("status") != "ok" or not isinstance(data.get("result"), dict) or data["result"].get("status", "ok") != "ok":
                raise RuntimeError("No valid Blender Lab result")
            calls.append(name)
            return data["result"]

        result = await checked("execute_blender_code", code=RECIPE)
        if result != receipt_file(folder / (step + ".json")):
            raise RuntimeError("Blender Lab output does not match the requested take")
        summary = await checked("get_blendfile_summary_datablocks")
        detail = await checked("get_object_detail_summary", name=armature)
        counts = summary["datablock_counts"]
        if counts.get("armatures") != 1 or detail.get("type") != "ARMATURE" or detail.get("name") != armature or not counts.get("meshes"):
            raise RuntimeError("Incomplete rig")
        if step != "build_character" and counts.get("cameras") != 1:
            raise RuntimeError("Camera not present")
        proof: Json = {
            "server": client.server_info.name,
            "ref": COMMIT,
            "tools": len(tools),
            "transport": "stdio+socketpair",
            "protocol": client.protocol_version,
            "calls": calls,
            "armature": armature,
            "data": {k: counts.get(k, 0) for k in ("armatures", "cameras", "lights", "meshes", "actions", "materials")},
        }
        if step == "animate_scene":
            shot = await checked("render_viewport_to_path", output_path="Camera.jpg")
            still = Path(shot["filepath"]).resolve(strict=True)
            if not still.is_relative_to(folder.resolve()) or still.name != "Camera.jpg" or not 0 < still.stat().st_size < 4 << 20:
                raise RuntimeError("Unexpected Blender Lab render")
            raw = still.read_bytes()
            if not raw.startswith(b"\xff\xd8") or any(key in raw for key in (b"Blender:File:", b"Blender:Host", str(folder.resolve()).encode())):
                raise RuntimeError("Unsafe Blender Lab poster metadata")
            dest = folder / "Camera.jpg"
            shutil.copyfile(still, dest)
            proof["poster"] = file_digest(dest)
        return proof


async def run(command: list[str], env: dict[str, str], folder: Path, step: str, armature: str) -> Json:
    if step != "render_frames":
        return await _once(command, env, folder, step, armature)
    # One overall MCP deadline and one exclusive project lease cover all the
    # private Lab sessions. Each collects evidence before the next one starts.
    marker = folder / "render_frames.json"
    scene = folder / "Scene.blend"
    identity = file_digest(scene)
    passes: list[Json] = []
    calls: list[str] = []
    previous = 0
    made = 0
    expected: tuple[int, ...] | None = None
    for _ in range(8):
        lab = await _once(command, env, folder, step, armature)
        result = receipt_file(marker)
        total, done, fresh = result["frames"], result["completed"], result["produced"]
        header = (total, result["width"], result["height"], result["samples"])
        if (
            any(type(value) is not int for value in (*header, done, fresh, result["cached"], result["cpu_ms"]))
            or result["cpu_ms"] < 0
            or not 1 <= total <= MAX_FRAMES
            or result["engine"] != "CYCLES"
            or expected is not None
            and header != expected
            or not 0 <= fresh <= min(32, done - previous)
            or not previous < done <= total
            or fresh == 0
            and done != total
            or result["cached"] != done - fresh
            or file_digest(scene) != identity
        ):
            raise ValueError("Invalid Lab frame checkpoint")
        expected = header
        calls.extend(lab["calls"])
        passes.append({"done": done, "produced": fresh, "cpu_ms": result["cpu_ms"]})
        made += fresh
        previous = done
        if done == total:
            # A previous pass in this invocation is not a reused frame. Count
            # only frames restored from an earlier interrupted invocation.
            summary = {**result, "produced": made, "cached": total - made, "passes": passes, "cpu_ms": sum(p["cpu_ms"] for p in passes)}
            temp = marker.with_suffix(".assembled")
            if temp.is_symlink():
                raise ValueError("Invalid summary path")
            temp.write_text(json.dumps(summary, allow_nan=False), encoding="utf8")
            temp.replace(marker)
            return {**lab, "calls": calls}
    raise TimeoutError("Frame budget exhausted")
