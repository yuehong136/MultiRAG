"""Shared transport validation for the self-hosted New API provider."""

import os

import httpx2
from openai import AsyncOpenAI, OpenAI

from common.url_utils import ensure_api_version

CAPABILITIES = frozenset({"chat", "image2text", "embedding", "rerank", "speech2text", "tts"})


def connection(key: str, base_url: str, *, rerank: bool = False) -> tuple[str, str]:
    from core.llm.model_meta import authorization, endpoint

    endpoint(base_url)
    auth = authorization(key, base_url)
    if not auth:
        raise ValueError("New API requires a credential")
    base = base_url.rstrip("/")
    if not rerank or not base.endswith("/rerank"):
        base = ensure_api_version(base)
    return auth["Authorization"].removeprefix("Bearer "), base


def wire_name(model_name: str) -> str:
    name = model_name.partition("___")[0]
    if not name or name.strip() != name or not name.isprintable():
        raise ValueError("Invalid New API model name")
    return name


def sync_client(key: str, base_url: str) -> OpenAI:
    key, base = connection(key, base_url)
    return OpenAI(api_key=key, base_url=base, timeout=int(os.environ.get("LLM_TIMEOUT_SECONDS", 600)), http_client=httpx2.Client(trust_env=False, follow_redirects=False))


def async_client(key: str, base_url: str) -> AsyncOpenAI:
    key, base = connection(key, base_url)
    return AsyncOpenAI(api_key=key, base_url=base, timeout=int(os.environ.get("LLM_TIMEOUT_SECONDS", 600)), http_client=httpx2.AsyncClient(trust_env=False, follow_redirects=False))
