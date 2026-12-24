"""Raw speech as the audio formats of OpenAI's Speech API, encoded as it is spoken.

The formats, their content types and the way an unfinished WAV file states its length are those of OpenAI's own
endpoint, which encodes with FFmpeg as well (recorded on 2026-12-24).
"""

import io
import struct
import threading
from fractions import Fraction
from typing import TYPE_CHECKING, Any

from common.realtime_speech import SAMPLE_RATE

if TYPE_CHECKING:
    from av.container import OutputContainer

DEFAULT_FORMAT = "mp3"
CONTENT_TYPES: dict[str, str] = {
    "mp3": "audio/mpeg",
    "opus": "audio/opus",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "pcm": "audio/pcm",
}
# Codec, container, its options, and the bit rate. An MP3 begins with sound, without the header that states a length
# nobody knows yet, so that files put end to end play as one. Opus pages are kept short, or a player would wait a second for each.
_ENCODERS: dict[str, tuple[str, str, dict[str, str], int | None]] = {
    "mp3": ("libmp3lame", "mp3", {"write_xing": "0", "id3v2_version": "0"}, 128_000),
    "opus": ("libopus", "ogg", {"page_duration": "20000"}, 64_000),
    "aac": ("aac", "adts", {}, 128_000),
    "flac": ("flac", "flac", {}, None),
}
_UNKNOWN_LENGTH = 0xFFFFFFFF


def _wav_header() -> bytes:
    """A header for sound of a length not known yet: 16-bit mono."""
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", _UNKNOWN_LENGTH, b"WAVE", b"fmt ", 16, 1, 1, SAMPLE_RATE, 2 * SAMPLE_RATE, 2, 16, b"data", _UNKNOWN_LENGTH)


class _Written(io.RawIOBase):
    """Where the encoder writes: what it wrote since the last look."""

    def __init__(self) -> None:
        self._held = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        self._held += data
        return len(data)

    def take(self) -> bytes:
        taken = bytes(self._held)
        self._held.clear()
        return taken


class SoundEncoder:
    """Turns 16-bit mono PCM at the service's rate into one of ``CONTENT_TYPES``, piece by piece.

    Encoding is work for a thread. One that is closed meanwhile waits for that thread, and makes nothing any more.
    """

    def __init__(self, response_format: str = DEFAULT_FORMAT) -> None:
        self._format = response_format
        self._started = self._closed = False
        self._alone = threading.Lock()
        # Half a sample, when a piece ended in the middle of one.
        self._odd = b""
        self._samples = 0
        self._written = _Written()
        self._container: OutputContainer | None = None
        self._stream: Any = None

    def feed(self, sound: bytes) -> bytes:
        """What these samples add to the file."""
        if self._format == "pcm":
            return sound
        if self._format == "wav":
            header, self._started = b"" if self._started else _wav_header(), True
            return header + sound
        with self._alone:
            sound = self._odd + sound
            whole = len(sound) - len(sound) % 2
            self._odd = sound[whole:]
            if whole and not self._closed:
                self._encode(sound[:whole])
            return self._written.take()

    def finish(self) -> bytes:
        """The end of the file."""
        with self._alone:
            if self._container is not None:
                for packet in self._stream.encode(None):
                    self._container.mux(packet)
                self._let_go()
            return self._written.take()

    def close(self) -> None:
        """Let go of the encoder; a file that was not finished stays unfinished."""
        with self._alone:
            self._closed = True
            self._let_go()

    def _let_go(self) -> None:
        container, self._container, self._stream = self._container, None, None
        if container is not None:
            container.close()

    def _encode(self, sound: bytes) -> None:
        # FFmpeg takes a while to load, and only who needs it waits for it.
        import av

        if self._container is None:
            codec, container, options, bit_rate = _ENCODERS[self._format]
            self._container = av.open(self._written, "w", format=container, options=options)
            self._stream = self._container.add_stream(codec, rate=SAMPLE_RATE, layout="mono")
            if bit_rate is not None:
                self._stream.bit_rate = bit_rate
        frame = av.AudioFrame(format="s16", layout="mono", samples=len(sound) // 2)
        frame.sample_rate, frame.pts, frame.time_base = SAMPLE_RATE, self._samples, Fraction(1, SAMPLE_RATE)
        self._samples += frame.samples
        frame.planes[0].update(sound)
        for packet in self._stream.encode(frame):
            self._container.mux(packet)
