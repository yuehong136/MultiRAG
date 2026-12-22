"""The opt-in local run uses real FastMCP, bpy, FFmpeg, HTTP, SQL and private objects.

Only the planner is controlled. Set STUDIO_BLENDER_ROOT to an installed, isolated test runtime.
"""

import hashlib
import json
import os
import time
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from sqlalchemy.orm import Session

from agent.sandbox.production import policy
from api.db.db_models import StudioJob
from api.db.services import studio_bakes, studio_performance, studio_planner
from api.media.studio_protocol import StudioError
from common.app_config import StudioRig, get_app_config
from tests.support.creative_studio import key, registered
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import skill_complete, skill_request
from tests.support.skills_http import skill_http as skill_http
from tests.support.studio_team import Team

pytestmark = pytest.mark.integration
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


def test_hold_no_project_lock_for_skill_bytes_and_recover_by_attempt(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Scene(skill_http, monkeypatch)
    monkeypatch.setattr(studio_performance, "ready", lambda: True)
    monkeypatch.setattr(policy, "asset_file", lambda _p, _d: Path("/unused"))
    body = s.mount()
    attempts = []

    async def offline(*args: Any, **kwargs: Any) -> None:
        attempts.append(kwargs["lock"])
        raise TimeoutError

    monkeypatch.setattr(studio_performance.resolve, "activate", offline)
    unique = key()
    headers = {"Idempotency-Key": unique}
    url = s.route + "s"
    issued = s.data("POST", url, 202, json=body, headers=headers)
    done = s.finish(issued["id"])
    assert done["state"] == "interrupted" and done["error"] == "performance_skill_busy"
    assert done["attempt"] == hashlib.sha256(f'["studio-attempt/1","{unique}"]'.encode()).hexdigest()
    assert unique not in str(done)
    assert attempts == [False]
    assert s.data("POST", url, 202, json=body, headers=headers)["id"] == issued["id"]
    assert attempts == [False]
    listing = s.data("GET", s.job.rstrip("/"))["items"]
    assert [r["attempt"] for r in listing] == [done["attempt"]]
    s.request("POST", s.job + issued["id"] + "/resume", 202)
    assert s.finish(issued["id"])["state"] == "interrupted"
    assert attempts == [False, False]


def test_performance_permission_and_fingerprint(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Scene(skill_http, monkeypatch)
    flags = get_app_config().creative_studio
    monkeypatch.setattr(studio_performance, "ready", lambda: True)
    monkeypatch.setattr(policy, "asset_file", lambda _p, _d: Path("/unused"))
    s.request("GET", s.route, 404, actor="other")
    s.request("GET", s.route, 403, actor="api")
    assert s.data("GET", s.route)["reason"] == "performance_skill_missing"
    bake = s.mount()
    url = s.route + "s"
    headers = {"Idempotency-Key": key()}
    rejected: list[tuple[Json, int]] = [
        ({"approve": False}, 422),
        ({"path": "/bad"}, 422),
        ({"asset": "a" * 64}, 409),
        ({"source": {**sample(), "rig": "nova/1"}}, 409),
        ({"source": {**sample(), "frames": 16}}, 422),
        ({"plan_id": key()}, 404),
        ({"pin": {**bake["pin"], "digest": "e" * 64}}, 409),
    ]
    for fields, code in rejected:
        s.request("POST", url, code, json={**bake, **fields}, headers=headers)
    s.request("POST", url, 404, json=bake, actor="other", headers=headers)
    s.request("POST", url, 403, json=bake, actor="api", headers=headers)
    other_grants: list[Json] = [{"owner_id": key()}, {"projects": frozenset([key()])}, {"tenant_id": key()}, {"spaces": frozenset([key()])}]
    for change in other_grants:
        flags.blender_rigs = (s.grant.model_copy(update=change),)
        assert not s.data("GET", s.route)["available"]
        s.request("POST", url, 409, json=bake, headers=headers)
    flags.blender_rigs = (s.grant,)
    previous = flags.blender
    flags.blender = frozenset()
    assert not s.data("GET", s.route)["available"]
    s.request("POST", url, 403, json=bake, headers=headers)
    flags.blender = previous
    s.rev["document"]["clips"][0]["locked"] = True
    locked = s.save(s.path, s.rev, "Lock")
    s.request("POST", url, 412, json=bake, headers=headers)
    s.request("POST", url, 409, json={**bake, "revision_id": locked["id"]}, headers=headers)
    assert not s.data("GET", s.job.rstrip("/"))["items"]


@pytest.mark.skipif(not os.getenv("STUDIO_BLENDER_ROOT"), reason="Requires the opt-in local Blender process and pinned Scene.glb")
def test_real_mcp_render_and_resume(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Scene(skill_http, monkeypatch)
    bake = s.mount()
    install(s.env, s.space, SECOND, "1.1.0")
    other = next(c["pin"] for c in s.data("GET", s.route)["choices"] if c["name"] == SECOND)
    model = registered(s, monkeypatch)
    calls = []

    async def choose(config: Json, context: Json, rules: str, functions: list[Json]) -> tuple[str, str, Json]:
        assert "Hidden title" not in str(context) and context["skills"] == {name: (SAMPLES / name / "SKILL.md").read_text() for name in [FIRST, SECOND]}
        assert all(set(fn["parameters"]["properties"]["skill"]["enum"]) == {FIRST, SECOND} for fn in functions)
        assert "rollL" not in context["controls_min_max_rest_meaning"]
        for fn in functions:
            field = fn["parameters"]["properties"]["cues"]
            assert (field["minItems"], field["maxItems"]) == (1, 32)
            cue = field["items"]["properties"]
            assert set(cue["control"]["enum"]) == set(context["controls_min_max_rest_meaning"])
            assert (cue["frame"]["minimum"], cue["frame"]["maximum"]) == (context["first_frame"], context["last_frame"])
        assert {fn["name"] for fn in functions} == {"stage_performance", "draft_motion"}
        calls.append(config["id"])
        cues = [{"control": k, "frame": frame, "value": value, "ease": "smooth"} for k, v in [("turn", 18), ("bendL", 78), ("liftL", 32), ("float", 15)] for frame, value in [(0, 0), (14, v)]]
        return "stage_performance", json.dumps({"skill": FIRST, "note": "Lift", "cues": cues}), {"tokens": 100, "input": 40, "output": 60}

    monkeypatch.setattr(studio_planner, "choose", choose)
    plan = {
        "model_id": model,
        "revision_id": s.rev["id"],
        "clip_id": s.clip,
        "goal": "VeryPrivate",
        "confirm_one_call": True,
        "language": "en",
        "blender": other,
        "alternatives": [bake["pin"]],
        "asset": ASSET,
        "motion": {"scope": "scene", "source": sample()},
    }
    headers = {"Idempotency-Key": key()}
    draft = s.data("POST", s.path + "/plans", 202, json=plan, headers=headers)
    result = s.finish(draft["id"])
    assert result["state"] == "complete", result
    assert result["directive"]["skill"] == FIRST and result["directive"]["considered"] == [SECOND, FIRST]
    assert result["directive"]["calls"][-1] == "stage_performance" and result["tokens"] == 100
    assert s.data("POST", s.path + "/plans", 202, json=plan, headers=headers) == result
    s.request("POST", s.job + draft["id"] + "/resume", 409)
    with Session(skill_http["engine"]) as db:
        row = db.get_one(StudioJob, draft["id"])
        assert "VeryPrivate" not in str((row.result, row.payload)) and "test-only-secret" not in str(row.result)
    url = s.route + "s"
    headers = {"Idempotency-Key": key()}
    bake["plan_id"] = draft["id"]
    s.request("POST", url, 409, json=bake, headers=headers)
    bake["source"]["tracks"].update(result["motion"]["patch"]["tracks"])
    s.request("POST", url, 409, json={**bake, "pin": other}, headers=headers)
    checkpoint = studio_bakes.checkpoint
    paused: list[int] = []

    async def interrupt(job: StudioJob, view: Json) -> None:
        await checkpoint(job, view)
        if not paused and view["stage"] == "render_frames" and view["done"] >= 2:
            paused.append(view["done"])
            raise StudioError("job_interrupted", 409)

    monkeypatch.setattr(studio_bakes, "checkpoint", interrupt)
    first = s.data("POST", url, 202, json=bake, headers=headers)
    jid = first["id"]
    item = s.finish(jid)
    assert item["state"] == "interrupted" and paused, item
    assert s.data("POST", url, 202, json=bake, headers=headers)["id"] == jid
    s.request("POST", url, 409, json={**bake, "quality": "fine"}, headers=headers)
    endpoint = s.job + jid
    s.request("GET", endpoint + "/movie", 404)
    s.request("POST", endpoint + "/resume", 202)
    s.request("POST", endpoint + "/resume", 202)
    final = s.finish(jid)
    assert final["state"] == "complete" and final["source"] == bake["source"], final
    progress = final["bake"]
    assert progress["steps"]["build_character"]["replayed"] and progress["steps"]["animate_scene"]["replayed"]
    assert progress["steps"]["render_frames"]["receipt"]["cached"] >= paused[0]
    for stage in policy.STEPS:
        lab = progress["steps"][stage]["lab"]
        assert lab["server"] == "blender-mcp" and lab["protocol"] == progress["mcp"]["protocol"]
        assert lab["data"]["armatures"] == 1 and "get_object_detail_summary" in lab["calls"]
    assert "render_viewport_to_path" in progress["steps"]["animate_scene"]["lab"]["calls"]
    assert calls == [model] and progress["mcp"]["calls"][-1] == "job_status"
    assert s.data("GET", s.path)["revision"] == s.rev
    assert len(s.data("GET", s.job.rstrip("/"))["items"]) == 2
    s.request("GET", endpoint + "/movie", 404, actor="other")
    s.request("GET", endpoint + "/content", 403, actor="api")
    movie = s.request("GET", endpoint + "/movie").content
    assert hashlib.sha256(movie).hexdigest() == progress["movie_sha256"]
    assert s.request("GET", endpoint + "/movie", 206, headers={"Range": "bytes=2-5"}).content == movie[2:6]
    blob = s.request("GET", endpoint + "/content").content
    assert hashlib.sha256(blob).hexdigest() == final["sha256"]
    with ZipFile(BytesIO(blob)) as pack:
        meta = json.loads(pack.read("performance.json"))
        assert meta["source"] == bake["source"] and meta["mcp"] == progress["mcp"]
        assert pack.read("Scene.mp4") == movie and pack.read("Scene.glb").startswith(b"glTF")
        assert pack.getinfo("Scene.blend").file_size > 65536
        poster = pack.read("Camera.jpg")
        assert hashlib.sha256(poster).hexdigest() == progress["steps"]["animate_scene"]["lab"]["poster"]
        for marker in (b"Blender:File:", b"Blender:Host", os.environ["STUDIO_BLENDER_ROOT"].encode()):
            assert marker not in poster
    keep = {"title": "Lan", "sha256": progress["movie_sha256"]}
    s.request("POST", endpoint + "/keep", 409, json={**keep, "sha256": "e" * 64})
    saved = s.data("POST", endpoint + "/keep", 201, json=keep)
    assert s.data("POST", endpoint + "/keep", 201, json=keep) == saved
    assert saved["kind"] == "video" and saved["properties"]["frames"] == 15
    assert len(s.data("GET", s.path)["assets"]) == 1


@pytest.mark.skipif(not os.getenv("STUDIO_BLENDER_ROOT"), reason="Requires local Blender and the approved sample rig")
def test_alternate_skill_and_profile(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Scene(skill_http, monkeypatch)
    flags = get_app_config().creative_studio
    flags.blender_rigs = (s.grant.model_copy(update={"rig": "nova/2", "prefix": "Nova"}),)
    install(s.env, s.space, SECOND, "1.1.0")
    catalog = s.data("GET", s.route)
    assert [c["name"] for c in catalog["choices"]] == [SECOND]
    url = s.route + "/rigs/"
    res = s.request("GET", url + ASSET)
    assert "no-store" in res.headers["cache-control"] and res.headers["content-type"] == "model/gltf-binary"
    assert hashlib.sha256(res.content).hexdigest() == ASSET
    s.request("GET", url + "a" * 64, 404)
    s.request("GET", url + ASSET, 404, actor="other")
    s.request("GET", url + ASSET, 403, actor="api")
    take = {**sample(), "rig": "nova/2", "pickups": [{"start": 3, "end": 11, "tracks": {"bendL": [{"frame": 7, "value": 89, "ease": "smooth"}]}}]}
    take["tracks"]["distance"].append({"frame": 14, "value": 356, "ease": "smooth"})
    body = {"pin": catalog["choices"][0]["pin"], "source": take, "revision_id": s.rev["id"], "clip_id": s.clip, "asset": ASSET, "quality": "review", "approve": True}
    launch = s.data("POST", s.route + "s", 202, json=body, headers={"Idempotency-Key": key()})
    result = s.finish(launch["id"])
    assert result["state"] == "complete", result
    assert result["bake"]["mcp"]["skill"] == SECOND and result["bake"]["mcp"]["version"] == "1.1.0"
    assert result["bake"]["steps"]["export_scene"]["lab"]["armature"] == "Nova_Rig"
    probes = result["bake"]["steps"]["animate_scene"]["receipt"]["probes"]
    assert probes[0]["wrist"] == pytest.approx(probes[-1]["wrist"]) and abs(probes[0]["wrist"][1] - probes[1]["wrist"][1]) > 0.05
