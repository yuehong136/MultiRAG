"""Feed the same in-memory HTTP replies to the SDK's HTTPX2 and LiteLLM's HTTPX."""

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import httpx2
import pytest


async def finish_test_logging() -> None:
    """Finish callbacks while this test's event loop is still available."""
    from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER as worker

    if worker._bound_loop is asyncio.get_running_loop():
        if worker._queue is not None:
            await asyncio.wait_for(worker._queue.join(), timeout=3)
        await asyncio.wait_for(worker.stop(), timeout=3)


def reject_openai_network(patch: pytest.MonkeyPatch) -> None:
    """Controlled tests may implement send(), but must never reach provider I/O."""
    for client in (httpx.Client, httpx.AsyncClient, httpx2.Client, httpx2.AsyncClient):
        original = client._transport_for_url

        def local_transport(self: Any, url: httpx.URL | httpx2.URL, _original: Callable[..., Any] = original) -> Any:
            if url.host == "api.openai.com":
                pytest.fail("Controlled OpenAI request reached the network transport")
            return _original(self, url)

        patch.setattr(client, "_transport_for_url", local_transport)


def intercept_chat(patch: pytest.MonkeyPatch, respond: Callable[[httpx.Request], httpx.Response]) -> None:
    """Keep both libraries' actual send, streaming, serialisation and error handling."""

    def v2(request: httpx2.Request) -> httpx2.Response:
        wire = httpx.Request(request.method, str(request.url), headers=request.headers.multi_items(), content=request.content)
        answer = respond(wire)
        return httpx2.Response(answer.status_code, headers=answer.headers.multi_items(), content=answer.content)

    bundle = httpx.MockTransport(respond)
    sdk = httpx2.MockTransport(v2)
    for cls in (httpx.Client, httpx.AsyncClient):
        patch.setattr(cls, "_transport_for_url", lambda self, url: bundle)
    for cls in (httpx2.Client, httpx2.AsyncClient):
        patch.setattr(cls, "_transport_for_url", lambda self, url: sdk)
