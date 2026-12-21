"""Windowing preserves the P6 single-edit limits, and constrains output to authorized scene aliases."""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from api.media import studio_arc, studio_treatment
from api.media.studio_mission import Brief, Scope
from api.media.studio_protocol import Board, Clip, Cut, Shot, StudioError, Take
from tests.unit.test_studio_continuity import key


def make(n: int = 36, group_size: int = 2) -> tuple[Cut, Scope]:
    shots = [Shot(id=key(i + 1), title=f"Shot {i}", scene=f"Street {i // group_size}", takes=[Take(id=key(500 + i), asset_id=key(800 + i))]) for i in range(n)]
    clips = [Clip(id=key(100 + i), shot_id=s.id, take_id=s.takes[0].id, frames=72) for i, s in enumerate(shots)]
    doc = Cut(format="wide", board=Board(format="wide"), shots=shots, clips=clips)
    scope = Scope.model_validate({"revision_id": key(0), "targets": [c.id for c in reversed(clips)], "language": "en", "arc": {"pace": "release", "samples": [], "auto_trial": False}})
    return doc, scope


def payload(doc: Cut, scope: Scope) -> tuple[list[dict[str, Any]], studio_treatment.Tools, dict[str, Any]]:
    tools = studio_treatment.tools(scope, {})
    rows = studio_treatment.placements(doc, scope, tools)
    result = studio_treatment.context(Brief(scope=scope), doc, rows, tools, None)
    studio_arc.organize(doc, scope, rows, result)
    return rows, tools, result


def test_direct_thirty_six_uses_in_eighteen_scenes() -> None:
    doc, scope = make()
    rows, tools, result = payload(doc, scope)
    assert len(result["sequence"]["groups"]) == 18
    assert scope.arc
    beats = studio_arc.local(scope.arc, rows, tools, result)["beats"]
    assert len(beats) == 36
    assert beats[-1]["controls"]["strength"] < beats[0]["controls"]["strength"]
    assert [b["target_id"] for b in beats] == [c.id for c in doc.clips]
    assert all(k not in str(result) for k in ["Street", key(1), key(50)])
    with pytest.raises(ValidationError):
        Scope.model_validate(scope.model_dump(exclude={"arc"}))
    with pytest.raises(StudioError, match="arc_scene_limit"):
        payload(*make(19, 1))


def test_unselected_gap_and_bad_transition_fail_closed() -> None:
    doc, scope = make(5, 1)
    scope.targets = [doc.clips[i].id for i in (0, 4)]
    scope.references = [doc.clips[1].id]
    rows, tools, content = payload(doc, scope)
    assert content["sequence"]["groups"][-1]["gap"] == 2
    assert "Shot 2" not in str(content)
    beats = [{"slot": i, "option": 1, "reason": "Closer", "value": "", "strength": 90, "mirror": False, "reverse": False} for i in (1, 3)]
    links = [{"scene": i, "entry": "Fog", "exit": "Wind", "match": "Sail"} for i in (1, 3)]
    plan = {"title": "Low tide", "overview": "Arrival", "attention": [], "beats": beats, "links": links}
    assert len(studio_arc.proposal(json.dumps(plan), rows, tools, content)["links"]) == 2
    for invalid in (links[:1], [links[0], links[0]], [links[0], {**links[1], "scene": 2}], [links[0], {**links[1], "entry": "<script>"}]):
        with pytest.raises(StudioError, match="invalid_proposal"):
            studio_arc.proposal(json.dumps({**plan, "links": invalid}), rows, tools, content)
