"""Put approved pictures on a registered figure. The result is plain glTF 2.0, so every reader sees one material.

A part can wear a picture when its mesh has TEXCOORD_0 and names its flat sheet in `extras.surface`.
"""

import json
import struct
from dataclasses import dataclass
from typing import Any

Json = dict[str, Any]
WIDEST = 3


@dataclass(frozen=True, slots=True)
class Cloth:
    part: str
    picture: bytes  # a PNG the host has decoded and encoded again
    metallic: int | None = None  # percent, None keeps the figure's own value
    roughness: int | None = None


def _open(raw: bytes) -> tuple[Json, bytes]:
    if len(raw) < 28 or raw[:4] != b"glTF":
        raise ValueError("Not a figure")
    size = struct.unpack_from("<I", raw, 12)[0]
    return json.loads(raw[20 : 20 + size]), raw[28 + size :]


def _sheet(mesh: Json) -> tuple[int, int] | None:
    surface = (mesh.get("extras") or {}).get("surface")
    if not surface or len(mesh["primitives"]) != 1 or "TEXCOORD_0" not in mesh["primitives"][0]["attributes"]:
        return None
    size = surface.get("size")
    if not isinstance(size, list) or len(size) != 2 or any(type(v) is not int or v <= 0 for v in size) or max(size) > WIDEST * min(size):
        return None
    return size[0], size[1]


def sheets(raw: bytes) -> dict[str, tuple[int, int]]:
    """Width and height in millimetres of every part that can wear a picture."""
    return {mesh["name"]: size for mesh in _open(raw)[0]["meshes"] if (size := _sheet(mesh))}


def dress(raw: bytes, clothes: list[Cloth]) -> bytes:
    doc, body = _open(raw)
    binary = bytearray(body[: doc["buffers"][0]["byteLength"]])
    parts = {mesh["name"]: mesh for mesh in doc["meshes"] if _sheet(mesh)}
    used = [p["material"] for mesh in doc["meshes"] for p in mesh["primitives"]]
    if not clothes or len({c.part for c in clothes}) != len(clothes) or any(c.part not in parts for c in clothes):
        raise ValueError("This figure cannot wear these pictures")
    for key in ("images", "textures", "samplers"):
        doc.setdefault(key, [])
    doc["samplers"].append({"magFilter": 9729, "minFilter": 9987, "wrapS": 33071, "wrapT": 33071})
    sampler = len(doc["samplers"]) - 1
    for cloth in sorted(clothes, key=lambda c: c.part):
        primitive = parts[cloth.part]["primitives"][0]
        index = primitive["material"]
        if used.count(index) > 1:
            doc["materials"].append(json.loads(json.dumps(doc["materials"][index])))
            primitive["material"] = index = len(doc["materials"]) - 1
        # glTF multiplies the factor, the picture and COLOR_0. Only the picture should count here.
        primitive["attributes"].pop("COLOR_0", None)
        binary.extend(b"\0" * (-len(binary) % 4))
        doc["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(cloth.picture)})
        binary.extend(cloth.picture)
        doc["images"].append({"name": cloth.part, "mimeType": "image/png", "bufferView": len(doc["bufferViews"]) - 1})
        doc["textures"].append({"sampler": sampler, "source": len(doc["images"]) - 1})
        shading = doc["materials"][index].setdefault("pbrMetallicRoughness", {})
        shading.update(baseColorFactor=[1, 1, 1, 1], baseColorTexture={"index": len(doc["textures"]) - 1})
        for name, value in (("metallicFactor", cloth.metallic), ("roughnessFactor", cloth.roughness)):
            if value is not None:
                shading[name] = value / 100
    binary.extend(b"\0" * (-len(binary) % 4))
    doc["buffers"][0]["byteLength"] = len(binary)
    text = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
    text += b" " * (-len(text) % 4)
    header = struct.pack("<4sIII4s", b"glTF", 2, 28 + len(text) + len(binary), len(text), b"JSON")
    return header + text + struct.pack("<I4s", len(binary), b"BIN\0") + bytes(binary)
