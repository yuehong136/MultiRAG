"""One sample clock for proxy mixing, subtitle sidecars and editorial interchange."""

from collections.abc import Iterator
from dataclasses import dataclass
from html import escape
from typing import Any

from api.media.studio_protocol import Cut
from api.media.studio_script import RATE, TICK, Line


@dataclass(frozen=True, slots=True)
class Sound:
    asset_id: str
    start: int
    offset: int
    samples: int
    volume: int


def dialogue(doc: Cut) -> Iterator[tuple[int, Line]]:
    t = 0
    for c in doc.clips:
        if c.script:
            for line in c.script.lines:
                yield t + line.start, line
        t += c.frames * TICK


def sounds(doc: Cut) -> list[Sound]:
    out = [Sound(a.asset_id, a.start * TICK, a.in_frame * TICK, a.frames * TICK, a.volume) for a in doc.audio if a.volume]
    for start, line in dialogue(doc):
        voice = line.voice
        if voice and voice.volume:
            out.append(Sound(voice.asset_id, start, voice.in_sample, voice.samples, voice.volume))
    return out


def _time(sample: int, web: bool) -> str:
    millis = (sample * 1000 + RATE // 2) // RATE
    seconds, ms = divmod(millis, 1000)
    minutes, s = divmod(seconds, 60)
    h, m = divmod(minutes, 60)
    return f"{h:02}:{m:02}:{s:02}{'.' if web else ','}{ms:03}"


def captions(doc: Cut, *, web: bool = False) -> str:
    cues: list[str] = []
    for start, line in dialogue(doc):
        if not line.subtitle:
            continue
        end = start + line.end - line.start
        body = escape(line.text, quote=False)
        if not web:
            # SRT readers may interpret ASS inline tags. WebVTT has no
            # brace styling, and does not support numeric HTML entities.
            body = body.replace("{", "&#123;").replace("}", "&#125;")
        cues.append(f"{len(cues) + 1}\n{_time(start, web)} --> {_time(end, web)}\n{body}\n")
    if not cues:
        return ""
    return ("WEBVTT\n\n" if web else "") + "\n".join(cues)


def voice_track(doc: Cut, timeline: Any, paths: dict[str, str], samples: dict[str, int]) -> None:
    import opentimelineio as otio

    def time(t: int) -> Any:
        return otio.opentime.RationalTime(t, RATE)

    def span(t: int, count: int) -> Any:
        return otio.opentime.TimeRange(time(t), time(count))

    track = otio.schema.Track(name="Dialogue", kind=otio.schema.TrackKind.Audio)
    end = 0
    for start, line in dialogue(doc):
        if line.subtitle:
            timeline.tracks.markers.append(otio.schema.Marker(name=line.text, marked_range=span(start, line.end - line.start), metadata={"cue_id": line.id, "speaker": line.speaker}))
        voice = line.voice
        if not voice:
            continue
        if start > end:
            track.append(otio.schema.Gap(duration=time(start - end)))
        ref = otio.schema.ExternalReference(target_url=paths[voice.asset_id], available_range=span(0, samples[voice.asset_id]))
        clip = otio.schema.Clip(name=line.speaker or line.text, media_reference=ref, source_range=span(voice.in_sample, voice.samples), metadata={"cairvo": line.model_dump()})
        clip.enabled = bool(voice.volume)
        track.append(clip)
        end = start + voice.samples
    if len(track):
        timeline.tracks.append(track)
