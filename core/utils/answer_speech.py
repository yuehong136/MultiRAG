"""An answer read aloud while it is still being written, for the dialog and Canvas streams."""

import asyncio
import re
from collections import deque
from collections.abc import AsyncIterator, Iterator
from threading import Event
from types import TracebackType
from typing import Self

from anyio import CancelScope

from core.utils.tts_cache import TTSModel, synthesize_with_cache

# The most one call is given, in characters.
_CALL_CHARACTERS = 500
# A sentence shorter than this waits for the next one. One longer than this is cut where it stands: with the piece
# of the answer that comes next it would no longer fit in a call.
_SHORT_SENTENCE = 16
_LONG_SENTENCE = 400
# Not after a digit: the full stop in "2. Then" numbers a list.
_SENTENCE_END = re.compile(r"""(?<![.!?…\d])[.!?…]++["'”’)\]]*+\s|[。！？]+["'”’」』）】]*|\n""")
_THINK_MARKER = re.compile(r"(</?think>)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0B-\x0C\x0E-\x1F\x7F]")
_EMOJI = re.compile("[\U0001f600-\U0001f64f\U0001f300-\U0001f5ff\U0001f680-\U0001f6ff\U0001f1e0-\U0001f1ff\U00002700-\U000027bf\U0001f900-\U0001f9ff\U0001fa70-\U0001faff\U0001fad0-\U0001faff]+")


_SPEECH_TAG = re.compile(r"""<(/?)([a-z][a-z0-9:_-]*)(?:\s(?:"[^"]*"|'[^']*'|[^"'<>])*+)?/?>""", re.IGNORECASE | re.ASCII)
_PARTIAL_THOUGHT = re.compile(r"</?(?:t(?:h(?:i(?:n(?:k)?)?)?)?)?\Z", re.IGNORECASE)


def _speech_markup(text: str, *, streaming: bool = False) -> str | None:
    """Strip matched markup. A lone <value> in an expression is still answer text."""
    if "<" not in text:
        return text
    tags = list(_SPEECH_TAG.finditer(text))
    opened: dict[str, list[int]] = {}
    remove: set[int] = set()
    for index, tag in enumerate(tags):
        name = tag[2].lower()
        if tag[0].endswith("/>") or name in {"br", "hr"}:
            remove.add(index)
        elif not tag[1]:
            opened.setdefault(name, []).append(index)
        elif opened.get(name):
            remove.add(opened[name].pop())
            remove.add(index)
    if streaming and (any(opened.values()) or text.rfind("<") > text.rfind(">")):
        return None
    parts: list[str] = []
    cursor = 0
    for index, tag in enumerate(tags):
        if index in remove:
            parts.append(text[cursor : tag.start()])
            if tag[2].lower() in {"br", "hr"}:
                parts.append(" ")
            cursor = tag.end()
    parts.append(text[cursor:])
    return "".join(parts)


def clean_tts_text(text: str) -> str:
    """What is read aloud of a text: the answer without what the model thought, in one line, as far as one call goes."""
    speech = SpeechText(None)
    speech.take_in(text)
    text = speech.rest()
    text = text.encode("utf-8", "ignore").decode("utf-8", "ignore")
    text = _EMOJI.sub("", _CONTROL.sub("", text))
    return re.sub(r"\s+", " ", text).strip()[:_CALL_CHARACTERS]


class SpeechText:
    """Which part of an answer is to be read aloud next, while the answer comes in.

    Most models are given the answer as it comes, as soon as more than ``over`` characters wait. A model that reads
    whole texts opens a session for every call, and is given whole sentences. What the model thinks is not read.
    """

    def __init__(self, tts_mdl: TTSModel | None, *, over: int = 0) -> None:
        self._by_sentence = bool(getattr(getattr(tts_mdl, "mdl", None), "reads_whole_text", False))
        self._over = over
        self._waiting = ""
        self._thinking = False
        self._partial = ""

    def take_in(self, text: str) -> None:
        """The next piece of the answer, or a marker of where the model starts or stops thinking."""
        text, self._partial = self._partial + text, ""
        if partial := _PARTIAL_THOUGHT.search(text):
            self._partial = partial.group()
            text = text[: partial.start()]
        for part in _THINK_MARKER.split(text):
            marker = part.lower()
            if marker == "<think>":
                self._thinking = True
                if self._waiting:
                    # What was said before the thought does not run on into what is said after it.
                    self._waiting += "\n"
            elif marker == "</think>":
                if not self._thinking:
                    # Some models only mark the end: what came before was the thought.
                    self._waiting = ""
                self._thinking = False
            elif not self._thinking:
                self._waiting += part

    def due(self, text: str) -> str:
        """Take in the next piece of the answer; what is to be read now, which may be nothing."""
        self.take_in(text)
        # A provider may split a tag or a matched pair between tokens.
        # Bound the lookahead for ordinary text containing comparisons.
        spoken = _speech_markup(self._waiting, streaming=len(self._waiting) <= _LONG_SENTENCE)
        if spoken is None:
            return ""
        self._waiting = spoken
        cut = len(self._waiting)
        if self._by_sentence:
            ends = [end.end() for end in _SENTENCE_END.finditer(self._waiting) if end.end() >= _SHORT_SENTENCE]
            if ends:
                cut = ends[-1]
            elif cut <= _LONG_SENTENCE:
                return ""
        elif cut <= self._over:
            return ""
        ready, self._waiting = self._waiting[:cut], self._waiting[cut:]
        return ready

    def rest(self) -> str:
        """What is still to be read when the answer is complete."""
        rest = self._waiting + ("" if self._thinking else self._partial)
        self._waiting = self._partial = ""
        return _speech_markup(rest) or ""


async def read_aloud(tts_mdl: TTSModel | None, text: str) -> str | None:
    """The sound of a text as hex, or ``None``, made in a worker thread while the event loop serves others.

    ``tts_mdl`` must not hold a session of the caller's. A listener that leaves cancels the caller: the synthesis then
    stops at its next piece of sound and closes what it opened, and the caller goes on once that is done.
    """
    text = clean_tts_text(text) if tts_mdl else ""
    if not text:
        return None
    left = Event()
    work = asyncio.ensure_future(asyncio.to_thread(synthesize_with_cache, tts_mdl, text, left))
    try:
        return await asyncio.shield(work)
    finally:
        if not work.done():
            left.set()
            with CancelScope(shield=True):
                await asyncio.wait({work})


class Voice:
    """Reads an answer aloud beside the stream that writes it, so that the text does not wait for the sound.

    The readings are made one after another, in the order they were asked for. The stream passes on the sounds that are
    ``ready`` between two pieces of text, and the ``rest`` of them before it ends. A stream that ends earlier, because
    its listener has left or it failed, stops the reading that is being made and begins none of the others.
    """

    def __init__(self, tts_mdl: TTSModel | None) -> None:
        self._tts_mdl = tts_mdl
        self._readings: deque[asyncio.Task[str | None]] = deque()
        # Whoever waits for it first has it first.
        self._turn = asyncio.Lock()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, kind: type[BaseException] | None, error: BaseException | None, trace: TracebackType | None) -> None:
        if self._readings:
            for reading in self._readings:
                reading.cancel()
            with CancelScope(shield=True):
                await asyncio.wait(self._readings)

    def read(self, text: str) -> None:
        """Have a text read after those before it. Without a model nothing is read."""
        if self._tts_mdl and text:
            self._readings.append(asyncio.create_task(self._reading(text)))

    async def _reading(self, text: str) -> str | None:
        async with self._turn:
            return await read_aloud(self._tts_mdl, text)

    def ready(self) -> Iterator[str]:
        """The sounds that are made by now, as hex."""
        while self._readings and self._readings[0].done():
            if sound := self._readings.popleft().result():
                yield sound

    async def rest(self) -> AsyncIterator[str]:
        """All the other sounds, each as soon as it is made."""
        while self._readings:
            await asyncio.wait({self._readings[0]})
            for sound in self.ready():
                yield sound
