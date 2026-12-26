"""Index contiguous ranges once. Only render dependencies invalidate a scene proxy."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from api.media.studio_protocol import Audio, Board, Cut, StudioError
from api.media.studio_script import TICK, Book, Episode, Scene, Script


@dataclass(frozen=True, slots=True)
class Range:
    episode: Episode
    scene: Scene
    index: int
    stop: int
    start: int
    end: int


def ranges(doc: Cut) -> dict[str, Range]:
    parents = {s.id: (episode, s) for episode in (doc.book or Book()).episodes for s in episode.scenes}
    result: dict[str, Range] = {}
    start = 0
    for i, c in enumerate(doc.clips):
        end = start + c.frames
        if c.script and c.script.scene_id:
            sid = c.script.scene_id
            ep, scene = parents[sid]
            prev = result.get(sid)
            result[sid] = Range(ep, scene, prev.index if prev else i, i + 1, prev.start if prev else start, end)
        start = end
    return result


def sound_window(audio: list[Audio], r: Range) -> list[Audio]:
    result = []
    for a in audio:
        start = max(a.start, r.start)
        end = min(a.start + a.frames, r.end)
        if end > start:
            result.append(a.model_copy(update={"start": start - r.start, "in_frame": a.in_frame + start - a.start, "frames": end - start}))
    return result


def isolate(doc: Cut, scene_id: str) -> Cut:
    """Materialize one sequence with no off-stage takes, scripts, artboards or reference images."""
    r = ranges(doc).get(scene_id)
    if not r:
        raise StudioError("scene_missing", 404)
    clips = []
    selected = set()
    shot_ids = set()
    for c in doc.clips[r.index : r.stop]:
        selected.add(c.take_id)
        shot_ids.add(c.shot_id)
        clips.append(c.model_copy(update={"script": Script(lines=c.script.lines) if c.script and c.script.lines else None}))
    shots = [s.model_copy(update={"takes": [t for t in s.takes if t.id in selected], "scene": "", "note": ""}) for s in doc.shots if s.id in shot_ids]
    return Cut(format=doc.format, board=Board(format=doc.format), shots=shots, clips=clips, audio=sound_window(doc.audio, r))


def _key(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def render_keys(doc: Cut) -> dict[str, str]:
    """The same scene after an upstream ripple may hear different portions of absolute tracks."""
    takes = doc.selected()
    titles = {s.id: s.title for s in doc.shots}
    result = {}
    for sid, r in ranges(doc).items():
        video = []
        for c in doc.clips[r.index : r.stop]:
            lines: list[tuple[int, int, str] | tuple[int, dict[str, Any]]] = []
            for line in c.script.lines if c.script else ():
                if line.subtitle:
                    lines.append((line.start, line.end, line.text))
                if line.voice and line.voice.volume:
                    lines.append((line.start, line.voice.model_dump()))
            video.append((takes[c.take_id] if c.take_id else None, None if c.take_id else titles[c.shot_id], c.in_frame, c.frames, c.fit, lines))
        audio = [(a.start, a.frames, a.asset_id, a.in_frame, a.volume) for a in sound_window(doc.audio, r) if a.volume]
        result[sid] = _key(["scene-proxy/1", doc.format, video, sorted(audio)])
    return result


def references(doc: Cut, asset_id: str) -> list[tuple[str, int]]:
    versions = {v.id for role in (doc.book or Book()).roles for v in role.versions if v.asset_id == asset_id}
    found = []
    start = 0
    for clip in doc.clips:
        if clip.performance and asset_id in clip.performance.look.pictures():
            found.append((clip.id, start))
        if clip.script:
            if any(pin.version_id in versions for pin in clip.script.pins):
                found.append((clip.id, start))
            found.extend((clip.id, start + line.start // TICK) for line in clip.script.lines if line.voice and line.voice.asset_id == asset_id)
        start += clip.frames
    return found


def risks(doc: Cut) -> list[str]:
    latest = {role.id: role.versions[-1].id for role in (doc.book or Book()).roles}
    return [c.id for c in doc.clips if c.script and any(not p.exception.strip() and latest[p.role_id] != p.version_id for p in c.script.pins)]


def changes(before: Cut, after: Cut) -> dict[str, Any]:
    if not (before.book or after.book or any(c.script for doc in (before, after) for c in doc.clips)):
        return {}
    a, b = render_keys(before), render_keys(after)
    return {
        "sequence": {
            "book": before.book != after.book,
            "dirty": [s for s in b if a.get(s) != b[s]],
            "removed": [s for s in a if s not in b],
            "reusable": [s for s in b if a.get(s) == b[s]],
            "risks": risks(after),
        }
    }
