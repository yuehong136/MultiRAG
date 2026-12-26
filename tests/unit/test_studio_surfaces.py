"""A picture may only change the part it was approved for."""

import hashlib
import importlib.util
import json
import struct
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from agent.sandbox.production.dress import Cloth, dress, sheets
from api.media import studio_character as character
from api.media.studio_blocking import Wardrobe
from api.media.studio_protocol import Cut, Source, StudioError, validate_sources
from api.media.studio_sequence import references
from api.media.studio_surfaces import cloth, crop

Json = dict[str, Any]
ROOT = Path(__file__).resolve().parents[2]
LOOK: Json = {"palette": "jade", "scarf": True, "armor": True, "height": 100, "shoulders": 100, "face": 100, "hair": 100}
SHEETS = {"ArmorPlate": (1092, 365), "SilkBanner": (1109, 370), "JadePlate": (543, 365)}


def rig(version: int) -> bytes:
    return (character.ROOT / f"lan-{version}.glb").read_bytes()


def png(size: tuple[int, int], tone: str = "teal") -> bytes:
    out = BytesIO()
    Image.new("RGB", size, tone).save(out, format="PNG")
    return out.getvalue()


def opened(raw: bytes) -> tuple[Json, bytes]:
    size = struct.unpack_from("<I", raw, 12)[0]
    assert struct.unpack_from("<I", raw, 8)[0] == len(raw)
    return json.loads(raw[20 : 20 + size]), raw[28 + size :]


def test_published_rig_is_rebuilt_from_the_first_version() -> None:
    spec = importlib.util.spec_from_file_location("build_lan_surfaces", ROOT / "scripts/build_lan_surfaces.py")
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    assert script.build(rig(1)) == rig(2)
    for version, (size, checksum) in character.SAMPLE_RIGS.items():
        data = character.sample_rig(version)
        assert len(data) == size and hashlib.sha256(data).hexdigest() == checksum
    with pytest.raises(StudioError, match="source_missing"):
        character.sample_rig(3)


def test_only_flat_sheets_can_wear_a_picture() -> None:
    assert sheets(rig(1)) == {}
    assert sheets(rig(2)) == SHEETS
    # The paid repaint accepts nothing longer than three to one.
    assert all(max(size) <= 3 * min(size) for size in SHEETS.values())


def test_dress_changes_one_part_and_embeds_its_picture() -> None:
    raw, art = rig(2), png((30, 10))
    done = dress(raw, [Cloth("SilkBanner", art, metallic=20), Cloth("ArmorPlate", art, roughness=70)])
    before, old = opened(raw)
    after, new = opened(done)
    assert new.startswith(old[: before["buffers"][0]["byteLength"]]) and after["accessors"] == before["accessors"]
    assert done == dress(raw, [Cloth("ArmorPlate", art, roughness=70), Cloth("SilkBanner", art, metallic=20)])
    for a, b in zip(before["meshes"], after["meshes"], strict=True):
        name = a["name"]
        if name not in {"SilkBanner", "ArmorPlate"}:
            assert a == b and before["materials"][a["primitives"][0]["material"]] == after["materials"][b["primitives"][0]["material"]]
            continue
        (was,), (now,) = a["primitives"], b["primitives"]
        assert was["attributes"].keys() - now["attributes"].keys() == {"COLOR_0"} and was["indices"] == now["indices"]
        original, material = before["materials"][was["material"]], after["materials"][now["material"]]
        shading = material["pbrMetallicRoughness"]
        assert material["name"] == original["name"] and shading["baseColorFactor"] == [1, 1, 1, 1]
        image = after["images"][after["textures"][shading["baseColorTexture"]["index"]]["source"]]
        view = after["bufferViews"][image["bufferView"]]
        assert image["name"] == name and "uri" not in image and new[view["byteOffset"] : view["byteOffset"] + view["byteLength"]] == art
        own = original["pbrMetallicRoughness"]
        assert (shading["metallicFactor"], shading["roughnessFactor"]) == ((0.2, own["roughnessFactor"]) if name == "SilkBanner" else (own["metallicFactor"], 0.7))


def test_two_parts_with_one_material_stay_apart() -> None:
    doc, body = opened(rig(2))
    index = {mesh["name"]: mesh["primitives"][0] for mesh in doc["meshes"]}
    index["JadePlate"]["material"] = index["ArmorPlate"]["material"]
    text = json.dumps(doc).encode()
    text += b" " * (-len(text) % 4)
    raw = struct.pack("<4sIII4s", b"glTF", 2, 28 + len(text) + len(body), len(text), b"JSON") + text + struct.pack("<I4s", len(body), b"BIN\0") + body
    after, _ = opened(dress(raw, [Cloth("ArmorPlate", png((3, 1)))]))
    parts = {mesh["name"]: mesh["primitives"][0]["material"] for mesh in after["meshes"]}
    assert parts["ArmorPlate"] != parts["JadePlate"]
    assert "baseColorTexture" not in after["materials"][parts["JadePlate"]]["pbrMetallicRoughness"]


@pytest.mark.parametrize(
    "version,clothes",
    [(1, ["ArmorPlate"]), (2, ["Skin"]), (2, ["Missing"]), (2, ["ArmorPlate", "ArmorPlate"]), (2, [])],
)
def test_reject_a_part_without_a_sheet(version: int, clothes: list[str]) -> None:
    with pytest.raises(ValueError, match="cannot wear"):
        dress(rig(version), [Cloth(part, png((3, 1))) for part in clothes])


@pytest.mark.parametrize(
    "size,sheet,box",
    [
        # The page holds the same table, see stage-cloth.test.ts.
        ((1920, 640), (1092, 365), (2, 0, 1917, 640)),
        ((1000, 1000), (1092, 365), (0, 333, 1000, 667)),
        ((1920, 1080), (543, 365), (156, 0, 1763, 1080)),
        ((10, 4000), (1109, 370), (0, 1998, 10, 2001)),
        ((4000, 1), (1109, 370), (1998, 0, 2001, 1)),
        ((1, 1), (543, 365), (0, 0, 1, 1)),
    ],
)
def test_crop_is_centred_and_never_stretched(size: tuple[int, int], sheet: tuple[int, int], box: tuple[int, int, int, int]) -> None:
    assert crop(*size, sheet) == box


def test_clear_areas_become_white(tmp_path: Path) -> None:
    art = Image.new("RGBA", (300, 100), (255, 0, 0, 0))
    art.paste((0, 0, 255, 255), (150, 0, 300, 100))
    art.save(tmp_path / "art.png")
    with Image.open(BytesIO(cloth(tmp_path / "art.png", (300, 100)))) as image:
        assert image.mode == "RGB" and image.format == "PNG" and image.size == (300, 100)
        assert image.getpixel((10, 50)) == (255, 255, 255) and image.getpixel((290, 50)) == (0, 0, 255)


def test_look_without_pictures_keeps_its_old_form() -> None:
    assert Wardrobe.model_validate(LOOK).model_dump() == LOOK
    art = "a" * 32
    worn = {**LOOK, "surfaces": [{"part": "SilkBanner", "image": art}, {"part": "ArmorPlate", "image": art, "roughness": 0}]}
    look = Wardrobe.model_validate(worn)
    assert look.model_dump() == worn and look.pictures() == {art}
    entry = {"part": "SilkBanner", "image": art}
    for bad in ([entry, entry], [{**entry, "image": "https://example.com/a.png"}], [{**entry, "part": "../Skin"}], [{**entry, "metallic": 101}], [{**entry, "file": "x"}]):
        with pytest.raises(ValidationError):
            Wardrobe.model_validate({**LOOK, "surfaces": bad})


def test_a_worn_picture_is_media_of_the_film() -> None:
    art, shot, first, second = ("a" * 32, "b" * 32, "c" * 32, "d" * 32)
    source: Json = {"version": "performance/1", "rig": "lan/2", "frames": 24, "set": "cyclorama", "prop": "off", "bind": {}, "pins": [], "tracks": {}}
    look = {**LOOK, "surfaces": [{"part": "SilkBanner", "image": art}]}
    clips = [{"id": first, "shot_id": shot, "frames": 24}, {"id": second, "shot_id": shot, "frames": 24, "performance": {**source, "look": look}}]
    doc = Cut.model_validate({"shots": [{"id": shot, "title": "One"}], "clips": clips})
    assert doc.surfaces() == {art} and art in doc.media() and references(doc, art) == [(second, 24)]
    picture = Source(kind="image", frames=0, sound=False)
    validate_sources(doc, {art: picture})
    with pytest.raises(StudioError, match="source_missing"):
        validate_sources(doc, {})
    with pytest.raises(StudioError, match="invalid_source"):
        validate_sources(doc, {art: Source(kind="video", frames=24, sound=False)})
