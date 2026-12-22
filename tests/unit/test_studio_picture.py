"""Real H.264 cuts verify decoded invariance when the last shot has a separate title."""

import shutil
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from api.media import studio_codec as codec
from api.media import studio_picture as picture
from api.media import studio_render as render
from api.media.studio_protocol import Audio, Clip, Cut, SceneTitle, Shot, StudioError, Take

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="media capability disabled")


def key() -> str:
    return uuid4().hex


def fixture(tmp_path: Path, crf: int = 16) -> tuple[Cut, dict[str, Path]]:
    doc = Cut()
    files = {}
    for i, frames in enumerate([19, 27, 31]):
        take = Take(id=key(), asset_id=key())
        shot = Shot(id=key(), title=str(i), takes=[take])
        doc.shots.append(shot)
        doc.clips.append(Clip(id=key(), shot_id=shot.id, take_id=take.id, frames=frames))
        path = tmp_path / f"s{i}.mp4"
        codec.ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=384x216:rate=24",
                "-frames:v",
                str(frames),
                "-an",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-colorspace",
                "bt709",
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-preset",
                "fast",
                "-crf",
                str(crf if i == 1 else 16),
                str(path),
            ]
        )
        files[take.asset_id] = path
    return doc, files


def check() -> None:
    pass


@pytest.mark.parametrize("titled", [False, True])
def test_decode_untouched_shots_across_non_whole_second_boundaries(tmp_path: Path, titled: bool) -> None:
    doc, files = fixture(tmp_path)
    title = SceneTitle(name="Sora", caption="Flight") if titled else None
    video, card, sources = picture.picture(tmp_path, doc, files, title, check)
    if titled:
        assert card and (card["frames"], card["start"]) == (31, 46)
        assert (tmp_path / "Title.mov").exists()
    assert sources[:2] == list(files.values())[:2]
    target = render.finish_audio(doc, tmp_path, files, check, video)
    assert codec.probe(target, "mov")["streams"][0]["avg_frame_rate"] == "24/1"
    shots: list[dict[str, Any]] = [{"start": i, "frames": c.frames} for i, c in zip([0, 19, 46], doc.clips, strict=True)]
    assert picture.verify(target, 77, shots, sources, titled, check) == ["copy", "copy", "title" if titled else "copy"]
    assert all(len(s["yuv420p_framehash_sha256"]) == 64 for s in shots)
    shots[0]["start"] = 1
    with pytest.raises(StudioError, match="frame_mismatch"):
        picture.verify(target, 77, shots, sources, titled, check)


def test_reencode_only_when_required(tmp_path: Path) -> None:
    doc, files = fixture(tmp_path, 21)
    assert picture.compatible(doc, list(files.values()), check) is None
    doc.clips[0].in_frame = 1
    doc.clips[0].frames -= 1
    video, _, sources = picture.picture(tmp_path, doc, files, None, check)
    assert not sources and codec.probe(video, "mov")["streams"][0]["nb_frames"] == str(doc.duration())
    assert picture.verify(video, doc.duration(), [{}] * 3, sources, False, check) == ["conform"] * 3
    doc.audio = [Audio(track="a1", id=key(), start=0, frames=90, asset_id=key())]
    assert picture.compatible(doc, list(files.values()), check) is None
