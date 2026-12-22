"""Offline Cairvo Studio tools for Python 3.10+. No API, model or project credentials.

  python3 cairvo_skill.py inspect move.json
  python3 cairvo_skill.py extract exchange.json --clip 1 -o move.json
  python3 cairvo_skill.py adapt move.json --strength 80 --mirror -o gentle.json
  python3 cairvo_skill.py project gentle.json --frames 96 --reverse

Only the name and normalized keyframes are copied from exchange.json.
Project the motion to actual footage last, to reverse exactly at frame boundaries.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, NamedTuple

Json = dict[str, Any]
LIMIT = 8 * 1024 * 1024


def check(ok: object, reason: str = "Invalid Cairvo skill") -> None:
    if not ok:
        raise ValueError(reason)


def mapping(items: list[tuple[str, Any]]) -> Json:
    check(len(dict(items)) == len(items), "Duplicate property")
    return dict(items)


def plain(value: Any, limit: int, minimum: int = 1) -> str:
    check(isinstance(value, str) and minimum <= len(value) <= limit)
    text: str = value
    check(all(c == "\n" or (ord(c) >= 32 and ord(c) != 127) for c in text))
    text.encode("utf-8")
    return text


def number(n: Any, low: int, high: int) -> int:
    check(type(n) is int and low <= n <= high, "Number outside the allowed range")
    return int(n)


def verify(pack: Json) -> Json:
    check(isinstance(pack, dict) and set(pack) == {"schema_version", "title", "recipe"} and pack["schema_version"] == "cairvo-skill/1")
    title = plain(pack["title"], 80).strip()
    check(title and "\n" not in title)
    r = pack["recipe"]
    check(isinstance(r, dict))
    if r.get("tool") == "camera/1":
        check(set(r) in ({"tool", "points"}, {"tool", "points", "hold"}))
        keys = r["points"]
        check(isinstance(keys, list) and 2 <= len(keys) <= 8)
        times = []
        for k in keys:
            check(isinstance(k, dict) and set(k) == {"at", "x", "y", "zoom"})
            times.append(number(k["at"], 0, 10000))
            number(k["x"], 0, 1000)
            number(k["y"], 0, 1000)
            number(k["zoom"], 100, 250)
        check(times[0] == 0 and times[-1] == 10000 and times == sorted(set(times)), "Invalid camera timing")
        if "hold" in r:
            hold = r["hold"]
            check(isinstance(hold, dict) and set(hold) == {"edge", "frames"} and hold["edge"] in ("start", "end"))
            number(hold["frames"], 2, 287)
            a, b = keys[:2] if hold["edge"] == "start" else keys[-2:]
            check(len(keys) >= 3 and all(a[k] == b[k] for k in ("x", "y", "zoom")), "Expected a stationary interval")
    elif r.get("tool") == "title/1":
        check(set(r) == {"tool", "patterns"} and isinstance(r["patterns"], list) and 1 <= len(r["patterns"]) <= 4)
        for item in r["patterns"]:
            pattern = plain(item, 120, 6)
            check(pattern.count("{text}") == pattern.count("{") == pattern.count("}") == 1 and pattern.count("\n") <= 10)
        check(len(set(r["patterns"])) == len(r["patterns"]))
    else:
        check(set(r) == {"tool", "guide"} and r["tool"] in ("choreo/1", "ideas/1", "look/1", "animate/1"))
        plain(r["guide"], 480, 0)
    return {**pack, "title": title}


def extract(sheet: Json, clip: int) -> Json:
    check(isinstance(sheet, dict) and sheet.get("schema_version") == "studio-exchange/1" and sheet.get("fps") == 24, "Expected Studio exchange.json")
    rows = sheet.get("clips")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 2048:
        raise ValueError("Invalid clip list")
    row = rows[number(clip, 1, len(rows)) - 1]
    check(isinstance(row, dict))
    rig = row.get("camera")
    check(isinstance(rig, dict), "No reference camera on this clip")
    pack = verify({"title": rig["title"], "schema_version": "cairvo-skill/1", "recipe": {"tool": "camera/1", "points": rig["keys"]}})
    data = json.dumps(rig["keys"], sort_keys=True, separators=(",", ":")).encode()
    check(hashlib.sha256(data).hexdigest() == rig.get("version"), "Camera version mismatch")
    return pack


class FrameRule(NamedTuple):
    """A zero-based frame is start + round_half_up((N - omit) * part / whole)."""

    start: int
    omit: int
    part: int
    whole: int

    def frame_index(self, count: int) -> int:
        return self.start + ((count - self.omit) * self.part + self.whole // 2) // self.whole


def frame_rules(times: list[int], edge: str | None = None, frames: int = 0) -> list[FrameRule]:
    """One ordered rule for every key, shared by the compiler and exported documentation."""
    if not edge:
        return [FrameRule(0, 1, t, 10000) for t in times]
    if edge == "start":
        anchor = times[1]
        return [FrameRule(0, 1, 0, 1)] + [FrameRule(frames - 1, frames, t - anchor, 10000 - anchor) for t in times[1:]]
    return [FrameRule(0, frames, t, times[-2]) for t in times[:-1]] + [FrameRule(0, 1, 1, 1)]


def frame_offsets(times: list[int], span: int, edge: str | None = None, frames: int = 0) -> list[int]:
    """Span is the last frame index. At 96 frames a 12-frame end hold begins at 84."""
    check(not edge or frames <= span, "The hold leaves no room for motion")
    return [rule.frame_index(span + 1) for rule in frame_rules(times, edge, frames)]


def project(pack: Json, span: int, start: int, strength: int, mirror: bool, reverse: bool) -> list[Json]:
    check(pack["recipe"]["tool"] == "camera/1", "Choose a camera skill")
    number(strength, 0, 150)
    keys: list[Json] = []
    recipe = pack["recipe"]
    times = [p["at"] for p in recipe["points"]]
    offsets = frame_offsets(times, span, **recipe.get("hold", {}))
    for p, offset in zip(recipe["points"], offsets, strict=True):
        zoom = 100 + ((p["zoom"] - 100) * strength + 50) // 100
        check(zoom <= 250, "Zoom exceeds 250%. Reduce strength")
        keys.append({"at": start + (span - offset if reverse else offset), "x": 1000 - p["x"] if mirror else p["x"], "y": p["y"], "zoom": zoom})
    check(len({k["at"] for k in keys}) == len(keys), "Keyframes collide. Extend the shot")
    return keys[::-1] if reverse else keys


def process(args: argparse.Namespace) -> Json:
    check(args.input.is_file(), "Expected a local file")
    with args.input.open("rb") as handle:
        raw = handle.read(LIMIT + 1)
    check(len(raw) <= LIMIT, "Maximum input size is 8 MiB")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=mapping)
    if args.action == "extract":
        return extract(data, args.clip)
    skill = verify(data)
    if args.action == "inspect":
        recipe = skill["recipe"]
        return {
            "schema_version": skill["schema_version"],
            "tool": recipe["tool"],
            "requires_model": "guide" in recipe,
            "keyframes": len(recipe.get("points", [])),
            "patterns": len(recipe.get("patterns", [])),
            **({"hold": recipe["hold"]} if "hold" in recipe else {}),
        }
    if args.action == "project":
        frames = number(args.frames, 2, 288)
        start = number(args.start, 0, 43200 - frames)
        return {
            "schema_version": "cairvo-keyframes/1",
            "fps": 24,
            "start": start,
            "end": start + frames,
            "keys": project(skill, frames - 1, start, args.strength, args.mirror, args.reverse),
        }
    # Adapt the normalized curve itself. A protected duration only has meaning on projection.
    original = skill["recipe"]
    plain_move = {"recipe": {k: v for k, v in original.items() if k != "hold"}}
    keys = project(plain_move, 10000, 0, args.strength, args.mirror, args.reverse)
    recipe = {"tool": "camera/1", "points": keys}
    if "hold" in original:
        hold = original["hold"]
        edge = hold["edge"]
        if args.reverse:
            edge = "end" if edge == "start" else "start"
        recipe["hold"] = {**hold, "edge": edge}
    return verify({**skill, "recipe": recipe})


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("inspect", "extract", "adapt", "project"):
        command = sub.add_parser(action, allow_abbrev=False)
        command.add_argument("input", type=Path)
        command.add_argument("-o", "--output", type=Path, help="create a new UTF-8 JSON file, defaults to stdout")
        if action == "extract":
            command.add_argument("--clip", type=int, required=True, help="clip number starting from 1")
        if action in ("project", "adapt"):
            command.add_argument("--strength", type=int, default=100, help="zoom strength from 0 to 150")
            command.add_argument("--mirror", action="store_true")
            command.add_argument("--reverse", action="store_true")
        if action == "project":
            command.add_argument("--frames", type=int, required=True)
            command.add_argument("--start", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        payload = json.dumps(process(args), ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as handle:
                handle.write(payload)
        else:
            sys.stdout.write(payload)
    except FileExistsError:
        print("Output already exists", file=sys.stderr)
        return 2
    except (ValueError, TypeError, KeyError, RecursionError, OSError):
        # Never print path, values, fixed instructions, or malformed input.
        print("Unable to process this file. Check its format, version, range and camera limits.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
