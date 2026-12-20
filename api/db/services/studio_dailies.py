"""Explicit model routes for per-scene reviews and built-in voice auditions."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import studio_planner as planner
from api.db.services.artwork_store import digest
from api.db.services.model_provider_service import models_for_owner, resolve_config
from api.db.services.studio_adapters import micros
from api.db.services.studio_store import Actor, Json
from api.media import studio_batch as batch
from api.media.studio_protocol import Cut, StudioError
from api.media.studio_sequence import ranges
from api.model_gateway.pricing import ModelPrice
from common.app_config import get_app_config

# OpenAI list price per million characters. Never reported as a metered invoice.
# https://developers.openai.com/api/docs/models/tts-1
_VOICE_RATES = {"tts-1": 15, "tts-1-hd": 30}
_MAX_AUDIO = 24 * 1024 * 1024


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
        if permits(model.id, "voice") and "tts" in model.model_types and name in _VOICE_RATES:
            modes.append("voice")
        if modes:
            result.append({"id": model.id, "name": name, "instance": inst.instance_name, "provider": "OpenAI", "modes": modes})
    return result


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
        return digest([planner.registration(self.config), self.mode, repr(self.price), _VOICE_RATES.get(self.name)])

    def estimate(self, unit: Json) -> int | None:
        if self.mode == "voice":
            return int(unit["characters"]) * _VOICE_RATES[self.name]
        if not self.price:
            return None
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
    if config["llm_factory"] != "OpenAI" or config["llm_name"] not in _VOICE_RATES or not config.get("api_key"):
        raise StudioError("model_unavailable", 404)
    return Route(config, None, selection.mode)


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


async def speak(route: Route, voice: batch.VoiceName, text: str, path: Path) -> None:
    """Bound the stream, disallow redirects, and never automatically retry a billed line."""
    import httpx2
    from openai import APIStatusError, AsyncOpenAI

    try:
        async with (
            asyncio.timeout(110),
            AsyncOpenAI(
                api_key=route.config["api_key"],
                base_url=route.config.get("api_base") or "https://api.openai.com/v1",
                max_retries=0,
                timeout=100,
                http_client=httpx2.AsyncClient(trust_env=False, follow_redirects=False),
            ) as client,
            client.audio.speech.with_streaming_response.create(model=route.name, input=text, voice=voice, response_format="mp3") as response,
        ):
            data = bytearray()
            async for chunk in response.iter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > _MAX_AUDIO:
                    raise StudioError("media_too_large", 413)
                data.extend(chunk)
        await asyncio.to_thread(path.write_bytes, data)
    except StudioError:
        raise
    except APIStatusError as exc:
        raise StudioError("provider_rejected" if 400 <= exc.status_code < 500 and exc.status_code != 408 else "dispatch_unknown", 502) from None
    except Exception:
        raise StudioError("dispatch_unknown", 502) from None
