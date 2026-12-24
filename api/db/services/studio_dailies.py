"""Explicit model routes for per-scene reviews and built-in voice auditions."""

import asyncio
import math
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import studio_planner as planner
from api.db.services.artwork_store import digest
from api.db.services.model_provider_service import models_for_owner, resolve_config
from api.db.services.studio_adapters import micros
from api.db.services.studio_store import Actor, Json
from api.media import studio_batch as batch
from api.media.studio_protocol import Cut, StudioError
from api.media.studio_sequence import ranges
from api.model_gateway.catalog import upstream_from_config
from api.model_gateway.errors import GatewayError
from api.model_gateway.pricing import ModelPrice
from api.model_gateway.speech import SpokenAnswer, read_aloud
from common.app_config import get_app_config
from common.realtime_speech import TOKENS_PER_SECOND, speaks_in_session

# OpenAI's own successor to its earlier voices, at a third of the price of the one above it.
_FIRST_VOICE = "gpt-realtime-2.1-mini"
# About what the instructions of a reading take; its text comes on top, once read and once written down as spoken.
_READING_TOKENS = 200
_MAX_AUDIO = 24 * 1024 * 1024
_CONNECT_SECONDS = 10.0
# How long the service may be silent, before its first sound and after it.
_SILENCE_SECONDS = 60.0


def enabled(actor: Actor) -> bool:
    return actor.production()


def require(actor: Actor) -> None:
    if not enabled(actor):
        raise StudioError("production_disabled", 403)


def permits(identifier: str, mode: batch.Mode) -> bool:
    route = "ideas" if mode == "script" else "voice"
    return route in get_app_config().creative_studio.trial_models.get(identifier, frozenset())


async def choices(db: AsyncSession, actor: Actor) -> list[Json]:
    require(actor)
    result = []
    for model, inst, provider in await models_for_owner(db, actor.tenant_id):
        if (model.status, inst.status, provider.status) != ("active",) * 3 or provider.provider_name != "OpenAI":
            continue
        name = model.model_name
        modes = []
        if actor.allowed(True) and permits(model.id, "script") and "chat" in model.model_types and planner.supported("OpenAI", name):
            modes.append("script")
        if permits(model.id, "voice") and "tts" in model.model_types and speaks_in_session(name):
            modes.append("voice")
        if modes:
            result.append({"id": model.id, "name": name, "instance": inst.instance_name, "provider": "OpenAI", "modes": modes})
    # The first one of a mode is the one picked when nobody chooses.
    return sorted(result, key=lambda option: "voice" in option["modes"] and option["name"] != _FIRST_VOICE)


@dataclass(slots=True)
class Route:
    config: Json
    price: ModelPrice | None
    mode: batch.Mode

    @property
    def name(self) -> str:
        return str(self.config["llm_name"])

    @property
    def fingerprint(self) -> str:
        return digest([planner.registration(self.config), self.mode, repr(self.price)])

    def estimate(self, unit: Json) -> int | None:
        if not self.price:
            return None
        if self.mode == "voice":
            # A character is counted as a token, which is more than most texts take.
            characters, sound = int(unit["characters"]), math.ceil(unit["speech_seconds"] * TOKENS_PER_SECOND)
            amount = self.price.cost(_READING_TOKENS + characters, characters + sound, output_audio_tokens=sound)
        else:
            # Byte-based planning estimate + schema/instructions allowance, no cached-token discount.
            amount = self.price.cost(int(unit["context_bytes"]) + 2048, batch.OUTPUT_TOKENS)
        return micros(Decimal(str(amount))) if amount is not None else None


async def resolve(db: AsyncSession, actor: Actor, selection: batch.Selection) -> Route | None:
    require(actor)
    mid = selection.model_id
    if not mid:
        return None
    if not permits(mid, selection.mode):
        raise StudioError("model_unavailable", 404)
    if selection.mode == "script":
        actor.require(True)
        config, price = await planner.configure(db, actor.tenant_id, mid)
        return Route(config, price, selection.mode)
    try:
        config = await resolve_config(db, actor.tenant_id, mid, "tts")
    except (LookupError, ValueError):
        raise StudioError("model_unavailable", 404) from None
    if config["llm_factory"] != "OpenAI" or not speaks_in_session(config["llm_name"]) or not config.get("api_key"):
        raise StudioError("model_unavailable", 404)
    return Route(config, await planner.price_of(db, actor.tenant_id, mid, config["llm_name"]), selection.mode)


async def review(route: Route, doc: Cut, spec: batch.Selection, target: str) -> Json:
    region = ranges(doc)[target]
    context = batch.context(doc, region, spec)
    raw, meter = await planner.structured(route.config, context, batch.INSTRUCTIONS, batch.Notes, "studio_script", batch.OUTPUT_TOKENS)
    result = await planner.bill(route.config["id"], meter, route.price)
    try:
        result["notes"] = batch.advice(raw, doc, region, spec)
    except StudioError as exc:
        result["error"] = exc.code
    return result


async def speak(route: Route, voice: batch.VoiceName, text: str, path: Path) -> Json:
    """Have one line read in a session and leave its MP3 at ``path``. A line that may have been billed is never asked for again by itself."""
    upstream = upstream_from_config(route.config, route.config["id"], "tts")
    asked = {"input": text, "voice": voice, "response_format": "mp3"}
    data = bytearray()
    meter: Json = {}
    error = None
    try:
        async with asyncio.timeout(110):
            answer = await read_aloud(upstream, asked, upstream.credential_headers(), connect_seconds=_CONNECT_SECONDS, silence_seconds=_SILENCE_SECONDS, first_seconds=_SILENCE_SECONDS)
            try:
                if answer.is_error:
                    error = "provider_rejected" if answer.status_code < 500 and answer.status_code != 408 else "dispatch_unknown"
                else:
                    async for chunk in answer.aiter_raw():
                        data.extend(chunk)
                        if len(data) > _MAX_AUDIO:
                            raise StudioError("media_too_large", 413)
            finally:
                await answer.aclose()
                if isinstance(answer.stream, SpokenAnswer):
                    used = answer.stream.usage
                    meter = {"tokens": used.total_tokens, "input": used.prompt_tokens, "output": used.completion_tokens, "cached": used.cache_read_tokens, "audio": used.output_audio_tokens}
    except StudioError as exc:
        error = exc.code
    except (GatewayError, httpx.HTTPError, TimeoutError):
        error = "dispatch_unknown"
    result = await planner.bill(route.config["id"], meter, route.price)
    if error:
        result["error"] = error
    else:
        await asyncio.to_thread(path.write_bytes, data)
    return result
