"""Keep the offline Lab comparison stricter than a visual smoke test."""

import hashlib
from pathlib import Path

import pytest
from PIL import Image

from tests.manual.studio_lab_probe import files, frame_proof, unmodified


def jpeg(folder: Path, name: str, comment: bytes, color: str = "navy") -> Path:
    target = folder / f"{name}.jpg"
    Image.new("RGB", (8, 8), color).save(target, comment=comment)
    target.with_suffix(".sha256").write_text(hashlib.sha256(target.read_bytes()).hexdigest(), encoding="ascii")
    return target


@pytest.mark.parametrize("field", [b"render", b"synchronization", b"total"])
def test_lab_frame_stamps(tmp_path: Path, field: bytes) -> None:
    prefix = b"Blender:cycles.ViewLayer." + field + b"_time:"
    reference = jpeg(tmp_path, "original", prefix + b"00:00.04")
    rerun = jpeg(tmp_path, "rerun", prefix + b"00:01.12")
    assert reference.read_bytes() != rerun.read_bytes()
    assert frame_proof(reference) == frame_proof(rerun)

    # Timing changes may not mask a different image, metadata or stale checkpoint.
    assert frame_proof(reference)[0] != frame_proof(jpeg(tmp_path, "different", prefix + b"00:00.04", "white"))[0]
    for other in (b"Blender:Frame:2", prefix + b"00:00.04 extra"):
        assert frame_proof(reference)[1] != frame_proof(jpeg(tmp_path, "metadata", other))[1]
    rerun.write_bytes(reference.read_bytes())
    with pytest.raises(ValueError, match="checkpoint"):
        frame_proof(rerun)


def test_lab_source_rejects_drift_and_links(tmp_path: Path) -> None:
    archive = tmp_path / "lab.tar.gz"
    archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Unreviewed"):
        unmodified(archive, tmp_path / "unpacked")
    assert not (tmp_path / "unpacked").exists()
    package = tmp_path / "blmcp"
    package.mkdir()
    module = package / "tools.py"
    module.write_bytes(b"# original")
    before = files(tmp_path)
    module.write_bytes(b"# changed")
    assert files(tmp_path) != before
    (package / "link").symlink_to(module)
    with pytest.raises(ValueError, match="Linked"):
        files(tmp_path)
