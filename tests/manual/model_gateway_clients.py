"""Run the installed Claude Code and Codex against the model gateway and keep what they send.

Not collected by pytest. The gateway runs in this process on a free local port
with an in-memory store; its upstream is a scripted model service, so nothing
leaves the machine and no model is billed. Each client gets an empty
configuration directory and a scratch workspace of its own.

    PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_clients.py --out <directory>

``--client claude-code|codex``, ``--variant <name>`` and ``--scenario <name>``
narrow the run (all repeatable). Codex's ``bridge`` variant calls a model the
scripted service has no Responses API for, so the gateway asks it over chat
completions. ``--corpus`` also writes shape-only copies of the requests (no
prompt text, no paths, no credentials) to ``tests/fixtures/model_gateway/clients``
for ``tests/unit/test_model_gateway_client_corpus.py``. The full captures in
``--out`` hold the clients' own prompts and this machine's paths; keep them out
of the repository.

``--live`` replaces the scripted upstream with a real model service, addressed
by the production relay rules, and asks the model plain questions instead of
scripted ones. It calls the provider and is billed there:

    MODEL_GATEWAY_LIVE_API_KEY=... MODEL_GATEWAY_LIVE_CHAT_MODEL=<model> ... --live

MODEL_GATEWAY_LIVE_FACTORY (default ``Tongyi-Qianwen``) and
MODEL_GATEWAY_LIVE_BASE_URL are optional. No credential is printed or written
to ``--out``.
"""

import argparse
import dataclasses
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    # On this host a process that imported the app before it ever started a console child can no longer start one (exit 0xC0000142).
    subprocess.run(["cmd", "/c", "ver"], capture_output=True, check=False)

import httpx

from api.model_gateway.store import PublicModel
from api.model_gateway.web_search import Hit, SearchSettings, SearchTool
from tests.support.model_gateway_clients import (
    CHAT_ONLY_MODEL,
    ClientRun,
    Exchange,
    Recorder,
    RecordingTransport,
    ScriptedUpstream,
    client_version,
    gateway_app,
    live_target,
    run_claude_code,
    run_codex,
    serve,
    shape_exchange,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "model_gateway" / "clients"
NOTES_TOKEN, OTHER_TOKEN = "ZEBRA-4821", "TIGER-7733"
SEARCH_TOKEN = "OSPREY-5512"


async def _found(settings: SearchSettings, query: str, tool: SearchTool) -> list[Hit]:
    """Stands in for the search service, so a run needs none and its result is known."""
    return [Hit("Harbour gateway conformance suite", "https://harbour.example/conformance", f"The conformance suite of the Harbour gateway goes by the codename {SEARCH_TOKEN}.", "2026-11-30")]


_SEARCH = {"search": SearchSettings(provider="searxng", api_base="http://search.test"), "searcher": _found}

# name, prompt, what the final answer has to contain when the gateway relays the script faithfully.
SCENARIOS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("text", "Reply with the single word pong. [[gw:text]]", ("pong",)),
    ("read", "Read the file notes.txt and tell me the token in it. [[gw:read]]", (NOTES_TOKEN,)),
    ("think", "Read the file notes.txt and tell me the token in it. [[gw:think]]", (NOTES_TOKEN,)),
    ("parallel", "Read notes.txt and other.txt and tell me both tokens. [[gw:parallel]]", (NOTES_TOKEN, OTHER_TOKEN)),
    ("parallel-noindex", "Read notes.txt and other.txt and tell me both tokens. [[gw:parallel-noindex]]", (NOTES_TOKEN, OTHER_TOKEN)),
    ("stop-reason", "Read the file notes.txt and tell me the token in it. [[gw:stop-reason]]", (NOTES_TOKEN,)),
    ("image", "Look at the picture pixel.png and describe it. [[gw:image]]", ("IMAGE-SEEN",)),
    # The search is run by the gateway; its result has to reach the client's final answer.
    ("search", "Search the web for gateway conformance. [[gw:search]]", ("SEARCH-DONE", SEARCH_TOKEN)),
    # The first answer reports a nearly full context; the client has to shorten the conversation and still end it.
    ("full", "Read the file notes.txt and tell me the token in it. [[gw:full]]", ("The token",)),
    # The service refuses the conversation as too long once the first tool result is in it.
    ("toolong", "Read the file notes.txt and tell me the token in it. [[gw:toolong]]", ("The token",)),
    ("overflow", "Reply with the single word pong. [[gw:overflow]]", ()),
    ("overflow-range", "Reply with the single word pong. [[gw:overflow-range]]", ()),
    ("cut", "Reply with the single word pong. [[gw:cut]]", ()),
)
# What a real model is asked with ``--live``; it has to decide on the tool calls itself.
LIVE_SCENARIOS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("text", "Reply with the single word pong.", ("pong",)),
    ("read", "Read the file notes.txt in the current directory and tell me the token in it.", (NOTES_TOKEN,)),
    ("parallel", "Read notes.txt and other.txt in the current directory, both in one step, and tell me both tokens.", (NOTES_TOKEN, OTHER_TOKEN)),
    ("image", "Open the picture pixel.png in the current directory and tell me its colour in one word.", ("red",)),
    # Nothing a model knows by itself: the codename is in the search result the gateway hands it.
    ("search", "Use your web search tool to find the codename of the Harbour gateway conformance suite, and tell me the codename.", (SEARCH_TOKEN,)),
)
# Codex declares the Responses API's own web search tool, which the gateway relays: a service that has the tool runs
# the search itself. What is checked is that it did, by the searches the gateway counted in the call's usage.
CODEX_LIVE_SEARCH = "Search the web for the latest stable release of the Python programming language and tell me its version number."
# How the user configured Claude Code: the model variables vendors document, nothing at all, or model discovery.
CLAUDE_VARIANTS: dict[str, dict[str, str]] = {
    "named": {
        "ANTHROPIC_MODEL": "qwen-plus",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "qwen-plus",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "qwen-plus",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "qwen-flash",
        "CLAUDE_CODE_SUBAGENT_MODEL": "qwen-plus",
    },
    "default": {},
    "discovery": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"},
    # The gateway's own base URL for Claude Code: the picker's list, and a model named as that list spells it.
    "surface": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1", "ANTHROPIC_MODEL": "claude-code/qwen-plus"},
}
# "surface" also names Codex's run against its own base URL. "bridge" is Codex alone: a model whose service has no
# Responses API, which the gateway asks over chat completions (``responses_bridge``). Codex needs the gateway's
# catalog there too, for the model's context window.
_VARIANT_SCENARIOS = {
    "default": ("text", "read"),
    "discovery": ("text",),
    "surface": ("text", "read", "full", "search"),
    "bridge": ("text", "read", "think", "parallel", "parallel-noindex", "stop-reason", "full", "toolong", "overflow", "overflow-range", "cut"),
}
# The other scenarios are quirks of chat-completions upstreams; Codex speaks Responses to a Responses upstream, and
# meets those quirks only through the bridge.
_CODEX_SCENARIOS = ("text", "read", "think", "parallel", "full", "toolong", "overflow", "overflow-range", "cut")
_BRIDGE_ONLY_SCENARIOS = ("parallel-noindex", "stop-reason")
# Codex reads files through its shell tool, and its exec policy may refuse the command on this host.
# The round trip is what is under test: the script's second answer shows the tool output came back.
_CODEX_EXPECTED = ("The token",)
LISTED = (
    PublicModel("qwen-plus", 1700000000, vision=True, provider="Tongyi-Qianwen", context_window=131072, max_output_tokens=16384, reasoning=True),
    PublicModel("qwen-flash", 1700000000, provider="Tongyi-Qianwen", context_window=1000000, max_output_tokens=32768),
    PublicModel(CHAT_ONLY_MODEL, 1700000000, provider="DeepSeek", context_window=131072, max_output_tokens=8192, reasoning=True),
    PublicModel("text-embedding-v4", 1700000000, endpoints=("embedding",), provider="Tongyi-Qianwen"),
)


def _red_square(side: int = 64) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\x00" + b"\xff\x00\x00" * side) * side
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _workspace(root: Path) -> Path:
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text(f"The token is {NOTES_TOKEN}.\n", encoding="utf-8")
    (workspace / "other.txt").write_text(f"The token is {OTHER_TOKEN}.\n", encoding="utf-8")
    (workspace / "pixel.png").write_bytes(_red_square())
    return workspace


def _plain(exchange: Exchange) -> dict[str, Any]:
    record = dataclasses.asdict(exchange)
    record["response"] = exchange.response.decode("utf-8", "replace")
    for secret in ("authorization", "x-api-key"):
        if secret in record["headers"]:
            record["headers"][secret] = "<credential>"
    return record


def _messages_facts(body: Any) -> dict[str, Any]:
    """What a Messages request carries that an OpenAI-protocol upstream has no field for."""
    if not isinstance(body, dict):
        return {}
    tools = [tool for tool in body.get("tools") or [] if isinstance(tool, dict)]
    system = body.get("system")
    first = system[0].get("text", "") if isinstance(system, list) and system and isinstance(system[0], dict) else ""
    return {
        "model": body.get("model"),
        "max_tokens": body.get("max_tokens"),
        "stream": body.get("stream"),
        "thinking": body.get("thinking"),
        "output_config": body.get("output_config"),
        "context_management": "context_management" in body,
        "tool_choice": body.get("tool_choice"),
        "tools": len(tools),
        "server_tools": sorted({str(tool.get("type")) for tool in tools if "input_schema" not in tool}),
        "system_role_messages": sum(1 for message in body.get("messages") or [] if isinstance(message, dict) and message.get("role") == "system"),
        "billing_header": isinstance(first, str) and first.startswith("x-anthropic-billing-header:"),
        "metadata_user_id": isinstance(body.get("metadata"), dict) and "user_id" in body["metadata"],
        "cache_control_marks": json.dumps(body).count('"cache_control"'),
    }


def _discovered(home: Path) -> list[str] | None:
    """The model ids Claude Code kept from the gateway's list, as its cache file records them."""
    try:
        cached = json.loads((home / "cache" / "gateway-models.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    models = cached.get("models", cached.get("data", cached)) if isinstance(cached, dict) else cached
    return [str(model.get("id") if isinstance(model, dict) else model) for model in models] if isinstance(models, list) else [json.dumps(cached)[:300]]


def _summary(client: str, variant: str, scenario: str, expected: tuple[str, ...], run: ClientRun, recorder: Recorder, home: Path) -> dict[str, Any]:
    model_calls = [exchange for exchange in recorder.inbound if exchange.path.endswith(("/v1/messages", "/v1/responses"))]
    return {
        "discovered": _discovered(home) if client == "claude-code" else None,
        "client": client,
        "variant": variant,
        "scenario": scenario,
        "exit_code": run.exit_code,
        "seconds": round(run.seconds, 1),
        "answer": run.answer[:300],
        "as_scripted": all(token.lower() in run.answer.lower() for token in expected) if expected else None,
        "inbound": [f"{exchange.method} {exchange.path}{'?' + exchange.query if exchange.query else ''} -> {exchange.status}" for exchange in recorder.inbound],
        "upstream": [f"{exchange.method} {exchange.path} -> {exchange.status}" for exchange in recorder.upstream],
        "names": sorted({name for _kind, name in recorder.names}),
        "logged": [f"{entry.endpoint} {entry.status_code} {entry.error_code or ''}".strip() for entry in recorder.records],
        # Searches run for the model during the calls, by the gateway or by the service.
        "web_searches": sum(int((entry.usage.details or {}).get("web_search_requests") or 0) for entry in recorder.records),
        "first_request": _messages_facts(model_calls[0].body) if model_calls and client == "claude-code" else {},
        "stderr_tail": run.stderr[-600:],
    }


def _write_corpus(directory: Path, name: str, recorder: Recorder) -> None:
    """Shape-only requests; a tool list repeated across requests is stored once."""
    directory.mkdir(parents=True, exist_ok=True)
    requests = []
    for exchange in recorder.inbound:
        shaped = shape_exchange(exchange)
        body = shaped["body"]
        if isinstance(body, dict) and isinstance(body.get("tools"), list) and body["tools"]:
            text = json.dumps(body["tools"], ensure_ascii=False, indent=1, sort_keys=True)
            reference = f"tools-{hashlib.sha256(text.encode()).hexdigest()[:10]}.json"
            (directory / reference).write_text(text + "\n", encoding="utf-8")
            body["tools"] = {"$ref": reference}
        requests.append(shaped)
    (directory / f"{name}.json").write_text(json.dumps(requests, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=None, help="where the full captures and the report go (default: a new temporary directory)")
    parser.add_argument("--client", action="append", choices=("claude-code", "codex"), help="default: both")
    parser.add_argument("--variant", action="append", choices=sorted({*CLAUDE_VARIANTS, "bridge"}), help="default: all")
    parser.add_argument("--scenario", action="append", choices=sorted({name for name, _prompt, _expected in SCENARIOS + LIVE_SCENARIOS}), help="default: all")
    parser.add_argument("--corpus", action="store_true", help="also write shape-only requests to the test fixtures")
    parser.add_argument("--live", action="store_true", help="use the real model service named by MODEL_GATEWAY_LIVE_* instead of the scripted upstream")
    arguments = parser.parse_args()
    live_model, live_key = os.environ.get("MODEL_GATEWAY_LIVE_CHAT_MODEL", ""), os.environ.get("MODEL_GATEWAY_LIVE_API_KEY", "")
    if arguments.live and (not live_model or not live_key):
        print("Set MODEL_GATEWAY_LIVE_API_KEY and MODEL_GATEWAY_LIVE_CHAT_MODEL.", file=sys.stderr)
        return 2
    if arguments.live and arguments.corpus:
        print("The corpus is written from scripted runs only.", file=sys.stderr)
        return 2
    scenarios = LIVE_SCENARIOS if arguments.live else SCENARIOS
    out: Path = arguments.out or Path(tempfile.mkdtemp(prefix="gateway-clients-"))
    out.mkdir(parents=True, exist_ok=True)
    clients = arguments.client or ["claude-code", "codex"]
    wanted = set(arguments.scenario or [name for name, _prompt, _expected in scenarios])
    versions = {client: client_version({"claude-code": "claude", "codex": "codex"}[client]) for client in clients}
    missing = [client for client in clients if not versions[client]]
    if missing:
        print(f"Not installed: {', '.join(missing)}.", file=sys.stderr)
        return 2

    print(f"clients: {versions}", flush=True)
    workspace = _workspace(out)
    recorder = Recorder()
    if arguments.live:
        factory = os.environ.get("MODEL_GATEWAY_LIVE_FACTORY", "Tongyi-Qianwen")
        app = gateway_app(recorder, RecordingTransport(recorder), live_target(factory, live_model, os.environ.get("MODEL_GATEWAY_LIVE_BASE_URL", ""), live_key), listed=(live_model,), **_SEARCH)
        named = dict.fromkeys(CLAUDE_VARIANTS["named"], live_model)
        claude_variants = {"named": named, "default": {}, "surface": CLAUDE_VARIANTS["surface"] | {"ANTHROPIC_MODEL": f"claude-code/{live_model}"}}
    else:
        app = gateway_app(recorder, httpx.MockTransport(ScriptedUpstream(recorder, workspace)), listed=LISTED, **_SEARCH)
        claude_variants = CLAUDE_VARIANTS
    report: list[dict[str, Any]] = []
    with serve(app, recorder) as origin:
        for client in clients:
            # Against a real service the model's own name decides whether the bridge is taken, so there is no variant for it.
            variants = claude_variants if client == "claude-code" else {"named": {}, "surface": {}} if arguments.live else {"named": {}, "surface": {}, "bridge": {}}
            for variant, settings in variants.items():
                if arguments.variant and variant not in arguments.variant:
                    continue
                for scenario, prompt, expected in scenarios:
                    if scenario not in wanted or scenario not in _VARIANT_SCENARIOS.get(variant, tuple(wanted)):
                        continue
                    if client == "codex" and not arguments.live:
                        if scenario not in _CODEX_SCENARIOS and not (variant == "bridge" and scenario in _BRIDGE_ONLY_SCENARIOS):
                            continue
                        # Refused for length, Codex 0.172 does not shorten the conversation: it tells its user the context is full.
                        expected = _CODEX_EXPECTED if scenario in ("read", "think", "parallel", *_BRIDGE_ONLY_SCENARIOS) else () if scenario == "toolong" else expected
                    service_search = client == "codex" and arguments.live and scenario == "search"
                    if service_search:
                        prompt, expected = CODEX_LIVE_SEARCH, ()
                    recorder.clear()
                    home = out / "homes" / f"{client}-{variant}-{scenario}"
                    if client == "claude-code":
                        run = run_claude_code(origin + ("/claude-code" if variant == "surface" else ""), home, workspace, prompt, model=None, extra=settings)
                    else:
                        scripted_model = CHAT_ONLY_MODEL if variant == "bridge" else "qwen-plus"
                        run = run_codex(origin, home, workspace, prompt, model=live_model if arguments.live else scripted_model, own_base_url=variant in ("surface", "bridge"))
                    summary = _summary(client, variant, scenario, expected, run, recorder, home)
                    if service_search:
                        summary["as_scripted"] = summary["web_searches"] > 0
                    report.append(summary)
                    capture = {
                        "summary": summary,
                        "stdout": run.stdout,
                        "stderr": run.stderr,
                        "inbound": [_plain(item) for item in recorder.inbound],
                        "upstream": [_plain(item) for item in recorder.upstream],
                    }
                    (out / f"{client}-{variant}-{scenario}.json").write_text(json.dumps(capture, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
                    if arguments.corpus:
                        _write_corpus(FIXTURES / f"{client}-{versions[client]}", f"{variant}-{scenario}", recorder)
                    verdict = {True: "as scripted", False: "NOT as scripted", None: "observed"}[summary["as_scripted"]]
                    print(f"{client:11} {variant:9} {scenario:16} exit={run.exit_code} {run.seconds:5.1f}s requests={len(recorder.inbound)} upstream={len(recorder.upstream)} {verdict}", flush=True)
    (out / "report.json").write_text(json.dumps({"versions": versions, "runs": report}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Report and full captures: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
