"""The private host and MCP process must independently agree on the entire edited take."""

from typing import Any

from .edits import compose
from .phrases import Phrase, Retime, gesture, retime
from .policy import STEPS, digest

Json = dict[str, Any]
TOOLS = {"sequence": "compose_movement", "retime": "retime_grasp"}


def proposal(spec: Json, tool: str, selection: Phrase | Retime) -> Json:
    if spec["purpose"] != "plan" or TOOLS.get(spec.get("intent", "")) != tool or selection.skill not in {m["name"] for m in spec["methods"]}:
        raise ValueError("Unapproved movement")
    note = selection.note.strip()
    if not 1 <= len(note) <= 140 or not note.isprintable() or any(x in note for x in ("<", ">", "://")):
        raise ValueError("Invalid note")
    src = spec["source"]
    window = spec.get("window")
    limits = {k: v for k, v in spec["limits"].items() if k not in src["pins"]}
    if tool == "compose_movement" and isinstance(selection, Phrase) and not window:
        patch = gesture(src, selection.score, limits)
    elif tool == "retime_grasp" and isinstance(selection, Retime) and window:
        patch = retime(src, selection.delay, window, limits, spec["rest"])
    else:
        raise ValueError("Unexpected movement scope")
    result = compose(src, patch["tracks"], window, patch.get("contacts"))
    return {**patch, "skill": selection.skill, "steps": list(STEPS), "approval": digest(result)}
