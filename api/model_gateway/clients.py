"""What Claude Code reads at startup: the model list in the shape its picker takes.

Claude Code plans by what it knows about a model, and leaves a name it does
not know out of its ``/model`` picker: it keeps a discovered id only when the
id contains "claude" or "anthropic". So under ``/claude-code``, the base URL
Claude Code is given (``ANTHROPIC_BASE_URL``), every chat model is listed as
``claude-code/<name>`` and that wrapping is taken off again before a call is
routed. ``[1m]`` is Claude Code's own mark for a model that takes a million
tokens of input.

Codex has a base URL of its own too, ``/codex/v1``; its catalog is built in
``codex``.
"""

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from api.model_gateway.limits import WINDOW_MINUTES, QuotaUse
from api.model_gateway.store import PublicModel

CLAUDE_CODE_PREFIX = "claude-code/"
LONG_CONTEXT = "[1m]"
_LONG_CONTEXT_TOKENS = 1_000_000

# The first product of a User-Agent, as the clients seen so far spell it, and the name shown for it.
# Claude Code: "claude-cli/2.1.334 (external, sdk-cli)". Codex: "codex_exec/0.172.0 (Windows ...)", "codex_cli_rs/...".
_PRODUCT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._ -]{0,40}?)/([0-9A-Za-z][0-9A-Za-z.+_-]{0,30})")
_VERSION_AFTER = re.compile(r"\s+([0-9][0-9A-Za-z.+_-]{0,30})")
_KNOWN_CLIENTS: tuple[tuple[str, str], ...] = (
    ("claude-cli", "Claude Code"),
    ("claude-code", "Claude Code"),
    ("codex", "Codex"),
    ("opencode", "OpenCode"),
    ("asyncopenai", "OpenAI SDK"),
    ("openai", "OpenAI SDK"),
    ("asyncanthropic", "Anthropic SDK"),
    ("anthropic", "Anthropic SDK"),
)
# Where each client says which of its sessions a call belongs to; the first header present wins.
_SESSION_HEADERS = ("x-claude-code-session-id", "session-id", "session_id", "x-session-id")
_SESSION = re.compile(r"[A-Za-z0-9._:-]{1,64}")


def identify(headers: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    """The client that made a call, its version and its session, as far as its headers say.

    Only for the request log: nothing is decided by it, and a caller can claim any of them.
    """
    client = version = None
    agent = headers.get("user-agent") or ""
    found = _PRODUCT.match(agent)
    if found:
        product = found.group(1).strip()
        spelled = product.lower().replace(" ", "")
        client = next((name for prefix, name in _KNOWN_CLIENTS if spelled.startswith(prefix)), product)
        version = found.group(2)
        if not version[0].isdigit():
            # The SDKs name their language there and the version after it: "OpenAI/Python 1.99.1".
            following = _VERSION_AFTER.match(agent, found.end())
            version = following.group(1) if following else None
    session = next((value for value in (headers.get(name) for name in _SESSION_HEADERS) if value and _SESSION.fullmatch(value)), None)
    return client, version, session


CODEX = "Codex"


def _share(use: QuotaUse) -> float:
    """How much of a quota is used, as a fraction."""
    return use.used / use.quota.limit


def usage_headers(client: str | None, uses: Sequence[QuotaUse]) -> dict[str, str]:
    """Where a key's quotas stand, in the response headers Codex shows its user's limits from.

    Codex keeps two windows, a shorter ``primary`` and a longer ``secondary``, and names them by their length
    (300 minutes is its "5h limit", 10080 its "weekly limit"). It reads them from any provider's Responses
    answers. A window with a token quota and a budget is told once, by the one nearer its end; of more than two
    windows, the two nearest their end are told. Claude Code has no such display
    behind a gateway: it ignores Anthropic's subscription headers unless it is signed in to a subscription.
    """
    if client != CODEX:
        return {}
    fullest: dict[str, QuotaUse] = {}
    for use in uses:
        if use.resets_at is not None and (use.quota.window not in fullest or _share(use) > _share(fullest[use.quota.window])):
            fullest[use.quota.window] = use
    nearest = sorted(fullest.values(), key=_share, reverse=True)[:2]
    headers: dict[str, str] = {}
    for slot, use in zip(("primary", "secondary"), sorted(nearest, key=lambda use: WINDOW_MINUTES[use.quota.window]), strict=False):
        assert use.resets_at is not None
        headers[f"x-codex-{slot}-used-percent"] = f"{min(_share(use) * 100, 100):.1f}"
        headers[f"x-codex-{slot}-window-minutes"] = str(WINDOW_MINUTES[use.quota.window])
        headers[f"x-codex-{slot}-reset-at"] = str(int(use.resets_at.timestamp()))
    return headers


def chat_models(models: list[PublicModel]) -> list[PublicModel]:
    """The models a coding agent can talk to."""
    return [model for model in models if "chat" in model.endpoints]


def claude_code_id(model: PublicModel) -> str:
    long_context = model.context_window is not None and model.context_window >= _LONG_CONTEXT_TOKENS
    return f"{CLAUDE_CODE_PREFIX}{model.name}{LONG_CONTEXT if long_context else ''}"


def call_name(listed: str) -> str:
    """The gateway's name for a model Claude Code names as its picker listed it; other names are returned as they are."""
    return listed.removeprefix(CLAUDE_CODE_PREFIX).removesuffix(LONG_CONTEXT)


def _summary(model: PublicModel) -> str:
    if model.description:
        return " ".join(model.description.split())
    facts = [model.provider] if model.provider else []
    if model.context_window:
        facts.append(f"{model.context_window // 1000}K context")
    if model.vision:
        facts.append("reads images")
    return ", ".join(facts) or "Served by this gateway"


def claude_code_page(models: list[PublicModel]) -> dict[str, Any]:
    """Anthropic's ``GET /v1/models`` page with ids Claude Code's picker keeps."""
    data = [
        {
            "type": "model",
            "id": claude_code_id(model),
            "display_name": model.name,
            "description": _summary(model),
            "created_at": datetime.fromtimestamp(model.created, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for model in chat_models(models)
    ]
    return {"data": data, "has_more": False, "first_id": data[0]["id"] if data else None, "last_id": data[-1]["id"] if data else None}
