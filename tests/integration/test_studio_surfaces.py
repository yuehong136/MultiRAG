"""Pictures on a figure, from an upload to the frames, the GLB and the USD package. Set STUDIO_BLENDER_ROOT for the real engine."""

import hashlib
import json
import subprocess
from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from agent.sandbox.interchange import runner
from agent.sandbox.production import policy
from api.db.db_models import StudioAsset, StudioJob
from api.db.services import studio_bakes, studio_performance
from api.media import studio_character as character
from api.media.studio_protocol import StudioError
from common.app_config import get_app_config
from tests.support.creative_studio import key
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import skill_http as skill_http
from tests.support.studio_performance import ASSET, FIRST, Scene, install, sample

pytestmark = pytest.mark.integration
Json = dict[str, Any]
RIG = character.SAMPLE_RIGS[2][1]
VERTICES = 69240


def art(tone: str, size: tuple[int, int] = (900, 400)) -> bytes:
    out = BytesIO()
    image = Image.new("RGBA", size, tone)
    image.paste((0, 0, 0, 0), (0, 0, size[0] // 8, size[1]))
    image.save(out, format="PNG")
    return out.getvalue()


class Tailor(Scene):
    """The same exercise scene with the version of the figure that has flat sheets."""

    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.grant = self.grant.model_copy(update={"rig": "lan/2", "sha256": RIG})
        patch.setattr(get_app_config().creative_studio, "blender_rigs", (self.grant,))
        self.pictures = [self.upload(art(tone)) for tone in ("#175c58", "#b8872f")]

    def upload(self, data: bytes, name: str = "art.png", kind: str = "image/png") -> str:
        return self.data("POST", self.path + "/uploads", 201, files={"file": (name, data, kind)}, headers={"Idempotency-Key": key()})["id"]

    def dressed(self, **look: Any) -> Json:
        source = sample()
        source["rig"] = "lan/2"
        first, second = self.pictures
        source["look"].update(surfaces=[{"part": "SilkBanner", "image": first}, {"part": "ArmorPlate", "image": second, "metallic": 30, "roughness": 55}], **look)
        return source

    def bake(self, source: Json) -> Json:
        self.rev["document"]["clips"][0]["performance"] = source
        self.rev = self.save(self.path, self.rev, "Dressed")
        install(self.env, self.space)
        server = self.data("GET", self.route)
        assert server["cast"] == [{"rig": "lan/2", "asset": RIG, "label": "Lan", "surfaces": ["ArmorPlate", "SilkBanner", "JadePlate"]}]
        pin = next(c["pin"] for c in server["choices"] if c["name"] == FIRST)
        return {"pin": pin, "asset": RIG, "source": source, "revision_id": self.rev["id"], "clip_id": self.clip, "quality": "review", "approve": True}


def test_pictures_are_checked_when_approved_and_again_before_the_render(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Tailor(skill_http, monkeypatch)
    monkeypatch.setattr(studio_performance, "ready", lambda: True)
    monkeypatch.setattr(policy, "asset_file", lambda _root, digest: character.ROOT / ("lan-2.glb" if digest == RIG else "lan-1.glb"))
    source = s.dressed()
    body = s.bake(source)
    saved = s.data("GET", s.path)["revision"]["document"]["clips"][0]["performance"]
    assert saved["look"]["surfaces"] == source["look"]["surfaces"]
    url = s.route + "s"
    headers = {"Idempotency-Key": key()}
    entry = {"part": "SilkBanner", "image": s.pictures[0]}
    rejected: list[tuple[list[Json], int, str | None]] = [
        ([{**entry, "part": "Suit"}], 409, "performance_surface"),
        ([{**entry, "image": key()}], 404, "source_missing"),
        ([{**entry, "image": "https://example.invalid/a.png"}], 422, None),
        ([entry, entry], 422, None),
    ]
    for surfaces, status, code in rejected:
        response = s.request("POST", url, status, json={**body, "source": {**source, "look": {**source["look"], "surfaces": surfaces}}}, headers=headers)
        assert code is None or response.json()["detail"] == code
    s.request("POST", url, 404, actor="other", json=body, headers=headers)
    assert not s.data("GET", s.job.rstrip("/"))["items"]

    started: list[bytes | None] = []

    async def fit(*args: Any) -> bytes | None:
        started.append(None)
        raise StudioError("performance_skill_busy", 409)

    monkeypatch.setattr(studio_bakes.studio_surfaces, "fit", fit)
    issued = s.data("POST", url, 202, json=body, headers=headers)
    assert s.finish(issued["id"])["error"] == "performance_skill_busy" and len(started) == 1
    with Session(skill_http["engine"]) as db:
        frozen = db.get_one(StudioJob, issued["id"]).payload["surfaces"]
        row = db.get_one(StudioAsset, s.pictures[0])
        assert frozen == {k: db.get_one(StudioAsset, k).files["proxy"]["sha256"] for k in s.pictures}
        row.files = {**row.files, "proxy": {**row.files["proxy"], "sha256": "e" * 64}}
        db.commit()
    s.data("POST", s.job + issued["id"] + "/resume", 202)
    assert s.finish(issued["id"])["error"] == "performance_changed" and len(started) == 1

    # The first version of the figure has no sheets. Nothing is silently dropped.
    old = s.grant.model_copy(update={"rig": "lan/1", "sha256": ASSET})
    monkeypatch.setattr(get_app_config().creative_studio, "blender_rigs", (old,))
    assert s.data("GET", s.route)["cast"][0]["surfaces"] == []
    plain = {**body, "asset": ASSET, "source": {**source, "rig": "lan/1"}}
    assert s.request("POST", url, 409, json=plain, headers={"Idempotency-Key": key()}).json()["detail"] == "performance_surface"


@pytest.mark.studio_engine("STUDIO_TEST_INTERCHANGE", reason="Requires installed Blender and USD environments")
def test_real_render_and_package_carry_the_same_pictures(skill_http: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = Tailor(skill_http, monkeypatch)
    # A hidden ribbon keeps its picture in the project file and the USD, not in the GLB of what is shown.
    body = s.bake(s.dressed(scarf=False))
    checkpoint = studio_bakes.checkpoint
    paused: list[int] = []

    async def interrupt(job: StudioJob, view: Json) -> None:
        await checkpoint(job, view)
        if not paused and view["stage"] == "render_frames" and view["done"] >= 2:
            paused.append(view["done"])
            raise StudioError("job_interrupted", 409)

    monkeypatch.setattr(studio_bakes, "checkpoint", interrupt)
    jid = s.data("POST", s.route + "s", 202, json=body, headers={"Idempotency-Key": key()})["id"]
    assert s.finish(jid)["state"] == "interrupted" and paused
    s.data("POST", s.job + jid + "/resume", 202)
    done = s.finish(jid)
    assert done["state"] == "complete", done
    steps = done["bake"]["steps"]
    assert steps["build_character"]["replayed"]
    built = steps["build_character"]["receipt"]
    # Seams on the flat sheet must not split the skin.
    assert built["vertices"] == VERTICES and built["surfaces"].keys() == {"SilkBanner", "ArmorPlate"}
    assert steps["export_scene"]["receipt"]["pictures"] == [built["surfaces"]["ArmorPlate"]]

    movie = done["bake"]["movie_sha256"]
    saved = s.data("POST", s.job + jid + "/keep", 201, json={"title": "Dressed", "sha256": movie})
    take = key()
    s.rev["document"]["shots"][0]["takes"] = [{"id": take, "asset_id": saved["id"]}]
    s.rev["document"]["clips"][0]["take_id"] = take
    rev = s.save(s.path, s.rev, "Picked")
    order = {"kind": "package", "scenes": {"jobs": [jid], "title": None}, "revision_id": rev["id"]}
    pack = s.finish(s.data("POST", s.path + "/exports", 202, json=order, headers={"Idempotency-Key": key()})["id"])
    assert pack["state"] == "complete", pack
    with ZipFile(BytesIO(s.request("GET", s.job + pack["id"] + "/content").content)) as archive:
        names = {f"S01/textures/{part}.png" for part in built["surfaces"]}
        assert {n for n in archive.namelist() if n.endswith(".png")} == names
        stamps = json.loads(archive.read("Checksums.json"))
        audit = json.loads(archive.read("S01/Validation.json"))
        for part, digest in built["surfaces"].items():
            data = archive.read(f"S01/textures/{part}.png")
            assert hashlib.sha256(data).hexdigest() == digest == audit["textures"][f"textures/{part}.png"] == stamps[f"S01/textures/{part}.png"]
            with Image.open(BytesIO(data)) as image:
                # Centred crop to the sheet, clear areas on white.
                assert image.mode == "RGB" and image.width == 900 and image.getpixel((5, 5)) == (255, 255, 255)
        assert built["surfaces"]["ArmorPlate"] in {hashlib.sha256(p).hexdigest() for p in pictures(archive.read("S01/Scene.glb"))}
        reopen(archive, tmp_path, "S01/textures/ArmorPlate.png")


CHECK = """import json, sys
sys.path.insert(0, sys.argv[1])
from scene import check_portable
textures = json.load(open("S01/Validation.json"))["textures"]
check_portable("S01/Scene.usda", {"S01/" + name: digest for name, digest in textures.items()})"""


def reopen(archive: ZipFile, home: Path, picture: str) -> None:
    """The package opens as delivered. A changed, linked or outside picture is refused by the same check the export runs."""
    outside = home / "outside.png"
    outside.write_bytes(archive.read(picture))

    def point(work: Path, target: str) -> None:
        shader = f'def Shader "Extra" {{ uniform token info:id = "UsdUVTexture" asset inputs:file = @{target}@ }}'
        with (work / "S01/Scene.usda").open("a") as layer:
            layer.write("\n" + shader.replace(" asset", "\nasset").replace(" uniform", "\nuniform").replace(" }", "\n}\n"))

    def link(work: Path) -> None:
        (work / picture).unlink()
        (work / picture).symlink_to(outside)

    changes: dict[str, tuple[bool, Callable[[Path], Any]]] = {
        "delivered": (True, lambda work: None),
        "named-twice": (True, lambda work: point(work, "./" + picture.removeprefix("S01/"))),
        "changed": (False, lambda work: (work / picture).write_bytes(outside.read_bytes() + b"0")),
        "missing": (False, lambda work: (work / picture).unlink()),
        "linked": (False, link),
        "absolute": (False, lambda work: point(work, str(outside))),
        "parent": (False, lambda work: point(work, "../../outside.png")),
        "web": (False, lambda work: point(work, "https://example.invalid/a.png")),
    }
    python = studio_performance.root() / "exchange/bin/python"
    for name, (accepted, change) in changes.items():
        work = home / name
        archive.extractall(work)
        change(work)
        code = subprocess.run([python, "-I", "-B", "-c", CHECK, runner.HOME], cwd=work, capture_output=True, text=True, check=False)
        assert (code.returncode == 0) is accepted, (name, code.stderr[-400:])
        assert accepted or "Scene readback mismatch" in code.stderr, (name, code.stderr[-400:])


def pictures(raw: bytes) -> list[bytes]:
    size = int.from_bytes(raw[12:16], "little")
    doc, body = json.loads(raw[20 : 20 + size]), raw[28 + size :]
    views = [doc["bufferViews"][image["bufferView"]] for image in doc["images"]]
    return [body[v.get("byteOffset", 0) :][: v["byteLength"]] for v in views]


def test_both_published_figures_are_served(skill_http: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = Scene(skill_http, monkeypatch)
    for version, (size, digest) in character.SAMPLE_RIGS.items():
        uri = s.path + f"/samples/lan/{version}/model"
        s.request("GET", uri, 404, actor="other")
        data = s.request("GET", uri).content
        assert len(data) == size and hashlib.sha256(data).hexdigest() == digest
    for version, status in (("3", 404), ("x", 422)):
        s.request("GET", s.path + f"/samples/lan/{version}/model", status)
    monkeypatch.setattr(character, "ROOT", tmp_path)
    s.request("GET", s.path + "/samples/lan/2/model", 404)
