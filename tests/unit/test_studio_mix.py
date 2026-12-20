"""Exercise the real local codecs, including sub-frame edges and resource cleanup."""

import shutil
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
from PIL import Image

from api.media.studio_codec import ffmpeg, local_input, prepare, probe
from api.media.studio_handoff import Media, budget
from api.media.studio_mix import needs_premix, premix
from api.media.studio_protocol import Audio, Clip, Cut, Shot, Take
from api.media.studio_render import render
from api.media.studio_script import MAX_FRAMES, TICK, Line, Script, StudioError, Voice
from api.media.studio_sound import Sound, sounds

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="media capability disabled")


def _key() -> str:
    return uuid4().hex


def test_mix_budget_depends_on_delay_and_number_of_inputs() -> None:
    line = Sound("source", 0, 0, 48000, 100)
    assert not needs_premix([line])
    assert needs_premix([line] * 17)
    assert needs_premix([Sound("source", 600 * 48000, 0, 5, 100)])


def test_many_dialogue_clips_with_sound_bed(tmp_path: Path) -> None:
    music, still = _key(), _key()
    song = tmp_path / "song"
    ffmpeg(["-f", "lavfi", "-i", "sine=frequency=311:sample_rate=48000", "-t", "4.5", "-f", "wav", str(song)])
    source = prepare(song).files["proxy"][0]
    picture = tmp_path / "picture.png"
    with Image.new("RGB", (112, 72), "#393c45") as image:
        image.save(picture)
    shot = Shot(id=_key(), title="A", takes=[Take(id=_key(), asset_id=still)])
    lines = [Line(id=_key(), start=2400 * i + 213, end=2400 * i + 2311, text=f"Line {i}", voice=Voice(asset_id=music, in_sample=47 * i, samples=2015, volume=150)) for i in range(80)]
    doc = Cut(
        shots=[shot],
        clips=[Clip(id=_key(), shot_id=shot.id, take_id=shot.takes[0].id, frames=96, script=Script(lines=lines))],
        audio=[Audio(id=_key(), asset_id=music, track="a1", start=0, in_frame=1, frames=96, volume=35)],
    )
    files = {music: source, still: picture}
    budget(doc, "review", {k: Media({}, {"proxy": {"bytes": f.stat().st_size}}) for k, f in files.items()})
    length = doc.duration() * TICK
    assert len(sounds(doc)) == 81
    samples = np.frombuffer(ffmpeg([*local_input(source, "mov"), "-c:a", "pcm_f32le", "-f", "f32le", "-"]), dtype="<f4").reshape((-1, 2))
    expected = samples[TICK : TICK + length] * 0.35
    for i, line in enumerate(lines):
        expected[line.start : line.start + 2015] += samples[47 * i : 47 * i + 2015] * 1.5
    with premix(tmp_path, sounds(doc), files, length, lambda: None) as bus:
        assert bus.stat().st_size == length * 8
        np.testing.assert_allclose(np.fromfile(bus, dtype="<f4").reshape((-1, 2)), expected, atol=1e-6)
    assert not bus.exists()
    output = render(doc, tmp_path, files, {}, lambda: None)
    streams = {s["codec_type"]: s for s in probe(output, "mov")["streams"]}
    assert streams["audio"]["duration_ts"] == length
    assert int(streams["video"]["nb_frames"]) == 96
    assert streams["subtitle"]["codec_name"] == "mov_text"
    assert (tmp_path / "captions.srt").read_text().count("-->") == 80
    assert not list(tmp_path.glob("mix-*"))


def test_cancel_and_invalid_duration_leave_no_scratch(tmp_path: Path) -> None:
    def cancel() -> None:
        raise StudioError("job_interrupted")

    line = Sound("key", 0, 0, 4096, 25)
    for length, code in [(4096, "job_interrupted"), (4095, "invalid_sound"), (MAX_FRAMES * TICK + 1, "delivery_limit")]:
        with pytest.raises(StudioError, match=code), premix(tmp_path, [line], {}, length, cancel):
            pytest.fail("invalid or cancelled mixes cannot reach mux")
    assert not list(tmp_path.iterdir())
