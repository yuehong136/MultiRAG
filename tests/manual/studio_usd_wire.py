"""Probe the upstream server in a disposable Linux container with --network none.
Mount one verified Studio scene as /data (read-only). Never start it on a host.
"""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from dcc_mcp_openusd.server import OpenUsdMcpServer

from mcp import Client


async def probe(url: str, scene: Path) -> None:
    async with Client(url, mode="auto", read_timeout_seconds=15) as client:
        page = await client.list_tools()
        names = {t.name for t in page.tools}
        pages = 1
        while page.next_cursor and pages < 12:
            page = await client.list_tools(cursor=page.next_cursor)
            names.update(t.name for t in page.tools)
            pages += 1
        tool = "set_variant_selection"
        if page.next_cursor or tool not in names or not client.server_info or client.server_info.name != "dcc-mcp-openusd":
            raise RuntimeError("No typed DCC tool")
        result = await client.call_tool(tool, {"stage_file": str(scene), "prim_path": "/Stage", "variant_set_name": "Wardrobe", "variant_name": "Unarmored"})
        if result.is_error or not result.content or not json.loads(result.content[0].text)["success"]:
            raise RuntimeError("DCC variant failed")
        print(
            json.dumps(
                {"protocol": client.protocol_version, "mcp": version("mcp"), "adapter": version("dcc-mcp-openusd"), "core": version("dcc-mcp-core"), "pages": pages, "tools": len(names), "tool": tool}
            )
        )


def readback(scene: Path) -> None:
    from pxr import Usd, UsdGeom

    stage = Usd.Stage.Open(str(scene))
    choice = stage.GetDefaultPrim().GetVariantSet("Wardrobe").GetVariantSelection()
    hidden = [p for p in stage.Traverse() if p.IsA(UsdGeom.Mesh) and UsdGeom.Imageable(p).ComputeVisibility() == "invisible"]
    if choice != "Unarmored" or not hidden:
        raise RuntimeError("DCC did not persist the edit")
    print(json.dumps({"reopened": choice, "invisible": len(hidden)}))


def main() -> None:
    interfaces = {p.parent.name for p in Path("/sys/class/net").glob("*/flags") if int(p.read_text().strip(), 16) & 1}
    if not Path("/.dockerenv").exists() or os.geteuid() == 0 or interfaces != {"lo"} or len(Path("/proc/net/route").read_text().splitlines()) != 1:
        raise RuntimeError("Use an isolated, unprivileged, offline container")
    if len(sys.argv) > 1:
        readback(Path("Scene.usda").resolve())
        return
    with TemporaryDirectory() as folder:
        dest = Path(folder)
        for name in ("Scene.usda", "Shot.usdc"):
            shutil.copyfile(Path("/data") / name, dest / name)
        server = OpenUsdMcpServer(
            port=19177, registry_dir=str(dest / "registry"), project_dir=folder, enable_gateway_failover=False, enable_telemetry=False, enable_file_logging=False, enable_job_persistence=False
        )
        server.register_builtin_actions(include_bundled=False)
        if not server.load_skill("openusd-composition"):
            raise RuntimeError("No composition adapter")
        server.start()
        try:
            asyncio.run(probe(server.mcp_url, dest / "Scene.usda"))
            subprocess.run([sys.executable, str(Path(__file__).resolve()), "readback"], cwd=folder, check=True, timeout=20)
        finally:
            server.stop()


if __name__ == "__main__":
    main()
