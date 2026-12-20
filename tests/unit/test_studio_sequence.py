"""Real episode/scene nesting with shared takes, absolute tracks and per-use dialogue."""

from collections.abc import Callable

import pytest
from pydantic import ValidationError

from api.media.studio_protocol import Audio, Clip, Cut, Shot, Source, StudioError, Take, impact, validate_sources
from api.media.studio_script import Book, Episode, Line, Look, Pin, Role, Scene, Script, Voice
from api.media.studio_sequence import isolate, ranges, references, render_keys, risks

S, T, V, A, P, R, U, W, C, D, E, X, Y, Z, F, G, L = (f"{i:032x}" for i in range(1, 18))


def cut() -> Cut:
    role = Role(id=R, kind="prop", versions=[Look(id=U, name="Lantern", asset_id=P), Look(id=W, name="Lit")])
    pin = Pin(role_id=R, version_id=U)
    line = Line(id=L, text="Nearly there.", start=123, end=45566, voice=Voice(asset_id=A, in_sample=777, samples=45000))
    book = Book(roles=[role], episodes=[Episode(id=F, title="01", scenes=[Scene(id=X, title="Bay"), Scene(id=Y, title="Road")]), Episode(id=G, title="02", scenes=[Scene(id=Z, title="Journey")])])
    return Cut(
        book=book,
        shots=[Shot(id=S, title="A", takes=[Take(id=T, asset_id=V)])],
        clips=[
            Clip(id=C, shot_id=S, take_id=T, frames=24, script=Script(scene_id=X, pins=[pin])),
            Clip(id=D, shot_id=S, take_id=T, frames=48, script=Script(scene_id=Y, lines=[line])),
            Clip(id=E, shot_id=S, take_id=T, frames=72, script=Script(scene_id=Z, pins=[pin.model_copy(update={"exception": "flashback"})])),
        ],
        audio=[Audio(id="e" * 32, asset_id=A, track="a1", start=12, in_frame=20, frames=96)],
    )


def test_range_local_audio_and_lookup() -> None:
    doc = cut()
    assert doc.media() == {V, A, P}
    assert references(doc, P) == [(C, 0), (E, 72)]
    assert references(doc, A) == [(D, 24)]
    assert risks(doc) == [C]
    assert [(r.start, r.end) for r in ranges(doc).values()] == [(0, 24), (24, 72), (72, 144)]
    part = isolate(doc, Y)
    assert part.duration() == 48 and part.book is None and part.media() == {V, A}
    assert part.audio[0].start == 0 and part.audio[0].in_frame == 32 and part.audio[0].frames == 48
    assert part.clips[0].script and part.clips[0].script.lines[0].start == 123
    assert isolate(doc, X).audio[0].frames == 12 and isolate(doc, Z).audio[0].frames == 36
    with pytest.raises(StudioError, match="scene_missing"):
        isolate(doc, C)
    src = {A: Source("audio", 120, True), P: Source("image", 0, False), V: Source("video", 90, False)}
    validate_sources(doc, src)
    with pytest.raises(StudioError, match="invalid_source"):
        validate_sources(doc, {**src, P: src[A]})
    part.audio.clear()
    with pytest.raises(StudioError, match="invalid_sound"):
        validate_sources(part, {**src, A: Source("audio", 22, True)})
    validate_sources(part, {**src, A: Source("audio", 22, True, 45777)})
    with pytest.raises(StudioError, match="invalid_sound"):
        validate_sources(part, {**src, A: Source("video", 160, True, 45776)})


def test_render_invalidation_and_version_pins() -> None:
    doc = cut()
    edited = cut()
    assert edited.book and edited.clips[0].script and edited.clips[1].script
    edited.book.episodes[0].title = "New"
    edited.clips[0].script.pins[0].version_id = W
    assert render_keys(doc) == render_keys(edited)
    edited.clips[1].script.lines[0].text = "Faster!"
    delta = impact(doc, edited)
    assert delta["sequence"] == {"book": True, "dirty": [Y], "removed": [], "reusable": [X, Z], "risks": []}
    assert {c["id"] for c in delta["placements"]} == {C, D}
    doc.clips[0].locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        impact(doc, edited)
    edited.book.roles[0].versions[0].note = "silent change"
    with pytest.raises(StudioError, match="look_changed"):
        impact(doc, edited)
    # A ripple through absolute sound changes all scenes it intersects.
    edited = cut()
    edited.clips[0].frames += 1
    assert impact(cut(), edited)["sequence"]["dirty"] == [X, Y, Z]


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["clips"][2]["script"].update(scene_id=X),
        lambda d: d["clips"].insert(1, d["clips"].pop()),
        lambda d: d["clips"][1]["script"]["lines"][0].update(id=C),
        lambda d: d["clips"][1]["script"]["lines"][0].update(end=96001),
        lambda d: d["clips"][1]["script"]["lines"][0]["voice"].update(samples=45500),
        lambda d: d["clips"][0]["script"]["pins"][0].update(version_id=T),
        lambda d: d["clips"][0]["script"].update(scene_id=L),
        lambda d: d["book"].update(cameras=[{"id": "c" * 32, "title": "Move", "keys": [{"at": i, "x": 0, "y": 0, "zoom": 100} for i in (0, 9999)]}]),
    ],
)
def test_invalid_graph(change: Callable[..., object]) -> None:
    data = cut().model_dump()
    change(data)
    with pytest.raises(ValidationError):
        Cut.model_validate(data)
