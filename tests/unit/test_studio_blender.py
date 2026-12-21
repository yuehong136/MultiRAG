"""The portable companion uses only checked relative media, even outside Blender."""

import hashlib
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from api.media.studio_blender import _unpack
from tests.support.creative_studio import key


@pytest.mark.parametrize("variant", ["ok", "traversal", "unexpected", "injection", "size", "tamper", "compressed", "wrong"])
def test_exchange_archive(tmp_path: Path, variant: str) -> None:
    clip = key()
    path = "media/0.png" if variant != "traversal" else "media/../../out"
    checksums = {p: hashlib.sha256(p.encode()).hexdigest() for p in (path, "review.mp4", "shots.usda")}
    sheet = {
        "schema_version": "studio-exchange/1",
        "fps": 24,
        "width": 1280,
        "height": 720,
        "frames": 43,
        "mix": False,
        "checksums": checksums,
        "revision_id": key(),
        "package_id": key(),
        "clips": [{"id": clip, "shot_id": key(), "media": path, "camera": None, "start": 0, "frames": 43, "minimum": 1, "in_frame": 0, "title": "OK", "locked": False}],
    }
    if variant == "wrong":
        sheet["fps"] = 30
    if variant == "size":
        sheet["frames"] = 43201
    archive = tmp_path / "kit.zip"
    root = tmp_path / "kit"
    root.mkdir()
    raw = json.dumps(sheet)
    with ZipFile(archive, "w", compression=ZIP_DEFLATED if variant == "compressed" else ZIP_STORED) as out:
        out.writestr("exchange.json", raw)
        for name in checksums:
            out.writestr(name, "corrupted" if variant == "tamper" else name)
        if variant == "unexpected":
            out.writestr("instructions.py", "no")
        if variant == "injection":
            out.writestr("../secret", "no")
    if variant == "ok":
        assert _unpack(archive, root) == raw
        assert (root / path).read_text() == path
        assert (root / "shots.usda").exists()
    else:
        with pytest.raises(ValueError):
            _unpack(archive, root)
    assert not (tmp_path / "out").exists() and not (tmp_path / "secret").exists() and not (root / "instructions.py").exists()
