"""The reviewer can cite visible frames, never invent a tool, source or unselected shot."""

import json
from typing import Any

import pytest

from api.media import studio_critic as critic
from api.media import studio_treatment as artist
from api.media.studio_mission import Scope
from api.media.studio_protocol import StudioError

Json = dict[str, Any]
KEY = "b" * 32


def inputs() -> tuple[Json, list[Json], tuple[bytes, ...]]:
    return {"slots": [{"sampled_frame": 4}, {"sampled_frame": 22}]}, [{"target_id": KEY, "positions": [0]}, {"target_id": "c" * 32, "positions": [0, 1]}], (b"a", b"b", b"c", b"d", b"e")


def test_bind_sparse_and_reject_mismatched_images() -> None:
    payload, stamps, images = inputs()
    bound = critic.bind(payload, stamps, images)
    assert [x["image"] for x in payload["slots"]] == [1, 3]
    assert payload["slots"][1]["evidence"] == [{"image": 4, "frame": 0}, {"image": 5, "frame": 1}]
    assert [x["frame"] for x in bound[0]["samples"]] == [4, 0]
    assert "target_id" not in str(payload)
    for wrong in (images[:4], images + (b"f",)):
        with pytest.raises(StudioError):
            critic.bind(payload, stamps, wrong)
    with pytest.raises(StudioError):
        critic.bind(payload, stamps[:1], images)


MOVE: Json = {"option": 1, "strength": 100, "mirror": False, "reverse": False}


def evaluate(overrides: Json, *, raw: str | None = None) -> Json:
    payload, stamps, images = inputs()
    evidence = critic.bind(payload, stamps, images)
    for i, slot in enumerate(payload["slots"], 1):
        slot["slot"] = i
    rows = [{"id": item["target_id"], "editable": True, "options": ["push"], "frames": 9} for item in evidence]
    tools = artist.tools(Scope(revision_id="a" * 32, language="en", targets=[row["id"] for row in rows]), {})
    f = {"subject": {"image": 1, "grade": "clear"}, "framing": "clear", "continuity": "unknown", "observation": "Red sail", "recommendation": "Check the next shot", "primary": 2, "supporting": []}
    content = {"title": "Cut", "overview": "Match", "shot_2": {**f, "primary": 4, "subject": "unknown", "supporting": [5]}, "shot_1": {**f, **overrides}}
    return critic.proposal(json.dumps(content) if raw is None else raw, rows, tools, evidence, critic.schema(payload))


@pytest.mark.parametrize(
    ("invalid", "error"),
    [
        ({"primary": 1}, "review_citation"),
        ({"primary": 4, "supporting": [2]}, "review_citation"),
        ({"supporting": [2]}, "review_citation"),
        ({"supporting": [3, 3]}, "review_citation"),
        ({"supporting": [6]}, "review_citation"),
        ({"subject": {"image": 3, "grade": "clear"}}, "review_citation"),
        ({"subject": {"image": 2, "grade": "clear"}}, "review_citation"),
        ({"continuity": {"image": 3, "grade": "clear"}}, "review_citation"),
        ({"continuity": {"image": 2, "grade": "clear"}}, "review_citation"),
        ({"supporting": [1]}, "review_citation"),
        ({"continuity": "clear"}, "review_shape"),
        ({"slot": 2}, "review_shape"),
        ({"target_id": KEY}, "review_shape"),
        ({"verdict": "defect"}, "review_shape"),
        ({"observation": "<script>"}, "review_text"),
        ({"recommendation": "https://invalid.test"}, "review_text"),
        ({"reframe": MOVE}, "review_shape"),
        ({"framing": {"concern": "clear", "reframe": MOVE}}, "review_shape"),
        ({"framing": {"concern": "defect", "reframe": {**MOVE, "option": 2}}}, "review_controls"),
        ({"framing": {"concern": "watch", "reframe": {**MOVE, "option": 4}}}, "review_shape"),
        ({"framing": {"concern": "defect", "reframe": {**MOVE, "strength": 126}}}, "review_shape"),
    ],
)
def test_model_cannot_reassign_samples_or_invent_repairs(invalid: Json, error: str) -> None:
    with pytest.raises(StudioError, match=error):
        evaluate(invalid)


@pytest.mark.parametrize(
    ("cites", "subject", "continuity"),
    [([], "unknown", "unknown"), ([1], "clear", "unknown"), ([5], "unknown", "clear"), ([1, 4], "clear", "clear")],
)
def test_pair_comparisons_require_source_and_actual_other_candidate(cites: list[int], subject: str, continuity: str) -> None:
    result = evaluate({"subject": {"image": 1, "grade": "clear"} if 1 in cites else "unknown", "continuity": {"image": cites[-1], "grade": "clear"} if continuity == "clear" else "unknown"})[
        "findings"
    ][0]
    assert (result["subject"], result["continuity"]) == (subject, continuity)
    assert result["verdict"] == ("clear" if subject == continuity == "clear" else "unknown")
    assert result["evidence"] == [2, *cites]


def test_only_supported_local_reframe_becomes_an_edit() -> None:
    result = evaluate({"framing": {"concern": "watch", "reframe": MOVE}, "continuity": {"image": 4, "grade": "defect"}})
    assert [f["verdict"] for f in result["findings"]] == ["defect", "unknown"]
    assert [beat["source"] for beat in result["beats"]] == ["push", None]
    notes = evaluate({"framing": {"concern": "defect", "reframe": None}})
    assert notes["beats"][0]["source"] is None
    assert notes["findings"][0]["evidence"] == [2, 1]


@pytest.mark.parametrize(("raw", "error"), [("", "review_incomplete"), ("invalid", "review_shape"), ('{"title":"Private","overview":"text"}', "review_shape")])
def test_invalid_shape_is_typed_without_the_private_response(raw: str, error: str) -> None:
    with pytest.raises(StudioError, match=error) as exc:
        evaluate({}, raw=raw)
    assert "Private" not in str(exc.value)


def test_comparisons_bind_image_roles_and_allow_abstaining() -> None:
    payload, stamps, images = inputs()
    critic.bind(payload, stamps, images)
    for i, row in enumerate(payload["slots"], 1):
        row["slot"] = i
    defs = critic.schema(payload).model_json_schema()["$defs"]
    assert defs["Original1"]["properties"]["image"]["enum"] == [1]
    assert defs["Peer1"]["properties"]["image"]["enum"] == [4, 5]
    assert defs["Shot1"]["properties"]["supporting"]["items"]["enum"] == [2]
    first = critic.schema({"slots": payload["slots"][:1]}).model_json_schema()["$defs"]
    assert "Peer1" not in first
    assert first["Shot1"]["properties"]["continuity"]["const"] == "unknown"
