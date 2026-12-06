"""Run the Open Responses compliance suite against the gateway, with a real model service behind it.

The suite is the specification's own (https://github.com/openresponses/openresponses, Apache-2.0) and is not
kept in this repository. Get it and its one runtime dependency, then point this script at the checkout:

    git clone --depth 1 https://github.com/openresponses/openresponses <dir>/repo
    (cd <dir> && npm install zod@3)        # found from the checkout's parent; `bun install` inside it does as well

    MODEL_GATEWAY_LIVE_API_KEY=... MODEL_GATEWAY_LIVE_CHAT_MODEL=<model> \\
        PYTHONPATH=. uv run --no-sync python tests/manual/model_gateway_open_responses.py --suite <dir>/repo

MODEL_GATEWAY_LIVE_FACTORY (default ``Tongyi-Qianwen``) and MODEL_GATEWAY_LIVE_BASE_URL are optional, as in
``model_gateway_clients.py``. The gateway runs in this process with an in-memory store and the suite is started
against it; no credential is printed or written. ``--runner`` is what runs the suite's TypeScript entry point:
``bun`` as the suite itself does (the default), ``npx tsx``, or plain ``node`` from version 24 on, which strips
the types itself and needs nothing installed (this script hands it the hook that finds the files the suite
imports without their extension).

A model whose service has no Responses API for it is asked over chat completions and its answer turned into a
response (``api/model_gateway/responses_bridge.py``); which of the two a run took is in its last line but one,
as ``upstream_apis``. For DashScope that is every model outside the qwen3.5 family, ``qwen-plus`` for one.
``--scripted`` runs the suite against that bridge without a model service: a stand-in that speaks only chat
completions answers, so no key is needed and nothing leaves the machine. It checks the shape of what the
gateway builds, not what a model says.

Only the suite's HTTP tests are run: the gateway has no WebSocket transport for the Responses API. The suite
gives every request 30 seconds, so a model that thinks for long fails tests on time alone.

Three results are the service's and are reported as such, not as failures of the gateway:

- ``compact-response`` needs the service's own ``POST /responses/compact``. A service without it makes the
  gateway answer 400 ``compaction_unavailable``.
- ``streaming-response`` fails on a model that streams its reasoning as text: services name those events
  ``response.reasoning_text.delta`` and ``.done`` as OpenAI does, where the specification has
  ``response.reasoning.delta`` and ``.done``. They are relayed under the names the clients of the API read.
- A test that ran out of the suite's 30 seconds while the service had not yet answered the gateway.

The exit status is 0 when every other test passed.
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

if sys.platform == "win32":
    # On this host a process that imported the app before it ever started a console child can no longer start one (exit 0xC0000142).
    subprocess.run(["cmd", "/c", "ver"], capture_output=True, check=False)

import httpx

from tests.support.model_gateway_clients import CALLER_KEY, CHAT_ONLY_MODEL, Recorder, RecordingTransport, ScriptedUpstream, gateway_app, live_target, serve

HTTP_TESTS = (
    "basic-response",
    "assistant-phase",
    "response-output-phase-schema",
    "streaming-response",
    "system-prompt",
    "tool-calling",
    "image-input",
    "multi-turn",
    "compact-response",
    "compact-missing-model",
)
_REASONING_TEXT = "Event validation failed for response.reasoning_text."
# What lets Node run the suite as it is: a module hook that tries a relative import again as a TypeScript file.
_NODE_HOOK = """
export async function resolve(specifier, context, next) {
  try { return await next(specifier, context); } catch (error) {
    if (specifier.startsWith(".")) {
      for (const suffix of [".ts", "/index.ts"]) { try { return await next(specifier + suffix, context); } catch {} }
    }
    throw error;
  }
}
"""
_NODE_REGISTER = 'import { register } from "node:module"; register("data:text/javascript," + encodeURIComponent(%s));'
_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def the_services_own(result: dict[str, Any], unanswered: list[Any]) -> str:
    """Why a failed test is the service's doing, or ``""`` when it is not.

    ``unanswered`` holds the inputs of the requests the service had sent no status line for when the suite ended.
    """
    errors = [str(error) for error in result.get("errors") or []]
    asked = result.get("request")
    if errors and all("timed out" in error for error in errors) and isinstance(asked, dict) and asked.get("input") in unanswered:
        return "the service had not answered within the suite's 30 seconds"
    answer = result.get("response")
    refusal = answer.get("error") if isinstance(answer, dict) else None
    if result.get("id") == "compact-response" and isinstance(refusal, dict) and refusal.get("code") == "compaction_unavailable":
        return "the service has no /responses/compact"
    if result.get("id") == "streaming-response" and errors and all(error.startswith(_REASONING_TEXT) for error in errors):
        return "the service streams reasoning text under OpenAI's event names"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", type=Path, required=True, help="a checkout of github.com/openresponses/openresponses")
    parser.add_argument("--runner", default="bun", help="what runs the suite's TypeScript entry point (default: bun; for example 'npx tsx', or 'node' from version 24 on)")
    parser.add_argument("--out", type=Path, default=None, help="where the suite's full JSON report is written")
    parser.add_argument("--scripted", action="store_true", help="answer from a stand-in that speaks only chat completions, through the gateway's bridge; needs no key")
    arguments = parser.parse_args()
    model, key = os.environ.get("MODEL_GATEWAY_LIVE_CHAT_MODEL", ""), os.environ.get("MODEL_GATEWAY_LIVE_API_KEY", "")
    if arguments.scripted:
        model = CHAT_ONLY_MODEL
    elif not model or not key:
        print("Set MODEL_GATEWAY_LIVE_API_KEY and MODEL_GATEWAY_LIVE_CHAT_MODEL, or pass --scripted.", file=sys.stderr)
        return 2
    entry = arguments.suite / "bin" / "compliance-test.ts"
    runner = shlex.split(arguments.runner)
    if len(runner) == 1 and Path(runner[0]).stem.lower() == "node":
        runner += ["--no-warnings", "--import", "data:text/javascript," + quote(_NODE_REGISTER % json.dumps(_NODE_HOOK))]
    program = shutil.which(runner[0]) if runner else None
    if not entry.is_file() or program is None:
        print(f"Not found: {entry if not entry.is_file() else arguments.runner}.", file=sys.stderr)
        return 2

    recorder = Recorder()
    if arguments.scripted:
        factory = "scripted"
        app = gateway_app(recorder, httpx.MockTransport(ScriptedUpstream(recorder, arguments.suite, eager_tools=True)), listed=(model,))
    else:
        factory = os.environ.get("MODEL_GATEWAY_LIVE_FACTORY", "Tongyi-Qianwen")
        app = gateway_app(recorder, RecordingTransport(recorder), live_target(factory, model, os.environ.get("MODEL_GATEWAY_LIVE_BASE_URL", ""), key), listed=(model,))
    # The suite talks to this machine only; the key it is given is the in-memory store's, not a real one.
    environment = {name: value for name, value in os.environ.items() if name not in _PROXIES and not name.startswith("MODEL_GATEWAY_LIVE_")}
    environment["OPENRESPONSES_API_KEY"] = CALLER_KEY
    with serve(app, recorder) as origin:
        command = [program, *runner[1:], str(entry), "--base-url", f"{origin}/v1", "--model", model, "--json", "--filter", ",".join(HTTP_TESTS)]
        run = subprocess.run(command, cwd=arguments.suite, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=900, check=False)
    try:
        report = json.loads(run.stdout)
    except ValueError:
        print(f"The suite did not report (exit status {run.returncode}).", run.stdout[-2000:], run.stderr[-2000:], sep="\n", file=sys.stderr)
        return 1
    if arguments.out is not None:
        arguments.out.write_text(run.stdout, encoding="utf-8")

    unanswered = [exchange.body.get("input") for exchange in recorder.upstream if exchange.status == 0 and isinstance(exchange.body, dict)]
    unexplained = 0
    for result in report["results"]:
        reason = the_services_own(result, unanswered) if result["status"] == "failed" else ""
        unexplained += result["status"] == "failed" and not reason
        print(f"{result['status']:7} {result['id']:30} {result.get('duration', 0):>6} ms  {reason}")
        for error in [] if reason else (result.get("errors") or [])[:8]:
            print(f"        - {str(error)[:300]}")
    # ``chat/completions`` here means the model was reached through the bridge.
    apis = sorted({exchange.path.split("/v1/", 1)[-1] for exchange in recorder.upstream})
    owned = sum(1 for result in report["results"] if result["status"] == "failed") - unexplained
    print(json.dumps({"model": model, "factory": factory, "upstream_apis": apis, **report["summary"], "the_services_own": owned}))
    print("result: OK" if not unexplained else "result: FAILED")
    return 1 if unexplained else 0


if __name__ == "__main__":
    raise SystemExit(main())
