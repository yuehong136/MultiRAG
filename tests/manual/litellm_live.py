"""Live check of the LiteLLM chat driver in ``core/llm`` against a real model service.

Not collected by pytest. The unit tests replace ``litellm.acompletion``, so
they cannot show that a LiteLLM release still sends what a provider accepts;
run this after changing the pinned version. It calls the registered driver of
one provider: a plain answer, a streamed answer, a tool call (complete and
streamed), an answer with reasoning, and a question about a picture. No
credential is printed.

    PYTHONPATH=. LITELLM_LIVE_API_KEY=... LITELLM_LIVE_CHAT_MODEL=<model> \
        uv run python tests/manual/litellm_live.py

Optional: LITELLM_LIVE_FACTORY (default ``Tongyi-Qianwen``),
LITELLM_LIVE_BASE_URL (default: the provider's own default),
LITELLM_LIVE_VISION_MODEL (asked about a picture; skipped when unset),
LITELLM_LIVE_REASONING_MODEL (default: the chat model) and
LITELLM_LIVE_REASONING_CONF, the generation settings that switch reasoning on
as JSON (default ``{"extra_body": {"enable_thinking": true}}``, DashScope's
switch; set it to ``{}`` to skip the reasoning call).
"""

import asyncio
import base64
import contextlib
import importlib.metadata
import io
import json
import os
import struct
import sys
import zlib
from collections.abc import Callable
from typing import Any

_PROMPT = [{"role": "user", "content": "Reply with the single word: pong"}]
_SECRET = "7319"
_TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_code",
        "description": "Returns the access code of a room.",
        "parameters": {"type": "object", "properties": {"room": {"type": "string", "description": "The name of the room."}}, "required": ["room"]},
    },
}
_TOOL_PROMPT = [{"role": "user", "content": "What is the access code of the room 'atlas'? Look it up with the tool and answer with the code."}]


def _red_square(side: int = 64) -> str:
    """A solid red PNG as a data URL; providers refuse images of only a few pixels."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\x00" + b"\xff\x00\x00" * side) * side
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png).decode()


class _Rooms:
    """The tool session: answers the one tool and remembers that it was asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def tool_call_async(self, name: str, arguments: dict[str, Any]) -> str:
        self.calls.append((name, arguments))
        return f"The access code is {_SECRET}."


async def _collect(stream: Any) -> tuple[str, int]:
    """A driver stream as its text and the token count it ends with."""
    text, tokens = "", 0
    async for piece in stream:
        if isinstance(piece, int):
            tokens = piece
        else:
            text += piece
    return text, tokens


def _driver(factory: str, model_name: str, api_key: str, base_url: str) -> Any:
    from core.llm import ChatModel

    return ChatModel[factory](api_key, model_name, base_url or None, provider=factory, max_retries=0)


async def _run(failures: list[str], say: Callable[[str], None]) -> None:
    api_key = os.environ["LITELLM_LIVE_API_KEY"]
    factory = os.environ.get("LITELLM_LIVE_FACTORY", "Tongyi-Qianwen")
    base_url = os.environ.get("LITELLM_LIVE_BASE_URL", "")
    chat_model = os.environ["LITELLM_LIVE_CHAT_MODEL"]
    vision_model = os.environ.get("LITELLM_LIVE_VISION_MODEL", "")
    reasoning_model = os.environ.get("LITELLM_LIVE_REASONING_MODEL", "") or chat_model
    reasoning_conf = json.loads(os.environ.get("LITELLM_LIVE_REASONING_CONF", '{"extra_body": {"enable_thinking": true}}'))

    model = _driver(factory, chat_model, api_key, base_url)
    say(f"litellm {importlib.metadata.version('litellm')}; driver={type(model).__name__}; model sent to LiteLLM={model.model_name!r}")

    def check(name: str, passed: bool, detail: str) -> None:
        say(f"{name}: {'ok' if passed else 'FAILED'} {detail}")
        if not passed:
            failures.append(name)

    answer, tokens = await model.async_chat("", list(_PROMPT), {})
    check("chat", "pong" in answer.lower() and tokens > 0, f"content={answer[:60]!r} tokens={tokens}")

    text, tokens = await _collect(model.async_chat_streamly("", list(_PROMPT), {}))
    check("stream", "pong" in text.lower() and tokens > 0, f"content={text[:60]!r} tokens={tokens}")

    rooms = _Rooms()
    model.bind_tools(rooms, [_TOOL])
    answer, tokens = await model.async_chat_with_tools("", list(_TOOL_PROMPT), {})
    check("tools", _SECRET in answer and rooms.calls[:1] == [("lookup_code", {"room": "atlas"})], f"calls={rooms.calls} tokens={tokens} answer_has_code={_SECRET in answer}")

    rooms.calls.clear()
    text, tokens = await _collect(model.async_chat_streamly_with_tools("", list(_TOOL_PROMPT), {}))
    check("tools stream", _SECRET in text and bool(rooms.calls), f"calls={rooms.calls} tokens={tokens} answer_has_code={_SECRET in text}")

    if reasoning_conf:
        thinker = _driver(factory, reasoning_model, api_key, base_url)
        question = [{"role": "user", "content": "Which is larger, 9.11 or 9.9? Answer with the number only."}]
        text, tokens = await _collect(thinker.async_chat_streamly("", question, reasoning_conf))
        reasoning, _, answer = text.rpartition("</think>")
        check("reasoning", "<think>" in text and "9.9" in answer, f"model={reasoning_model!r} reasoning_chars={len(reasoning)} answer={answer.strip()[:40]!r} tokens={tokens}")

    if vision_model:
        seer = _driver(factory, vision_model, api_key, base_url)
        question = [{"role": "user", "content": [{"type": "text", "text": "What colour is this image? Answer with one word."}, {"type": "image_url", "image_url": {"url": _red_square()}}]}]
        answer, tokens = await seer.async_chat("", question, {})
        check("image", ("red" in answer.lower() or "红" in answer) and tokens > 0, f"model={vision_model!r} content={answer[:40]!r} tokens={tokens}")


def main() -> int:
    if not os.environ.get("LITELLM_LIVE_API_KEY") or not os.environ.get("LITELLM_LIVE_CHAT_MODEL"):
        print("Set LITELLM_LIVE_API_KEY and LITELLM_LIVE_CHAT_MODEL.", file=sys.stderr)
        return 2
    failures: list[str] = []
    # LiteLLM's notices are printed, not logged; they are collected apart from the results and reported at the end.
    printed, results = io.StringIO(), sys.stdout
    with contextlib.redirect_stdout(printed):
        asyncio.run(_run(failures, lambda line: print(line, file=results, flush=True)))
    notices = sorted({line.strip() for line in printed.getvalue().splitlines() if line.strip()})
    print(f"written to stdout by libraries: {len(notices)} distinct line(s)")
    for line in notices[:10]:
        print("  ", line[:160])
    if any(os.environ["LITELLM_LIVE_API_KEY"] in line for line in notices):
        failures.append("the credential appeared in library output")
    for failure in failures:
        print("FAILED:", failure, file=sys.stderr)
    print("result:", "FAILED" if failures else "OK")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
