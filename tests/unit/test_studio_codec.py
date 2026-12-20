"""Exercise the real, local demuxer and deterministic project time base."""

import shutil
from pathlib import Path

import pytest

from api.media.studio_codec import ffmpeg, prepare, probe
from api.media.studio_protocol import StudioError


@pytest.mark.parametrize("data", [b"<svg onload='ignored'/>", b"#EXTM3U\nfile:///ignored", b"GIF89a", b""])
def test_untrusted_source(tmp_path: Path, data: bytes) -> None:
    original = tmp_path / "original.png"
    original.write_bytes(data)
    with pytest.raises(StudioError, match=r"invalid_media|media_too_large"):
        prepare(original)
    assert list(tmp_path.iterdir()) == [original]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="media capability disabled")
@pytest.mark.parametrize("video", [False, True])
def test_normalize_source(tmp_path: Path, video: bool) -> None:
    original = tmp_path / "original"
    pattern = ["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30000/1001"] if video else []
    args = ["-c:v", "libx264", "-c:a", "aac", "-f", "mp4"] if video else ["-f", "wav"]
    ffmpeg([*pattern, "-f", "lavfi", "-i", "sine=frequency=100:sample_rate=44100", "-t", "1", *args, str(original)])
    raw = original.read_bytes()
    media = prepare(original)
    assert media.kind == ("video" if video else "audio")
    assert media.properties["sound"]
    assert media.properties["frames"] == 24
    assert 1 <= len(media.properties["waveform"]) <= 160 and max(media.properties["waveform"]) > 0
    assert media.files["original"][0].read_bytes() == raw
    streams = probe(media.files["proxy"][0], "mov")["streams"]
    assert streams[-1]["sample_rate"] == "48000"
    if video:
        assert streams[0]["avg_frame_rate"] == "24/1"
        assert media.properties["source_rate"] == "30000/1001"
        assert media.files["poster"][0].read_bytes()[8:12] == b"WEBP"
    else:
        assert "poster" not in media.files


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="media capability disabled")
def test_recording_retains_last_partial_frame(tmp_path: Path) -> None:
    audio = tmp_path / "audio"
    ffmpeg(["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000", "-t", "0.816", "-f", "wav", str(audio)])
    result = prepare(audio)
    assert result.properties["frames"] == 19
    assert result.properties["audio_samples"] == 39168
