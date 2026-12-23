"""Contract tests. The optional local proof runs the installed, isolated Kimodo without a mocked model."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from agent.sandbox.production.locomotion import install, worker


def test_incomplete_or_modified_motion_package_is_not_advertised(tmp_path: Path) -> None:
    assert not install.runtime(tmp_path)
    assert not install.runtime(Path("."))
    (tmp_path / "code").mkdir()
    (tmp_path / install.TAG).mkdir()
    assert not install.verified(tmp_path)
    (tmp_path / "code" / "link.py").symlink_to(tmp_path / "release")
    with pytest.raises(ValueError):
        install.verified(tmp_path)
    for data in [b"[]", b"{}" * 33000]:
        path = tmp_path / "sample.json"
        path.write_bytes(data)
        with pytest.raises(ValueError):
            worker.read(path)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("STUDIO_KIMODO_ROOT"), reason="requires operator-installed, isolated Kimodo runtime")
async def test_real_soma_clip_replay_and_tamper_guard() -> None:
    root = Path(os.environ["STUDIO_KIMODO_ROOT"]).resolve()
    assert install.runtime(root, verify=True)
    with TemporaryDirectory(dir=root / "runs") as folder:
        path = Path(folder)
        command, env = worker.command(root, path)
        assert not (set(env) & {"PYTHONPATH", "OPENAI_API_KEY", "HF_TOKEN"})
        assert env["HF_HUB_OFFLINE"] == "1" and "-I" in command
        config = {"samples": 90, "cm": 78, "seed": 371, "right": 0}
        value = await worker.sample(root, path, config, "motion")
        assert len(value["samples"]) == 90
        assert all(len(row) == 51 and 810 < row[1] < 1160 for row in value["samples"])
        assert value["samples"][-1][2] - value["samples"][0][2] > 400
        stamp = path / "gait.json"
        before = stamp.stat().st_mtime_ns
        assert await worker.sample(root, path, config, "motion") == value
        assert stamp.stat().st_mtime_ns == before
        for scope, seed in [("changed", 371), ("motion", 372)]:
            with pytest.raises(ValueError):
                await worker.sample(root, path, {**config, "seed": seed}, scope)
        damaged = worker.read(stamp)
        damaged["joints"]["samples"][0][0] += 1
        stamp.write_text(json.dumps(damaged))
        with pytest.raises(ValueError):
            await worker.sample(root, path, config, "motion")
