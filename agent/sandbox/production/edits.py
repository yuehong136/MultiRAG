"""Pure edit boundary used by both the host and its private MCP server."""

from typing import Any

Json = dict[str, Any]


def compose(take: Json, changes: Json, window: Json | None, contacts: Json | None = None) -> Json:
    """Replace the named lanes in one range. Never split a cubic curve at an approximate key."""
    if not changes or set(take["pins"]) & changes.keys():
        raise ValueError("Locked or empty edit")
    start, end = (window["start"], window["end"]) if window else (0, take["frames"])
    if not 0 <= start < end <= take["frames"] or any(not start <= key["frame"] < end for keys in changes.values() for key in keys):
        raise ValueError("Out of range")
    result = {**take, "tracks": dict(take["tracks"])}
    if contacts is not None:
        result["contacts"] = contacts
    pickups = []
    replacement = None
    for old in take.get("pickups", []):
        if window and (old["start"], old["end"]) == (start, end):
            replacement = {**old, "tracks": {**old["tracks"], **changes}}
            pickups.append(replacement)
        elif window:
            if old["start"] < end and start < old["end"] and changes.keys() & old["tracks"].keys():
                raise ValueError("Overlapping range on one lane")
            pickups.append(old)
        elif rest := {k: v for k, v in old["tracks"].items() if k not in changes}:
            pickups.append({**old, "tracks": rest})
    if window:
        if replacement is None:
            pickups.append({"start": start, "end": end, "tracks": changes})
    else:
        result["tracks"].update(changes)
    if pickups:
        result["pickups"] = pickups
    else:
        result.pop("pickups", None)
    if result == take or len(pickups) > 24 or sum(len(v) for block in [result, *pickups] for v in block["tracks"].values()) > 512:
        raise ValueError("Empty or excessive take")
    return result
