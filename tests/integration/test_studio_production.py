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
    check = progress["steps"]["animate_scene"]["receipt"]["prop_check"]
    assert check["frames"] == 15 and 0 in check["hits"] and 14 not in check["hits"]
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


@pytest.mark.skipif(not os.getenv("STUDIO_BLENDER_ROOT"), reason="Requires isolated Blender and the weighted exercise asset")
def test_measured_sole_height_and_slide_without_a_prop(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    scene = Scene(skill_http, monkeypatch)
    body = scene.mount()
    take = body["source"]
    take["prop"] = "off"
    take["look"]["height"] = 108
    take["contacts"] = {
        "version": "contacts/1",
        "floor": {
            "clearance": 60,
            "L": [{"start": 0, "end": 4, "x": 170, "z": -143, "yaw": 0}, {"start": 9, "end": 15, "x": 160, "z": 48, "yaw": 23}],
            "R": [{"start": 0, "end": 15, "x": -164, "z": 34, "yaw": -10}],
        },
    }
    launch = scene.data("POST", scene.route + "s", 202, json=body, headers={"Idempotency-Key": key()})
    result = scene.finish(launch["id"])
    assert result["state"] == "complete", result
    evidence = result["bake"]["steps"]["animate_scene"]["receipt"]["prop_check"]
    assert evidence["frames"] == 15 and evidence["hits"] == [] and not evidence["prop_visible"]
    for k, count in (("L", 10), ("R", 15)):
        row = evidence["soles"][k]
        assert row["points"] > 2 and row["samples"] == count == evidence["anchors"][k]["samples"]
        assert abs(row["height_mm"]) < 0.01 and row["slide_mm"] < 0.01
        assert max(row["height_frame"], row["slide_frame"]) < 15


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
    take["tracks"]["orbX"] = [{"frame": 0, "value": 25, "ease": "smooth"}, {"frame": 14, "value": 36, "ease": "smooth"}]
    take["tracks"]["orbZ"] = [{"frame": 0, "value": 8, "ease": "smooth"}, {"frame": 14, "value": -9, "ease": "smooth"}]
    body = {"pin": catalog["choices"][0]["pin"], "source": take, "revision_id": s.rev["id"], "clip_id": s.clip, "asset": ASSET, "quality": "review", "approve": True}
    launch = s.data("POST", s.route + "s", 202, json=body, headers={"Idempotency-Key": key()})
    result = s.finish(launch["id"])
    assert result["state"] == "complete", result
    assert result["bake"]["mcp"]["skill"] == SECOND and result["bake"]["mcp"]["version"] == "1.1.0"
    assert result["bake"]["steps"]["export_scene"]["lab"]["armature"] == "Nova_Rig"
    receipt = result["bake"]["steps"]["animate_scene"]["receipt"]
    probes = receipt["probes"]
    assert receipt["prop_check"] == {"frames": 15, "hits": []}
    assert [b - a for a, b in zip(probes[0]["star"], probes[-1]["star"], strict=True)] == pytest.approx([0.11, 0, -0.17], abs=1e-6)
    assert probes[0]["wrist"] == pytest.approx(probes[-1]["wrist"]) and abs(probes[0]["wrist"][1] - probes[1]["wrist"][1]) > 0.05


@pytest.mark.skipif(not os.getenv("STUDIO_BLENDER_ROOT"), reason="Requires the private MCP subprocess")
def test_dolly_approval_uses_verified_fitted_path(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.sandbox.production.engine.curves import sample as interpolate

    s = Scene(skill_http, monkeypatch)
    bake = s.mount()
    model = registered(s, monkeypatch)
    calls = []

    async def choose(config: Json, context: Json, rules: str, functions: list[Json]) -> tuple[str, str, Json]:
        assert context["framing_guide"]["bands"] == [[0, 5, 198], [6, 11, 260], [12, 14, 230]]
        assert "minimum_cm" not in str(context)
        assert all(fn["parameters"]["properties"]["cues"]["items"]["properties"]["control"]["enum"] == ["distance"] for fn in functions)
        calls.append(config["id"])
        cues = [{"control": "distance", "frame": 0, "value": 195, "ease": "smooth"}, {"control": "distance", "frame": 14, "value": 140, "ease": "smooth"}]
        return "stage_performance", json.dumps({"skill": FIRST, "note": "Dolly", "cues": cues}), {"tokens": 100, "input": 40, "output": 60}

    monkeypatch.setattr(studio_planner, "choose", choose)
    samples = [198] * 6 + [260] * 6 + [230] * 3
    dolly = {"format": "wide", "minimum_cm": samples}
    plan = {
        "model_id": model,
        "revision_id": s.rev["id"],
        "clip_id": s.clip,
        "goal": "Private aim",
        "confirm_one_call": True,
        "language": "en",
        "blender": bake["pin"],
        "asset": ASSET,
        "motion": {"scope": "camera", "source": sample(), "dolly": dolly, "channels": ["distance"]},
    }
    url = s.path + "/plans"
    headers = {"Idempotency-Key": key()}
    wrong = {**plan, "motion": {**plan["motion"], "dolly": {**dolly, "format": "tall"}}}
    s.request("POST", url, 422, json=wrong, headers=headers)
    assert not calls
    draft = s.data("POST", url, 202, json=plan, headers=headers)
    result = s.finish(draft["id"])
    assert result["state"] == "complete", result
    patch = result["motion"]["patch"]
    assert patch["fit"]["under"] == 15 and patch["fit"]["peak_cm"] == 260
    assert list(patch["tracks"]) == ["distance"]
    assert all(interpolate(patch["tracks"]["distance"], i) >= v - 1e-7 for i, v in enumerate(samples))
    assert "dolly" not in result["motion"]
    assert result["directive"]["calls"][-1] == "stage_performance"
    take = sample()
    take["tracks"].update(patch["tracks"])
    assert result["directive"]["approval"] == policy.digest(take)
    assert s.data("POST", url, 202, json=plan, headers=headers) == result and len(calls) == 1
    with Session(skill_http["engine"]) as db:
        row = db.get_one(StudioJob, draft["id"])
        assert "minimum_cm" not in str((row.payload, row.result))
    samples[2] += 1
    s.request("POST", url, 409, json=plan, headers=headers)
    assert len(calls) == 1


@pytest.mark.skipif(not os.getenv("STUDIO_TEST_INTERCHANGE"), reason="Requires installed Blender and USD environments")
def test_adopted_scene_package(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    import opentimelineio as otio

    from api.db.services import studio_scene_packages

    s = Scene(skill_http, monkeypatch)
    bake = s.mount()
    assert s.data("GET", s.route)["interchange"] is True
    bake["source"]["look"].update(armor=False, scarf=False)
    bake["source"].update(prop="off")
    bake["source"]["tracks"]["lens"] = [{"frame": 0, "value": 48, "ease": "linear"}, {"frame": 14, "value": 54, "ease": "linear"}]
    draft = s.data("POST", s.route + "s", 202, json=bake, headers={"Idempotency-Key": key()})
    done = s.finish(draft["id"])
    assert done["state"] == "complete", done
    assert done["bake"]["steps"]["animate_scene"]["receipt"]["prop_check"] == {"frames": 0, "hits": []}
    saved = s.data("POST", s.job + done["id"] + "/keep", 201, json={"title": "Hidden layers", "sha256": done["bake"]["movie_sha256"]})
    doc = s.rev["document"]
    take = key()
    doc["shots"][0]["takes"] = [{"id": take, "asset_id": saved["id"]}]
    doc["clips"][0]["take_id"] = take
    old = s.save(s.path, s.rev, "Stale performance")
    url = s.path + "/exports"
    options: Json = {"jobs": [done["id"]], "title": {"name": "Lan", "caption": "Compass"}}
    body = {"kind": "package", "scenes": options, "revision_id": old["id"]}
    headers = {"Idempotency-Key": key()}
    s.request("POST", url, 409, json=body, headers=headers)
    old["document"]["clips"][0].update(performance=bake["source"], in_frame=3, frames=10)
    rev = s.save(s.path, old, "Trim")
    s.request("POST", url, 412, json=body, headers=headers)
    body["revision_id"] = rev["id"]
    path = s.path + f"/revisions/{rev['id']}/title-preview"
    s.request("POST", path, 404, actor="other", json=options["title"])
    s.request("POST", path, 403, actor="api", json=options["title"])
    s.request("POST", path, 422, json={**options["title"], "path": "/not-an-input"})
    preview = s.request("POST", path, json=options["title"])
    assert preview.headers["content-type"] == "image/png" and "no-store" in preview.headers["cache-control"]
    assert preview.content.startswith(b"\x89PNG") and int(preview.headers["content-length"]) == len(preview.content)
    s.request("POST", url, 404, actor="other", json=body, headers=headers)
    s.request("POST", url, 403, actor="api", json=body, headers=headers)
    s.request("POST", url, 404, json={**body, "scenes": {"jobs": [key()]}}, headers=headers)
    caught: list[str] = []
    original = studio_scene_packages.checkpoint

    async def pause(row: StudioJob, step: str, done: int) -> None:
        await original(row, step, done)
        if step == "compose" and not caught:
            caught.append(step)
            raise StudioError("job_interrupted", 409)

    monkeypatch.setattr(studio_scene_packages, "checkpoint", pause)
    receipt = s.data("POST", url, 202, json=body, headers=headers)
    jid = receipt["id"]
    assert "scene_title" not in receipt
    assert receipt["scenes"]["total"] == 1 and receipt["scenes"]["frames"] == 10 and receipt["scenes"]["titled"]
    report = s.finish(jid)
    assert report["state"] == "interrupted" and caught and "scene_checks" not in report, report
    endpoint = s.job + jid
    s.request("GET", endpoint + "/content", 404)
    s.request("GET", endpoint + "/movie", 404)
    s.data("POST", endpoint + "/resume", 202)
    s.data("POST", endpoint + "/resume", 202)
    result = s.finish(jid)
    assert result["state"] == "complete", result
    assert result["scene_title"] == options["title"]
    s.request("GET", endpoint, 404, actor="other")
    s.request("GET", endpoint, 403, actor="api")
    assert s.data("POST", url, 202, json=body, headers=headers)["id"] == jid
    s.request("POST", url, 409, json={**body, "scenes": {"jobs": [done["id"]]}}, headers=headers)
    s.request("GET", endpoint + "/movie", 404, actor="other")
    blob = s.request("GET", endpoint + "/content").content
    film = s.request("GET", endpoint + "/movie").content
    assert s.request("GET", endpoint + "/movie", 206, headers={"Range": "bytes=4-8"}).content == film[4:9]
    assert hashlib.sha256(film).hexdigest() == result["scenes"]["movie_sha256"]
    s.request("POST", endpoint + "/keep", 404, json={"title": "Combined", "sha256": result["scenes"]["movie_sha256"]})
    assert hashlib.sha256(blob).hexdigest() == result["sha256"]
    with ZipFile(BytesIO(blob)) as archive:
        stamps = json.loads(archive.read("Checksums.json"))
        assert set(stamps) == set(archive.namelist()) - {"Checksums.json"}
        for name, stamp in stamps.items():
            content = archive.read(name)
            assert hashlib.sha256(content).hexdigest() == stamp
            assert os.environ["STUDIO_BLENDER_ROOT"].encode() not in content and b"studio-assembly-" not in content
        assert archive.read("Film.mp4") == film
        assert archive.read("Title.png") == preview.content
        audit = json.loads(archive.read("S01/Validation.json"))
        optics = audit["projection"]
        assert optics["file"] == "Scene.glb" and "S01/Playback.glb" not in stamps
        assert optics["lens_keys"] == 15 and len(optics["yfov_rad"]) == 15 and optics["yfov_error"] < 2e-6
        assert json.loads(archive.read("Cut.json"))["shots"][0]["playback"] == "Scene.glb"
        assert audit["frames"] == 15 and audit["bones"] == 56 and not audit["prop_visible"]
        skin = audit["binding"]
        assert skin["tool"] == "blender_rigging__inspect_armature" and skin["transport"] == "adapter-in-process"
        assert skin["batches"] == 2 and skin["assignments"] >= skin["vertices"] == skin["scanned"] == 69240
        (check,) = result["scene_checks"]
        assert check["clip"] == s.clip and check["parts"] == skin["parts"] == 21
        assert check["picture"] == "conform" and "yuv420p_framehash_sha256" not in json.loads(archive.read("Cut.json"))["shots"][0]
        assert check["source_frames"] == 15 and check["max_influences"] == 4 and check["weight_error"] < 1e-4
        assert audit["wardrobe"]["first"] == {"selection": "Armored", "visible": 19}
        assert audit["wardrobe"]["restored"] == {"selection": "Original", "visible": 14}
        assert json.loads(archive.read("Readback.json"))["cuts"][0]["in"] == 3
        timeline = otio.adapters.read_from_string(archive.read("Edit.otio").decode(), adapter_name="otio_json")
        assert timeline.duration().value == 10
        assert [clip.media_reference.target_url for clip in timeline.find_clips()] == ["S01/Scene.mp4", "Title.mov"]
    items = s.data("GET", s.job.rstrip("/"))["items"]
    assert len(items) == 2 and all("scene_title" not in row and "scene_checks" not in row for row in items)


@pytest.mark.skipif(not os.getenv("STUDIO_BLENDER_ROOT"), reason="Needs an isolated installed Studio engine")
def test_scoped_grasp_mcp_plan(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.sandbox.production.anchors import ARM
    from agent.sandbox.production.edits import compose

    s = Scene(skill_http, monkeypatch)
    skill = "grounded-acting"
    install(s.env, s.space, skill)
    pin = next(c["pin"] for c in s.data("GET", s.route)["choices"] if c["name"] == skill)
    origin = {**sample(), "frames": 120, "pins": ["lens"]}
    s.rev = s.data("GET", s.path)["revision"]
    s.rev["document"]["clips"][0].update(frames=120, performance=origin)
    rev = s.save(s.path, s.rev)
    model = registered(s, monkeypatch)
    calls = []

    async def choose(config: Json, context: Json, rules: str, functions: list[Json]) -> tuple[str, str, Json]:
        assert list(context["skills"]) == [skill] and len(functions) == 1
        name = functions[0]["name"]
        args: Json = {"skill": skill, "note": "Lift the instrument"}
        schema = functions[0]["parameters"]["properties"]
        if name == "compose_movement":
            assert ["collect"] == schema["score"]["properties"]["action"]["enum"]
            assert context["pinned_action"] == {"action": "collect", "touch": 32}
            args["score"] = {"action": "collect", "travel_cm": 70, "beat": 62, "strength": 100, "lead": "L", "facing": 5, "accents": [{"control": "nod", "frame": 82, "value": 1}]}
        else:
            assert name == "retime_grasp" and 6 in schema["delay"]["enum"]
            assert context["grasp"]["touch"] == 32
            args["delay"] = 6
        calls.append(name)
        return name, json.dumps(args), {"tokens": 90, "input": 50, "output": 40}

    monkeypatch.setattr(studio_planner, "choose", choose)
    body: Json = {"revision_id": rev["id"], "clip_id": s.clip, "model_id": model, "language": "en", "goal": "Lift, then wait", "confirm_one_call": True, "asset": ASSET, "blender": pin}
    src = origin
    for intent in ("sequence", "retime"):
        motion: Json = {"scope": "action", "source": src, "intent": intent}
        if intent == "sequence":
            motion["cue"] = {"action": "collect", "touch": 32}
        if intent == "retime":
            motion.update(window={"start": 24, "end": 48}, channels=[k + "L" for k in ARM])
        body["motion"] = motion
        headers = {"Idempotency-Key": key()}
        first = s.data("POST", s.path + "/plans", 202, json=body, headers=headers)
        result = s.finish(first["id"])
        assert result["state"] == "complete", result.get("error")
        assert result == s.data("POST", s.path + "/plans", 202, json=body, headers=headers)
        assert result["directive"]["calls"][-1] == calls[-1]
        p = result["motion"]["patch"]
        src = compose(src, p["tracks"], p.get("window"), p["contacts"])
        assert policy.digest(src) == result["directive"]["approval"]
    assert calls == ["compose_movement", "retime_grasp"]
    assert src["contacts"]["grasp"]["touch"] == 38
    assert src["tracks"]["distance"] == origin["tracks"]["distance"]
    assert s.data("GET", s.path)["revision"]["document"]["clips"][0]["performance"] == origin


@pytest.mark.skipif(not os.getenv("STUDIO_KIMODO_ROOT"), reason="Needs the local verified SOMA worker and Blender installation")
def test_local_gait_resume_and_no_second_gpt_dispatch(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.sandbox.production import broker
    from agent.sandbox.production.edits import compose

    s = Scene(skill_http, monkeypatch)
    skill = "grounded-acting"
    install(s.env, s.space, skill)
    options = s.data("GET", s.route)
    assert options["locomotion"]
    pin = next(c["pin"] for c in options["choices"] if c["name"] == skill)
    origin = {**sample(), "frames": 120, "pins": ["lens", "wristR"]}
    rev = s.data("GET", s.path)["revision"]
    rev["document"]["clips"][0].update(frames=120, performance=origin)
    rev = s.save(s.path, rev)
    model = registered(s, monkeypatch)
    chosen = []
    called = []

    async def choose(config: Json, context: Json, rules: str, functions: list[Json]) -> tuple[str, str, Json]:
        assert set(context["available_actions"]) == {"walk", "approach", "cross"}
        assert len(functions) == 1 and functions[0]["name"] == "generate_locomotion"
        chosen.append(True)
        args = {
            "skill": skill,
            "note": "Stop beside the plinth",
            "score": {"action": "approach", "travel_cm": 81, "lead": "L", "strength": 96, "beat": 33, "facing": 4, "accents": [{"control": "nod", "frame": 83, "value": 8}]},
        }
        return "generate_locomotion", json.dumps(args), {"tokens": 60, "input": 41, "output": 19}

    call = broker.Session.call

    async def interrupted(self: broker.Session, name: str, *args: Any, **kwargs: Any) -> Json:
        if name == "generate_locomotion":
            called.append(name)
            if len(called) == 1:
                raise broker.Unavailable
        return await call(self, name, *args, **kwargs)

    monkeypatch.setattr(studio_planner, "choose", choose)
    monkeypatch.setattr(broker.Session, "call", interrupted)
    body = {
        "revision_id": rev["id"],
        "clip_id": s.clip,
        "model_id": model,
        "language": "en",
        "goal": "Move and stop",
        "confirm_one_call": True,
        "asset": ASSET,
        "blender": pin,
        "motion": {"scope": "action", "intent": "locomotion", "source": origin},
    }
    headers = {"Idempotency-Key": key()}
    first = s.data("POST", s.path + "/plans", 202, json=body, headers=headers)
    paused = s.finish(first["id"])
    assert paused["state"] == "interrupted" and paused["tokens"] == 60 and paused["motion_phase"] == "sampling", paused.get("error")
    endpoint = s.job + first["id"] + "/resume"
    s.request("POST", endpoint, 404, actor="other")
    s.data("POST", endpoint, 202)
    done = s.finish(first["id"])
    assert done["state"] == "complete", done.get("error")
    assert done == s.data("POST", s.path + "/plans", 202, json=body, headers=headers)
    assert len(chosen) == 1 and len(called) == 2 and done["tokens"] == 60
    assert "source_joints" not in str(done) and "motion_phase" not in done
    tool = done["directive"]
    assert tool["calls"][-1] == "generate_locomotion" and tool["generator"]["samples"] == 150
    p = done["motion"]["patch"]
    proposed = compose(origin, p["tracks"], None, p["contacts"])
    assert p["contacts"]["floor"] and p["contacts"]["grasp"]["lift"] == 120
    assert policy.digest(proposed) == tool["approval"] and "wristR" not in p["tracks"]
    s.request("POST", endpoint, 409)
