"""Exercise /run in a fresh interpreter so its api/core packages stay isolated."""

from __future__ import annotations

import asyncio
import base64
import subprocess
import sys
from pathlib import Path

import httpx


def test_run_admission_keeps_the_container_limit(tmp_path: Path) -> None:
    subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve())], check=True, cwd=tmp_path, timeout=45)


async def exercise_run_route() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent/sandbox/executor_manager"))
    from main import app
    from models.enums import ResultStatus, SupportLanguage
    from models.schemas import CodeExecutionRequest, CodeExecutionResult

    from api import handlers

    allowed = asyncio.Semaphore(2)
    handlers._CONTAINER_EXECUTION_SEMAPHORES[SupportLanguage.PYTHON] = allowed
    entered = peak = running = 0
    full = asyncio.Event()
    release = asyncio.Event()

    async def controlled_execution(request: CodeExecutionRequest) -> CodeExecutionResult:
        nonlocal entered, peak, running
        entered += 1
        running += 1
        peak = max(peak, running)
        if running == 2:
            full.set()
        try:
            await release.wait()
            if request.arguments == {"fail": True}:
                raise TimeoutError("controlled execution timeout")
            return CodeExecutionResult(status=ResultStatus.SUCCESS, stdout="ok", stderr="", exit_code=0)
        finally:
            running -= 1

    handlers.execute_code = controlled_execution
    code = {"code_b64": base64.b64encode(b"def main(): return 1").decode("ascii")}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://sandbox.test") as http:
        assert (await http.get("/healthz")).json() == {"status": "ok"}
        pending = [asyncio.create_task(http.post("/run", json=code)) for _ in range(72)]
        await asyncio.wait_for(full.wait(), 5)
        assert entered == running == 2 and allowed.locked()
        release.set()
        result = await asyncio.wait_for(asyncio.gather(*pending), 10)
        assert [r.status_code for r in result] == [200] * len(pending)
        assert all(r.json()["stdout"] == "ok" for r in result)
        assert entered == len(pending) and peak == 2 and running == 0
        invalid = await http.post("/run", json={"code_b64": "$"})
        assert invalid.status_code == 422
        denied = await http.post("/run", json={"code_b64": base64.b64encode(b"import os").decode("ascii")})
        assert denied.json()["detail"] == "Code is unsafe" and entered == len(pending)
        failed = await http.post("/run", json={**code, "arguments": {"fail": True}})
        assert failed.json()["status"] == "program_runner_error" and failed.json()["exit_code"] != 0
        assert not allowed.locked() and (await http.post("/run", json=code)).json()["stdout"] == "ok"


if __name__ == "__main__":
    asyncio.run(exercise_run_route())
