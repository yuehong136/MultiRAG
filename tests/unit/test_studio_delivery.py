"""The actual codecs and OTIO reader verify the portable contract, including a sound tail."""

import json
import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

import opentimelineio as otio
import pytest
from PIL import Image

from api.media import studio_storage
from api.media.studio_codec import ffmpeg, prepare, probe, sha
from api.media.studio_handoff import Media, deliver
from api.media.studio_protocol import Audio, Board, Clip, Cut, Layer, Shot, Take

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="media capability disabled")


def _key() -> str:
    return uuid4().hex


def test_handoff_media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work = tmp_path / "work"
    work.mkdir()
    movie, song, still = tmp_path / "movie", tmp_path / "song", tmp_path / "still"
    ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=144x96:rate=30000/1001",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=144:sample_rate=44100",
            "-t",
            "1.8",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-f",
            "mp4",
            str(movie),
        ]
    )
    ffmpeg(["-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000", "-t", "2", "-f", "wav", str(song)])
    with Image.new("RGB", (42, 42), "#35c77f") as image:
        image.save(still, "PNG")

    def restore(_space: str, meta: dict[str, Any], dest: Path) -> None:
        shutil.copyfile(meta["key"], dest)

    monkeypatch.setattr(studio_storage, "restore", restore)
    assets = {}
    for file in [movie, song, still]:
        media = prepare(file)
        info = {"kind": media.kind, "properties": media.properties, "name": "../../unsafe"}
        assets[_key()] = Media(info, {k: {"key": str(path), "bytes": path.stat().st_size, "mime": mime} for k, (path, mime) in media.files.items()})
    v, a, p = assets
    first = Shot(id=_key(), title="A", takes=[Take(id=_key(), asset_id=v)])
    last = Shot(id=_key(), title="B", takes=[Take(id=_key(), asset_id=p)])
    doc = Cut(
        shots=[first, last],
        clips=[Clip(id=_key(), shot_id=first.id, take_id=first.takes[0].id, frames=22, in_frame=8), Clip(id=_key(), shot_id=last.id, take_id=last.takes[0].id, frames=14, fit="cover")],
        board=Board(layers=[Layer(id=_key(), kind="image", asset_id=p)]),
        audio=[Audio(id=_key(), asset_id=v, track="a1", start=0, frames=30), Audio(id=_key(), asset_id=a, track="a2", start=8, frames=35, in_frame=4, volume=60)],
    )
    package = deliver(work, "private", "package", _key(), "Edit", doc, assets, lambda: None)
    with ZipFile(package, "r") as z:
        names = z.namelist()
        assert len(names) == len(set(names)) and not any(n.startswith("/") or ".." in n for n in names)
        manifest = json.loads(z.read("manifest.json"))
        assert Cut.model_validate(manifest["document"]) == doc and manifest["frames"] == 43
        timeline = otio.adapters.read_from_string(z.read("cut.otio").decode(), adapter_name="otio_json")
        assert [t.name for t in timeline.tracks] == ["V1", "A1", "A2"]
        assert timeline.duration().value == 43 and timeline.duration().rate == 24
        assert timeline.tracks[0][0].source_range.start_time.value == 8
        assert timeline.tracks[0][-1].duration().value == 7
        assert timeline.tracks[2][0].duration().value == 8
        assert timeline.tracks[2][1].source_range.start_time.value == 4
        assert timeline.tracks[2][1].metadata["cairvo"]["volume"] == 60
        for clip in timeline.find_clips():
            assert clip.media_reference.target_url in names
        assert z.read("board.png").startswith(b"\x89PNG")
        assert manifest["checksums"]["review.mp4"] == sha(work / "review.mp4")
        assert "private" not in str(manifest)
        assert manifest["checksums"]["originals/" + v + ".mp4"] == sha(movie)
    streams = probe(work / "review.mp4", "mov")["streams"]
    assert int(streams[0]["nb_frames"]) == 43 and streams[1]["sample_rate"] == "48000"
    assert abs(float(streams[1]["duration"]) - 43 / 24) < 0.002
