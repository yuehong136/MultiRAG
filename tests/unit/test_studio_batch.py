"""A model receives only the user's named context and cannot add work to a batch."""

import json

import pytest
from pydantic import ValidationError

from api.media.studio_batch import Authorize, Control, Selection, advice, approved, context, tasks
from api.media.studio_protocol import StudioError
from api.media.studio_sequence import ranges
from tests.unit.test_studio_sequence import A, D, L, R, X, Y, Z, cut


def test_context_minimization_and_boundaries() -> None:
    doc = cut()
    spec = Selection(revision_id=R, mode="script", model_id=A, targets=[Y, X])
    assert [s["scene_id"] for s in tasks(doc, spec)] == [X, Y]
    shot = context(doc, ranges(doc)[X], spec)["shots"][0]
    assert set(shot) == {"shot", "title", "seconds", "locked"}
    spec.fields = ["notes", "dialogue", "roles"]
    shot = context(doc, ranges(doc)[X], spec)["shots"][0]
    assert shot["roles"][0]["name"] == "Lantern" and "asset_id" not in str(shot) and "Nearly" not in str(shot)
    seq = ranges(doc)[Y]
    assert context(doc, seq, spec)["shots"][0]["lines"][0]["text"] == "Nearly there."
    data = {"summary": "Ready", "attention": ["Light"], "suggestions": [{"shot": 1, "line": 1, "text": "Almost!"}]}
    assert advice(json.dumps(data), doc, seq, spec)["suggestions"] == [{"clip_id": D, "cue_id": L, "text": "Almost!"}]
    invalid_items: list[dict[str, object]] = [{"shot": 2}, {"line": 0}, {"text": "new\ncue"}, {"tool": "extra"}]
    for item in invalid_items:
        invalid = {**data, "suggestions": [{"shot": 1, "line": 1, "text": "bad", **item}]}
        with pytest.raises(StudioError, match="invalid_plan"):
            advice(json.dumps(invalid), doc, seq, spec)
    spec.fields = []
    with pytest.raises(StudioError, match="invalid_plan"):
        advice(json.dumps(data), doc, seq, spec)
    doc.clips[1].locked = True
    spec.fields = ["dialogue"]
    with pytest.raises(StudioError, match="invalid_plan"):
        advice(json.dumps(data), doc, seq, spec)
    with pytest.raises(StudioError, match="placement_locked"):
        tasks(doc, Selection(revision_id=R, targets=[L], mode="voice", model_id=A, voice="marin"))


def test_a_line_to_be_voiced_has_words_and_a_length() -> None:
    doc = cut()
    spec = Selection(revision_id=R, targets=[L], mode="voice", model_id=A, voice="cedar")
    (unit,) = tasks(doc, spec)
    assert (unit["characters"], unit["speech_seconds"]) == (13, 1.8)
    line = next(line for clip in doc.clips if clip.script for line in clip.script.lines if line.id == L)
    line.text = "快到了，再等等。"
    assert tasks(doc, spec)[0]["speech_seconds"] == 2.5
    # Asked to read this, a model says words of its own.
    line.text = "……"
    with pytest.raises(StudioError, match="cue_wordless"):
        tasks(doc, spec)


@pytest.mark.parametrize("voice", ["nova", "onyx", "fable"])
def test_a_voice_that_is_gone_is_not_asked_for_and_does_not_break_what_was_saved(voice: str) -> None:
    saved = {"revision_id": R, "mode": "voice", "model_id": A, "targets": [L], "fields": [], "voice": voice, "language": "zh"}
    with pytest.raises(ValidationError):
        Selection.model_validate(saved)
    with pytest.raises(StudioError, match="model_unavailable"):
        approved(saved)
    assert approved({**saved, "voice": "alloy"}).voice == "alloy"


def test_approval_shapes() -> None:
    doc = cut()
    with pytest.raises(ValidationError):
        Selection(revision_id=R, targets=[X, X], mode="preview")
    with pytest.raises(ValidationError):
        Selection(revision_id=R, targets=[X], mode="voice", model_id=A, voice="marin", fields=["dialogue"])
    with pytest.raises(ValidationError):
        Selection(revision_id=R, targets=[X], mode="script")
    with pytest.raises(ValidationError):
        Control(action="resume", epoch=0)
    with pytest.raises(ValidationError):
        Authorize(count=12, calls=12, proof="a" * 64)
    with pytest.raises(StudioError, match="scene_missing"):
        tasks(doc, Selection(revision_id=R, targets=[X, Y, Z, R], mode="preview"))
