"""Frame checkpoints in one authorized MCP render, independent of Blender in CI."""

import json
from pathlib import Path

import pytest

from agent.sandbox.production import lab
from agent.sandbox.production.policy import Json, receipt_file
from api.media.studio_bake import assemble
from api.media.studio_protocol import StudioError


def simulate(folder: Path, monkeypatch: pytest.MonkeyPatch, segments: list[tuple[int, int]], change: str = "") -> None:
    scene = folder / "Scene.blend"
    scene.write_bytes(b"v1")

    async def once(command: list[str], env: dict[str, str], path: Path, step: str, armature: str) -> Json:
        assert path == folder and step == "render_frames"
        done, produced = segments.pop(0)
        counts: Json = {"engine": "CYCLES", "frames": 120, "width": 960, "height": 540, "samples": 2, "completed": done, "produced": produced, "cached": done - produced, "cpu_ms": 301}
        if not segments:
            if change == "scene":
                scene.write_bytes(b"v2")
            elif change:
                counts[change] += 1
        (path / "render_frames.json").write_text(json.dumps(counts))
        return {"calls": ["execute", "summary", "detail"]}

    monkeypatch.setattr(lab, "_once", once)


@pytest.mark.parametrize(("segments", "cached"), [([(32, 32), (64, 32), (94, 30), (120, 26)], 0), ([(95, 30), (120, 25)], 65), ([(120, 0)], 120)])
async def test_only_previous_invocations_are_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, segments: list[tuple[int, int]], cached: int) -> None:
    simulate(tmp_path, monkeypatch, segments.copy())
    outcome = await lab.run([], {}, tmp_path, "render_frames", "Demo")
    receipt = receipt_file(tmp_path / "render_frames.json")
    assert receipt["cached"] == cached and receipt["produced"] == 120 - cached
    assert receipt["completed"] == 120 and receipt["cpu_ms"] == 301 * len(segments)
    assert [p["done"] for p in receipt["passes"]] == [s[0] for s in segments]
    assert len(outcome["calls"]) == 3 * len(segments)


@pytest.mark.parametrize(("last", "change"), [((120, 10), "scene"), ((120, 10), "samples"), ((120, 10), "cached"), ((121, 11), ""), ((120, 11), ""), ((110, 0), ""), ((117, 0), "")])
async def test_reject_invalid_progress_and_mixed_scenes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: tuple[int, int], change: str) -> None:
    simulate(tmp_path, monkeypatch, [(110, 20), last], change)
    with pytest.raises(ValueError, match="checkpoint"):
        await lab.run([], {}, tmp_path, "render_frames", "Demo")


async def test_bound_number_of_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    simulate(tmp_path, monkeypatch, [(n, 1) for n in range(1, 9)])
    with pytest.raises(TimeoutError):
        await lab.run([], {}, tmp_path, "render_frames", "Demo")
    partial = receipt_file(tmp_path / "render_frames.json")
    with pytest.raises(StudioError):
        assemble(tmp_path, 120, {"steps": {"render_frames": {"receipt": partial}}})
