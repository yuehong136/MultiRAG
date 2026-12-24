"""The private host and MCP process must independently agree on the entire edited take."""

from typing import Any

from .edits import compose
from .locomotion.direct import adapt, config
from .retarget import Joints
from .phrases import Cue, Phrase, Retime, Shade, gesture, retime, shade
from .policy import STEPS, digest

Json = dict[str, Any]
TOOLS = {"locomotion": "generate_locomotion", "sequence": "compose_movement", "retime": "retime_grasp"}


def proposal(spec: Json, tool: str, selection: Phrase | Retime, joint_data: Json | None = None) -> Json:
    if spec["purpose"] != "plan" or TOOLS.get(spec.get("intent", "")) != tool or selection.skill not in {m["name"] for m in spec["methods"]}:
        raise ValueError("Unapproved movement")
    note = selection.note.strip()
    if not 1 <= len(note) <= 140 or not note.isprintable() or any(x in note for x in ("<", ">", "://")):
        raise ValueError("Invalid note")
    src = spec["source"]
    window = spec.get("window")
    limits = {k: v for k, v in spec["limits"].items() if k not in src["pins"]}
    extra: Json = {}
    cue = Cue.model_validate(spec["cue"]) if spec.get("cue") else None
    feet = spec.get("feet")
    acting = [Shade.model_validate(s) for s in spec.get("acting", [])]
    if (feet or acting) and tool != "compose_movement":
        raise ValueError("Footsteps are already fixed")
    if cue and isinstance(selection, Retime):
        raise ValueError("Retiming cannot replace the action")
    if tool == "generate_locomotion" and isinstance(selection, Phrase) and not window:
        request = config(spec, selection)
        if joint_data is None:
            raise ValueError("Missing measured gait")
        patch, receipt = adapt(src, limits, selection.score, Joints.model_validate(joint_data), request["seed"], cue)
        extra = {"generator": receipt}
    elif tool == "compose_movement" and isinstance(selection, Phrase) and not window:
        patch = gesture(src, selection.score, limits, cue, feet)
        if acting:
            patch["tracks"] = shade(src, patch["tracks"], acting, limits, spec["rest"])
    elif tool == "retime_grasp" and isinstance(selection, Retime) and window:
        patch = retime(src, selection.delay, window, limits, spec["rest"])
    else:
        raise ValueError("Unexpected movement scope")
    result = compose(src, patch["tracks"], window, patch.get("contacts"))
    return {**patch, **extra, "skill": selection.skill, "steps": list(STEPS), "approval": digest(result)}
