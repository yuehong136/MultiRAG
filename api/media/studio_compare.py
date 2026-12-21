"""Frame-aware change list and a conservative three-way cut merge. No automatic ripple guesses."""

from typing import Any, Literal

from pydantic import Field, ValidationError

from api.media.studio_protocol import Cut, Id, Strict, StudioError, impact
from api.media.studio_script import Book

Json = dict[str, Any]
Choice = Literal["current", "incoming"]


class Merge(Strict):
    source_id: Id
    choices: dict[str, Choice] = Field(default_factory=dict, max_length=10000)


def placements(doc: Cut) -> dict[str, Json]:
    start = 0
    result = {}
    selected = doc.selected()
    shots = {s.id: s for s in doc.shots}
    for c in doc.clips:
        result[c.id] = {
            "start": start,
            "frames": c.frames,
            "title": shots[c.shot_id].title,
            "picture": (selected.get(c.take_id or ""), c.in_frame, c.fit, doc.format, None if c.take_id else shots[c.shot_id].title),
            "dialogue": c.script.lines if c.script else [],
            "look": c.script.pins if c.script else [],
            "lock": c.locked,
        }
        start += c.frames
    return result


def difference(before: Cut, after: Cut, kind: str) -> Json:
    """Cover the delivered surface. A changed drawing cannot silently count as a changed movie."""
    if kind == "board":
        left = {layer.id: (i, layer) for i, layer in enumerate(before.board.layers)}
        right = {layer.id: (i, layer) for i, layer in enumerate(after.board.layers)}
        return {
            "board": before.board != after.board,
            "layers": sum(left.get(k) != right.get(k) for k in left.keys() | right.keys()),
            "items": [],
            "audio": False,
            "format": before.board.format != after.board.format,
        }
    old, new = placements(before), placements(after)
    items = []
    for key in dict.fromkeys([*new, *old]):
        a, b = old.get(key), new.get(key)
        flags = ["added"] if a is None else ["removed"] if b is None else [k for k in ("start", "frames", "picture", "dialogue", "look", "lock", "title") if a[k] != b[k]]
        if not flags:
            continue
        item = b or a
        assert item is not None
        items.append(
            {
                "id": key,
                "title": item["title"],
                "flags": flags,
                "before": a["start"] if a else None,
                "after": b["start"] if b else None,
                "old_frames": a["frames"] if a else 0,
                "frames": b["frames"] if b else 0,
            }
        )
    return {"items": items, "audio": before.audio != after.audio, "format": before.format != after.format, "board": False, "layers": 0}


def join_cuts(base: Cut, current: Cut, incoming: Cut, choices: dict[str, Choice]) -> tuple[Cut | None, list[Json]]:
    """A placement, audio region, layer, or role is atomic. Order is a separate conflict.
    Only stable known keys can be selected. The merged graph must still pass schema and lock checks.
    """
    conflicts: list[Json] = []

    def choose(path: str, ancestor: Any, mine: Any, theirs: Any) -> Any:
        if mine == theirs or ancestor == theirs:
            return mine
        if mine == ancestor:
            return theirs
        conflicts.append({"key": path, "base": ancestor, "current": mine, "incoming": theirs})
        return theirs if choices.get(path) == "incoming" else mine

    def collection(name: str, one: list[Json], two: list[Json], three: list[Json]) -> list[Json]:
        old, ours, other = ({v["id"]: v for v in items} for items in (one, two, three))
        if ours.keys() != other.keys() and (
            (list(ours) != list(old) and list(other) != list(old))
            or any(old[k] != other[k] for k in (old.keys() & other.keys()) - ours.keys())
            or any(old[k] != ours[k] for k in (old.keys() & ours.keys()) - other.keys())
        ):
            # Keep order and content together for a delete/edit conflict. The keys
            # presented to the reviewer must not change when they select a side.
            return list(choose(name, one, two, three))
        order = choose(name + "/order", list(old), list(ours), list(other))
        nodes = {}
        for k in dict.fromkeys([*ours, *other, *old]):
            path = f"{name}/{k}"
            if name == "shots" and k in old and k in ours and k in other:
                # Independent direction edits must not disappear when choosing a
                # title. Takes stay atomic; we never re-pair their asset ids.
                node = {field: choose(f"{path}/{field}", old[k][field], ours[k][field], other[k][field]) for field in old[k]}
            else:
                node = choose(path, old.get(k), ours.get(k), other.get(k))
            if node is not None:
                nodes[k] = node
        if set(order) != nodes.keys():
            raise StudioError("merge_incompatible", 409)
        return [nodes[k] for k in order]

    docs = (base, current, incoming)
    a, b, c = [doc.model_dump() for doc in docs]
    result: Json = {name: collection(name, a[name], b[name], c[name]) for name in ("clips", "audio", "shots")}
    result["format"] = choose("format", base.format, current.format, incoming.format)
    result["board"] = {name: choose("board/" + name, *(doc.board.model_dump()[name] for doc in docs)) for name in ("format", "color")}
    result["board"]["layers"] = collection("layers", a["board"]["layers"], b["board"]["layers"], c["board"]["layers"])
    books = [(d.book or Book()).model_dump() for d in docs]
    book = {k: collection(k, *(v[k] for v in books)) for k in ("episodes", "roles", "cameras")}
    if any(book.values()) or any(d.book for d in docs):
        result["book"] = book
    known = {row["key"] for row in conflicts}
    if choices.keys() - known:
        raise StudioError("merge_changed", 409)
    if known - choices.keys():
        return None, conflicts
    try:
        joined = Cut.model_validate(result)
    except ValidationError:
        raise StudioError("merge_incompatible", 409) from None
    impact(current, joined)
    return joined, conflicts
