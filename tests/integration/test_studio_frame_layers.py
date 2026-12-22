"""Round-trip client plates through real storage, versioning and the production board compositor."""

from io import BytesIO
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zipfile import ZIP_STORED, ZipFile

import pytest
from PIL import Image, ImageChops, PngImagePlugin
from psd_tools import PSDImage

from api.media import studio_storage as storage
from api.media.studio_protocol import SIZES
from tests.support.creative_studio import Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]
Upload = tuple[str, tuple[str, bytes, str]]


def plate(piece: str, image: Image.Image) -> Upload:
    dest = BytesIO()
    tag = PngImagePlugin.PngInfo()
    tag.add_text("private", "No metadata in normalized plates")
    image.save(dest, format="PNG", pnginfo=tag)
    return ("file", (piece + ".png", dest.getvalue(), "image/png"))


def test_frame_replay_order_privacy_and_pixel_placement(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    pid = s.start()
    assert s.data("GET", "/creative/capabilities")["frame_layers"] == "stage-frame/1"
    addr = pid + "/stage-frames/uploads"
    headers = {"Idempotency-Key": key()}
    params = {"gate": "wide", "frame": 156, "language": "zh"}
    bg = Image.new("RGBA", SIZES["wide"], "#304854")
    figure = Image.new("RGBA", bg.size)
    figure.paste((12, 150, 92, 220), (32, 117, 619, 720))
    star = Image.new("RGBA", bg.size)
    star.paste((251, 233, 112, 168), (585, 83, 699, 188))
    files = [plate("prop", star), plate("set", bg), plate("figure", figure)]
    s.request("POST", addr, 404, actor="other", files=files, params=params, headers=headers)
    result = s.data("POST", addr, 201, files=files, params=params, headers=headers)
    assert result == s.data("POST", addr, 201, files=files[::-1], params=params, headers=headers)
    s.request("POST", addr, 409, files=files[1:], params=params, headers=headers)
    s.request("POST", addr, 409, files=files, params={**params, "frame": 157}, headers=headers)
    s.request("POST", addr, 409, files=[plate("prop", figure), *files[1:]], params=params, headers=headers)
    items = result["items"]
    assert [a["origin"]["piece"] for a in items] == ["set", "figure", "prop"]
    assert items[-1]["name"] == "道具 · 00:06:12"
    rev = s.data("GET", pid)["revision"]
    assert not rev["document"]["board"]["layers"]
    layers = []
    for a in items:
        assert a["origin"]["kind"] == "upload" and a["origin"]["kit"] == "stage-frame/1"
        rect = dict(a["origin"]["plate"])
        assert rect.pop("format") == "wide" and rect.pop("frame") == 156
        layers.append(dict(rect, id=key(), kind="image", asset_id=a["id"]))
    assert layers[-1]["x"] == 450 and layers[-1]["width"] == 100
    face = pid + "/assets/" + items[-1]["id"] + "/content/original"
    s.request("GET", face, 404, actor="other")
    with Image.open(BytesIO(s.request("GET", face).content)) as cropped:
        assert cropped.mode == "RGBA" and cropped.size == (128, 126)
        assert "private" not in cropped.info
    rev["document"]["board"].update(layers=layers, format="wide")
    rev = s.save(pid, rev, "Frame 156")
    saved = s.data("POST", pid + "/boards", 201, json={"name": "Composite", "revision_id": rev["id"]}, headers={"Idempotency-Key": key()})
    merged = s.request("GET", pid + "/assets/" + saved["id"] + "/content/original")
    with Image.open(BytesIO(merged.content)) as output:
        reference = Image.alpha_composite(Image.alpha_composite(bg, figure), star)
        assert not ImageChops.difference(output.convert("RGB"), reference.convert("RGB")).getbbox()


def test_board_files_are_immutable_private_stacks_with_opt_in_hidden_layers(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    assert s.data("GET", "/creative/capabilities")["board_exports"] == ["psd", "ora"]
    pid = s.start()
    rev = s.data("GET", pid)["revision"]
    s.request("GET", pid + "/revisions/" + rev["id"] + "/board.ora", 422)
    image = Image.new("RGBA", SIZES["wide"])
    image.paste((44, 220, 130, 234), (300, 60, 854, 558))
    item = s.data("POST", pid + "/stage-frames/uploads?gate=wide&frame=515&language=zh", 201, files=[plate("hair", image)], headers={"Idempotency-Key": key()})["items"][0]
    layers = [
        {"kind": "rect", "id": key(), "color": "#c04350", "x": -100, "width": 300, "height": 500},
        {"kind": "image", "id": key(), "asset_id": item["id"], "pivot": {"x": 500, "y": 500, "angle": 25}, "opacity": 60, "locked": True},
        {"kind": "rect", "id": key(), "color": "#e2a099", "visible": False, "width": 50},
        {"kind": "rect", "id": key(), "color": "#123333", "opacity": 0},
    ]
    rev["document"]["board"]["layers"] = layers
    rev = s.save(pid, rev, "Layers")
    suffix = "/revisions/" + rev["id"] + "/board.ora"
    path = pid + suffix
    s.request("GET", path, 404, actor="other")
    s.request("GET", s.start() + suffix, 404)
    s.request("GET", path + "?include_hidden=maybe", 422)
    visible = s.request("GET", path)
    assert visible.headers["content-type"] == "image/openraster"
    assert int(visible.headers["content-length"]) == len(visible.content)
    assert visible.headers["x-content-type-options"] == "nosniff"
    assert "attachment" in visible.headers["content-disposition"]
    assert visible.content == s.request("GET", path + "?include_hidden=no").content
    before = s.data("GET", pid)
    explicit = s.request("GET", path + "?include_hidden=yes")
    psd_path = path.removesuffix(".ora") + ".psd"
    s.request("GET", psd_path, 404, actor="other")
    s.request("GET", psd_path.removesuffix(".psd") + ".exe", 422)
    simple = s.request("GET", psd_path)
    assert simple.headers["content-type"] == "image/vnd.adobe.photoshop"
    assert simple.content[:4] == b"8BPS" and item["id"].encode() not in simple.content
    native = PSDImage.open(BytesIO(simple.content))
    assert native.size == image.size and len(native) == 3
    assert native[2].name == item["name"] and native[2].opacity == 153
    assert native[2].locks is not None and native[2].locks.complete
    assert native[1].locks is None and native[2].visible and not native[2].has_mask()
    assert native[1].bbox == (0, 0, 256, 360)
    with_hidden = PSDImage.open(BytesIO(s.request("GET", psd_path + "?include_hidden=yes").content))
    assert len(with_hidden) == 5 and not with_hidden[3].visible and with_hidden[4].opacity == 0
    assert s.data("GET", pid) == before
    assert item["id"].encode() not in explicit.content
    with ZipFile(BytesIO(visible.content)) as z:
        assert not z.testzip()
        assert z.namelist()[0] == "mimetype" and z.getinfo("mimetype").compress_type == ZIP_STORED
        assert z.read("mimetype") == b"image/openraster"
        stack = ET.fromstring(z.read("stack.xml"))
        assert stack.attrib == {"version": "0.0.6", "w": "1280", "h": "720"}
        tiles = stack.findall("stack/layer")
        assert len(tiles) == 3 and tiles[0].get("name") == item["name"]
        assert tiles[0].get("opacity") == "0.6" and tiles[0].get("edit-locked") == "true"
        assert int(tiles[0].attrib["x"]) > 0
        assert len(z.namelist()) == 7
        assert {e.attrib["src"] for e in tiles} == {"data/base.png", "data/layer01.png", "data/layer02.png"}
        with Image.open(BytesIO(z.read("Thumbnails/thumbnail.png"))) as thumb:
            assert thumb.size == (256, 144)
        with Image.open(BytesIO(z.read("data/layer01.png"))) as clipped:
            assert clipped.size == (256, 360)
        with Image.open(BytesIO(z.read("data/layer02.png"))) as hair:
            # Bicubic edges can overshoot. The interior keeps unscaled source alpha.
            assert hair.getchannel("A").getpixel((hair.width // 2, hair.height // 2)) == 234
        with ZipFile(BytesIO(explicit.content)) as full:
            all_parts = ET.fromstring(full.read("stack.xml")).findall("stack/layer")
            assert len(all_parts) == 5 and all_parts[0].get("opacity") == "0.0" and all_parts[1].get("visibility") == "hidden"
            assert z.read("mergedimage.png") == full.read("mergedimage.png")
        still = s.data("POST", pid + "/boards", 201, json={"name": "Freeze", "revision_id": rev["id"]}, headers={"Idempotency-Key": key()})
        with Image.open(BytesIO(s.request("GET", pid + "/assets/" + still["id"] + "/content/original").content)) as png, Image.open(BytesIO(z.read("mergedimage.png"))) as other:
            assert png.size == other.size and png.convert("RGBA").tobytes() == other.convert("RGBA").tobytes()
            for file in (native, with_hidden):
                document = file.topil()
                assert document and document.convert("RGB").tobytes() == png.convert("RGB").tobytes()


def test_reject_and_rollback_whole_stack(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    pid = s.start()
    addr = pid + "/stage-frames/uploads?gate=tall&frame=0&language=en"
    headers = {"Idempotency-Key": key()}
    img = Image.new("RGBA", SIZES["tall"], "#304854")
    base = plate("set", img)

    def objects() -> set[str]:
        return {o.object_name for o in s.env["client"].list_objects(s.env["bucket"], recursive=True)}

    before = objects()
    bad = [
        base,
        plate("../prop", img),
        plate("random", img),
        plate("prop", Image.new("RGBA", SIZES["tall"])),
        plate("hair", Image.new("RGBA", SIZES["wide"])),
        plate("hair", img.convert("RGB")),
        ("file", ("hair.png", b"bad", "image/png")),
    ]
    for extra in bad:
        s.request("POST", addr, 422, files=[base, extra], headers=headers)
        assert objects() == before
    put = storage.put

    def interrupted(space: str, source: Path, mime: str, staged: list[Json]) -> Json:
        result = put(space, source, mime, staged)
        if len(staged) == 5:
            raise OSError("stop")
        return result

    monkeypatch.setattr(storage, "put", interrupted)
    s.request("POST", addr, 503, files=[base, plate("banner", img)], headers=headers)
    assert not s.data("GET", pid)["assets"] and objects() == before
    monkeypatch.setattr(storage, "put", put)
    restored = s.data("POST", addr, 201, files=[base, plate("banner", img)], headers=headers)
    assert [v["name"] for v in restored["items"]] == ["Set · 00:00:00", "Ribbons · 00:00:00"]
