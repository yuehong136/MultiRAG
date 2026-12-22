"""An authored method with first-party citations and local positive/negative examples. No code or model calls."""

from __future__ import annotations

import json
import unicodedata
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from api.skills.schemas import SkillError, StrictModel
from api.skills.usage import Hash, Identity, Json, checked_context, checksum

NodeId = Annotated[str, Field(pattern=r"^[0-9a-f]{16}(?:[0-9a-f]{16})?$")]
Short = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=96, pattern=r"^[^\x00-\x1f]+$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=480, pattern=r"^[^\x00]+$")]


def normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


class Fragment(StrictModel):
    document: Identity
    chunk: str = Field(pattern=r"^[a-zA-Z0-9_.:-]{1,128}$")
    digest: Hash


class Check(StrictModel):
    source: Fragment
    instruction: Text
    kind: Literal["max_chars", "max_lines", "include", "exclude", "private_exclude"]
    value: Short
    basis: Literal["direct", "interpretation"]

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.kind in {"max_chars", "max_lines"} and (not self.value.isascii() or not self.value.isdecimal() or not 1 <= int(self.value) <= 480):
            raise ValueError("Choose a maximum from 1 to 480")
        return self

    def accepts(self, text: str) -> bool:
        if self.kind == "max_chars":
            return len(unicodedata.normalize("NFC", text.strip())) <= int(self.value)
        if self.kind == "max_lines":
            return len(text.strip().splitlines()) <= int(self.value)
        contains = normalized(self.value) in normalized(text)
        return contains if self.kind == "include" else not contains


class MethodDraft(StrictModel):
    title: Short
    trigger: Short
    exclude: Short
    inputs: Text
    deliverable: Text
    checks: list[Check] = Field(min_length=1, max_length=6)
    eligible: Text
    example: Text
    unrelated: Text

    def applies(self, goal: str) -> bool:
        return normalized(self.trigger) in normalized(goal) and normalized(self.exclude) not in normalized(goal)

    def test(self) -> Json:
        positive = self.applies(self.eligible)
        negative = not self.applies(self.unrelated) and normalized(self.eligible) != normalized(self.unrelated)
        passed = [c.accepts(self.example) for c in self.checks]
        return {"positive": positive, "negative": negative, "checks": passed, "passed": positive and negative and all(passed)}

    def instructions(self) -> str:
        # Keep quotations, source names, input examples and local addresses out of host prompts.
        title = json.dumps(self.title, ensure_ascii=False)
        description = json.dumps(self.trigger, ensure_ascii=False)
        steps = []
        visible = [self.title, self.trigger, self.exclude, self.inputs, self.deliverable]
        local = []
        for i, c in enumerate(self.checks, 1):
            visible.append(c.instruction)
            if c.kind == "private_exclude":
                local.append(normalized(c.value))
                steps.append({"instruction": c.instruction, "basis": c.basis, "evidence": i})
            else:
                visible.append(c.value)
                steps.append({**c.model_dump(exclude={"source"}), "evidence": i})
        if any(term in normalized(value) for term in local for value in visible):
            raise SkillError(422, "METHOD_PRIVATE_VALUE", "A local check also appears in the visible guidance")
        content = {
            "when": self.trigger,
            "unless": self.exclude,
            "inputs": self.inputs,
            "steps": steps,
            "deliverable": self.deliverable,
            "on_failure": "Ask for missing inputs or report the conflicting checks. Do not run tools.",
        }
        body = json.dumps(content, ensure_ascii=False, indent=2)
        return f"---\nname: {title}\ndescription: {description}\ndisable-model-invocation: true\n---\n\n{body}"

    def context(self, version: str) -> Json:
        data = {"name": self.title, "version": version, "instructions": self.instructions(), "references": []}
        return checked_context([data])[0]


class Rehearsal(StrictModel):
    source: Hash
    head: Hash
    draft: MethodDraft


class Publish(StrictModel):
    head: Hash
    trial: Hash
    confirmed: bool = Field(strict=True)


class Withdraw(StrictModel):
    head: Hash
    version_id: Identity


def review_key(subject: Json, source: str, draft: MethodDraft) -> str:
    return checksum({"contract": "compiled-method/1", "subject": subject, "source": source, "draft": draft.model_dump(), "result": draft.test(), "instructions": draft.instructions()})
