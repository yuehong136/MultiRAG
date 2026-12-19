"""Shared generation for authenticated and embedded search recommendations."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any


async def generate_related_questions(chat: Callable[[str, list[dict[str, str]], dict[str, Any]], Awaitable[str]], question: str, prompt: str, settings: dict[str, Any]) -> list[str]:
    generation = deepcopy(settings)
    generation.pop("parameter", None)
    answer = await chat(prompt, [{"role": "user", "content": f"\nKeywords: {question}\nRelated search terms:\n    "}], generation)

    # Never suggest questions from a model's private reasoning, even if the
    # provider splits or omits the closing tag.
    visible: list[str] = []
    depth = 0
    for part in re.split(r"(</?think>)", answer, flags=re.IGNORECASE):
        if part.lower() == "<think>":
            depth += 1
        elif part.lower() == "</think>":
            depth = max(depth - 1, 0)
        elif not depth:
            visible.append(part)
    return [match.group(1).strip() for line in "".join(visible).splitlines() if (match := re.match(r"^\s*[0-9]+\.\s+(.+?)\s*$", line)) and match.group(1).strip()]
