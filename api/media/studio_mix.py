"""Bound dialogue mixing by working memory, never by the number of lines."""

from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from api.media.studio_codec import ffmpeg, local_input
from api.media.studio_script import MAX_FRAMES, RATE, TICK, StudioError
from api.media.studio_sound import Sound

_STRIDE = 2 * 4  # stereo f32le
_BLOCK = RATE * 2


def needs_premix(mix: list[Sound]) -> bool:
    # FFmpeg's adelay needs memory for each silent prefix. Keep the fast
    # in-graph route for small jobs only, including late placements in the sum.
    return len(mix) > 16 or sum(s.start + s.samples for s in mix) > 120 * RATE


@contextmanager
def premix(root: Path, items: list[Sound], files: dict[str, Path], samples: int, check: Callable[[], None]) -> Iterator[Path]:
    """Decode each proxy once. Keep only one source and one sparse stereo bus on disk.

    The validated edit has disjoint intervals on each of A1, A2 and dialogue.
    At most three times the programme duration is summed, even with 10k objects.
    The single AAC encode happens in the final mux, never at a cue boundary.
    """
    import numpy as np

    if not 0 < samples <= MAX_FRAMES * TICK:
        raise StudioError("delivery_limit", 413)
    uses: dict[str, list[Sound]] = defaultdict(list)
    for item in items:
        if not (0 <= item.start < item.start + item.samples <= samples and 0 <= item.offset < item.offset + item.samples <= MAX_FRAMES * TICK):
            raise StudioError("invalid_sound")
        uses[item.asset_id].append(item)
    with TemporaryDirectory(prefix="mix-", dir=root) as folder:
        scratch = Path(folder) / "source.f32"
        bus = Path(folder) / "bus.f32"
        with bus.open("w+b") as output:
            output.truncate(samples * _STRIDE)
            for key, clips in uses.items():
                check()
                end = max(c.offset + c.samples for c in clips)
                ffmpeg(
                    [
                        *local_input(files[key], "mov"),
                        "-map",
                        "0:a:0",
                        "-af",
                        f"atrim=end_sample={end}",
                        "-ar",
                        str(RATE),
                        "-ac",
                        "2",
                        "-c:a",
                        "pcm_f32le",
                        "-f",
                        "f32le",
                        "-fs",
                        str(end * _STRIDE + 65536),
                        str(scratch),
                    ]
                )
                with scratch.open("rb") as source:
                    available = scratch.stat().st_size // _STRIDE
                    for c in clips:
                        # Some video sources end with picture only. Silence
                        # beyond their audio tail must not overwrite other tracks.
                        left = min(c.samples, available - c.offset)
                        source.seek(c.offset * _STRIDE)
                        start = c.start
                        while left > 0:
                            count = min(_BLOCK, left)
                            length = count * _STRIDE
                            offset = start * _STRIDE
                            output.seek(offset)
                            block = np.frombuffer(output.read(length), dtype="<f4")
                            add = np.frombuffer(source.read(length), dtype="<f4")
                            output.seek(offset)
                            output.write((block + add * np.float32(c.volume / 100)).astype("<f4", copy=False).tobytes())
                            start += count
                            left -= count
                            if left:
                                check()
                scratch.unlink()
        check()
        yield bus
