"""Check MiniMax business errors before OpenAI-compatible clients discard them."""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx2

from common.token_utils import ChatTokens, chat_tokens_from_response


class MiniMaxError(RuntimeError):
    def __init__(self, message: str, status: int) -> None:
        self.status_code = status
        self.tokens: ChatTokens | None = None
        super().__init__(f"MiniMax HTTP {status}: {message}")


def check_minimax_response(data: Any, status: int = 200) -> None:
    """Expose a bounded reason to retry logic, never a provider's free-form message."""
    if not isinstance(data, dict):
        raise MiniMaxError("invalid response", status)
    base = data.get("base_resp") or {}
    if not isinstance(base, dict):
        raise MiniMaxError("invalid base_resp", status)
    code = base.get("status_code", 0)
    error = data.get("error")
    if type(code) is int and code == 0 and error is None and 200 <= status < 300:
        return
    fields = [base.get("status_msg")]
    if isinstance(error, dict):
        fields.extend(error.get(key) for key in ("message", "type", "code"))
    reason = "provider error"
    for field in fields:
        if not isinstance(field, (int, str)):
            continue
        lower = str(field).lower().replace("_", " ")
        if "frequency limit" in lower:
            reason = "frequency limit reached (rate limit)"
            break
        if "rate limit" in lower or "too many requests" in lower or lower == "429":
            reason = "rate limit exceeded"
            break
    if type(code) is int and code and abs(code) < 10**10:
        reason += f" (status_code {code})"
    raise MiniMaxError(reason, status)


class _MiniMaxEvents(httpx2.AsyncByteStream):
    """Inspect each complete SSE event without buffering the entire answer."""

    def __init__(self, response: httpx2.Response, client: "MiniMaxClient") -> None:
        self.response = response
        self.client = client

    async def __aiter__(self) -> AsyncIterator[bytes]:
        fields: list[str] = []
        size = 0
        try:
            async for line in self.response.aiter_lines():
                if line.startswith("data:"):
                    value = line[5:].lstrip(" ")
                    size += len(value) + 1
                    if size > 4 * 1024 * 1024:
                        raise MiniMaxError("oversized stream event", self.response.status_code)
                    fields.append(value)
                if not line and fields:
                    event = "\n".join(fields)
                    fields.clear()
                    size = 0
                    if event.strip() not in ("", "[DONE]"):
                        self.client.check(event, self.response.status_code)
                yield (line + "\n").encode()
            if fields and "\n".join(fields).strip() not in ("", "[DONE]"):
                self.client.check("\n".join(fields), self.response.status_code)
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await self.response.aclose()


class MiniMaxClient(httpx2.AsyncClient):
    """A single SDK call owns this client, including any outstanding SSE stream."""

    failure: MiniMaxError | None = None
    _snapshot: ChatTokens | None = None

    @contextmanager
    def provider_errors(self) -> Iterator[None]:
        # LiteLLM/OpenAI can wrap transport exceptions as connection errors.
        try:
            yield
        except Exception:
            if self.failure is None:
                raise
            raise self.failure from None

    def check(self, content: str | bytes, status: int) -> None:
        try:
            data = json.loads(content)
        except (ValueError, UnicodeError):
            data = None
        try:
            check_minimax_response(data, status)
        except MiniMaxError as exc:
            # LiteLLM delays the usage frame until successful completion.
            # Retain only the last accepted snapshot, never the failing event.
            exc.tokens = self._snapshot
            self.failure = exc
            raise
        if "usage" in data:
            snapshot = chat_tokens_from_response(data)
            if snapshot.calls:
                self._snapshot = snapshot

    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        response = await super().send(request, **kwargs)
        if response.is_success and "text/event-stream" in response.headers.get("content-type", "").lower():
            headers = response.headers.copy()
            # aiter_lines decodes compression and canonicalizes the line endings.
            headers.pop("content-encoding", None)
            headers.pop("content-length", None)
            return httpx2.Response(response.status_code, headers=headers, request=request, stream=_MiniMaxEvents(response, self), extensions=response.extensions)
        try:
            self.check(await response.aread(), response.status_code)
            return response
        finally:
            await response.aclose()
