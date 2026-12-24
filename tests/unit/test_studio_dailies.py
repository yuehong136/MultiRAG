"""One line of a scene read aloud in a session: the sound, what it cost, and what a failure is taken for."""

import io
from decimal import Decimal
from pathlib import Path
from typing import Any

import av
import pytest

from api.db.services import studio_planner
from api.db.services.studio_dailies import Route, speak
from api.model_gateway.pricing import CUSTOM, ModelPrice, bundled_table, custom_price
from common.realtime_speech import seconds_to_read
from tests.support.live_transcription import listening
from tests.support.spoken import SECONDS_PER_CHARACTER, SpeechService

_TEXT = "快到码头了。Hold on."


def _route(root: str, name: str = "gpt-realtime-2.1-mini", key: str = "upstream-key", price: ModelPrice | None = None) -> Route:
    config = {"id": "a" * 32, "llm_factory": "OpenAI", "llm_name": name, "api_base": root, "api_key": key}
    return Route(config, price or bundled_table().lookup("OpenAI", name), "voice")


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The tokens written to the model's own counter."""
    tokens: list[int] = []

    async def increase(model_id: str, used: int) -> None:
        tokens.append(used)

    monkeypatch.setattr(studio_planner.TenantLLMService, "increase_usage_by_id_async", increase)
    return tokens


async def test_a_line_is_read_word_for_word_and_charged_by_what_the_service_counted(tmp_path: Path, counted: list[int]) -> None:
    service, path = SpeechService(), tmp_path / "voice"
    async with listening(service) as root:
        receipt = await speak(_route(root), "cedar", _TEXT, path)

    with av.open(io.BytesIO(path.read_bytes())) as sound:
        assert sound.format.name == "mp3"
        assert sum(frame.samples for frame in sound.decode(audio=0)) / 24_000 == pytest.approx(SECONDS_PER_CHARACTER * len(_TEXT), abs=0.15)
    assert service.texts == [_TEXT] and service.session["audio"]["output"]["voice"] == "cedar"
    # 100 tokens of text in, 10 out, and two of sound for each character at a price of their own.
    cost = 100 * Decimal("0.0000006") + 10 * Decimal("0.0000024") + 2 * len(_TEXT) * Decimal("0.00002")
    assert receipt == {"tokens": 110 + 2 * len(_TEXT), "cost_usd": float(cost), "price_source": "litellm"}
    assert counted == [110 + 2 * len(_TEXT)]


@pytest.mark.parametrize(
    ("route", "manner", "error", "charged"),
    [
        ({}, "limit", "provider_rejected", False),
        ({"key": "wrong"}, "read", "provider_rejected", False),
        ({"name": "gpt-realtime-9"}, "read", "provider_rejected", False),
        ({}, "vanish", "dispatch_unknown", False),
        ({}, "mute", "dispatch_unknown", False),
        ({}, "fail", "dispatch_unknown", True),
    ],
)
async def test_a_line_that_was_not_read_leaves_no_file_and_is_not_asked_for_again(tmp_path: Path, counted: list[int], route: dict[str, str], manner: str, error: str, charged: bool) -> None:
    service, path = SpeechService(), tmp_path / "voice"
    service.on_ask = manner
    async with listening(service) as root:
        receipt = await speak(_route(root, **route), "marin", _TEXT, path)
    assert receipt["error"] == error and not path.exists()
    assert len(service.handshakes) == 1 and len(service.texts) <= 1
    # A reading that broke off after its first sound was paid for as far as it got.
    assert (receipt["cost_usd"] is not None, bool(counted)) == (charged, charged)


async def test_a_service_that_is_not_there_is_an_unknown_outcome(tmp_path: Path, counted: list[int]) -> None:
    receipt = await speak(_route("http://127.0.0.1:1/v1"), "marin", _TEXT, tmp_path / "voice")
    assert receipt == {"tokens": None, "cost_usd": None, "price_source": None, "error": "dispatch_unknown"}


def _unit(text: str) -> dict[str, Any]:
    return {"characters": len(text), "speech_seconds": seconds_to_read(text)}


@pytest.mark.parametrize(("name", "measured"), [("gpt-realtime-2.1-mini", 2_200), ("gpt-realtime-2.1", 9_500)])
def test_an_estimate_is_a_little_above_what_the_live_service_charged(name: str, measured: int) -> None:
    # 53 characters, about five seconds: measured on 2026-12-24, see docs/model-gateway/README.md.
    estimate = _route("", name).estimate(_unit("The order has shipped and it will arrive on Tuesday. "))
    assert estimate is not None and measured <= estimate <= 1.3 * measured


def test_an_estimate_uses_the_owners_price_and_is_unknown_without_any() -> None:
    own = custom_price(Decimal("0.000001"), Decimal("0.00001"), None)
    assert own is not None and own.source == CUSTOM
    # 200 + 5 tokens in; 5 of text and 20 of sound out, which this price does not tell apart.
    assert _route("", price=own).estimate(_unit("Hello")) == 205 + 250
    assert Route({"llm_name": "gpt-realtime-2.1"}, None, "voice").estimate(_unit("Hello")) is None
