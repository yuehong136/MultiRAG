"""Wire construction shared by native Gemini text and image conversations."""

from typing import Any


def with_system_instruction(system: str | None, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if system and not (history and history[0].get("role") == "system" and history[0].get("content") == system):
        return [{"role": "system", "content": system}, *history]
    return history


def output_token_limit(options: dict[str, Any]) -> int | None:
    if "max_tokens" not in options and "max_output_tokens" not in options:
        return None
    limit = options.get("max_tokens", options.get("max_output_tokens"))
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= 2**31 - 1:
        raise ValueError("Gemini max_tokens is out of int32 range")
    return limit


def google_history(history: list[dict[str, Any]], image_parts: list[Any] | None = None) -> tuple[list[Any], Any]:
    from google.genai.types import Content, Part

    instructions: list[Part] = []
    contents: list[Content] = []
    images = image_parts or []
    for message in history:
        role, content = message["role"], message["content"]
        if role == "system":
            if isinstance(content, str):
                instructions.append(Part(text=content))
                continue
            if not isinstance(content, list):
                raise ValueError("Gemini system instructions only support text")
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str):
                    raise ValueError("Gemini system instructions only support text")
                instructions.append(Part(text=part["text"]))
            continue
        parts = [Part(text=content)]
        if role == "user" and images:
            parts.extend(images)
            images = []
        contents.append(Content(role="model" if role == "assistant" else role, parts=parts))
    if images:
        contents.insert(0, Content(role="user", parts=images))
    if not contents:
        raise ValueError("Gemini requires a conversation message")
    return contents, Content(parts=instructions) if instructions else None
