"""Conform never assigns a different source, changes a locked use, or drops dialogue."""

from typing import Any

import pytest

from api.media.studio_exchange import ReturnCut, conform
from api.media.studio_protocol import Clip, Cut, Shot, Source, StudioError, Take
from api.media.studio_script import Book, Camera, CameraPoint, Episode, Line, Scene, Script
from api.media.studio_stage import _conform, fingerprint, stage
from tests.support.creative_studio import key


def make() -> tuple[Cut, dict[str, Source]]:
    take = Take(id=key(), asset_id=key())
    shot = Shot(id=key(), title="A", takes=[take])
    movie = Clip(id=key(), shot_id=shot.id, take_id=take.id, frames=24, in_frame=40)
    card = Clip(id=key(), shot_id=shot.id, frames=16, script=Script(lines=[Line(id=key(), text="line", start=0, end=29001)]))
    return Cut(shots=[shot], clips=[movie, card]), {take.asset_id: Source("video", 144, False)}


def edits(a: Clip, b: Clip, **opts: int) -> ReturnCut:
    first: dict[str, Any] = {"id": a.id, "start": 0, "in_frame": 42, "frames": 22}
    second: dict[str, Any] = {"id": b.id, "start": 22, "in_frame": 0, "frames": 17}
    for k, v in opts.items():
        (first if k.startswith("a_") else second)[k[2:]] = v
    return ReturnCut.model_validate({"schema_version": "studio-return/1", "revision_id": key(), "package_id": key(), "exchange_sha256": "0" * 64, "fps": 24, "clips": [first, second]})


def test_conform_keeps_cues_and_source() -> None:
    cut, sources = make()
    a, b = cut.clips
    new = conform(cut, edits(a, b), sources)
    assert new.clips[0].take_id == a.take_id and new.clips[0].in_frame == 42
    assert new.clips[1].script == b.script and new.duration() == 39
    b.locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        conform(cut, edits(a, b, b_frames=16), sources)


@pytest.mark.parametrize(
    ("opts", "error"),
    [
        ({"a_in_frame": 38}, "exchange_handles"),
        ({"a_frames": 23}, "exchange_handles"),
        ({"b_in_frame": 1}, "exchange_handles"),
        ({"b_start": 23}, "exchange_gap"),
        ({"b_start": 21}, "exchange_gap"),
        ({"b_frames": 14}, "exchange_dialogue"),
        ({"b_frames": 43200}, "exchange_sequence"),
    ],
)
def test_conform_bounds(opts: dict[str, int], error: str) -> None:
    cut, sources = make()
    a, b = cut.clips
    with pytest.raises(StudioError, match=error):
        conform(cut, edits(a, b, **opts), sources)


def test_conform_ids_and_scene() -> None:
    cut, sources = make()
    a, b = cut.clips
    ret = edits(a, b)
    ret.clips.pop()
    with pytest.raises(StudioError, match="exchange_identity"):
        conform(cut, ret, sources)
    scene = Scene(id=key(), title="B")
    cut.book = Book(episodes=[Episode(id=key(), title="A", scenes=[scene])])
    a.script = Script(scene_id=scene.id)
    c = a.model_copy(update={"id": key()})
    cut.clips.insert(1, c)
    ret = edits(a, b)
    ret.clips.append(ret.clips[0].model_copy(update={"id": c.id, "start": 39}))
    with pytest.raises(StudioError, match="exchange_sequence"):
        conform(cut, ret, sources)


def test_camera_conform_and_version() -> None:
    camera = Camera(id=key(), title="Move", keys=[CameraPoint(at=t, x=500, y=500, zoom=z) for t, z in [(0, 100), (1, 130), (2, 150), (10000, 180)]])
    assert [p.at for p in _conform(camera, 6)] == [0, 1, 2, 5]
    assert [p.zoom for p in _conform(camera, 2)] == [100, 180]
    assert [p.zoom for p in _conform(camera, 1)] == [100]
    assert fingerprint(camera.model_copy(update={"title": "On shore"})) == fingerprint(camera)
    row = {"start": 7, "frames": 1, "camera": {"id": camera.id}, "id": key(), "shot_id": key(), "take_id": None, "in_frame": 0}
    usd = stage({"width": 1280, "height": 720, "frames": 8, "clips": [row], "revision_id": key(), "package_id": key()}, {camera.id: camera})
    assert fingerprint(camera) in usd and '7: "inherited", 8: "invisible"' in usd and "7: 10.000000000" in usd
    camera.keys[0].x = 600
    assert fingerprint(camera) not in usd
