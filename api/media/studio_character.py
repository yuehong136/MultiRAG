"""A small, versioned cut-out puppet. Everything a copy needs travels with its project."""

import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, TypeAdapter, ValidationError

from api.media.studio_board import paint
from api.media.studio_protocol import Board, Layer, Pivot, Strict, StudioError

ROOT = Path(__file__).with_name("lan")
KIT = "lan/1"
# Each version stays as published. lan/2 is lan/1 with flat sheets for three parts, see scripts/build_lan_surfaces.py.
SAMPLE_RIGS = {
    1: (4_239_092, "85d32a80cdf3f35c09e657d19e76a9ea401c34b8bf18ff30e8775915b2dbfeef"),
    2: (4_256_716, "8dad2235baaad365342a6d4526765e4f7b27339df2992620339df5061f7ef78e"),
}
POSES = ("summon", "signal", "return")
Pose = Literal["summon", "signal", "return"]
# A socket is a specific point *in* a piece, separate from the point it turns around.
# Values are measured in its local rectangle, never in world pixels.
SOCKETS = {"hand": [801, 239], "profile": [247, 263], "gaze": [278, 257]}
NAMES = {
    "terrace": ("观星台", "Observatory"),
    "hair": ("马尾", "Ponytail"),
    "silk": ("朱红披带", "Silk ribbons"),
    "hand": ("前臂与手掌", "Forearm and palm"),
    "chest": ("躯干与肩甲", "Torso and armour"),
    "profile": ("岚 · 侧颜", "Lan · Profile"),
    "gaze": ("岚 · 回望", "Lan · Gaze"),
    "halo": ("星光", "Starlight"),
    "astrolabe": ("星仪", "Astrolabe"),
    "summon": ("唤星", "Summon"),
    "signal": ("举起", "Raise"),
    "return": ("回望", "Turn"),
}
PIECES = tuple(k for k in NAMES if k not in POSES)


class Character(Strict):
    language: Literal["zh", "en"]


class Mount(Strict):
    id: str
    x: int = Field(ge=-1000, le=1000)
    y: int = Field(ge=-1000, le=1000)
    width: int = Field(ge=1, le=2000)
    height: int = Field(ge=1, le=2000)
    pivot: Pivot

    def image(self, asset_id: str) -> Layer:
        return Layer(id=asset_id, asset_id=asset_id, kind="image", **self.model_dump(exclude={"id"}))


def mounts() -> dict[str, list[Mount]]:
    try:
        available = TypeAdapter(dict[str, list[Mount]]).validate_python(json.loads((ROOT / "poses.json").read_bytes()), strict=True)
        for pose in POSES:
            skip = "profile" if pose == "return" else "gaze"
            if [p.id for p in available[pose]] != [p for p in PIECES if p != skip]:
                raise ValueError("parts")
        return available
    except (OSError, KeyError, ValueError, ValidationError):
        raise StudioError("source_missing", 404) from None


def available() -> bool:
    try:
        mounts()
    except StudioError:
        return False
    return all((ROOT / (name + ".webp")).is_file() for name in (*PIECES, *("cover-" + k for k in POSES)))


def sample_rig(version: int) -> bytes:
    """The public exercise mesh has no grant to run Blender or load a project rig."""
    if version not in SAMPLE_RIGS:
        raise StudioError("source_missing", 404)
    size, checksum = SAMPLE_RIGS[version]
    try:
        with (ROOT / f"lan-{version}.glb").open("rb") as file:
            data = file.read(size + 1)
    except OSError:
        raise StudioError("source_missing", 404) from None
    if hashlib.sha256(data).hexdigest() != checksum:
        raise StudioError("performance_asset_changed", 409)
    return data


def poster(pose: Pose) -> bytes:
    if pose not in POSES:
        raise StudioError("source_missing", 404)
    try:
        return (ROOT / ("cover-" + pose + ".webp")).read_bytes()
    except OSError:
        raise StudioError("source_missing", 404) from None


def sources(folder: Path, body: Character) -> Iterator[tuple[str, str, Path, dict[str, Any]]]:
    poses = mounts()
    paths: dict[str, Path] = {}
    ids = {piece: f"{i:032x}" for i, piece in enumerate(PIECES)}
    for code, names in NAMES.items():
        origin: dict[str, Any] = {"kind": "sample", "kit": KIT, "piece": code}
        dest = folder / code
        if code in POSES:
            # Use the exact same compositor as Freeze, including local rotation and alpha.
            layers = [p.image(ids[p.id]) for p in poses[code]]
            paint(Board(layers=layers), paths, dest)
            origin["pose"] = [m.model_dump() for m in poses[code]]
        else:
            try:
                shutil.copyfile(ROOT / (code + ".webp"), dest)
            except OSError:
                raise StudioError("source_missing", 404) from None
            paths[ids[code]] = dest
            if code in SOCKETS:
                origin["socket"] = SOCKETS[code]
        yield code, names[0 if body.language == "zh" else 1], dest, origin
