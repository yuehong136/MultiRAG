"""Authenticated Studio HTTP, reviewed immutable Skill Assets, queue, SQL and S3.

By default the provider boundary is controlled. Set STUDIO_EVAL_SOCKET and STUDIO_EVAL_IMAGE
to exercise a dedicated, explicitly approved Studio worker with both original packages.
"""

import asyncio
import hashlib
import os
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import select

from agent.sandbox.studio.journal import Journal, Receipt
from agent.sandbox.studio.protocol import ENTRY, Artifact, Launch, Permit, Profile, Provider, ProviderError, package_digest
from api.db.db_models import StudioAsset
from api.db.services import studio_render
from api.media.studio_codec import ffmpeg
from api.skills.render_client import Client
from common.app_config import get_app_config
from tests.integration.test_skill_imports import Studio, pinned
from tests.support.creative_studio import Workbench, key
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import skill_complete
from tests.support.skills_http import skill_http as skill_http
from tests.support.studio_render import env

pytestmark = pytest.mark.integration
Json = dict[str, Any]
SAMPLE: dict[Profile, str] = {"python": "lan-registration", "remotion": "lan-orrery"}


def source(profile: Profile) -> dict[str, str]:
    root = Path(__file__).resolve().parents[2] / "agent/sandbox/studio/examples" / SAMPLE[profile]
    return {path: (root / path).read_text() for path in ("SKILL.md", ENTRY[profile])}


class Controlled(Client):
    """Simulate outputs for API tests. The isolated acceptance path bypasses this entirely."""

    def __init__(self, root: Path) -> None:
        self.log = Journal(root)
        self.info = Provider(environment=env(self.log), allowed=[Permit(profile=p, digest=package_digest(p, source(p))) for p in SAMPLE])
        super().__init__("/unused", self.info.environment.image)
        buf = BytesIO()
        Image.new("RGB", (1280, 720), "white").save(buf, format="PNG")
        self.png = buf.getvalue()
        self.dispatched = 0

    async def profile(self) -> Provider:
        return self.info

    async def start(self, launch: Launch) -> Receipt:
        job, fresh = self.log.claim(launch.approval, self.info.environment)
        if fresh:
            self.dispatched += 1
            for step in ("run.started", "artifact.checking"):
                job = job.next(step)
                self.log.save(job)
            data = self.png
            if launch.approval.case.profile == "remotion":
                data = await asyncio.to_thread(
                    ffmpeg, ["-f", "lavfi", "-i", "testsrc2=size=960x540:rate=24:duration=3", "-an", "-c:v", "libx264", "-threads", "2", "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1"]
                )
            job = job.next("run.completed", artifact=Artifact.of(data))
            self.log.save(job, data)
        return job

    async def read(self, scope: str, rid: str, *, cancel: bool = False) -> Receipt:
        return self.log.get(scope, rid)

    async def recent(self, scope: str) -> list[Receipt]:
        return self.log.recent(scope)

    async def content(self, job: Receipt) -> bytes:
        return self.log.content(job)


class Bench(Workbench):
    def __init__(self, setup: Json, patch: pytest.MonkeyPatch, root: Path):
        super().__init__(setup, patch)
        self.space = Studio(setup, patch)
        self.space.enable()
        self.patch = patch
        self.flags = self.space.flags
        owners = frozenset([self.space.tenant, setup["ids"]["other"]])
        for flag in ("production", "skills"):
            patch.setattr(get_app_config().creative_studio, flag, owners)
        self.controlled: Controlled | None = None
        if os.environ.get("STUDIO_EVAL_SOCKET"):
            address = os.environ["STUDIO_EVAL_SOCKET"]
            image = os.environ["STUDIO_EVAL_IMAGE"]
        else:
            self.controlled = Controlled(root)
            address = "/unused"
            image = self.controlled.info.environment.image
            patch.setattr(studio_render, "Client", lambda *_: self.controlled)
        patch.setattr(self.flags, "render_socket", address)
        patch.setattr(self.flags, "render_image", image)
        patch.setattr(self.flags, "render", owners)
        self.path = self.start()
        self.data("POST", self.path + "/samples/lan", 201, json={"language": "zh"}, headers={"Idempotency-Key": key()})
        snap = self.data("GET", self.path)
        pieces = {i["origin"]["piece"]: i for i in snap["assets"]}
        self.layers = [{**m, "id": key(), "kind": "image", "asset_id": pieces[m["id"]]["id"]} for m in pieces["signal"]["origin"]["pose"]]
        revision = snap["revision"]
        revision["document"]["board"]["layers"] = self.layers
        self.rev = self.save(self.path, revision, "Raise")
        self.base = self.path + "/branches/" + self.rev["branch_id"] + "/skill-renders"
        self.headers = {"If-Match": '"' + self.rev["id"] + '"', "Idempotency-Key": key()}

    def install(self, profile: Profile, active: bool = True) -> Json:
        inputs = source(profile)
        spec = {"kind": "directory", "paths": list(inputs)}
        files = [s.encode() for s in inputs.values()]
        pending = self.space.request("/imports/preview", spec, files)
        assert pending["review"]["inspection"]["decision"] == "review"
        op = self.space.request("/imports/install", pinned(spec, pending), files, key=key(), status=202)
        result = skill_complete(self.env, op)["result"]
        if active:
            self.space.activate(result, key())
        return result

    def plan(self, profile: Profile) -> tuple[Json, Json]:
        selection = next(s for s in self.data("GET", self.base)["choices"] if s["profile"] == profile)
        choice = {"pin": selection["pin"], "palette": "brass", "layer_id": self.layers[3 if profile == "python" else 7]["id"]}
        plan = self.data("POST", self.base + "/preview", json=choice, headers=self.headers)
        auth = {**choice, "proof": plan["proof"], "expires": plan["expires"], "approve": True}
        return plan, auth

    def finish(self, plan: Json, auth: Json) -> Json:
        first = self.data("POST", self.base, 202, json=auth, headers=self.headers)
        second = self.data("POST", self.base, 202, json=auth, headers=self.headers)
        assert first["id"] == second["id"] == plan["id"]
        address = self.base + "/" + first["id"]
        until = time.monotonic() + 175
        while time.monotonic() < until:
            job = self.data("GET", address)
            if job["status"] not in ("running", "queued"):
                break
            time.sleep(0.25)
        assert job["status"] == "completed", job["failure"]
        assert [e["type"] for e in job["events"]] == ["run.accepted", "run.queued", "run.started", "artifact.checking", "run.completed"]
        assert self.data("GET", self.base)["jobs"][0] == job
        assert self.data("POST", address + "/cancel", json={}) == job
        return job


def test_exact_version_availability_does_not_dispatch(skill_http: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    b = Bench(skill_http, monkeypatch, tmp_path)
    sample = b.install("python")
    (selected,) = b.data("GET", b.base)["choices"]
    pin = selected["pin"]
    path = "/creative/skill-renders/availability"
    unavailable = {"state": "unavailable"}
    assert b.data("POST", path, json=pin) == {"state": "available", "tool": selected}
    for field in ("version", "space_id", "skill_id", "version_id", "digest"):
        assert b.data("POST", path, json={**pin, field: "0" * len(pin[field])}) == unavailable
    assert b.data("POST", path, json={**pin, "provider": "core"}) == unavailable
    assert b.data("POST", path, actor="other", json=pin) in (unavailable, {"state": "off"})
    b.request("POST", path, 422, json={**pin, "approve": True})
    assert b.data("GET", b.base)["jobs"] == []
    if b.controlled:

        async def offline() -> Provider:
            raise ProviderError(503)

        assert b.controlled.dispatched == 0
        monkeypatch.setattr(b.controlled, "profile", offline)
        assert b.data("POST", path, json=pin) == {"state": "offline"}
    b.space.activate(sample, key(), False)
    assert b.data("POST", path, json=pin) == unavailable
    monkeypatch.setattr(b.flags, "render", frozenset())
    assert b.data("POST", path, json=pin) == {"state": "off"}


def test_render_status_storage_and_revocation(skill_http: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    b = Bench(skill_http, monkeypatch, tmp_path)
    assert b.data("GET", "/creative/capabilities")["skill_render"]
    sample = b.install("python", active=False)
    assert b.data("GET", b.base)["choices"] == []
    b.space.activate(sample, key())
    plan, auth = b.plan("python")
    assert plan["dispatches"] == 0 and len(plan["input"]["layers"]) == 8 and plan["input"]["focus"] == 3
    assert plan["input"]["layers"][3]["pivot"] == b.layers[3]["pivot"]
    assert set(plan["input"]["layers"][0]) == {"x", "y", "width", "height", "pivot"}
    assert b.data("GET", b.base)["jobs"] == []
    b.request("GET", b.base, 404, actor="other")
    for change in ({"palette": "jade"}, {"approve": False}, {"layer_id": b.layers[0]["id"]}, {"expires": 1}):
        b.request("POST", b.base, 409, headers=b.headers, json={**auth, **change})
    b.request("POST", b.base, 422, headers=b.headers, json={**auth, "files": {"a": "b"}})
    b.request("POST", b.base, 409, headers={**b.headers, "Idempotency-Key": key()}, json=auth)
    b.request("POST", b.base, 428, headers={"Idempotency-Key": key()}, json=auth)
    assert b.data("GET", b.base)["jobs"] == []
    job = b.finish(plan, auth)
    if b.controlled:
        assert b.controlled.dispatched == 1
    url = b.base + "/" + job["id"]
    result = b.request("GET", url + "/content")
    assert result.headers["Content-Type"] == "image/png" and result.content[:8] == b"\x89PNG\r\n\x1a\n"
    sha = hashlib.sha256(result.content).hexdigest()
    assert job["artifact"] == {"sha256": sha, "size": len(result.content)}
    if not b.controlled:
        assert job["artifact"]["size"] > 25000
    b.request("GET", url + "/content", 404, actor="other")
    b.request("POST", url + "/keep", 409, headers=b.headers, json={"title": "Bad", "sha256": "0" * 64})
    keep = {"title": "Registration", "sha256": sha}
    asset = b.data("POST", url + "/keep", 201, json=keep, headers=b.headers)
    assert b.data("POST", url + "/keep", 201, json=keep, headers=b.headers) == asset
    assert asset["origin"] == {"kind": "render", "revision_id": b.rev["id"], "source_id": job["id"]}
    assert asset["digest"] == sha
    assert b.data("GET", url)["asset_id"] == asset["id"]
    assert b.request("GET", b.path + "/assets/" + asset["id"] + "/content/original").content == result.content
    assert b.data("GET", b.path)["revision"] == b.rev
    with b.env["engine"].connect() as db:
        row = db.execute(select(StudioAsset.origin).where(StudioAsset.id == asset["id"])).scalar_one()["render_receipt"]
        assert row["job"]["case"] == job["case"] and row["environment"]["tools"]["lock"]
    b.space.activate(sample, key(), False)
    assert b.data("GET", b.base)["jobs"] == []
    b.request("GET", url + "/content", 409)
    b.request("GET", url, 409)
    b.request("POST", url + "/keep", 409, json=keep, headers=b.headers)
    b.request("POST", b.base, 409, json=auth, headers=b.headers)
    assert b.request("GET", b.path + "/assets/" + asset["id"] + "/content/original").content == result.content


def test_actor_gate_explicit_profile_and_changed_board(skill_http: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    b = Bench(skill_http, monkeypatch, tmp_path)
    b.install("remotion")
    plan, auth = b.plan("remotion")
    assert len(plan["input"]["layers"]) == 1 and plan["input"]["focus"] == 0
    assert plan["input"]["layers"][0]["pivot"] == b.layers[7]["pivot"]
    assert plan["output"] == {"frames": 72, "width": 960, "height": 540, "fps": 24, "mime": "video/mp4"}
    assert "registry" not in plan["environment"] and "files" not in plan
    assert auth["layer_id"] not in str(plan["input"])
    other = b.start()
    other_branch = b.data("GET", other)["revision"]["branch_id"]
    b.request("GET", b.base.replace(b.rev["branch_id"], other_branch), 404)
    b.request("POST", b.base + "/preview", 409, headers=b.headers, json={"pin": auth["pin"], "layer_id": key(), "palette": "jade"})
    b.rev["document"]["board"]["layers"][7]["visible"] = False
    newer = b.save(b.path, b.rev, "Hide instrument")
    assert b.request("POST", b.base, 412, headers=b.headers, json=auth).json()["detail"] == "revision_changed"
    b.request("POST", b.base, 409, headers={**b.headers, "If-Match": '"' + newer["id"] + '"'}, json=auth)
    assert b.data("GET", b.base)["jobs"] == []
    monkeypatch.setattr(b.flags, "render", frozenset())
    assert b.data("GET", "/creative/capabilities")["skill_render"] is False
    b.request("GET", b.base, 403)
    b.request("POST", b.base, 403, headers=b.headers, json=auth)


def test_motion_through_skill_and_studio_storage(skill_http: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    b = Bench(skill_http, monkeypatch, tmp_path)
    b.install("remotion")
    plan, auth = b.plan("remotion")
    job = b.finish(plan, auth)
    address = b.base + "/" + job["id"]
    content = b.request("GET", address + "/content")
    assert content.headers["Content-Type"] == "video/mp4" and content.content[4:8] == b"ftyp"
    sha = hashlib.sha256(content.content).hexdigest()
    assert sha == job["artifact"]["sha256"]
    if b.controlled:
        assert b.controlled.dispatched == 1
    else:
        assert plan["environment"]["image"] == os.environ["STUDIO_EVAL_IMAGE"] and job["artifact"]["size"] > 100000
    keep = {"title": "Armillary", "sha256": sha}
    item = b.data("POST", address + "/keep", 201, json=keep, headers=b.headers)
    assert item["kind"] == "video" and item["properties"]["frames"] == 72 and not item["properties"]["sound"]
    assert item["digest"] == sha and item["size"] == len(content.content)
    assert b.request("GET", b.path + "/assets/" + item["id"] + "/content/original").content == content.content
    assert b.data("GET", b.path)["revision"] == b.rev
    b.rev["document"]["board"]["layers"][7]["x"] = 25
    b.save(b.path, b.rev, "Reposition")
    assert b.request("POST", address + "/keep", 412, json=keep, headers=b.headers).json()["detail"] == "revision_changed"
    assert b.request("GET", address + "/content").content == content.content
