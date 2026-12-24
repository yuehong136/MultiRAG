"""The scene, sample performance and Skill shared by the tests that bake and compare performances."""

import json
import os
import time
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from agent.sandbox.production import policy
from common.app_config import StudioRig, get_app_config
from tests.support.creative_studio import key
from tests.support.skills_http import skill_complete, skill_request
from tests.support.studio_team import Team

Json = dict[str, Any]
SAMPLES = Path(__file__).resolve().parents[2] / "examples/studio"
ASSET = "85d32a80cdf3f35c09e657d19e76a9ea401c34b8bf18ff30e8775915b2dbfeef"
FIRST = "lan-performance"
SECOND = "camera-arc"


def install(env: Json, space_id: str, name: str = FIRST, version: str = "1.0.0") -> None:
    archive = BytesIO()
    with ZipFile(archive, "w") as pack:
        pack.writestr("SKILL.md", (SAMPLES / name / "SKILL.md").read_bytes())
    receipt = skill_request(
        env,
        "POST",
        f"/spaces/{space_id}/versions",
        data={"manifest": json.dumps({"name": name, "version": version, "activate": True})},
        files={"archive": ("package.zip", archive.getvalue(), "application/zip")},
        key=key(),
        expected=202,
    )
    skill_complete(env, receipt)


def sample() -> Json:
    return {
        "version": "performance/1",
        "rig": "lan/1",
        "frames": 15,
        "look": {"palette": "jade", "scarf": True, "armor": True, "height": 100, "shoulders": 100, "face": 100, "hair": 100},
        "set": "terrace",
        "prop": "left",
        "bind": {"LeftForeArm": {"x": 0, "y": 2, "z": 0, "influence": 18}},
        "pins": ["rollL"],
        "tracks": {"distance": [{"frame": 0, "value": 510, "ease": "smooth"}]},
    }


class Scene(Team):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.space = skill_request(env, "POST", "/spaces", body={"name": "Lan performances", "session_only": True})["id"]
        for feature in ("discovery", "activation"):
            patch.setattr(get_app_config().skill_use, feature, frozenset([self.ids["owner"]]))
        flags = get_app_config().creative_studio
        flags.skills = flags.blender = flags.collaboration
        flags.blender_root = os.environ.get("STUDIO_BLENDER_ROOT", "/unused")
        self.grant = StudioRig(
            tenant_id=self.ids["owner"], owner_id=self.ids["owner"], projects=frozenset([self.pid]), spaces=frozenset([self.space]), rig="lan/1", prefix="Lan", probe="Suit", sha256=ASSET
        )
        patch.setattr(flags, "blender_rigs", (self.grant,))
        shot = key()
        self.clip = key()
        self.rev["document"].update(shots=[{"id": shot, "title": "Hidden title"}], clips=[{"id": self.clip, "shot_id": shot, "frames": 15, "performance": sample()}])
        self.rev = self.save(self.path, self.rev)
        self.route = self.path + "/performance"
        self.job = self.path + "/jobs/"

    def mount(self) -> Json:
        install(self.env, self.space)
        server = self.data("GET", self.route)
        assert server["available"] and server["cast"][0]["asset"] == ASSET
        pin = next(c["pin"] for c in server["choices"] if c["name"] == FIRST)
        assert pin["digest"] == policy.skill_digest((SAMPLES / FIRST / "SKILL.md").read_bytes())
        return {"pin": pin, "asset": ASSET, "source": sample(), "revision_id": self.rev["id"], "clip_id": self.clip, "quality": "review", "approve": True}

    def finish(self, rid: str) -> Json:
        end = time.monotonic() + 160
        while time.monotonic() < end:
            status = self.data("GET", self.job + rid)
            if status["state"] not in {"queued", "running"}:
                return status
            time.sleep(0.2)
        pytest.fail("Timed out")
