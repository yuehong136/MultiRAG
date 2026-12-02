"""What Claude Code reads at startup: the model list in the shape its picker takes.

Claude Code plans by what it knows about a model, and leaves a name it does
not know out of its ``/model`` picker: it keeps a discovered id only when the
id contains "claude" or "anthropic". So under ``/claude-code``, the base URL
Claude Code is given (``ANTHROPIC_BASE_URL``), every chat model is listed as
``claude-code/<name>`` and that wrapping is taken off again before a call is
routed. ``[1m]`` is Claude Code's own mark for a model that takes a million
tokens of input.

Codex has a base URL of its own too, ``/codex/v1``, but no model catalog
there yet. Codex 0.172 refuses a catalog entry that does not carry the
model's whole base instructions (``deserialize_model_infos_with_legacy_base``
in ``codex-rs/protocol/src/openai_models.rs``), so serving one means replacing
Codex's own agent prompt for that model.
"""

from datetime import UTC, datetime
from typing import Any

from api.model_gateway.store import PublicModel

CLAUDE_CODE_PREFIX = "claude-code/"
LONG_CONTEXT = "[1m]"
_LONG_CONTEXT_TOKENS = 1_000_000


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
