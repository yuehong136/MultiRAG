"""Run Blender Lab's stdio server with a private, inherited add-on connection."""

import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, sys.argv[1])

import blmcp
from blmcp.tools_helpers import connection


def main() -> None:
    source, runtime, *scope = sys.argv[1:]
    sys.argv[:] = ["blender-mcp", "--transport", "stdio"]
    server, child = socket.socketpair()
    serial = threading.Lock()
    script = Path(__file__).with_name("lab_addon.py")
    worker = subprocess.Popen([runtime, "-I", "-B", "-u", str(script), source, *scope, str(child.fileno())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, pass_fds=(child.fileno(),))
    child.close()
    server.settimeout(840)

    def send(code: str, strict_json: bool) -> dict[str, object]:
        # Preserve Blender's null-delimited request and response framing. This channel has no address to open.
        if not strict_json and code != "from execute import authorized\nresult=authorized()":
            raise PermissionError("Only the approved recipe can run")
        message = json.dumps({"type": "execute", "code": code, "strict_json": strict_json}).encode() + b"\x00"
        with serial:
            server.sendall(message)
            data = bytearray()
            while not data.endswith(b"\x00"):
                if len(data) > 2 << 20 or not (chunk := server.recv(65536)):
                    raise ConnectionError("No Blender receipt")
                data.extend(chunk)
            response = json.loads(data[:-1])
            if not isinstance(response, dict):
                raise ConnectionError("Invalid Blender receipt")
            return response

    # Upstream registers its tools after main() is called. Bind the local transport before discovery.
    connection.send_code = send
    try:
        blmcp.main()
    finally:
        server.close()
        try:
            worker.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()


if __name__ == "__main__":
    os.umask(0o077)
    main()
