"""Stress the full timeline, multiple placements, cross-episode gaps and explicit protection."""

import pytest
from pydantic import ValidationError

from api.media.studio_continuity import Correction, atlas, correct
from api.media.studio_protocol import Board, Clip, Cut, Shot, StudioError, Take
from api.media.studio_script import Book, Episode, Look, Pin, Role, Scene, Script


def key(i: int) -> str:
    return f"{i:032x}"


def test_whole_cut_index_and_long_range_pin() -> None:
    scenes = [Scene(id=key(5000 + i), title="Night") for i in range(2048)]
    episodes = [Episode(id=key(i + 2), title="Arc", scenes=scenes[i * 512 : (i + 1) * 512]) for i in range(4)]
    role = Role(id=key(11), kind="character", versions=[Look(id=key(12), name="First"), Look(id=key(13), name="Second")])
    shot = Shot(id=key(21), title="Repeat", takes=[Take(id=key(22), asset_id=key(23))])
    clips = [
        Clip(id=key(100 + i), shot_id=shot.id, take_id=key(22), frames=21, script=Script(scene_id=s.id, pins=[Pin(role_id=role.id, version_id=key(12))] if i in (0, 2047) else []))
        for i, s in enumerate(scenes)
    ]
    doc = Cut(format="wide", board=Board(format="wide"), shots=[shot], clips=clips, book=Book(episodes=episodes, roles=[role]))
    index = atlas(doc)
    assert len(index["groups"]) == 2048 and index["groups"][-1]["end"] == 43008
    assert index["threads"][0]["uses"][1]["gap"] == 2046
    cmd = Correction(revision_id=key(1), role_id=role.id, version_id=key(12), targets=[clips[-1].id], action="align")
    aligned = correct(doc, cmd)
    assert [u["status"] for u in atlas(aligned)["threads"][0]["uses"]] == ["stale", "current"]
    assert [u["status"] for u in atlas(doc)["threads"][0]["uses"]] == ["stale", "stale"]
    doc.clips[0].locked = True
    with pytest.raises(StudioError, match="placement_locked"):
        correct(doc, cmd.model_copy(update={"targets": [clips[-1].id, clips[0].id]}))
    with pytest.raises(ValidationError):
        Correction.model_validate({**cmd.model_dump(), "action": "exception", "reason": "  "})


def test_virtual_groups_fall_back_to_real_positions() -> None:
    shots = [Shot(id=key(i), title="View", scene=name, takes=[Take(id=key(i + 10), asset_id=key(i + 20))]) for i, name in enumerate(["A", "A", "", "", "A"])]
    clips = [Clip(id=key(i + 30), shot_id=s.id, take_id=key(i + 10) if i else None, frames=n) for i, (s, n) in enumerate(zip(shots, [4, 24, 300, 1, 24], strict=True))]
    doc = Cut(format="wide", board=Board(format="wide"), shots=shots, clips=clips)
    result = atlas(doc)
    assert [(g["index"], g["stop"]) for g in result["groups"]] == [(0, 2), (2, 3), (3, 4), (4, 5)]
    assert result["blocks"] == ["slate", None, "duration", "duration", None]
    assert doc.book is None and all(c.script is None for c in clips)
