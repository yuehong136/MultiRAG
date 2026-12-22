"""Install a verified checkout of the Blender Foundation Lab stdio tools in a private operator runtime."""

import argparse
import hashlib
import shutil
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

COMMIT = "dbbf836ad4b1025f14a2b3b504c43903f39e0b04"
SOURCE = f"https://projects.blender.org/api/v1/repos/lab/blender_mcp/archive/{COMMIT}.tar.gz"
CHECKSUM = "5e6865acb5fbe0b2d63af15fa1179ae0616f39fad3ab5dedf193849bc8681824"


def migrate(entry: Path) -> None:
    """Update the official server's Python SDK imports on the installed copy only."""
    for file in entry.rglob("*.py"):
        raw = file.read_text(encoding="utf8")
        data = raw.replace("mcp.server.fastmcp import FastMCP", "mcp.server.mcpserver import MCPServer")
        data = data.replace("mcp.types import ToolAnnotations", "mcp_types import ToolAnnotations")
        data = data.replace("mcp: FastMCP", "mcp: MCPServer").replace("mcp = FastMCP(", "mcp = MCPServer(")
        if data != raw:
            file.write_text("# Modified for MCP Python SDK 2 by Cairvo Studio. See CAIRVO.txt.\n" + data, encoding="utf8")


def install(root: Path, archive: Path) -> None:
    if not root.is_absolute() or not root.is_dir() or root.stat().st_mode & 0o022:
        raise ValueError("Supply a private absolute runtime root")
    dest = root / ("lab-" + COMMIT)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != CHECKSUM:
            raise ValueError("Blender Lab archive does not match the reviewed revision")
    if dest.exists():
        raise FileExistsError("Runtime already installed")
    with TemporaryDirectory(dir=root) as tmp:
        with tarfile.open(archive) as repo:
            repo.extractall(tmp, filter="data")
        source = Path(tmp) / "blender_mcp"
        out = Path(tmp) / "runtime"
        out.mkdir(mode=0o700)
        for subdir in ("mcp/blmcp", "addon/blender_mcp_addon"):
            shutil.copytree(source / subdir, out / Path(subdir).name)
        shutil.copy(source / "LICENSE", out / "LICENSE")
        shutil.copy(source / "readme.md", out / "readme.md")
        migrate(out / "blmcp")
        (out / "CAIRVO.txt").write_text(
            f"Blender Authors, GPL-3.0-or-later.\nSource {SOURCE}\n"
            "Cairvo Studio migration from FastMCP to MCPServer for Python SDK 2. Only stdio is supported.\n"
            "No bundled Skill, third-party service or internet connection is required.\n",
            encoding="utf8",
        )
        out.replace(dest)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("archive", type=Path, help=SOURCE)
    args = cli.parse_args()
    install(args.root, args.archive)
