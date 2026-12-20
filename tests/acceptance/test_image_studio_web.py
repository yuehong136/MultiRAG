"""Opt-in browser regression against real private HTTP, SQL and object storage.

Build the Web checkout first. Only the vendor transport uses synthetic responses.
"""

import hashlib
import json
import os
import subprocess
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw

from api.media.artwork_pixels import png
from common.app_config import get_app_config
from tests.integration import test_image_artworks as cases
from tests.integration.conftest import _require_services as _require_services
from tests.integration.test_image_artworks import ROOT, Studio, _input, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def _seed(studio: Studio, patch: pytest.MonkeyPatch, edits: bool = False) -> tuple[str, str, bytes]:
    access = get_app_config().image_artwork
    for flag in ("layouts", "background"):
        patch.setattr(access, flag, access.read)
    if edits:
        patch.setattr(access, "edits", access.read)
    rectangle = cases._png

    def bitmap(width: int, height: int, color: str) -> bytes:
        # A foreground with transparent corners over the text region exercises
        # both the native hit canvas and the overlap switch on the same pixels.
        if edits and (width, height) == (768, 512):
            width, height = 1024, 768
        if color == "yellow":
            with Image.new("RGBA", (width, height)) as image:
                ImageDraw.Draw(image).ellipse((14, 9, width - 14, height - 9), fill=(249, 187, 34, 255))
                return png(image)
        return rectangle(width, height, {"blue": "#254542", "green": "#738da0", "red": "#db7b41"}.get(color, color))

    patch.setattr(cases, "_png", bitmap)
    initial = studio.generate(studio.payload())
    artwork = initial["artwork"]["id"]
    source = studio.generate(studio.payload(work=artwork, inputs=[_input(initial)], operation="split"))
    parent = source["artwork"]["version_ids"][0]
    work = ROOT + "/" + artwork
    versions = work + "/versions"
    document = studio.data("GET", versions + "/" + parent)["output"]
    fonts = studio.data("GET", ROOT + "/capabilities")["fonts"]
    assert fonts, "A configured font is required for the image studio acceptance test"
    document["layers"][1].update(mode="text", text={"value": "FORGE", "font_key": fonts[0]["key"], "size_px": 45, "line_height_px": 52, "align": "center", "color": "#f9f4cd"})
    final = studio.data("POST", versions, 201, json={"request_id": key(), "parent_version_id": parent, "operation": "compose", "output": document})["version_id"]
    ready = studio.wait(work, ready=True)
    job = studio.data("POST", versions + "/" + final + "/renders", 202, json={"request_id": key(), "purpose": "export", "format": "png"})
    file_id = studio.wait(work + "/renders/" + job["id"])["file_id"]
    headers = {"If-Match": f'"artwork-{ready["revision"]}"'}
    studio.data("PATCH", work, json={"request_id": key(), "primary_version_id": final, "title": "FORGE"}, headers=headers)
    return work, final, studio.image(file_id)


@pytest.mark.parametrize("scenario", ["delivery", "editing", "batch", "recovery", "templates", "series"])
def test_image_studio_web(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scenario: str) -> None:
    root = Path(os.environ["WEB_COMPLETION_CHECKOUT"]).resolve()
    script = root / "scripts/browser/verify-image-studio.mjs"
    assert script.is_file() and (root / "dist/index.html").is_file()
    directory = Path(os.environ.get("IMAGE_STUDIO_EVIDENCE", str(tmp_path))).resolve() / scenario
    directory.mkdir(parents=True, exist_ok=False, mode=0o700)
    studio = Studio(image_http_api, monkeypatch)
    work, base, exported = _seed(studio, monkeypatch, edits=scenario in ("batch", "recovery"))
    if scenario == "templates":
        access = get_app_config().image_artwork
        monkeypatch.setattr(access, "templates", access.read)
    if scenario == "series":
        access = get_app_config().image_artwork
        for flag in ("templates", "series", "project_assets"):
            monkeypatch.setattr(access, flag, access.read)
    spec = {"base": studio.env["base"], "token": studio.env["tokens"]["owner"], "dir": str(directory), "scenario": scenario}
    subprocess.run(["node", str(script)], cwd=root, input=json.dumps(spec), text=True, timeout=180, check=True)
    result = json.loads((directory / "result.json").read_text())
    after = studio.data("GET", work)
    assert after["primary_version_id"] == base
    assert len(studio.calls) == 2 + result["attempts"]
    if scenario in ("batch", "recovery"):
        assert result["attempts"] == 2
        jobs = studio.data("GET", work + "/edits", params={"base_version_id": base})["items"]
        assert jobs
        drafts = [studio.data("GET", work + "/edits/" + job["id"]) for job in jobs]
        saved = next(d for d in drafts if d["items"])
        by_task = {item["task_id"]: item for item in saved["items"]}
        first, second = [by_task[t["id"]] for t in saved["state"]["tasks"][:2]]
        assert first["version_id"] == base
        if scenario == "batch":
            assert [first["state"], second["state"]] == ["accepted", "accepted"]
            assert after["version_count"] == 5
            children_by_id = {v["id"]: v for v in after["versions"]["items"] if v["number"] > 3}
            for item in (first, second):
                child = children_by_id[item["accepted_version_id"]]
                assert child["kind"] == "flat" and child["operation"] == "edit" and child["parent_version_id"] == item["version_id"]
            source = Image.open(BytesIO(exported)).convert("RGBA")
            clipped = Image.open(BytesIO(studio.image(children_by_id[second["accepted_version_id"]]["file_id"]))).convert("RGBA")
            assert source.size == clipped.size == (1024, 768)
            assert clipped.getpixel((40, 40)) == source.getpixel((40, 40))
            assert clipped.getpixel((730, 490)) != source.getpixel((730, 490))
            assert clipped.getpixel((780, 530)) == source.getpixel((780, 530))
        else:
            assert after["version_count"] == 4
            assert first["state"] == "accepted" and second["state"] == "discarded"
            assert sum(event["status"] == 412 for event in result["events"]) == 1
            assert len(drafts) == 2
    elif scenario == "series":
        assert result["attempts"] == 0 and after["version_count"] == 9
        _verify_series(studio, work, base, directory)
    elif scenario == "templates":
        assert result["attempts"] == 0 and after["version_count"] == 5
        (template,) = studio.data("GET", work + "/templates")["items"]
        assert template["base_version_id"] == base and template["fields"] == ["headline", "date"] and template["protected_count"] == 1
        original = studio.data("GET", work + "/versions/" + base)["output"]["layers"]
        assert original[1]["text"]["value"] == "FORGE"
        children = [item for item in after["versions"]["items"] if item["number"] > 3]
        assert len(children) == 2
        widths = set()
        for item in children:
            published = studio.data("GET", work + "/versions/" + item["id"])
            assert published["operation"] == "compose" and published["parent_version_id"] == base and not published["inputs"]
            layers = published["output"]["layers"]
            assert len(layers) == 4 and {layer["text"]["value"] for layer in layers if "text" in layer} == {"GOLD", "10.01"}
            assert {layer["source_file_id"] for layer in original[1:]} <= {layer["source_file_id"] for layer in layers}
            with Image.open(BytesIO(studio.image(item["file_id"]))) as exported_image:
                assert exported_image.height == 1080
                widths.add(exported_image.width)
        assert widths == {1080, 1920}
    elif scenario == "editing":
        assert result["attempts"] == 0 and after["version_count"] == 3
        assert sum(event["status"] == 412 for event in result["events"]) == 1
        # The two UI paths must already have materialized this exact frame.
        job = studio.data("POST", work + "/versions/" + base + "/renders", 200, json={"request_id": key(), "purpose": "video_frame", "format": "png"})
        assert job["state"] == "ready" and studio.image(job["file_id"]) == exported
    else:
        assert result["attempts"] == 1 and after["version_count"] == 7
        children = sorted((item for item in after["versions"]["items"] if item["number"] > 3), key=lambda item: item["number"])
        assert len(children) == 4 and all(child["parent_version_id"] == base and child["kind"] == "layers" for child in children)
        for archive, pair in (("free.zip", children[:2]), ("applied.zip", children[2:])):
            with ZipFile(BytesIO((directory / archive).read_bytes())) as pack:
                assert pack.namelist() == ["01-1080x1080.png", "02-1080x1920.png"]
                assert pack.testzip() is None
                for name, child in zip(pack.namelist(), pair, strict=True):
                    assert pack.read(name) == studio.image(child["file_id"])


def _verify_series(studio: Studio, work: str, base: str, directory: Path) -> None:
    (summary,) = studio.data("GET", work + "/series")["items"]
    path = work + "/series/" + summary["id"]
    saved = studio.data("GET", path)
    assert saved["base_version_id"] == base
    (run,) = saved["runs"]
    result = studio.data("GET", path + "/runs/" + run["id"])
    assert result["state"] == "complete" and result["provider_calls"] == 0
    assert [item["alias"] for item in result["items"]] == ["North", "South"]
    original = studio.data("GET", work + "/versions/" + base)["output"]["layers"]
    assert original[1]["text"]["value"] == "FORGE"
    files = {}
    for row in result["items"]:
        assert row["selected"] == ["square", "wide", "story"]
        for out in row["outputs"]:
            version = studio.data("GET", work + "/versions/" + out["version_id"])
            assert version["operation"] == "compose" and version["parent_version_id"] == base
            assert not version["inputs"]
            layers = version["output"]["layers"]
            assert {layer["source_file_id"] for layer in original[1:]} <= {layer["source_file_id"] for layer in layers}
            title = "NOVA" if out["id"] == "wide" else "GOLD"
            expected = {title, "10.01"} if row["alias"] == "North" else {"SAGE", "10.02"}
            assert {layer["text"]["value"] for layer in layers if "text" in layer} == expected
            files[out["number"]] = (out["sha256"], row["alias"])
    assert len(files) == 6
    with ZipFile(directory / "series.zip") as package:
        assert package.testzip() is None and len(package.namelist()) == 7
        manifest = json.loads(package.read("manifest.json"))
        assert len(manifest) == 6
        for index, item in enumerate(manifest, 1):
            assert set(item) == {"alias", "format", "width", "height", "version", "sha256", "status"}
            assert files[item["version"]] == (item["sha256"], item["alias"])
            content = package.read(f"{index:02d}-{item['format']}-V{item['version']}.png")
            assert hashlib.sha256(content).hexdigest() == item["sha256"]
            with Image.open(BytesIO(content)) as frame:
                assert frame.size == (item["width"], item["height"])
    assert hashlib.sha256((directory / "single.png").read_bytes()).hexdigest() == manifest[0]["sha256"]
