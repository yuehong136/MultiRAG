"""The offline director can replay a range. It cannot change the source edit."""

import json
import struct
from pathlib import Path
from zipfile import ZipFile

import pytest

from tools.studio_director import compare, stage
from tools.studio_director.stage import Json


def cut() -> Json:
    return {
        "schema": "studio-scene-pack/1",
        "frames": 96,
        "fps": 24,
        "shots": [
            {"folder": "S01", "start": 0, "in_frame": 4, "frames": 36, "source_frames": 52, "playback": "Playback.glb"},
            {"folder": "S02", "start": 36, "in_frame": 16, "frames": 60, "source_frames": 100, "playback": "Scene.glb"},
        ],
    }


def test_range_crosses_two_trimmed_sources_and_keeps_sensor_motion() -> None:
    selected = stage.select(cut(), 31, 47)
    assert [(s["key"], s["start"], s["at"], s["first"], s["count"], s["file"]) for s in selected] == [("S01", 0, 31, 35, 5, "Playback.glb"), ("S02", 5, 36, 16, 11, "Scene.glb")]
    selected[0]["prop"] = True
    selected[1]["prop"] = False
    source, locked = stage.manifest(selected, "a" * 64)
    front, witness = stage.manifest(selected, "a" * 64, True)
    assert source["gameVersion"] != front["gameVersion"] and locked["id"] != witness["id"]
    assert locked["cues"] == witness["cues"]
    poses = locked["cues"]
    assert [row["t"] for row in poses] == [0, 0, 5 / 24, 5 / 24]
    assert poses[1]["shot"]["with"] == ["prop"] and "with" not in poses[3]["shot"]


@pytest.mark.parametrize("start,end", [(32, 32), (-1, 2), (96, None), (0, 97), (5, 4)])
def test_bad_ranges(start: int, end: int | None) -> None:
    with pytest.raises(ValueError, match="Range"):
        stage.select(cut(), start, end)


@pytest.mark.parametrize("key,value", [("folder", "../S02"), ("start", 41), ("playback", "scene.js"), ("in_frame", 69)])
def test_bad_source_outside_selection(key: str, value: int | str) -> None:
    doc = cut()
    doc["shots"][1][key] = value
    with pytest.raises(ValueError):
        stage.select(doc, 0, 1)


def test_offline_desk_refuses_foreign_resources_and_partial_installs(tmp_path: Path) -> None:
    data = json.dumps({"buffers": [{}], "images": [{"uri": "file:///not-visible.png"}]}).encode()
    header = struct.pack("<4sIII4s", b"glTF", 2, 28 + len(data), len(data), b"JSON")
    with pytest.raises(ValueError, match="External URI"):
        stage.check_glb(header + data + bytes(8))
    archive = tmp_path / "delivery.zip"
    with ZipFile(archive, "w") as z:
        z.writestr("Checksums.json", b'{"Cut.json":"wrong"}')
        z.writestr("Cut.json", b"{}")
    for expected, reason in (("0" * 64, "Delivery hash"), (compare.digest(archive), "Entry hash")):
        with pytest.raises(ValueError, match=reason):
            stage.install(archive, expected, tmp_path, tmp_path / "stage")
        assert list(tmp_path.iterdir()) == [archive]


def test_vertex_proof_cannot_refer_to_a_changed_measurement(tmp_path: Path) -> None:
    expected = {"rows": [{"frame": 9, "camera": {"fov": 30}}]}
    path = tmp_path / "measure.json"
    stage.put(path, expected)
    assert compare.checked_digest(path, expected) == compare.digest(path)
    stage.put(path, {"rows": [{"frame": 9, "camera": {"fov": 31}}]})
    with pytest.raises(ValueError, match="Reviewed file changed"):
        compare.checked_digest(path, expected)


def test_replay_detects_stale_bounds_even_for_identical_images() -> None:
    def sample(i: int) -> Json:
        return {"frame": i, "time": i / 24, "camera": {"fov": 46}, "horizonRoll": 0, "composition": {"center": [0.5, 0.5, 4.2]}}

    first = {"source": "a", "checkView": False, "shots": [{"at": 143}]}, {"rows": [sample(0), sample(1)]}, ["ab" * 32, "cd" * 32]
    other = {"source": "a", "checkView": False, "shots": [{"at": 144}]}, {"rows": [sample(0)]}, ["cd" * 32]
    assert compare.replay(first, other)["identical"] == 1
    other[1]["rows"][0]["composition"]["center"][2] = 3
    with pytest.raises(ValueError, match="pose or camera"):
        compare.replay(first, other)
    other[2][0] = first[2][0]
    with pytest.raises(ValueError, match="pixels"):
        compare.replay(first, other)
