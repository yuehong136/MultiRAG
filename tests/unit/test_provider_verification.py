"""Bounded selected-model checks preserve order, identity and cancellation."""

import asyncio
import json
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

import core.llm as drivers
from api.db.model_contract import ModelRegistration
from api.db.services import provider_verification as probes

pytestmark = pytest.mark.usefixtures("owned_model_http")

FACTORY = "SelectedModels"


def declared(name: str, *types: str) -> ModelRegistration:
    return ModelRegistration.model_validate({"model_name": name, "model_types": list(types) or ["chat"], "max_tokens": 128})


async def test_mixed_probe_outcomes_do_not_cross_models(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[str] = []

    class Driver:
        def __init__(self, model_name: str, **_: Any) -> None:
            self.name = model_name
            if model_name == "constructor":
                raise RuntimeError("private-credential")

        async def async_chat(self, *_: Any) -> tuple[str, int]:
            if self.name == "network":
                raise httpx.ConnectError("private-credential")
            if self.name == "slow":
                raise httpx.ReadTimeout("private-credential")
            return (" " if self.name == "empty" else "OK", 0)

        def encode(self, texts: list[str]) -> tuple[list[list[float]], int]:
            return ([[1.0] if self.name == "vector" else []], 1)

        def similarity(self, query: str, items: list[str]) -> tuple[list[float], int]:
            return ([0.0], 1)

        def describe(self, image: Any) -> tuple[str, int]:
            return ("recognized", 0)

        def parse_pdf(self, *_: Any, **options: Any) -> tuple[list[str], list[str]]:
            return (["recognized"], [])

        def tts(self, text: str) -> Iterator[bytes]:
            yield b"" if self.name == "mute" else b"sound"

        def transcription(self, path: str) -> tuple[str, int]:
            return ("", 0)  # a valid result for the supplied silence

        async def aclose(self) -> None:
            closed.append(self.name)

    for registry in [drivers.ChatModel, drivers.EmbeddingModel, drivers.RerankModel, drivers.CvModel, drivers.OcrModel, drivers.TTSModel, drivers.Seq2txtModel]:
        monkeypatch.setitem(registry, FACTORY, Driver)
    models = [
        declared("empty"),
        declared("chat"),
        declared("constructor"),
        declared("network"),
        declared("slow"),
        declared("vector", "embedding"),
        declared("blank", "embedding"),
        declared("rank", "rerank"),
        declared("vision", "image2text"),
        declared("ocr", "ocr"),
        declared("mute", "tts"),
        declared("voice", "tts"),
        declared("silent", "speech2text"),
    ]
    answer = await probes.verify_models(FACTORY, "private-credential", "", models)
    assert answer["verified"] and answer["model_name"] == "chat"
    assert "private-credential" not in str(answer)
    assert [r["model_name"] for r in answer["results"]] == [m.model_name for m in models]
    assert [r["model_name"] for r in answer["results"] if r["verified"]] == ["chat", "vector", "rank", "vision", "ocr", "voice", "silent"]
    assert {r["model_name"]: r["reason"] for r in answer["results"] if not r["verified"]} == {
        "empty": "empty",
        "constructor": "failed",
        "network": "network",
        "slow": "timeout",
        "blank": "empty",
        "mute": "empty",
    }
    assert sorted(closed) == sorted(m.model_name for m in models)
    monkeypatch.delitem(drivers.ChatModel, FACTORY)
    fallback = await probes.verify_model(FACTORY, "", "", declared("vector", "chat", "embedding"))
    assert fallback["model_type"] == "embedding"
    with pytest.raises(ValueError, match=r"^Provider connection verification failed$"):
        await probes.verify_models(FACTORY, "private-credential", "", [declared("unknown")])
    with pytest.raises(probes.ModelVerificationFailed, match=r"^Provider connection verification failed$") as failed:
        await probes.verify_models(FACTORY, "private-credential", "", [declared("unknown"), declared("other")])
    assert "private-credential" not in str(failed.value.results)
    assert [r["reason"] for r in failed.value.results] == ["unavailable", "unavailable"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_batch_deadline_and_cancel_drain_active_clients(monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    opened = asyncio.Event()
    active: set[str] = set()
    closed: set[str] = set()

    class Delayed:
        def __init__(self, model_name: str, **_: Any) -> None:
            self.name = model_name

        async def async_chat(self, *_: Any) -> tuple[str, int]:
            active.add(self.name)
            if len(active) == 4:
                opened.set()
            await asyncio.sleep(10)
            return "late", 0

        async def aclose(self) -> None:
            await asyncio.sleep(0)
            closed.add(self.name)

    monkeypatch.setitem(drivers.ChatModel, FACTORY, Delayed)
    monkeypatch.setenv("LLM_PROBE_TIMEOUT_SECONDS", "5" if cancel else "0.5")
    task = asyncio.create_task(probes.verify_models(FACTORY, "", "", [declared(str(i)) for i in range(10)]))
    try:
        await asyncio.wait_for(opened.wait(), 1.5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(probes.ModelVerificationFailed, match="timed out") as problem:
                await asyncio.wait_for(task, 2)
            assert [r["attempted"] for r in problem.value.results] == [True] * 4 + [False] * 6
            assert all(r["reason"] == "timeout" for r in problem.value.results)
        assert active == closed == {"0", "1", "2", "3"}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_probe_worker_cancellation_propagates_out_of_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    cleaned = asyncio.Event()

    async def cancel_one(provider: str, key: str, url: str, model: ModelRegistration) -> dict[str, Any]:
        if model.model_name == "cancel":
            await asyncio.sleep(0)
            raise asyncio.CancelledError
        try:
            await asyncio.sleep(5)
        finally:
            cleaned.set()
        return {}

    monkeypatch.setattr(probes, "verify_model", cancel_one)
    with pytest.raises(asyncio.CancelledError):
        await probes.verify_models(FACTORY, "", "", [declared("cancel"), declared("sibling")])
    assert cleaned.is_set()


@pytest.mark.parametrize(("name", "temperature"), [("kimi-k3", 1), ("kimi-k2.7-code", 1), ("kimi-k2.7-code-highspeed", None), ("moonshot-v1-8k", None)])
async def test_moonshot_probe_temperature(name: str, temperature: int | None) -> None:
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            seen.append({"path": self.path, **json.loads(self.rfile.read(int(self.headers["Content-Length"])))})
            data = json.dumps(
                {
                    "id": "fixture",
                    "model": name,
                    "object": "chat.completion",
                    "created": 1,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    journal = Path(os.environ["B_MODEL_EVIDENCE_DIR"]) / f"{name}.json" if os.getenv("B_MODEL_EVIDENCE_DIR") else None
    if journal:
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text(json.dumps({"before": "127.0.0.1:0"}))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03})
    worker.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/instance/v1"
        result = await probes.verify_model("Moonshot", "controlled-test", url, declared(name))
        assert result["verified"] and len(seen) == 1
        assert seen[0]["path"] == "/instance/v1/chat/completions"
        assert seen[0]["model"] == name and seen[0].get("temperature") == temperature
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)
        assert not worker.is_alive()
        if journal:
            journal.write_text(json.dumps({"closed": server.server_port, "calls": seen}))


def test_moonshot_tools_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.model_provider_service import catalog
    from common import settings
    from common.app_config import get_factory_llm_infos

    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", get_factory_llm_infos())
    records = catalog("Moonshot")
    for name, limit in {"kimi-k3": 1048576, "kimi-k2.7-code": 262144, "kimi-k2.6": 262144}.items():
        models = [model for model in records if model.model_name == name]
        assert len(models) == 1 and models[0].is_tools and models[0].max_tokens == limit and "chat" in models[0].model_types
