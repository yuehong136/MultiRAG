"""Opt-in isolated Chrome/Playwright acceptance with a loopback model.

Run with MULTIRAG_BROWSER_EXECUTABLE_PATH and MULTIRAG_BROWSER_EVIDENCE pointing to owned paths.
Uses no provider credentials or user browser profile. SQL/MinIO acceptance lives
in tests/integration/test_browser_component_files.py.
"""

import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil

from agent.browser_runtime import BrowserModel
from agent.component.browser import Browser, BrowserParam


def main() -> None:
    root = Path(os.environ["MULTIRAG_BROWSER_EVIDENCE"])
    root.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {"root": str(root), "port": None, "actions": [], "uploads": [], "downloads": 0}
    manifest = root / "chromium.json"
    mode = {"value": "actions", "step": 0}
    received, release = threading.Event(), threading.Event()
    upload = root / "upload.txt"
    upload.write_bytes(b"browser input bytes")

    def save() -> None:
        manifest.write_text(json.dumps(record, indent=2))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def reply(self, body: bytes, mime: str = "text/html") -> None:
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            if mime == "application/octet-stream":
                self.send_header("Content-Disposition", 'attachment; filename="report.txt"')
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:
            if self.path.startswith("/download"):
                record["downloads"] += 1
                self.reply(b"browser download bytes", "application/octet-stream")
            else:
                self.reply(b"""<!doctype html><title>Controlled browser</title>
                <input type="password" value="must-not-leave">
                <input type="file" id="upload" aria-label="Owned upload">
                <a href="/download" download="report.txt">Download report</a>
                <script>
                const show = (s) => document.body.append(Object.assign(document.createElement("p"),{textContent:s}));
                const send = body => fetch("/uploaded",{method:"POST",body});
                const value = localStorage.getItem("actor");
                show("profile="+value);
                document.querySelector("#upload").onchange = async (e)=>{
                    await send(await e.target.files[0].arrayBuffer());
                    localStorage.setItem("actor","G");show("received");
                }
                </script>""")

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path == "/uploaded":
                record["uploads"].append(body.decode())
                self.reply(b"ok", "text/plain")
                return
            request = json.loads(body)
            assert "must-not-leave" not in json.dumps(request)
            assert str(root) not in json.dumps(request) and request["parallel_tool_calls"] is False
            assert self.path == "/v1/responses" and request["store"] is False and "temperature" not in request
            snapshot = json.loads(request["input"][-1]["content"])
            step = mode["step"]
            mode["step"] += 1
            if mode["value"] == "cancel":
                received.set()
                release.wait(30)
            action, params = "Finish", {"success": True, "text": "controlled browser complete"}
            if step == 0:
                action, params = "Navigate", {"url": f"http://127.0.0.1:{port}/"}
            elif mode["value"] == "actions" and step == 1:
                ref = next(item["ref"] for item in snapshot["items"] if item.get("name") == "Owned upload")
                action, params = "Upload", {"ref": ref, "file_index": 0}
            elif mode["value"] == "actions" and step == 2:
                ref = next(item["ref"] for item in snapshot["items"] if item.get("name") == "Download report")
                action, params = "Interact", {"ref": ref, "action": "download"}
            elif mode["value"] in {"same", "other"}:
                expected = "G" if mode["value"] == "same" else "null"
                assert "profile=" + expected in json.dumps(snapshot["items"]), snapshot["items"]
                record["uploads"].append("profile:" + expected)
            record["actions"].append(action)
            call = {"type": "function_call", "id": "fc_controlled", "call_id": "call_controlled", "name": action, "arguments": json.dumps(params), "status": "completed"}
            response = {"id": "resp_controlled", "object": "response", "created_at": 1, "model": request["model"], "output": [call], "status": "completed"}
            self.reply(json.dumps(response).encode(), "application/json")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_port
    record["port"] = port
    save()  # Listener bound, not started; root owns all profile/temp writes.
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    os.environ["MULTIRAG_BROWSER_PROFILE_ROOT"] = str(root / "profiles")

    async def verify() -> None:
        obj = object.__new__(Browser)
        obj._id = "Browser:real"
        obj._param = BrowserParam()
        obj._param.llm_id = "controlled-browser@OpenAI"
        obj._param.max_steps = 6
        obj._canvas = SimpleNamespace(get_tenant_id=lambda: "tenant", artifact_owner_id="actor-A", _id="graph", is_canceled=lambda: False)

        async def build() -> Any:
            return BrowserModel("gpt-6-astra", "loopback-test-only", f"http://127.0.0.1:{port}/v1", 0, 0, "responses")

        obj._build_browser_llm = build
        downloads = root / "downloads"
        downloads.mkdir(exist_ok=True)
        try:
            for value in ("actions", "same", "other"):
                mode.update(value=value, step=0)
                if value == "other":
                    obj._canvas.artifact_owner_id = "actor-B"
                async with obj._profile() as profile:
                    content = await obj._run_browser(f"Visit http://127.0.0.1:{port}/ and perform the controlled task", str(downloads), [str(upload)], profile)
                    assert content == "controlled browser complete"
                save()
            assert "browser input bytes" in record["uploads"], record["uploads"]
            assert "profile:G" in record["uploads"] and "profile:null" in record["uploads"], record["uploads"]
            assert any(path.read_bytes() == b"browser download bytes" for path in downloads.rglob("*") if path.is_file())
            mode.update(value="cancel", step=0)
            obj._param.persist_session = False
            async with obj._profile() as profile:
                task = asyncio.create_task(obj._run_browser(f"Visit http://127.0.0.1:{port}/", str(downloads), [], profile))
                assert await asyncio.to_thread(received.wait, 30)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    record["cancellation_propagated"] = True
                finally:
                    release.set()
            assert not profile.exists()
            record["ephemeral_profile_removed"] = True
        finally:
            for actor in ("actor-A", "actor-B"):
                obj._canvas.artifact_owner_id = actor
                obj._param.persist_session = True
                await obj.clear_persistent_profile()

    try:
        asyncio.run(verify())
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)
        alive = []
        for process in psutil.process_iter(["pid", "cmdline", "name"]):
            try:
                cmdline = " ".join(process.info["cmdline"] or [])
                if str(root) in cmdline and "chrome" in str(process.info["name"]).lower():
                    alive.append(process.pid)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        record["remaining_chrome_pids"] = alive
        record["listener_closed"] = not thread.is_alive()
        save()
        assert not alive and not thread.is_alive(), record
    print(json.dumps({key: value for key, value in record.items() if key != "actions"}, indent=2))


if __name__ == "__main__":
    main()
