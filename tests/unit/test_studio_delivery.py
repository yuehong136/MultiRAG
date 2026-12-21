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
from api.media.studio_protocol import Audio, Board, Clip, Cut, Exchange, Layer, Shot, Take
from api.media.studio_script import Camera, CameraPoint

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
        assert set(manifest["checksums"]) == set(names) - {"manifest.json"}
        assert manifest["checksums"]["cut.otio"] == sha(work / "cut.otio")
        assert manifest["checksums"]["review.mp4"] == sha(work / "review.mp4")
        assert "private" not in str(manifest)
        assert manifest["checksums"]["originals/" + v + ".mp4"] == sha(movie)
    streams = probe(work / "review.mp4", "mov")["streams"]
    assert int(streams[0]["nb_frames"]) == 43 and streams[1]["sample_rate"] == "48000"
    assert abs(float(streams[1]["duration"]) - 43 / 24) < 0.002

    from api.media.studio_script import Book

    kit = tmp_path / "kit"
    kit.mkdir()
    cam = Camera(id=_key(), title='a"/bad', keys=[CameraPoint(at=0, zoom=100, x=500, y=500), CameraPoint(at=10000, zoom=150, x=750, y=400)])
    doc.book = Book(cameras=[cam])
    edit = deliver(kit, "private", "package", _key(), "Edit", doc, assets, lambda: None, exchange=(_key(), Exchange(cameras={doc.clips[0].id: cam.id})))
    with ZipFile(edit) as z:
        manifest = json.loads(z.read("exchange.json"))
        assert manifest["mix"] and manifest["frames"] == 43
        assert manifest["clips"][0]["in_frame"] == 8 and manifest["clips"][0]["media"] == "media/0.mp4"
        assert not any(x in str(manifest) for x in (v, a, p, "unsafe"))
        assert z.read("media/1.png").startswith(b"\x89PNG")
        part = kit / "selected.mp4"
        part.write_bytes(z.read("media/0.mp4"))
        streams = probe(part, "mov")["streams"]
        assert len(streams) == 1 and streams[0]["codec_type"] == "video" and int(streams[0]["nb_frames"]) == 22
        stage = z.read("shots.usda").decode()
        assert 'a"/bad' not in stage and "cairvo:endExclusive = 22" in stage


@pytest.mark.parametrize("voice", [True, False])
def test_nested_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, voice: bool) -> None:
    from api.media.studio_script import Book, Episode, Line, Scene, Script, Voice

    def restore(_space: str, meta: dict[str, Any], dest: Path) -> None:
        shutil.copyfile(meta["key"], dest)

    monkeypatch.setattr(studio_storage, "restore", restore)
    source = tmp_path / "art"
    with Image.new("RGB", (60, 48), "navy") as image:
        image.save(source, "PNG")
    audio = tmp_path / "line"
    ffmpeg(["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000", "-t", "2", "-f", "wav", str(audio)])
    assets = {}
    for path in (source, audio):
        media = prepare(path)
        info = {"kind": media.kind, "properties": media.properties, "name": path.name}
        assets[_key()] = Media(info, {k: {"key": str(file), "bytes": file.stat().st_size, "mime": mime} for k, (file, mime) in media.files.items()})
    still, sound = assets
    a, b = Scene(id=_key(), title="One"), Scene(id=_key(), title="Two")
    shot = Shot(id=_key(), title="Still", takes=[Take(id=_key(), asset_id=still)])
    cue = Line(id=_key(), text="风 <b> & {海}", start=24312, end=48000, voice=Voice(asset_id=sound, in_sample=155, samples=21447) if voice else None)
    doc = Cut(
        book=Book(episodes=[Episode(id=_key(), title="Sea", scenes=[a, b])]),
        shots=[shot],
        clips=[Clip(id=_key(), shot_id=shot.id, take_id=shot.takes[0].id, frames=24, script=Script(scene_id=scene.id, lines=[cue] if scene == b else [])) for scene in (a, b)],
    )
    root = tmp_path / "out"
    root.mkdir()
    package = deliver(root, "private", "package", _key(), "Radio", doc, assets, lambda: None)
    with ZipFile(package) as z:
        srt = z.read("captions.srt").decode()
        assert "00:00:01,507 --> 00:00:02,000" in srt and "&lt;b&gt;" in srt
        assert "&#123;海&#125;" in srt and "{海}" in z.read("captions.vtt").decode()
        assert z.read("captions.vtt").startswith(b"WEBVTT\n\n1\n00:00:01.507")
        edit = otio.adapters.read_from_string(z.read("cut.otio").decode(), adapter_name="otio_json")
        assert [s.name for s in edit.tracks[0][0]] == ["One", "Two"]
        assert edit.tracks.markers[0].marked_range.start_time.value == 72312
        if voice:
            assert edit.tracks[1][0].duration().value == 72312
            assert edit.tracks[1][1].source_range.start_time.value == 155
        assert edit.duration().to_frames(24) == 48
    movie = root / "review.mp4"
    streams = probe(movie, "mov")["streams"]
    assert streams[-1]["codec_name"] == "mov_text"
    assert any(s["codec_type"] == "audio" for s in streams) == voice
    if voice:
        import array

        pcm = array.array("h", ffmpeg(["-i", str(movie), "-map", "0:a", "-ac", "1", "-ar", "48000", "-f", "s16le", "pipe:1"]))
        start = next(i for i, v in enumerate(pcm) if abs(v) > 700)
        assert abs(start - 72312) < 200
