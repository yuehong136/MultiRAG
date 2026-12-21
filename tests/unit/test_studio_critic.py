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


def evaluate(overrides: Json) -> Json:
    evidence = critic.bind(*inputs())
    rows = [{"id": item["target_id"], "editable": True, "options": ["push"], "frames": 9} for item in evidence]
    tools = artist.tools(Scope(revision_id="a" * 32, language="en", targets=[row["id"] for row in rows]), {})
    f = {
        "subject": "clear",
        "framing": "clear",
        "continuity": "unknown",
        "observation": "Red sail",
        "recommendation": "Check the next shot",
        "option": 0,
        "strength": 100,
        "mirror": False,
        "reverse": False,
    }
    content = {"title": "Cut", "overview": "Match", "findings": [{**f, "slot": 2, "evidence": [2, 4]}, {**f, "slot": 1, "evidence": [2], **overrides}]}
    return critic.proposal(json.dumps(content), rows, tools, evidence)


@pytest.mark.parametrize(
    "invalid",
    [
        {"evidence": []},
        {"evidence": [1, 3, 4]},
        {"evidence": [2, 2]},
        {"evidence": [2, 6]},
        {"slot": 2},
        {"slot": 0},
        {"target_id": KEY},
        {"verdict": "defect"},
        {"observation": "<script>"},
        {"recommendation": "https://invalid.test"},
        {"option": 1},
        {"option": 2, "framing": "defect"},
        {"option": 4, "framing": "watch"},
        {"option": 1, "strength": 126, "framing": "defect"},
    ],
)
def test_model_cannot_reassign_samples_or_invent_repairs(invalid: Json) -> None:
    with pytest.raises(StudioError, match="invalid_proposal"):
        evaluate(invalid)


def test_only_supported_local_reframe_becomes_an_edit() -> None:
    result = evaluate({"option": 1, "framing": "watch", "continuity": "defect"})
    assert [f["verdict"] for f in result["findings"]] == ["defect", "unknown"]
    assert [beat["source"] for beat in result["beats"]] == ["push", None]
