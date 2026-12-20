"""Invariant tests independent of HTTP, providers and media codecs."""

from copy import deepcopy

import pytest
from pydantic import ValidationError

from api.media.studio_protocol import Audio, Board, Clip, Cut, Layer, Shot, Source, StudioError, Take, impact, validate_sources

PHOTO, VIDEO, AUDIO, SHOT, A, B, C, D, E, F, OTHER = [f"{i:032x}" for i in range(11)]
SOURCES = {PHOTO: Source("image", 0, False), VIDEO: Source("video", 120, True), AUDIO: Source("audio", 120, True)}


def reel() -> Cut:
    return Cut(
        shots=[Shot(id=SHOT, title="Snow", takes=[Take(id=A, asset_id=PHOTO), Take(id=B, asset_id=VIDEO)])],
        clips=[Clip(id=C, shot_id=SHOT, take_id=A, frames=48), Clip(id=D, shot_id=SHOT, take_id=A, frames=72, locked=True)],
        audio=[Audio(id=E, asset_id=AUDIO, track="a1", start=0, frames=120, locked=True)],
        board=Board(layers=[Layer(id=F, kind="image", asset_id=PHOTO)]),
    )


def test_resolved_placement_does_not_fan_out() -> None:
    before = reel()
    after = deepcopy(before)
    after.clips[0].take_id = B
    validate_sources(after, SOURCES)
    diff = impact(before, after)
    assert diff["duration"] == 120 and not diff["board"] and not diff["shots"]
    assert diff["placements"] == [{"id": C, "change": "changed", "track": "v1", "start": 0, "frames": 48, "uses": 3, "before": PHOTO, "after": VIDEO}]


@pytest.mark.parametrize("case", ["motion", "erase", "asset", "unlock_edit", "crop", "mute"])
def test_locks_hold_across_indirect_edits(case: str) -> None:
    original = reel()
    changed = deepcopy(original)
    if case == "motion":
        changed.clips[0].frames -= 1
    elif case == "erase":
        changed.clips.pop()
    elif case == "asset":
        changed.shots[0].takes[0].asset_id = VIDEO
    elif case == "unlock_edit":
        changed.clips[1].locked = False
        changed.clips[1].take_id = B
    elif case == "crop":
        changed.format = "square"
    else:
        changed.audio[0].volume = 0
    with pytest.raises(StudioError, match=r"placement_locked|take_changed"):
        impact(original, changed)
    changed = deepcopy(original)
    changed.clips[1].locked = False
    assert impact(original, changed)["placements"][0]["change"] == "lock"


def test_refuse_cross_shot_or_missing_sources_and_bad_ranges() -> None:
    cut = reel()
    with pytest.raises(StudioError, match="source_missing"):
        validate_sources(cut, {})
    cut.clips[0].take_id = B
    cut.clips[0].in_frame = 73
    with pytest.raises(StudioError, match="source_too_short"):
        validate_sources(cut, SOURCES)
    cut.clips[0].take_id = OTHER
    with pytest.raises(ValidationError):
        Cut.model_validate(cut.model_dump())
    cut = reel()
    cut.audio.append(Audio(id=OTHER, asset_id=AUDIO, track="a1", start=119, frames=1))
    with pytest.raises(ValidationError):
        Cut.model_validate(cut.model_dump())
    cut.audio[1].track = "a2"
    validate_sources(Cut.model_validate(cut.model_dump()), SOURCES)
    cut.audio[1].asset_id = PHOTO
    with pytest.raises(StudioError, match="invalid_sound"):
        validate_sources(cut, SOURCES)


def test_document_limits() -> None:
    with pytest.raises(ValidationError):
        Layer(id=F, kind="ink", points=[[1, 2], [4, 5, 6]])
    with pytest.raises(ValidationError):
        Layer(id=F, kind="text", text="private", font="../../oops")
    with pytest.raises(ValidationError):
        Clip(id=B, shot_id=SHOT, frames=True)
    cut = reel()
    cut.clips[1].id = C
    with pytest.raises(ValidationError):
        Cut.model_validate(cut.model_dump())
