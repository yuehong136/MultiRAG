"""Build a sequence from bounded cut windows. A handoff belongs to a scene, not to a free-form chat history."""

import json
from typing import Any

from api.media import studio_treatment as artist
from api.media.studio_continuity import segments
from api.media.studio_mission import MAX_PAID, MAX_SCENES, Arc, Decision, Scope, Treatment
from api.media.studio_protocol import Cut, Strict, StudioError
from api.media.studio_recipe import Controls

Json = dict[str, Any]


class Link(Strict):
    scene: int
    entry: str
    exit: str
    match: str


class Sequence(Treatment):
    links: list[Link]


RULES = (
    artist.RULES
    + """
You are directing a sequence in a longer film. Plan the dramatic rhythm across ALL supplied scenes in chronological order.
A gap means intervening scenes have deliberately been omitted. Never invent off-screen events.
Pace rise builds energy toward the end, steady favors small moves, release starts closer and opens out.
Give one link for EACH scene that has editable slots. Use the provided scene number. Each link contains three short
production instructions, entry (opening composition), exit (outgoing action or image), match (one detail to carry forward),
each <=90 characters. A reference-only scene has no link. Stick to the slots and camera options actually listed.
A recurring thread denotes the same character, prop or place across cuts. Respect explicit intentional variations.
If no references or frames are supplied, make suggestions, do not claim to have seen them. Do not claim results are verified.
Use different angles and holds where appropriate. Honor the user's direction over the pace preset.
For a requested camera sequence make a purposeful camera choice on editable clips unless a hold is needed.
Use no more than six external generations, and only when explicitly requested."""
)


def organize(doc: Cut, scope: Scope, rows: list[Json], payload: Json) -> None:
    """No unseen shot, note, pin, image, or storage identifier is copied into a model request."""
    if not scope.arc and not scope.inspect_id:
        return
    indexes = {doc.clips[i].id: (j, i) for j, g in enumerate(segments(doc)) for i in range(g["index"], g["stop"])}
    threads: dict[str, int] = {}
    versions: dict[str, int] = {}
    prior: dict[str, int] = {}
    links: list[Json] = []
    last = -1
    for row, slot in zip(rows, payload["slots"], strict=True):
        group, at = indexes[row["id"]]
        if group != last:
            links.append({"scene": len(links) + 1, "gap": group - last - 1 if last >= 0 else 0, "slots": [], "editable": False})
            last = group
        link = links[-1]
        link["slots"].append(slot["slot"])
        if row["editable"]:
            link["editable"] = True
        script = doc.clips[at].script
        if script and "looks" in scope.fields:
            for pin, spec in zip(script.pins, slot["continuity"], strict=True):
                thread = threads.setdefault(pin.role_id, len(threads) + 1)
                version = versions.setdefault(pin.version_id, len(versions) + 1)
                spec.update(thread=thread, version=version, previous_slot=prior.get(pin.role_id))
                prior[pin.role_id] = slot["slot"]
    if len(links) > MAX_SCENES:
        raise StudioError("arc_scene_limit", 409)
    payload["sequence"] = {"pace": scope.arc.pace if scope.arc else "check", "groups": links}
    if len(json.dumps(payload, ensure_ascii=False).encode()) > 2 * artist.MAX_CONTEXT_BYTES:
        raise StudioError("mission_too_large", 413)


def _links(values: list[Link], payload: Json) -> list[Json]:
    expected = [v["scene"] for v in payload["sequence"]["groups"] if v["editable"]]
    if sorted(link.scene for link in values) != expected:
        raise ValueError
    return [
        {"scene": link.scene, "entry": artist.sentence(link.entry, 150), "exit": artist.sentence(link.exit, 150), "match": artist.sentence(link.match, 150)}
        for link in sorted(values, key=lambda link: link.scene)
    ]


def proposal(raw: str, rows: list[Json], catalog: artist.Tools, payload: Json) -> Json:
    try:
        plan = Sequence.model_validate_json(raw)
        base = artist.treatment(plan.model_dump_json(exclude={"links"}), rows, catalog)
        if sum(1 for b in base["beats"] if b["source"] in ("relight", "animate")) > MAX_PAID:
            raise ValueError
        return {**base, "links": _links(plan.links, payload)}
    except ValueError:
        raise StudioError("invalid_proposal", 502) from None


def local(arc: Arc, rows: list[Json], catalog: artist.Tools, payload: Json) -> Json:
    """Arrange momentum without inferring meaning from pixels. Each scene changes the movement envelope."""
    groups = [g for g in payload["sequence"]["groups"] if g["editable"]]
    slots = payload["slots"]
    beats = []
    active = [slot for slot in slots if slot["editable"]]
    first = active[0]["slot"]
    last = active[-1]["slot"]
    for index, group in enumerate(groups):
        sequence = [s for s in group["slots"] if slots[s - 1]["editable"]]
        for offset, num in enumerate(sequence):
            row = rows[num - 1]
            amount = round(42 * index / max(1, len(groups) - 1))
            strength = {"rise": 62 + amount, "release": 108 - amount, "steady": 56}[arc.pace]
            name = "reveal" if num == last and num != first else "push" if offset == 0 and index % 2 == 0 else "drift"
            candidates = [name, "push", "drift", "reveal"]
            if payload.get("methods"):
                candidates = [*row["options"], *candidates]
            key = next((k for k in candidates if k in row["options"]), None)
            if not key:
                raise StudioError("mission_no_tools", 409)
            # A steady audition of an explicit recipe must match the key points shown at approval.
            # Only a requested rise/release should reinterpret its authored scale.
            explicit = bool(payload.get("methods"))
            controls = Controls(strength=100 if explicit and arc.pace == "steady" else strength, mirror=not explicit and key == "drift" and (index + offset) % 2 == 0)
            decision = Decision(target_id=row["id"], source=key, controls=controls)
            artist.check_step(row, decision, catalog)
            beats.append({**decision.model_dump(), "reason": ""})
    return {"title": "", "overview": "", "attention": [], "beats": beats, "links": []}
