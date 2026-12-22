"""Round-trip client plates through real storage, versioning and the production board compositor."""

from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageChops, PngImagePlugin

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
