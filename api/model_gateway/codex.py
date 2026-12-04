"""Codex's model catalog for the gateway's models.

Codex asks a provider whose configuration names a ``model_catalog_url`` for
``GET <that url>?client_version=<its release>`` and decodes
``{"models": [ModelInfo]}`` (``codex-rs/protocol/src/openai_models.rs``). From
then on that list is all it knows about the provider's models, and it refuses
the whole list when one entry lacks the model's base instructions.

So the catalog is built from what that very release of Codex ships, as
LiteLLM's proxy does: for a model Codex knows, its own entry; for any other,
Codex's default instructions (``prompt.md``) around what the gateway knows of
the model. Both files are read from the release tag of ``openai/codex``
(Apache-2.0) the first time a release asks and kept in memory; nothing of them
is stored in this repository. When they cannot be had (no route to the source,
a build without a tag) there is no catalog, and Codex goes on with the
defaults it has for a model it does not know, as it did before.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from api.model_gateway.catalog import ANTHROPIC, dialect_of
from api.model_gateway.store import PublicModel

logger = logging.getLogger(__name__)

# The files of one release, and how they are named there.
_INSTRUCTIONS_FILE, _MODELS_FILE = "prompt.md", "models.json"
_RELEASE = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z][0-9A-Za-z.]*)?")
# A client waits for its catalog at startup; a slow source is given up on for this request and finishes in the background.
_ANSWER_WITHIN_SECONDS = 3.0
_FETCH_TIMEOUT_SECONDS = 20.0
_KEPT_RELEASES = 8
_FAILURE_TTL_SECONDS = 3600.0
_REMEMBERED_FAILURES = 256
# Callers name the release; this bounds the requests a caller can make the gateway send by inventing them.
_FETCHES_PER_MINUTE = 6
# Releases before the limit was lifted drop a larger catalog without a word and keep their own.
_CATALOG_BYTES = 1_000_000
_REASONING_LEVELS = (("low", "Fast responses with lighter reasoning"), ("medium", "Balances speed and reasoning depth"), ("high", "Greater reasoning depth for complex problems"))
# Whose models may be matched with Codex's own entries: the same name from another provider is another model.
_STOCK_PROVIDERS = frozenset({"OpenAI"})


@dataclass(frozen=True, slots=True)
class Release:
    """What one Codex release ships about models: its default instructions and its own catalog entries by slug."""

    instructions: str
    entries: dict[str, dict[str, Any]]


class CodexReleases:
    """The model files of Codex releases, read from ``source`` on first request and kept in memory.

    ``source`` is a URL or local path with ``{version}`` and ``{file}`` in it; empty turns the catalog off.
    """

    def __init__(self, client: httpx.AsyncClient, source: str, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._client, self._source, self._clock = client, source.strip(), clock
        self._releases: dict[str, Release] = {}
        self._failed_until: dict[str, float] = {}
        self._loading: dict[str, asyncio.Task[Release | None]] = {}
        self._started: list[float] = []

    async def release(self, version: str) -> Release | None:
        """That release's files, or ``None`` when they are not to be had right now."""
        if not self._source or not _RELEASE.fullmatch(version):
            return None
        known = self._releases.get(version)
        if known is not None:
            return known
        now = self._clock()
        if self._failed_until.get(version, 0.0) > now:
            return None
        task = self._loading.get(version)
        if task is None:
            self._started = [moment for moment in self._started if now - moment < 60.0]
            if len(self._started) >= _FETCHES_PER_MINUTE:
                return None
            self._started.append(now)
            task = asyncio.get_running_loop().create_task(self._load(version))
            self._loading[version] = task
        try:
            return await asyncio.wait_for(asyncio.shield(task), _ANSWER_WITHIN_SECONDS)
        except TimeoutError:
            return None

    async def _load(self, version: str) -> Release | None:
        try:
            async with asyncio.timeout(_FETCH_TIMEOUT_SECONDS):
                instructions, models = await asyncio.gather(self._read(version, _INSTRUCTIONS_FILE), self._read(version, _MODELS_FILE))
            listed = json.loads(models).get("models")
            entries = {entry["slug"]: entry for entry in listed if isinstance(entry, dict) and isinstance(entry.get("slug"), str)} if isinstance(listed, list) else {}
            if not instructions.strip():
                raise ValueError("the release has no default instructions")
            release = Release(instructions, entries)
        except (httpx.HTTPError, OSError, ValueError, AttributeError, TimeoutError) as error:
            logger.warning("model gateway: Codex %s model files could not be read (%s); its catalog is not served for an hour", version, type(error).__name__)
            if len(self._failed_until) >= _REMEMBERED_FAILURES:
                self._failed_until.pop(next(iter(self._failed_until)))
            self._failed_until[version] = self._clock() + _FAILURE_TTL_SECONDS
            return None
        finally:
            self._loading.pop(version, None)
        if len(self._releases) >= _KEPT_RELEASES:
            self._releases.pop(next(iter(self._releases)))
        self._releases[version] = release
        return release

    async def _read(self, version: str, name: str) -> str:
        location = self._source.replace("{version}", version).replace("{file}", name)
        if not location.lower().startswith(("http://", "https://")):
            return await asyncio.to_thread(Path(location).read_text, encoding="utf-8")
        # Nothing of the caller goes along: not its key, not its request id.
        response = await self._client.get(location, headers={"accept": "text/plain, application/json"}, timeout=_FETCH_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.text


def _summary(model: PublicModel) -> str:
    if model.description:
        return " ".join(model.description.split())
    facts = [model.provider] if model.provider else []
    if model.context_window:
        facts.append(f"{model.context_window // 1000}K context")
    return ", ".join(facts) or "Served by this gateway"


def _own_entry(model: PublicModel, stock: dict[str, Any], priority: int) -> dict[str, Any]:
    """Codex's entry for a model it knows, under the name the gateway calls it by."""
    renamed = model.name != stock.get("slug")
    return {
        **stock,
        "slug": model.name,
        "display_name": model.name if renamed else stock.get("display_name") or model.name,
        "visibility": "list",
        "supported_in_api": True,
        "priority": priority,
        # Its successor may not be served here, and its announcement is OpenAI's to make.
        "upgrade": None,
        "availability_nux": None,
    }


def _entry(model: PublicModel, instructions: str, priority: int) -> dict[str, Any]:
    """An entry for a model Codex does not know: its default instructions, and only what the gateway knows of the model."""
    entry: dict[str, Any] = {
        "slug": model.name,
        "display_name": model.name,
        "description": _summary(model),
        "base_instructions": instructions,
        "supported_reasoning_levels": [{"effort": effort, "description": text} for effort, text in _REASONING_LEVELS] if model.reasoning else [],
        # The shell tool Codex gives a model it does not know; apply_patch is a freeform tool few services take.
        "shell_type": "unified_exec",
        "apply_patch_tool_type": None,
        "visibility": "list",
        "supported_in_api": True,
        "priority": priority,
        "availability_nux": None,
        "upgrade": None,
        "support_verbosity": False,
        "default_verbosity": None,
        "truncation_policy": {"mode": "tokens", "limit": 10000},
        "experimental_supported_tools": [],
        "input_modalities": ["text", "image"] if model.vision else ["text"],
    }
    if model.reasoning:
        entry["default_reasoning_level"] = "medium"
    if model.context_window:
        entry["context_window"] = model.context_window
    return entry


def catalog(models: list[PublicModel], release: Release) -> dict[str, Any]:
    """Codex's ``ModelsResponse`` for the chat models a key may call, in their listed order."""
    entries: list[dict[str, Any]] = []
    size = len('{"models":[]}')
    for model in models:
        # Codex speaks the Responses API. Every OpenAI-protocol chat model answers it, relayed or through the bridge;
        # a model that speaks the Anthropic protocol does not, and would only be found out by picking it.
        if "chat" not in model.endpoints or dialect_of(model.provider) == ANTHROPIC:
            continue
        stock = release.entries.get(model.upstream_name or model.name) if model.provider in _STOCK_PROVIDERS else None
        entry = _own_entry(model, stock, len(entries)) if stock is not None else _entry(model, release.instructions, len(entries))
        size += len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) + 1
        if size > _CATALOG_BYTES:
            logger.warning("model gateway: the Codex catalog holds %d of the key's models; the rest would take it over the size older releases accept", len(entries))
            break
        entries.append(entry)
    return {"models": entries}
