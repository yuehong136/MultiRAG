"""Run with the executor_manager environment and the real ASGI routes."""

import asyncio
import base64
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest


def test_executor_limits_each_address_per_second(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "executor_manager"))
    from api import handlers
    from main import app
    from models.enums import ResultStatus, SupportLanguage
    from models.schemas import CodeExecutionRequest, CodeExecutionResult
    from services.limiter import limiter

    async def exercise() -> None:
        calls = 0
        semaphore = asyncio.Semaphore(1)

        async def execute(request: CodeExecutionRequest) -> CodeExecutionResult:
            nonlocal calls
            assert request.language == SupportLanguage.PYTHON
            assert semaphore.locked()
            calls += 1
            return CodeExecutionResult(status=ResultStatus.SUCCESS, stdout="42", stderr="", exit_code=0)

        monkeypatch.setitem(handlers._CONTAINER_EXECUTION_SEMAPHORES, SupportLanguage.PYTHON, semaphore)
        monkeypatch.setattr(handlers, "execute_code", execute)
        payload = {"code_b64": base64.b64encode(b"def main():\n    return 42\n").decode()}

        def client(host: str) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 1234)), base_url="http://test")

        async with client("192.0.2.1") as first, client("192.0.2.2") as second:
            with patch("time.time", return_value=1_900_000_000.0) as clock:
                for i in range(60):
                    response = await first.post("/run", json=payload)
                    assert response.status_code == 200
                    assert response.json()["exit_code"] == 0, i
                limited = await first.post("/run", json=payload)
                assert limited.status_code == 200
                result = limited.json()
                assert result["status"] == ResultStatus.PROGRAM_RUNNER_ERROR
                assert result["exit_code"] == -429
                assert result["stdout"] == ""
                assert result["stderr"] == result["detail"] == "Too many requests, please try again later"
                assert calls == 60
                assert (await first.get("/healthz")).json() == {"status": "ok"}
                assert (await second.post("/run", json=payload)).json()["exit_code"] == 0
                clock.return_value += 1.01
                assert (await first.post("/run", json=payload)).json()["exit_code"] == 0
                unsafe = await first.post("/run", json={"code_b64": base64.b64encode(b"import os").decode()})
                assert unsafe.json()["detail"] == "Code is unsafe"
                assert unsafe.json()["exit_code"] == -999
                assert (await first.post("/run", json={"code_b64": "!"})).status_code == 422
                assert calls == 62
                assert not semaphore.locked()

    limiter.reset()
    try:
        asyncio.run(exercise())
    finally:
        limiter.reset()
