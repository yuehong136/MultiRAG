"""Bounded selected-model checks preserve order, identity and cancellation."""

import asyncio
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

import core.llm as drivers
from api.db.model_contract import ModelRegistration
from api.db.services import provider_verification as probes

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
