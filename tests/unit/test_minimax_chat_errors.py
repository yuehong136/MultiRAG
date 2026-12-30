"""Use the registered adapter and the synchronous client against the same loopback server."""

import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from common.token_utils import ChatStreamFailure, ChatTokens
from core.llm import ChatModel
from core.llm.chat_model.models.minimax_chat import MiniMaxChat
from tests.support.openai_http import finish_test_logging
from tests.support.resource_journal import ResourceJournal

pytestmark = pytest.mark.usefixtures("owned_model_http")

_PRIVATE = "do-not-echo-fixture"
_LIMIT = {"base_resp": {"status_code": 1027, "status_msg": f"frequency limit reached {_PRIVATE}"}}
_COMPATIBLE = {"error": {"code": "rate_limit_exceeded", "message": _PRIVATE}}


@pytest.fixture
def minimax_http() -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []
    journal = ResourceJournal("minimax-errors")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            kind = self.path.split("/")[1]
            seen.append(kind)
            stream = data.get("stream", False)
            error = _COMPATIBLE if kind in {"http", "compatible"} else _LIMIT
            body = json.dumps(error)
            sse = stream and kind not in {"http", "json"}
            if sse:
                body = f"data: {body}\r\n\r\ndata: [DONE]\r\n\r\n"
                if kind == "late":
                    chunk = {
                        "usage": {"prompt_tokens": 2, "completion_tokens": 5, "total_tokens": 7},
                        "id": "partial",
                        "model": "MiniMax-M2",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "choices": [{"index": 0, "delta": {"content": "partial\n"}, "finish_reason": None}],
                    }
                    body = f"data: {json.dumps(chunk)}\r\n\r\n" + body
            if kind == "control":
                body = _control_body(data)
            self.send_response(429 if kind == "http" else 200)
            self.send_header("Content-Type", "text/event-stream" if sse else "application/json")
            self.send_header("Content-Length", str(len(body.encode())))
            self.end_headers()
            self.wfile.write(body.encode())

    journal.event("reserve-server", host="127.0.0.1", port=0)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    address = ("127.0.0.1", server.server_port)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, name="minimax-error-server")
    journal.event("reserve-thread", name=worker.name, address=list(address))
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
        with socket.socket() as reader:
            reader.settimeout(1)
            absent = reader.connect_ex(address) != 0
        journal.event("listener-independent-readback", address=list(address), absent=absent, thread_absent=not worker.is_alive())
        assert absent and not worker.is_alive()


@pytest.mark.parametrize("kind", ["http", "base", "compatible", "json", "late"])
@pytest.mark.parametrize("stream", [True, False])
async def test_minimax_error_on_both_clients(minimax_http: tuple[str, list[str]], kind: str, stream: bool) -> None:
    url, seen = minimax_http
    retries = 1 if stream and kind in {"late", "base"} else 0
    model = ChatModel["MiniMax"]("fixture", "MiniMax-M2", f"{url}/{kind}/v1", provider="MiniMax", max_retries=retries, retry_interval=0)
    messages = [{"role": "user", "content": "hi"}]
    try:
        if stream:
            parts = [p async for p in model.async_chat_streamly("", messages, {})]
            answer = "".join(p for p in parts if isinstance(p, str))
            assert isinstance(parts[-2], ChatStreamFailure)
            assert isinstance(parts[-1], ChatTokens)
            assert parts[-2].tokens == parts[-1] == (7 if kind == "late" else 0)
            assert parts[-1].calls == int(kind == "late")
            if kind == "late":
                assert (parts[-1].prompt, parts[-1].completion) == (2, 5)
        else:
            answer, tokens = await model.async_chat("", messages, {})
            assert tokens == 0
        assert seen == [kind] * (2 if stream and kind == "base" else 1)
        expected_code = "MAX_RETRIES_EXCEEDED" if stream and kind == "base" else "RATE_LIMIT_EXCEEDED"
        assert answer.count("**ERROR**") == 1 and _PRIVATE not in answer and expected_code in answer
        assert "429" in answer if kind == "http" else ("rate limit" in answer)
        if stream and kind == "late":
            assert answer.count("partial") == 1
    finally:
        await finish_test_logging()

    sync = MiniMaxChat("fixture", "MiniMax-M2", f"{url}/{kind}/v1/chat/completions", max_retries=0)
    try:
        if stream:
            pieces = list(sync.chat_streamly("", messages, {}))
            assert pieces[-1] == (7 if kind == "late" else 0)
            text = "".join(p for p in pieces if isinstance(p, str))
        else:
            text, tokens = sync.chat("", messages, {})
            assert tokens == 0
        assert "**ERROR**" in text and "rate limit" in text and _PRIVATE not in text
        if stream and kind == "late":
            assert text.count("partial") == 1
        assert len(seen) == (3 if stream and kind == "base" else 2)
    finally:
        sync.client.close()


_MARKER = "]<]minimax[>["


def _control_body(data: dict[str, Any]) -> str:
    stream = data.get("stream", False)
    call = data.get("tools") and not any(m.get("role") == "tool" for m in data["messages"])
    text = _MARKER if call else f"MiniMax 好{_MARKER}结果[mi"
    pieces = list(text) if stream else [text]
    frames = []
    for i, piece in enumerate(pieces):
        last = i + 1 == len(pieces)
        value: dict[str, Any] = {"content": piece, "role": "assistant"}
        if call and last:
            value["tool_calls"] = [{"id": "search-one", "index": 0, "type": "function", "function": {"name": "search", "arguments": json.dumps({"query": _MARKER})}}]
        choice = {"index": 0, "delta" if stream else "message": value, "finish_reason": ("tool_calls" if call else "stop") if last else None}
        frame: dict[str, Any] = {"model": "MiniMax-M2", "object": "chat.completion.chunk" if stream else "chat.completion", "id": "reply", "created": 1, "choices": [choice]}
        if last:
            frame["usage"] = {"prompt_tokens": 2, "completion_tokens": 5, "total_tokens": 7}
        frames.append(json.dumps(frame))
    if stream:
        return "".join(f"data: {frame}\n\n" for frame in frames) + "data: [DONE]\n\n"
    return frames[0]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tools", [False, True])
async def test_minimax_control_is_filtered_only_from_answer(minimax_http: tuple[str, list[str]], stream: bool, tools: bool) -> None:
    url, seen = minimax_http
    model = ChatModel["MiniMax"]("fixture", "MiniMax-M2", f"{url}/control/v1", provider="MiniMax", max_retries=0)
    messages = [{"role": "user", "content": "hi"}]
    calls = []

    class Session:
        async def tool_call_async(self, name: str, arguments: dict[str, Any]) -> dict[str, str]:
            calls.append((name, arguments))
            return {"content": "ok"}

    if tools:
        model.bind_tools(Session(), [{"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}}])
    try:
        if stream:
            iterator = model.async_chat_streamly_with_tools if tools else model.async_chat_streamly
            parts = [p async for p in iterator("", messages, {})]
            answer = "".join(p for p in parts if isinstance(p, str))
            tokens = parts[-1]
        else:
            method = model.async_chat_with_tools if tools else model.async_chat
            answer, tokens = await method("", messages, {})
        if tools:
            *updates, answer = answer.split("</tool_call>")
            assert len(updates) == (2 if stream else 1)
            assert all(item.startswith("<tool_call>") for item in updates)
            completed = json.loads(updates[-1].removeprefix("<tool_call>"))
            assert completed["args"] == {"query": _MARKER}
        assert answer == "MiniMax 好结果[mi"
        assert seen == ["control"] * (2 if tools else 1)
        assert tokens == 7 * len(seen)
        assert calls == ([("search", {"query": _MARKER})] if tools else [])
    finally:
        await finish_test_logging()

    if tools:
        return
    sync = MiniMaxChat("fixture", "MiniMax-M2", f"{url}/control/v1/chat/completions", max_retries=0)
    try:
        if stream:
            pieces = list(sync.chat_streamly("", messages, {}))
            assert pieces[-1] == 7
            assert "".join(p for p in pieces if isinstance(p, str)) == answer
        else:
            assert sync.chat("", messages, {}) == (answer, 7)
    finally:
        sync.client.close()
