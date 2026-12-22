"""Private socket-pair endpoint for the official Blender Lab background add-on."""

import os
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, sys.argv[1])

import blender_mcp_addon
import bpy
from blender_mcp_addon import mcp_to_blender_server as addon


def main() -> None:
    import execute

    if not bpy.app.background or bpy.app.version != (5, 3, 1):
        raise RuntimeError("A background Blender runtime is required")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    blender_mcp_addon.register()
    try:
        execute.selection = (sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]))
        with socket.socket(fileno=int(sys.argv[5])) as channel:
            while addon._handle_blocking_client(channel.dup()):
                if not os.getppid() or os.getppid() == 1:
                    break
    finally:
        blender_mcp_addon.unregister()


if __name__ == "__main__":
    main()
