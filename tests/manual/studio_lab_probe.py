"""Offline upgrade gate for Blender Lab. Run against a private test install, never the API's active root.

Use python -m tests.manual.studio_lab_probe ROOT [--upstream]. Compare the same signed-off
source archive, Python environments, Blender recipe and original asset, with no tenant data.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import tarfile
from importlib.metadata import distributions, version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from mcp_types import LATEST_PROTOCOL_VERSION
from PIL import Image

from agent.sandbox.production import install_lab, lab, policy, runner
from api.media.studio_blocking import REST, Performance
from mcp import Client, StdioServerParameters

Json = dict[str, Any]
SAMPLE = Path(__file__).resolve().parents[2] / "api/media/lan/lan-1.glb"


def specimen() -> Json:
    """Use three real frames with elbow deformation, a moving camera and a variable lens."""
    tracks = {
        key: [{"frame": n, "value": v, "ease": "linear"} for n, v in enumerate(values)]
        for key, values in {"liftL": [10, 30, 43], "bendL": [10, 22, 51], "distance": [510, 481, 445], "lens": [41, 44, 48]}.items()
    }
    source = Performance.model_validate(
        {
            "version": "performance/1",
            "rig": "lan/1",
            "frames": 3,
            "set": "terrace",
            "prop": "left",
            "look": {"palette": "jade", "scarf": True, "armor": True, "height": 100, "shoulders": 100, "face": 100, "hair": 100},
            "bind": {},
            "pins": [],
            "tracks": tracks,
        }
    )
    return {
        "source": source.model_dump(),
        "profile": {"rig": source.rig, "prefix": "Lan", "probe": "Suit"},
        "quality": "review",
        "format": "wide",
        "rest": REST,
        "asset": policy.file_digest(SAMPLE),
        "engine": policy.ENGINE,
    }


def unmodified(archive: Path, folder: Path) -> Path:
    """Only use the same local source verified by the installer. No network or branch input."""
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != install_lab.CHECKSUM:
            raise ValueError("Unreviewed Lab archive")
        stream.seek(0)
        with tarfile.open(fileobj=stream) as bundle:
            bundle.extractall(folder, filter="data")
    base = folder / "blender_mcp"
    target = folder / "original"
    target.mkdir()
    for part in ("mcp/blmcp", "addon/blender_mcp_addon"):
        shutil.copytree(base / part, target / Path(part).name)
    return target


def files(directory: Path) -> dict[Path, str]:
    result = {}
    for tree in ("blmcp", "blender_mcp_addon"):
        for item in (directory / tree).rglob("*"):
            if item.is_symlink():
                raise ValueError("Linked files are not allowed in the comparison")
            if item.is_file() and "__pycache__" not in item.parts:
                result[item.relative_to(directory)] = policy.file_digest(item)
    return result


async def catalog(command: list[str], env: dict[str, str], folder: Path) -> Json:
    spec = StdioServerParameters(command=command[0], args=command[1:], cwd=folder, env=env)
    async with Client(spec, mode="auto", read_timeout_seconds=45, validate_tool_results=True) as client:
        if not client.server_info or client.server_info.name != "blender-mcp" or client.protocol_version != LATEST_PROTOCOL_VERSION:
            raise ValueError("Lab did not negotiate the current protocol")
        tools = {t.name: t for t in (await client.list_tools()).tools}
        if not lab.REQUIRED <= tools.keys():
            raise ValueError("Required Lab tools missing")
        execute = tools["execute_blender_code"].annotations
        inspect = tools["get_object_detail_summary"].annotations
        if not execute or execute.destructive_hint is not True or not inspect or inspect.read_only_hint is not True:
            raise ValueError("Unexpected tool annotations")
        for name, query in (("search_api_docs", "Armature"), ("search_manual_docs", "Inverse Kinematics")):
            reply = await client.call_tool(name, {"query": query, "max_results": 1})
            if reply.is_error or not reply.structured_content or not reply.structured_content.get("hits"):
                raise ValueError("Missing offline Blender docs")
        return {"protocol": client.protocol_version, "tools": len(tools), "resources": len((await client.list_resources()).resources)}


def verify(folder: Path) -> Json:
    rig, motion, frames, glb = (policy.receipt_file(folder / (stage + ".json")) for stage in policy.STEPS)
    if rig["bones"] != 56 or rig["vertices"] != 69240 or glb["joints"] != rig["bones"] or glb["lens_keys"] != 3:
        raise ValueError("Skeleton or animated projection failed")
    if motion["elbow_vertices"] <= 0 or [p["frame"] for p in motion["probes"]] != [0, 1, 2]:
        raise ValueError("Missing deformation probes")
    for key in ("wrist", "camera"):
        if len({tuple(p[key]) for p in motion["probes"]}) != 3:
            raise ValueError("Expected wrist and camera movement")
    if frames["completed"] != 3 or frames["produced"] != 3 or frames["engine"] != "CYCLES":
        raise ValueError("Incomplete Cycles pass")
    hashes = set()
    for index in range(3):
        with Image.open(folder / "frames" / f"{index:04d}.jpg", formats=("JPEG",)) as frame:
            if frame.size != (frames["width"], frames["height"]):
                raise ValueError("Wrong gate")
            hashes.add(hashlib.sha256(frame.convert("RGB").tobytes()).hexdigest())
    if len(hashes) != 3 or not (folder / "Scene.blend").stat().st_size or (folder / "Scene.glb").stat().st_size != glb["glb_bytes"]:
        raise ValueError("Repeated frame or incomplete file")
    return {"bones": rig["bones"], "vertices": rig["vertices"], "frames": len(hashes), "lens_keys": glb["lens_keys"], "glb": policy.file_digest(folder / "Scene.glb")}


def frame_proof(path: Path) -> tuple[str, str]:
    # Cycles injects variable work timings even with visible render stamps off.
    # Require equality of the decoded image AND of every byte outside those COMs.
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != path.with_suffix(".sha256").read_text("ascii"):
        raise ValueError("Invalid frame checkpoint")
    timings = rb"Blender:cycles\.ViewLayer\.(?:total|render|synchronization)_time:[0-9:.]+"
    with Image.open(path, formats=("JPEG",)) as frame:
        pixels = frame.convert("RGB").tobytes()
        for segment, data in getattr(frame, "applist", ()):
            if segment == "COM" and re.fullmatch(timings, data):
                marker = b"\xff\xfe" + (len(data) + 2).to_bytes(2, "big") + data
                payload = payload.replace(marker, b"", 1)
    return hashlib.sha256(pixels).hexdigest(), hashlib.sha256(payload).hexdigest()


async def verify_repair(command: list[str], env: dict[str, str], work: Path) -> Json:
    # Truncate only our disposable middle frame. Its sidecar must no longer match.
    pictures = [work / "frames" / f"{frame:04d}.jpg" for frame in range(3)]
    for path in pictures:
        if path.is_symlink() or path.resolve().parent != work / "frames" or path.stat().st_nlink != 1:
            raise ValueError("Unexpected frame path")
    previous = [frame_proof(path) for path in pictures]
    edges = (pictures[0], pictures[2])
    before = [(p.stat().st_mtime_ns, policy.file_digest(p)) for p in edges]
    middle = policy.file_digest(pictures[1])
    pictures[1].write_bytes(b"cut short")
    await lab.run(command, env, work, "render_frames", "Lan_Rig")
    run = policy.receipt_file(work / "render_frames.json")
    if run["cached"] != 2 or run["produced"] != 1 or before != [(p.stat().st_mtime_ns, policy.file_digest(p)) for p in edges]:
        raise ValueError("Expected one new frame")
    if previous != [frame_proof(path) for path in pictures]:
        raise ValueError("Restored frames differ")
    return {"cached": run["cached"], "produced": run["produced"], "identical_rgb": len(previous), "timings_changed": middle != policy.file_digest(pictures[1])}


async def probe(root: Path, upstream: bool, report: Json) -> None:
    if not policy.compatible(root):
        raise ValueError("Use a complete, isolated test runtime")
    packages = distributions(path=[str(p) for p in (root / "lab/lib").glob("python*/site-packages")])
    report.update(server_sdk=next(d.version for d in packages if d.name == "mcp"), sdk=version("mcp"), bpy=policy.ENGINE, ref=install_lab.COMMIT)
    with runner.exclusive(root), TemporaryDirectory(dir=root, prefix="probe-") as tmp:
        scratch = Path(tmp)
        spec = scratch / "job.json"
        spec.write_text(json.dumps(specimen()), encoding="utf8")
        work = scratch / "out"
        work.mkdir()
        distribution = root / install_lab.DISTRIBUTION
        report["stage"] = "source"
        source = unmodified(root / "lab.tar.gz", scratch)
        if not upstream:
            install_lab.migrate(source / "blmcp")
            if files(source) != files(distribution):
                raise ValueError("Installed Lab files differ from the approved SDK migration")
        render = None
        for step in policy.STEPS:
            command, env = runner.isolate(root, spec, work, step)
            if upstream:
                # Change only the source mapped by the sandbox and passed to lab_stdio.
                paths = {str(distribution): str(source), f"UPSTREAM={distribution}": f"UPSTREAM={source}"}
                command = [paths.get(arg, arg) for arg in command]
                if str(source) not in command:
                    raise ValueError("Could not select the reviewed source")
            if step == "build_character":
                report["stage"] = "discovery"
                report.update(await catalog(command, env, work))
            report["stage"] = step
            proof = await lab.run(command, env, work, step, "Lan_Rig")
            report.setdefault("calls", {})[step] = proof["calls"]
            if step == "render_frames":
                render = command, env
        report["stage"] = "readback"
        report.update(verify(work))
        if render is None:
            raise ValueError("Missing Cycles call")
        report["stage"] = "repair"
        report["repair"] = await verify_repair(*render, work)
    report.update(stage="complete", passed=True)


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--upstream", action="store_true", help="Probe the unmodified Lab archive instead of the installed SDK port.")
    args = parser.parse_args()
    report: Json = {"passed": False, "stage": "runtime", "source": "upstream" if args.upstream else "installed"}
    try:
        async with asyncio.timeout(360):
            await probe(args.root.resolve(strict=True), args.upstream, report)
    except Exception as exc:
        report["error"] = type(exc).__name__
    print(json.dumps(report, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(asyncio.run(main()))
