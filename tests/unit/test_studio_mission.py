"""Exercise read isolation, model-independent limits and safe plan compilation."""

import json
from typing import Any

import pytest
from pydantic import ValidationError

from api.media import studio_treatment as director
from api.media.studio_mission import Assembly, Brief, Draft, Scope
from api.media.studio_protocol import Board, Clip, Cut, Layer, Shot, StudioError, Take
from api.media.studio_recipe import Camera, Hold, path
from api.media.studio_script import Line, Script


def key(i: int) -> str:
    return f"{i:032x}"


def project() -> Cut:
    shot = Shot(id=key(10), title="Across the coast", note="confidential note", takes=[Take(id=key(11), asset_id=key(201))])
    clips = [Clip(id=key(i), shot_id=shot.id, take_id=key(11), frames=72, locked=(i == 2)) for i in range(1, 4)]
    clips[0].script = Script(lines=[Line(id=key(88), text="quiet dialogue", start=0, end=22000)])
    clips[2].script = Script(lines=[Line(id=key(87), text="undisclosed", start=0, end=22000)])
    return Cut(clips=clips, shots=[shot], board=Board(layers=[Layer(id=key(4), kind="text", text="Waves", font="Regular"), Layer(id=key(5), kind="image", asset_id=key(201))]))


def scope(**extra: Any) -> Scope:
    return Scope.model_validate({"revision_id": key(99), "language": "en", "targets": [key(1)], **extra})


def beat(**items: Any) -> dict[str, Any]:
    return {"slot": 1, "option": 1, "reason": "Lift the horizon", "value": "", "strength": 88, "mirror": True, "reverse": False, **items}


def raw(*items: dict[str, Any]) -> str:
    return json.dumps({"title": "Fog", "overview": "Gently build tension", "attention": [], "beats": items})


def test_aliases_only_authorized_placement_fields_and_fixed_items() -> None:
    doc = project()
    spec = scope(references=[key(2)], fields=["frames", "lines"])
    options = director.tools(spec, {})
    selected = director.placements(doc, spec, options)
    assert [r["id"] for r in selected] == [key(1), key(2)]
    assert not selected[1]["options"]
    assert director.stills(selected, spec) == [(key(1), 35), (key(2), 35)]
    context = director.context(Brief(scope=spec, goal="Focus", model_id=key(240)), doc, selected, options, None)
    payload = json.dumps(context)
    assert "confidential note" not in payload and "undisclosed" not in payload and "quiet dialogue" in payload
    assert "0000000000000000" not in payload
    assert {i["option"] for i in context["options"]} == set(context["slots"][0]["options"])
    assert all(v["tool"] == "camera/1" for v in context["options"])
    assert [i["editable"] for i in context["slots"]] == [True, False]
    parsed = director.treatment(raw(beat()), selected, options)
    assert parsed["beats"][0]["controls"]["strength"] == 88
    new = scope(references=[key(1)], targets=[key(3)])
    review = director.context(Brief(scope=new, goal="Next", model_id=key(240)), doc, director.placements(doc, new, options), options, parsed)
    assert "previous" not in json.dumps(review) and "quiet dialogue" not in json.dumps(review)


@pytest.mark.parametrize(
    "bad",
    [
        raw(beat(slot=2)),
        raw(beat(slot=0)),
        raw(beat(option=-1)),
        raw(beat(option=5)),
        raw(beat(option=4, value="Title")),
        raw(beat(strength=190)),
        raw(beat(reason="https://example.invalid")),
        raw(beat(reason="")),
        raw(beat(execute="run")),
        raw(beat(), beat()),
        raw(),
        "nonsense",
    ],
)
def test_model_cannot_change_references_choose_extra_tools_or_repeat_a_target(bad: str) -> None:
    spec = scope(references=[key(2)])
    catalog = director.tools(spec, {})
    with pytest.raises(StudioError, match="invalid_proposal"):
        director.treatment(bad, director.placements(project(), spec, catalog), catalog)


def test_keep_and_title_are_explicit() -> None:
    spec = scope(targets=[key(4), key(1)])
    catalog = director.tools(spec, {})
    rows = director.placements(project(), spec, catalog)
    result = director.treatment(raw(beat(slot=2, option=4, value="Coast"), beat(option=0)), rows, catalog)
    assert result["beats"][0]["source"] is None
    assert result["beats"][1]["target_id"] == key(4)
    assert result["beats"][1]["value"] == "Coast" and result["beats"][1]["controls"]["strength"] == 100
    assert director.local(rows, catalog)["beats"][1]["value"] == "Waves"


def test_custom_hold_eligibility_and_board_routing() -> None:
    spec = scope(skills=[key(44)])
    move = path((0, 500, 500, 100), (8000, 600, 600, 122), (10000, 600, 600, 122))
    camera = Camera(tool="camera/1", points=move.points, hold=Hold(edge="end", frames=12))
    catalog = director.tools(spec, {key(44): (camera, {"title": "Harbor"})})
    rows = director.placements(project(), spec, catalog)
    assert director.local(rows, catalog)["beats"][0]["source"] == key(44)
    doc = project()
    doc.clips[0].frames = 9
    assert key(44) not in director.placements(doc, spec, catalog)[0]["options"]
    for wrong, problem in [([2], "placement_locked"), ([5], "mission_no_tools"), ([61], "mission_unavailable")]:
        with pytest.raises(StudioError, match=problem):
            director.placements(doc, scope(targets=[key(i) for i in wrong]), catalog)
    paid = scope(targets=[key(5)], image_id=key(55))
    catalog = director.tools(paid, {})
    image_rows = director.placements(doc, paid, catalog)
    assert image_rows[0]["options"] == ["relight"]
    payload = director.context(Brief(scope=paid, goal="Blue", model_id=key(240)), doc, image_rows, catalog, None)
    assert [i["option"] for i in payload["options"]] == payload["slots"][0]["options"] == [5]


def test_lexical_and_cardinality_bounds() -> None:
    with pytest.raises(ValidationError):
        scope(references=[key(1)])
    with pytest.raises(ValidationError):
        Brief(scope=scope(fields=["frames"]))
    with pytest.raises(ValidationError):
        Draft.model_validate({"steps": [{"target_id": key(1), "source": "push"}] * 2})
    with pytest.raises(ValidationError):
        Assembly.model_validate({"picks": [{"shoot_id": key(1), "variant": 0}] * 2})
    with pytest.raises(StudioError, match="mission_frames"):
        director.stills([{"id": key(i), "kind": "clip", "frames": 24} for i in range(9)], scope(fields=["frames"]))
