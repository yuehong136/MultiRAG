"""Mistral's API token is independent of a saved voice on that account."""

import json
from typing import Any


def _unique_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    values = dict(items)
    if len(items) != len(values):
        raise ValueError("Ambiguous Mistral credentials")
    return values


def valid_voice_id(voice: Any) -> bool:
    return isinstance(voice, str) and 0 < len(voice.encode("utf-8")) <= 256 and voice.isprintable() and not any(c.isspace() for c in voice)


def mistral_credentials(key: str | dict[str, Any]) -> tuple[str, str | None]:
    value = key
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(value, object_pairs_hook=_unique_pairs)
        except ValueError:
            raise ValueError("Invalid Mistral credentials") from None
    voice = None
    if isinstance(value, dict):
        if set(value) - {"api_key", "voice_id"}:
            raise ValueError("Invalid Mistral credentials")
        if "voice_id" in value and not valid_voice_id(value["voice_id"]):
            raise ValueError("Invalid Mistral voice ID")
        voice = value.get("voice_id")
        value = value.get("api_key")
    if not isinstance(value, str) or not value or not value.isprintable() or not value.isascii() or any(c.isspace() or c in "{}[]" for c in value):
        raise ValueError("Invalid Mistral credentials")
    return value, voice
