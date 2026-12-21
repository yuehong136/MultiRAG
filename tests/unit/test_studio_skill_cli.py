"""The standalone adapter has the same keyframe semantics as the Studio compiler."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from api.media import studio_skill_cli as cli
from api.media.studio_recipe import BUILTINS, Camera, Controls, Package
from api.media.studio_skill_compile import project

Json = dict[str, Any]


def example() -> Json:
    return Package(title="Run", schema_version="cairvo-skill/1", recipe=BUILTINS["drift"]).model_dump()


def test_same_integer_frames_with_a_nonzero_in_point() -> None:
    seed = example()
    move = Camera.model_validate(seed["recipe"])
    for frames in range(4, 289):
        knobs = Controls(strength=frames % 151, reverse=bool(frames % 2), mirror=bool(frames % 3))
        found = cli.project(seed, frames - 1, 505, **knobs.model_dump())
        assert found == [v.model_dump() for v in project(move, knobs, 505, 505 + frames)]
    with pytest.raises(ValueError, match="collide"):
        cli.project(seed, 1, 0, 100, False, False)


def test_exchange_to_skill_without_a_server(tmp_path: Path) -> None:
    pack = example()
    keys = pack["recipe"]["points"]
    version = hashlib.sha256(json.dumps(keys, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    camera = {"id": "private", "title": "Run", "keys": keys, "version": version}
    data = {"schema_version": "studio-exchange/1", "fps": 24, "clips": [{"camera": None}, {"camera": camera, "media": "unused"}]}
    src, dest = tmp_path / "exchange.json", tmp_path / "new.json"
    src.write_text(json.dumps(data))
    cmd = [sys.executable, "-I", "-S", cli.__file__]
    extract = [*cmd, "extract", str(src), "--clip", "2", "-o", str(dest)]
    subprocess.run(extract, check=True)
    assert json.loads(dest.read_bytes()) == pack
    assert subprocess.run(extract, capture_output=True).returncode == 2
    out = subprocess.check_output([*cmd, "adapt", str(dest), "--strength", "75", "--mirror", "--reverse"])
    adjusted = Package.model_validate_json(out)
    assert isinstance(adjusted.recipe, Camera)
    assert adjusted.recipe.points[0].x == 1000 - keys[-1]["x"]
    output = subprocess.check_output([*cmd, "project", str(dest), "--start", "8", "--frames", "5"])
    assert [k["at"] for k in json.loads(output)["keys"]] == [8, 10, 12]
    with pytest.raises(ValueError):
        cli.extract(data, 1)
    keys[1]["x"] = 15
    with pytest.raises(ValueError, match="version"):
        cli.extract(data, 2)


def test_inspect_omits_fixed_text_and_invalid_data(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    src = tmp_path / "input.json"
    seed = example()
    seed["recipe"] = {"tool": "choreo/1", "guide": "do not print this"}
    src.write_text(json.dumps(seed))
    assert cli.main(["inspect", str(src)]) == 0
    report = capsys.readouterr()
    assert json.loads(report.out)["requires_model"] and "do not print" not in report.out
    for payload in (json.dumps({**seed, "model_id": "private"}), '{"title":"private","title":"new"}', "private", " " * (cli.LIMIT + 1)):
        src.write_text(payload)
        assert cli.main(["inspect", str(src)]) == 2
        captured = capsys.readouterr()
        assert not captured.out and "private" not in captured.err
    seed = example()
    seed["recipe"]["points"][0]["at"] = False
    with pytest.raises(ValueError):
        cli.verify(seed)
    for recipe in BUILTINS.values():
        valid = {**example(), "recipe": recipe.model_dump()}
        assert cli.verify(valid) == valid


def test_offline_protected_hold_round_trip(tmp_path: Path) -> None:
    seed = example()
    recipe = seed["recipe"]
    recipe["hold"] = {"edge": "end", "frames": 12}
    with pytest.raises(ValueError, match="stationary"):
        cli.verify(seed)
    recipe["points"][-1] = {**recipe["points"][-2], "at": 10000}
    src = tmp_path / "move.json"
    src.write_text(json.dumps(seed))
    cmd = [sys.executable, "-I", "-S", cli.__file__]
    result = json.loads(subprocess.check_output([*cmd, "inspect", str(src)]))
    assert result["hold"] == recipe["hold"]
    assert json.loads(subprocess.check_output([*cmd, "adapt", str(src)])) == seed
    adapted = json.loads(subprocess.check_output([*cmd, "adapt", str(src), "--mirror", "--reverse"]))
    assert adapted["recipe"]["hold"] == {"edge": "start", "frames": 12}
    camera = Camera.model_validate(adapted["recipe"])
    for frames in (13, 72, 96, 144, 288):
        expected = [p.model_dump() for p in project(camera, Controls(), 20, 20 + frames)]
        assert [k["at"] for k in expected] == [20, 31, 19 + frames]
        assert cli.project(adapted, frames - 1, 20, 100, False, False) == expected
    assert subprocess.run([*cmd, "project", str(src), "--frames", "12"], capture_output=True).returncode == 2
