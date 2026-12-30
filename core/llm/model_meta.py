"""Read-only model discovery with bounded I/O and explicit failure semantics."""

import asyncio
import hashlib
import ipaddress
import json
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from common import model_http
from common.aimlapi_utils import model_headers
from common.asyncio_utils import finish_owned_work
from common.url_utils import ensure_api_version
from common.video_protocol import VIDEO_MODELS
from common.volc_auth import decode_volc_credentials
from core.llm import aimlapi_endpoint, greenpt_endpoint
from core.llm.gemini import gemini_base
from core.llm.openrouter_auth import decode_openrouter_key

MAX_MODELS = 100
# Complete /models inventories are independent of API page and create sizes.
MAX_INVENTORY_MODELS = 2000
MAX_BODY_BYTES = 1024 * 1024
CONCURRENCY = 4
DISCOVERY_SECONDS = 30


class DiscoveryError(ValueError):
    """The remote inventory could not be read completely and safely."""


@dataclass
class ModelMetadata:
    name: str
    model_types: list[str]
    max_tokens: int = 8192
    features: list[str] = field(default_factory=list)
    display_name: str = ""
    max_output: int | None = None


def fish_access_token(key: str) -> str:
    """Accept known structured credentials without using a JSON blob as a token."""
    if not key or key != key.strip() or any(ord(char) < 32 for char in key):
        raise ValueError("Invalid Fish Audio credential")
    if not key.startswith(("{", "[", '"')):
        return key
    try:
        payload = json.loads(key)
    except ValueError:
        raise ValueError("Invalid Fish Audio credential") from None
    if not isinstance(payload, dict):
        raise ValueError("Invalid Fish Audio credential")
    tokens = [payload[name] for name in ("fish_audio_ak", "access_token", "api_key") if name in payload]
    if not tokens or any(not isinstance(token, str) or not token or token != token.strip() or any(ord(char) < 32 for char in token) for token in tokens) or len(set(tokens)) != 1:
        raise ValueError("Invalid Fish Audio credential")
    return tokens[0]


def endpoint(base_url: str) -> str:
    parsed = urlsplit(base_url)
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid discovery base URL") from None
    if (
        not base_url
        or base_url != base_url.strip()
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or "\\" in base_url
        or any(ord(char) < 32 for char in base_url)
        or (port is not None and not 0 < port <= 65535)
        or any(part in {".", ".."} for part in parsed.path.split("/"))
        or "%" in parsed.path
    ):
        raise ValueError("Invalid discovery base URL")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    if address is not None and (address.is_link_local or address.is_multicast or address.is_unspecified):
        raise ValueError("Invalid discovery host")
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3]
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 128 or value != value.strip() or not value.isprintable():
        raise DiscoveryError("Invalid model identity in remote inventory")
    return value


def access_token(key: str, *, openrouter: bool = False) -> str:
    """Resolve the known connection envelope before constructing a Bearer header."""
    if openrouter:
        return decode_openrouter_key(key)["api_key"] if key else ""
    if key.startswith(("{", "[", '"')):
        try:
            payload = json.loads(key)
        except ValueError:
            raise ValueError("Invalid discovery credential") from None
        allowed = {"api_key", "is_tools"} | ({"provider_order"} if openrouter else set())
        if not isinstance(payload, dict) or set(payload) - allowed or "api_key" not in payload:
            raise ValueError("Invalid discovery credential")
        if "is_tools" in payload and type(payload["is_tools"]) is not bool:
            raise ValueError("Invalid discovery credential")
        order = payload.get("provider_order", "")
        if not isinstance(order, str) and (not isinstance(order, list) or any(not isinstance(item, str) for item in order)):
            raise ValueError("Invalid discovery credential")
        key = payload["api_key"]
    if not isinstance(key, str) or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError("Invalid discovery credential")
    return key


def authorization(key: str, base: str, *, openrouter: bool = False, loopback_only: bool = False) -> dict[str, str]:
    token = access_token(key, openrouter=openrouter)
    if token:
        parsed = urlsplit(base)
        try:
            loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            loopback = False
        if not loopback and (loopback_only or parsed.scheme != "https"):
            raise ValueError("Authenticated discovery requires HTTPS or a literal loopback origin")
    return {"Authorization": "Bearer " + token} if token else {}


def context_length(*values: Any) -> int:
    for value in values:
        if value is None:
            continue
        if type(value) is not int or not 0 <= value <= 2147483647:
            raise DiscoveryError("Invalid model context length")
        return value
    return 8192


def output_limit(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 2147483647:
        raise DiscoveryError("Invalid model output limit")
    return value


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise DiscoveryError("Invalid model modalities or parameters")
    return value


def _complete_rows(raw: dict[str, Any], key: str, limit: int) -> list[dict[str, Any]]:
    models = raw.get(key)
    if not isinstance(models, list) or len(models) > limit or any(not isinstance(item, dict) for item in models):
        raise DiscoveryError("Invalid or excessive model inventory")
    # These protocols return a complete inventory, never silently accept a page.
    if raw.get("has_more", False) is not False or raw.get("next") or raw.get("next_page"):
        raise DiscoveryError("Incomplete model inventory")
    total = raw.get("total", len(models))
    if type(total) is not int or total != len(models):
        raise DiscoveryError("Inconsistent model inventory total")
    return models


def inventory(raw: dict[str, Any], key: str = "data", *, limit: int = MAX_MODELS, probe: bool = False) -> list[dict[str, Any]]:
    models = _complete_rows(raw, key, limit)
    if probe:
        # A verification candidate is not a catalog import. Ignore nameless
        # placeholders only here, after enforcing the complete response budget.
        models = [{**item, "id": name.strip()} for item in models if isinstance((name := item.get("id")), str) and name.strip()]
    names = [identifier(item.get("id" if key == "data" else "name")) for item in models]
    if len(names) != len(set(names)):
        raise DiscoveryError("Duplicate model identity in remote inventory")
    return models


class Base(ABC):
    def __init__(self, api_key: str, base_url: str = "") -> None:
        self.api_key = api_key
        self.base_url = base_url

    @abstractmethod
    async def get_model_list(self) -> list[ModelMetadata]:
        raise NotImplementedError

    async def _request(self, client: httpx.AsyncClient, method: str, url: str, *, allow_array: bool = False, **kwargs: Any) -> dict[str, Any]:
        try:
            async with client.stream(method, url, **kwargs) as response:
                if response.status_code != 200:
                    raise DiscoveryError("Model discovery returned an unsuccessful response")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BODY_BYTES:
                        raise DiscoveryError("Model discovery response exceeds its size limit")
            value = json.loads(body)
            if allow_array and isinstance(value, list):
                return {"data": value}
            if not isinstance(value, dict):
                raise DiscoveryError("Invalid model discovery response")
            return value
        except (httpx.HTTPError, ValueError) as error:
            if isinstance(error, DiscoveryError):
                raise
            # Remote exceptions may include URL, Authorization or response bodies.
            raise DiscoveryError("Model discovery transport or response failed") from None

    def _client(self) -> httpx.AsyncClient:
        transport = model_http.AsyncModelTransport(
            allow_private=model_http.local_driver(self._FACTORY_NAME, self.base_url), provider=self._FACTORY_NAME, base_url=self.base_url, limits=httpx.Limits(max_connections=CONCURRENCY)
        )
        return httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), transport=transport, follow_redirects=False, trust_env=False)

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[httpx.AsyncClient]:
        client = self._client()
        try:
            yield client
        finally:
            await finish_owned_work(client.aclose())


class Gemini(Base):
    _FACTORY_NAME = "Gemini"

    async def get_model_list(self) -> list[ModelMetadata]:
        base = gemini_base(self.base_url)
        token = access_token(self.api_key)
        if not token:
            raise DiscoveryError("Gemini requires an API key")
        rows: dict[str, ModelMetadata] = {}
        pages: set[str] = set()
        cursor = ""
        total = 0
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                while True:
                    raw = await self._request(client, "GET", base + "/models", headers={"x-goog-api-key": token}, params={"pageToken": cursor} if cursor else {})
                    if raw.get("error") is not None:
                        raise DiscoveryError("Gemini inventory unavailable")
                    items = _complete_rows(raw, "models", MAX_INVENTORY_MODELS - total)
                    total += len(items)
                    for item in items:
                        name = identifier(item.get("name")).removeprefix("models/")
                        display = identifier(item.get("displayName") or name)
                        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", name) or any(value == token or (len(token) >= 8 and token in value) for value in (name, display)):
                            raise DiscoveryError("Invalid Gemini model identity")
                        actions = _string_list(item.get("supportedGenerationMethods", []))
                        types = []
                        if "generateContent" in actions:
                            types.append("chat")
                        if "embedContent" in actions or "batchEmbedContents" in actions:
                            types.append("embedding")
                        if actions and not types:
                            continue
                        limit = context_length(item.get("inputTokenLimit"), 0)
                        if previous := rows.get(name):
                            if previous.model_types != types or previous.max_tokens != limit:
                                raise DiscoveryError("Inconsistent Gemini model declaration")
                            continue
                        # A missing action list requires a matching configured model.
                        rows[name] = ModelMetadata(name, types, limit, display_name=display)
                    cursor = raw.get("nextPageToken", "")
                    if cursor == "":
                        return list(rows.values())
                    if (
                        not isinstance(cursor, str)
                        or len(cursor) > 4096
                        or cursor != cursor.strip()
                        or not cursor.isprintable()
                        or cursor in pages
                        or len(pages) >= 127
                        or cursor == token
                        or (len(token) >= 8 and token in cursor)
                    ):
                        raise DiscoveryError("Invalid Gemini page token")
                    pages.add(cursor)
        except TimeoutError:
            raise DiscoveryError("Gemini discovery timed out") from None


def huggingface_inference_headers(key: str | None, base: str) -> dict[str, str]:
    """Legacy plain HTTP TEI deployments received no token. Never add one on an insecure hop."""
    headers = {"Content-Type": "application/json"}
    if key and key != "x":
        url = urlsplit(base)
        if url.scheme == "http":
            try:
                if not ipaddress.ip_address(url.hostname or "").is_loopback:
                    return headers
            except ValueError:
                return headers
        headers.update(authorization(key, base))
    return headers


class HuggingFace(Base):
    """Discover a single model on a user-selected TEI or TGI deployment."""

    _FACTORY_NAME = "HuggingFace"

    @staticmethod
    def _capability(kind: Any) -> str:
        if isinstance(kind, dict):
            if "embedding" in kind:
                return "embedding"
            if "rerank" in kind or "reranker" in kind:
                return "rerank"
        elif isinstance(kind, str) and kind.strip():
            return "embedding" if "embedding" in kind.lower() else "chat"
        raise DiscoveryError("Unsupported HuggingFace inference model type")

    async def get_model_list(self) -> list[ModelMetadata]:
        # Validate without stripping a deployment's own path prefix.
        endpoint(self.base_url)
        base = self.base_url.rstrip("/")
        headers = authorization(self.api_key, base)
        async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
            info = await self._request(client, "GET", base + "/info", headers=headers)
        name = identifier(info.get("model_id"))
        token = access_token(self.api_key)
        if token and (name == token or (len(token) >= 8 and token in name)):
            raise DiscoveryError("Invalid model identity in remote inventory")
        capability = self._capability(info.get("model_type"))
        limit = context_length(info.get("max_input_length")) if info.get("max_input_length") is not None else 0
        if not limit:
            limit = context_length(info.get("max_total_tokens")) or 8192
        return [ModelMetadata(name=name, model_types=[capability], max_tokens=limit)]


class Ollama(Base):
    _FACTORY_NAME = "Ollama"

    async def get_model_list(self) -> list[ModelMetadata]:
        base = endpoint(self.base_url)
        headers = authorization(self.api_key, base, loopback_only=True)
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                tags = await self._request(client, "GET", base + "/api/tags", headers=headers)
                models = tags.get("models")
                if not isinstance(models, list) or len(models) > MAX_MODELS:
                    raise DiscoveryError("Invalid or excessive Ollama inventory")
                names = [identifier(model.get("name")) if isinstance(model, dict) else identifier(None) for model in models]
                if len(names) != len(set(names)):
                    raise DiscoveryError("Duplicate model identity in remote inventory")
                semaphore = asyncio.Semaphore(CONCURRENCY)

                async def detail(name: str) -> ModelMetadata:
                    async with semaphore:
                        raw = await self._request(client, "POST", base + "/api/show", headers=headers, json={"model": name})
                    capabilities, info = raw.get("capabilities"), raw.get("model_info")
                    details = raw.get("details", {})
                    if not isinstance(capabilities, list) or any(not isinstance(value, str) for value in capabilities) or not isinstance(info, dict) or not isinstance(details, dict):
                        raise DiscoveryError("Invalid Ollama model metadata")
                    types = {"completion": "chat", "vision": "image2text", "embedding": "embedding"}
                    model_types = list(dict.fromkeys(types[value] for value in capabilities if value in types))
                    if not model_types:
                        raise DiscoveryError("Unsupported Ollama model capabilities")
                    family = info.get("general.architecture", details.get("family", ""))
                    context = info.get(f"{family}.context_length", 8192)
                    if type(context) is not int or not 0 <= context <= 2147483647:
                        raise DiscoveryError("Invalid Ollama model context length")
                    features = [feature for value, feature in (("tools", "is_tools"), ("thinking", "thinking")) if value in capabilities]
                    return ModelMetadata(name, model_types, context, features, name)

                tasks = [asyncio.create_task(detail(name)) for name in names]
                try:
                    return await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await finish_owned_work(asyncio.gather(*tasks, return_exceptions=True))
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class OpenAIAPICompatible(Base):
    _FACTORY_NAME = "OpenAI-API-Compatible"
    _SUPPORTED = {"chat", "image2text", "embedding", "rerank"}

    @staticmethod
    def _infer_model_types(name: str) -> list[str]:
        name = name.lower()
        for hints, capability in (
            (("rerank",), "rerank"),
            (("embed", "bge"), "embedding"),
            (("asr", "stt", "transcrib", "whisper"), "speech2text"),
            (("tts", "text-to-speech"), "tts"),
        ):
            if any(hint in name for hint in hints):
                return [capability]
        vision = ("vl", "vision", "llava", "minicpm-v", "gpt-4o", "glm-4v", "qvq", "pixtral")
        return ["chat", "image2text"] if any(hint in name for hint in vision) else ["chat"]

    def _metadata(self, model: dict[str, Any]) -> ModelMetadata | None:
        name = identifier(model.get("id"))
        inferred = self._infer_model_types(name)
        supported = self._SUPPORTED
        if self._FACTORY_NAME == "OpenAI-API-Compatible":
            # OCR is an inventory hint, not a callable compatible chat model.
            if "ocr" in name.lower() and inferred[0] == "chat":
                return None
            supported = supported | {"speech2text", "tts"}
        types = [value for value in inferred if value in supported]
        context = context_length(model.get("context_length"), model.get("max_model_len"), model.get("max_tokens"))
        output = output_limit(model.get("max_completion_tokens")) if {"chat", "image2text"}.intersection(types) else None
        return ModelMetadata(name, types, context, [], name, output) if types else None

    async def get_model_list(self, *, probe: bool = False) -> list[ModelMetadata]:
        base = endpoint(self.base_url)
        headers = authorization(self.api_key, base)
        if self._FACTORY_NAME == "VLLM" and not self.api_key:
            # Non-secret placeholder for an unauthenticated self-hosted server.
            # A caller-supplied key still requires HTTPS or literal loopback.
            headers["Authorization"] = "Bearer x"
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                target = ensure_api_version(self.base_url) if self._FACTORY_NAME == "OpenAI-API-Compatible" else base + "/v1"
                raw = await self._request(client, "GET", target + "/models", headers=headers)
                result = []
                for model in inventory(raw, limit=MAX_INVENTORY_MODELS, probe=probe):
                    metadata = self._metadata(model)
                    if metadata is None:
                        continue
                    if probe and (declared := model.get("model_types")):
                        # A capability advertised as unsupported is not an implicit chat model.
                        if not isinstance(declared, list) or not all(isinstance(kind, str) for kind in declared):
                            continue
                        metadata.model_types = [kind.strip() for kind in declared]
                    result.append(metadata)
                return result
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class Jina(OpenAIAPICompatible):
    _FACTORY_NAME = "Jina"
    _SUPPORTED = {"chat", "embedding", "rerank"}

    def __init__(self, api_key: str, base_url: str = "") -> None:
        super().__init__(api_key, base_url or "https://api.jina.ai/v1")


class TongyiQianwen(OpenAIAPICompatible):
    _FACTORY_NAME = "Tongyi-Qianwen"
    _SUPPORTED = OpenAIAPICompatible._SUPPORTED | {"speech2text", "tts"}

    def __init__(self, api_key: str, base_url: str = "") -> None:
        if not access_token(api_key):
            raise ValueError("Supply a Tongyi-Qianwen API key")
        super().__init__(api_key, base_url)


class NVIDIA(OpenAIAPICompatible):
    _FACTORY_NAME = "NVIDIA"
    _CATALOG_URL = "https://api.ngc.nvidia.com/v2/search/catalog/resources/ENDPOINT"
    _PAGE_SIZE = 500

    @staticmethod
    def _publisher(value: str) -> str:
        return value.strip().lower().replace("_", "-")

    @classmethod
    def _active_endpoint(cls, item: dict[str, Any], today: date) -> tuple[str, str] | None:
        labels = item.get("labels")
        attributes = item.get("attributes", [])
        if not isinstance(labels, list) or not isinstance(attributes, list):
            return None
        free = False
        publisher = ""
        for label in labels:
            if not isinstance(label, dict):
                continue
            if label.get("key") == "nimType" and isinstance(values := label.get("values"), list):
                free = "Free Endpoint" in values
            if label.get("key") == "publisher" and isinstance(values := label.get("unresolvedValues"), list) and values and isinstance(values[0], str):
                publisher = cls._publisher(values[0])
        name = item.get("displayName") or item.get("name")
        if not free or not publisher or not isinstance(name, str) or not name:
            return None
        for attr in attributes:
            if isinstance(attr, dict) and attr.get("key") == "DEPRECATION":
                try:
                    if datetime.strptime(attr.get("value"), "%m/%d/%Y").date() <= today:
                        return None
                except (TypeError, ValueError):
                    return None
        return publisher, name

    async def _active_endpoints(self) -> set[tuple[str, str]]:
        today = datetime.now(UTC).date()
        active: set[tuple[str, str]] = set()
        total = None
        received = 0
        seen: set[bytes] = set()
        # Use a separate client so even cookies from /models cannot reach NGC.
        async with self._session() as client:
            while total is None or received < total:
                query = json.dumps({"page": len(seen), "pageSize": self._PAGE_SIZE}, separators=(",", ":"))
                payload = await self._request(client, "GET", self._CATALOG_URL, params={"q": query, "group-labels-by-labelset": "true"})
                groups = payload.get("results")
                if not isinstance(groups, list):
                    raise DiscoveryError("Invalid NVIDIA catalog groups")
                matches = [g for g in groups if isinstance(g, dict) and g.get("groupValue") == "ENDPOINT"]
                if len(matches) != 1:
                    raise DiscoveryError("Missing or ambiguous NVIDIA endpoint catalog")
                rows, count = matches[0].get("resources"), matches[0].get("totalCount")
                if type(count) is not int or not 0 < count <= MAX_INVENTORY_MODELS or (total is not None and total != count):
                    raise DiscoveryError("Invalid NVIDIA endpoint count")
                total = count
                if not isinstance(rows, list) or len(rows) != min(total - received, self._PAGE_SIZE):
                    raise DiscoveryError("Incomplete NVIDIA endpoint catalog")
                fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).digest()
                if fingerprint in seen:
                    raise DiscoveryError("Repeated NVIDIA endpoint page")
                seen.add(fingerprint)
                received += len(rows)
                for item in rows:
                    if isinstance(item, dict) and (key := self._active_endpoint(item, today)):
                        active.add(key)
        return active

    async def get_model_list(self, *, probe: bool = False) -> list[ModelMetadata]:
        base = endpoint(self.base_url or "https://integrate.api.nvidia.com/v1")
        hosted = urlsplit(base).hostname == "integrate.api.nvidia.com"
        headers = authorization(self.api_key, base)
        if hosted and not headers:
            raise DiscoveryError("NVIDIA requires an API key")
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS):
                async with self._session() as client:
                    raw = await self._request(client, "GET", base + "/v1/models", headers=headers, allow_array=True)
                rows = _complete_rows(raw, "data", MAX_INVENTORY_MODELS)
                active = await self._active_endpoints() if hosted else None
                result: dict[str, ModelMetadata] = {}
                for row in rows:
                    raw_id = row.get("id")
                    if not isinstance(raw_id, str) or not (name := raw_id.strip()) or name in result:
                        continue
                    publisher, _, model = name.partition("/")
                    if active is not None and (self._publisher(publisher), model) not in active:
                        continue
                    if metadata := self._metadata({**row, "id": name}):
                        result[name] = metadata
                if not result:
                    raise DiscoveryError("NVIDIA returned no available models")
                return [result[name] for name in sorted(result)]
        except TimeoutError:
            raise DiscoveryError("NVIDIA discovery timed out") from None


class GreenPT(OpenAIAPICompatible):
    _FACTORY_NAME = "GreenPT"
    _SUPPORTED = {"chat", "embedding", "rerank"}

    def __init__(self, api_key: str, base_url: str = "") -> None:
        super().__init__(api_key, greenpt_endpoint(base_url))

    async def get_model_list(self, *, probe: bool = False) -> list[ModelMetadata]:
        if not access_token(self.api_key):
            raise DiscoveryError("GreenPT requires an API key")
        return await super().get_model_list(probe=probe)

    def _metadata(self, model: dict[str, Any]) -> ModelMetadata | None:
        name = identifier(model.get("id"))
        if "@" in name:
            raise DiscoveryError("Invalid GreenPT model identity")
        if name in {"green-s", "green-s-pro"}:
            return ModelMetadata(name, ["speech2text"], 0, display_name=name)
        if "ocr" in name.lower():
            return None
        item = super()._metadata(model)
        if item is None:
            return None
        if name in {"green-embedding", "qwen3-embedding-8b", "green-rerank"}:
            item.max_tokens = 32768
        elif name in {"glm-5.2", "kimi-k2.7-code"}:
            item.max_tokens = 1_000_000 if name == "glm-5.2" else 262144
            item.features = ["is_tools"]
        return item


class FunASR(OpenAIAPICompatible):
    _FACTORY_NAME = "FunASR"

    async def get_model_list(self) -> list[ModelMetadata]:
        models = await super().get_model_list()
        if not models:
            raise DiscoveryError("FunASR returned an empty model list")
        return models

    def _metadata(self, model: dict[str, Any]) -> ModelMetadata:
        # Deployment IDs can be arbitrary, including names without an ASR hint.
        name = identifier(model.get("id"))
        return ModelMetadata(name, ["speech2text"], display_name=name)


class RAGcon(OpenAIAPICompatible):
    _FACTORY_NAME = "RAGcon"
    _SUPPORTED = {"chat", "image2text", "embedding", "rerank", "speech2text", "tts"}


class NewAPI(OpenAIAPICompatible):
    _FACTORY_NAME = "New API"
    _SUPPORTED = {"chat", "image2text", "embedding", "rerank", "speech2text", "tts"}

    async def get_model_list(self) -> list[ModelMetadata]:
        from core.llm.new_api import connection, wire_name

        key, base = connection(self.api_key, self.base_url)
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                raw = await self._request(client, "GET", base + "/models", headers={"Authorization": "Bearer " + key})
                if raw.get("error") is not None or raw.get("success", True) is not True:
                    raise DiscoveryError("New API discovery was rejected")
                rows = []
                for item in inventory(raw, limit=MAX_INVENTORY_MODELS):
                    model = self._metadata(item)
                    if model is None or key in {model.name, wire_name(model.name)}:
                        raise DiscoveryError("Invalid New API model identity")
                    rows.append(model)
                return rows
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class VLLM(OpenAIAPICompatible):
    _FACTORY_NAME = "VLLM"


class LMStudio(OpenAIAPICompatible):
    _FACTORY_NAME = "LM-Studio"
    # The registered rerank class is an unimplemented placeholder.
    _SUPPORTED = {"chat", "image2text", "embedding"}


class Xinference(OpenAIAPICompatible):
    _FACTORY_NAME = "Xinference"

    def _metadata(self, model: dict[str, Any]) -> ModelMetadata | None:
        name = identifier(model.get("id"))
        kind = model.get("model_type", "LLM")
        if not isinstance(kind, str):
            raise DiscoveryError("Invalid Xinference model type")
        # Xinference image models generate images; vision belongs to LLM abilities.
        if kind not in {"LLM", "chat", "embedding", "rerank", "audio"}:
            return None
        abilities = model.get("model_ability")
        if abilities is not None and (not isinstance(abilities, list) or any(not isinstance(value, str) for value in abilities)):
            raise DiscoveryError("Invalid Xinference model abilities")
        types = {"embedding": ["embedding"], "rerank": ["rerank"]}.get(kind, [])
        if kind in {"LLM", "chat"}:
            types = ["chat"] if abilities is None or "chat" in abilities else []
            if abilities is not None and "vision" in abilities:
                types.append("image2text")
        if kind == "audio":
            types = [capability for ability, capability in (("text2audio", "tts"), ("audio2text", "speech2text")) if ability in (abilities or [])]
        if not types:
            return None
        abilities = abilities or []
        features = [feature for value, feature in (("tools", "is_tools"), ("reasoning", "thinking")) if value in abilities]
        context = context_length(model.get("context_length"), model.get("max_tokens"))
        return ModelMetadata(name, types, context, features, name) if types else None


class OpenRouter(OpenAIAPICompatible):
    _FACTORY_NAME = "OpenRouter"

    def _metadata(self, model: dict[str, Any]) -> ModelMetadata | None:
        name = identifier(model.get("id"))
        architecture, top = model.get("architecture"), model.get("top_provider", {})
        if not isinstance(architecture, dict) or not isinstance(top, dict):
            raise DiscoveryError("Invalid OpenRouter model metadata")
        inputs, outputs = _string_list(architecture.get("input_modalities")), _string_list(architecture.get("output_modalities"))
        parameters = _string_list(model.get("supported_parameters", []))
        types = [capability for modality, capability in (("text", "chat"), ("image", "image2text")) if modality in inputs and "text" in outputs]
        if "text" in inputs and "embeddings" in outputs:
            types.append("embedding")
        if not types:
            return None
        if types == ["embedding"]:
            return ModelMetadata(name, types, context_length(model.get("context_length"), top.get("context_length")), [], name)
        features = (["is_tools"] if "tools" in parameters else []) + (["thinking"] if {"reasoning", "include_reasoning"} & set(parameters) else [])
        context = context_length(model.get("context_length"), top.get("context_length"))
        return ModelMetadata(name, types, context, features, name, output_limit(top.get("max_completion_tokens")))

    async def get_model_list(self) -> list[ModelMetadata]:
        base = endpoint(self.base_url or "https://openrouter.ai/api/v1")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or parsed.hostname != "openrouter.ai" or parsed.port not in {None, 443} or parsed.path not in {"", "/api"}:
            raise ValueError("OpenRouter discovery requires its official HTTPS origin")
        headers = authorization(self.api_key, base, openrouter=True)
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                raw = await self._request(client, "GET", "https://openrouter.ai/api/v1/models", headers=headers, params={"output_modalities": "all"})
                return [metadata for model in inventory(raw, limit=MAX_INVENTORY_MODELS) if (metadata := self._metadata(model)) is not None]
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class LocalAI(Ollama):
    _FACTORY_NAME = "LocalAI"

    async def get_model_list(self) -> list[ModelMetadata]:
        base = endpoint(self.base_url)
        headers = authorization(self.api_key, base)
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                tags = inventory(await self._request(client, "GET", base + "/api/tags", headers=headers), "models")
                callable_models = inventory(await self._request(client, "GET", base + "/v1/models", headers=headers))
                callable_names = {model["id"] for model in callable_models}
                names: list[tuple[str, str]] = []
                for model in tags:
                    tagged = model["name"]
                    name = tagged
                    if name not in callable_names:
                        # Only normalize a terminal tag when the second inventory
                        # confirms the base ID. Exact callable IDs take priority;
                        # a registry host's port is not a model tag.
                        candidate, separator, tag = tagged.rpartition(":")
                        if not separator or not tag or "/" in tag or candidate not in callable_names:
                            raise DiscoveryError("LocalAI tag has no callable model identity")
                        name = candidate
                    names.append((tagged, name))
                if len({name for _, name in names}) != len(names) or {name for _, name in names} != callable_names:
                    raise DiscoveryError("Ambiguous or incomplete LocalAI inventory")
                semaphore = asyncio.Semaphore(CONCURRENCY)

                async def detail(tagged: str, name: str) -> ModelMetadata:
                    async with semaphore:
                        raw = await self._request(client, "POST", base + "/api/show", headers=headers, json={"model": tagged})
                    capabilities, info = raw.get("capabilities"), raw.get("model_info")
                    if not isinstance(capabilities, list) or any(not isinstance(value, str) for value in capabilities) or not isinstance(info, dict):
                        raise DiscoveryError("Invalid LocalAI model metadata")
                    types = {"completion": "chat", "vision": "image2text", "embedding": "embedding", "rerank": "rerank"}
                    model_types = list(dict.fromkeys(types[value] for value in capabilities if value in types))
                    if not model_types:
                        raise DiscoveryError("Unsupported LocalAI model capabilities")
                    features = [feature for value, feature in (("tools", "is_tools"), ("thinking", "thinking")) if value in capabilities]
                    return ModelMetadata(name, model_types, context_length(info.get("general.context_length")), features, name)

                tasks = [asyncio.create_task(detail(tagged, name)) for tagged, name in names]
                try:
                    return await asyncio.gather(*tasks)
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await finish_owned_work(asyncio.gather(*tasks, return_exceptions=True))
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class FishAudio(Base):
    _FACTORY_NAME = "Fish Audio"

    async def get_model_list(self) -> list[ModelMetadata]:
        token = fish_access_token(self.api_key)
        base = endpoint(self.base_url or "https://api.fish.audio")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or parsed.hostname != "api.fish.audio" or parsed.port not in {None, 443} or parsed.path not in {"", "/tts", "/v1/tts"}:
            raise ValueError("Fish Audio discovery requires its official HTTPS origin")
        result: list[ModelMetadata] = []
        seen: set[str] = set()
        expected_total: int | None = None
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                for page_number in range(1, 12):
                    raw = await self._request(
                        client, "GET", "https://api.fish.audio/model", headers={"Authorization": "Bearer " + token}, params={"page_size": 10, "page_number": page_number, "self": "true"}
                    )
                    items, total = raw.get("items"), raw.get("total")
                    if not isinstance(items, list) or len(items) > 10 or type(total) is not int or total < 0 or total > MAX_MODELS:
                        raise DiscoveryError("Invalid or excessive Fish Audio inventory")
                    if expected_total is not None and total != expected_total:
                        raise DiscoveryError("Fish Audio inventory changed during pagination")
                    expected_total = total
                    for item in items:
                        if not isinstance(item, dict):
                            raise DiscoveryError("Invalid Fish Audio model metadata")
                        name = identifier(item.get("_id"))
                        if len(name) not in {24, 32} or any(char not in "0123456789abcdefABCDEF" for char in name) or name in seen:
                            raise DiscoveryError("Invalid or duplicate Fish Audio model identity")
                        title = item.get("title", name)
                        if not isinstance(title, str) or not title.strip() or len(title) > 512 or any(ord(char) < 32 for char in title):
                            raise DiscoveryError("Invalid Fish Audio model title")
                        seen.add(name)
                        result.append(ModelMetadata(name, ["tts"], 8192, [], title))
                    if len(result) == total:
                        return result
                    if not items or len(result) > total:
                        raise DiscoveryError("Inconsistent Fish Audio inventory pagination")
                raise DiscoveryError("Fish Audio inventory exceeds its page limit")
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class VolcEngine(Base):
    _FACTORY_NAME = "VolcEngine"

    def _metadata(self, model: dict[str, Any]) -> ModelMetadata | None:
        name = identifier(model.get("id"))
        status = model.get("status", "")
        if not isinstance(status, str):
            raise DiscoveryError("Invalid VolcEngine model status")
        if status == "Shutdown":
            return None
        domain = model.get("domain", "")
        tasks = _string_list(model.get("task_type", []))
        modalities = model.get("modalities", {})
        features, limits = model.get("features", {}), model.get("token_limits", {})
        if not isinstance(domain, str) or any(not isinstance(value, dict) for value in (modalities, features, limits)):
            raise DiscoveryError("Invalid VolcEngine model metadata")
        inputs = _string_list(modalities.get("input_modalities", []))
        outputs = _string_list(modalities.get("output_modalities", []))
        # Expose only capabilities implemented by the Python runtime registry.
        if domain == "Embedding" or set(tasks) & {"TextEmbedding", "ImageEmbedding"}:
            types = ["embedding"]
        elif domain == "ImageGeneration":
            # Ark says an image model by its domain; such a model has no token limits to read a context from.
            return ModelMetadata(name, ["image_generation"], 0, [], name)
        elif domain == "VideoGeneration":
            # Only the pinned Seedance models have a matching video adapter.
            if name in VIDEO_MODELS[self._FACTORY_NAME]:
                return ModelMetadata(name, ["video_generation"], 0, [], name)
            return None
        else:
            types = (["chat"] if "text" in outputs else []) + (["embedding"] if {"embedding", "embeddings"}.intersection(outputs) else [])
            if "image" in inputs and "text" in outputs:
                types.append("image2text")
        tools = features.get("tools", {})
        if not isinstance(tools, dict) or type(tools.get("function_calling", False)) is not bool:
            raise DiscoveryError("Invalid VolcEngine tools metadata")
        reasoning = limits.get("max_reasoning_token_length", 0)
        if type(reasoning) is not int:
            raise DiscoveryError("Invalid VolcEngine reasoning token limit")
        context_length(reasoning)
        context = context_length(limits.get("max_input_token_length"))
        flags = (["is_tools"] if tools.get("function_calling", False) else []) + (["thinking"] if reasoning > 0 else [])
        return ModelMetadata(name, types, context, flags, name) if types else None

    async def get_model_list(self) -> list[ModelMetadata]:
        base = endpoint(self.base_url or "https://ark.cn-beijing.volces.com/api/v3")
        parsed = urlsplit(base)
        if parsed.scheme != "https" or parsed.hostname != "ark.cn-beijing.volces.com" or parsed.port not in {None, 443} or parsed.path not in {"", "/api/v3"}:
            raise ValueError("VolcEngine discovery requires its official HTTPS origin")
        token, payload = decode_volc_credentials(self.api_key)
        if set(payload) - {"api_key", "ark_api_key", "ep_id", "endpoint_id", "dimensions", "encoding_format", "is_tools"}:
            raise ValueError("Invalid VolcEngine credential fields")
        if any(not 33 <= ord(char) <= 126 for char in token):
            raise ValueError("Invalid VolcEngine API key")
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                raw = await self._request(client, "GET", "https://ark.cn-beijing.volces.com/api/v3/models", headers={"Authorization": "Bearer " + token})
                return [metadata for model in inventory(raw, limit=MAX_INVENTORY_MODELS) if (metadata := self._metadata(model)) is not None]
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None


class AIMLAPI(Base):
    """One model ID can occur under several different AIMLAPI endpoint families."""

    _FACTORY_NAME = "aimlapi.com"
    _VISION_HINTS = (
        "gpt-4o",
        "gpt-4.1",
        "gpt-4-turbo",
        "gpt-5",
        "chatgpt-4o",
        "claude-3",
        "claude-opus-4",
        "claude-sonnet-4",
        "claude-haiku-4",
        "gemini",
        "qwen-vl",
        "qwen2-vl",
        "qwen2.5-vl",
        "qwen3-vl",
        "internvl",
        "llava",
        "pixtral",
        "minicpm-v",
        "glm-4v",
        "glm-4.1v",
        "llama-3.2",
        "llama-4",
        "grok-2-vision",
        "grok-4",
        "vision",
        "-vl",
    )
    _CAPABILITIES = {
        "openai/chat-completions": "chat",
        "openai/responses/submit": "chat",
        "anthropic/messages": "chat",
        "openai/embeddings": "embedding",
    }

    async def get_model_list(self) -> list[ModelMetadata]:
        base = ensure_api_version(aimlapi_endpoint(self.base_url))
        endpoint(base)
        headers = authorization(self.api_key, base)
        if not headers:
            raise DiscoveryError("AIMLAPI requires a key")
        headers.update(model_headers(base))
        try:
            async with asyncio.timeout(DISCOVERY_SECONDS), self._session() as client:
                raw = await self._request(client, "GET", base + "/models", headers=headers, allow_array=True)
        except TimeoutError:
            raise DiscoveryError("Model discovery timed out") from None
        if raw.get("error") is not None:
            raise DiscoveryError("AIMLAPI inventory unavailable")
        merged: dict[str, ModelMetadata] = {}
        for row in _complete_rows(raw, "data", MAX_INVENTORY_MODELS):
            kind = row.get("type")
            capability = self._CAPABILITIES.get(kind) if isinstance(kind, str) else None
            if not capability or not row.get("id"):
                continue
            name = identifier(row["id"])
            if "@" in name:
                raise DiscoveryError("Invalid AIMLAPI model identity")
            if name not in merged:
                info = row.get("info")
                length = context_length(info.get("contextLength") if isinstance(info, dict) else None)
                merged[name] = ModelMetadata(name, [], length or 8192)
            types = merged[name].model_types
            if capability not in types:
                types.append(capability)
            if capability == "chat" and "image2text" not in types and any(hint in name.lower() for hint in self._VISION_HINTS):
                types.append("image2text")
        return list(merged.values())
