"""Remove leaked MiniMax control tokens from answer text, never from tool arguments."""

import re

# One match covers either a complete token or the only suffix that could
# become one. The bounds cap lookbehind even for a stream of punctuation.
_OPEN = r"[\[\]<>]{1,16}\s{0,8}"
_CLOSE = r"\s{0,8}[\[\]<>]{1,16}"
_CONTROL = re.compile(_OPEN + "minimax" + _CLOSE, re.IGNORECASE)
_STREAM = re.compile(_CONTROL.pattern + "|" + _OPEN + r"(?:m|mi|min|mini|minim|minima|minimax\s{0,8})?\Z", re.IGNORECASE)


def clean_minimax_content(text: str) -> str:
    return _CONTROL.sub("", text)


class MiniMaxContent:
    """One instance per model response, including each tool round and retry."""

    def __init__(self) -> None:
        self.pending = ""

    def feed(self, text: str) -> str:
        if not text:
            return ""
        text = self.pending + text
        self.pending = ""
        parts = []
        offset = 0
        for match in _STREAM.finditer(text):
            parts.append(text[offset : match.start()])
            offset = match.end()
            if offset == len(text):
                # The closing brackets themselves can span multiple events.
                self.pending = match.group()
        parts.append(text[offset:])
        return "".join(parts)

    def flush(self) -> str:
        text, self.pending = self.pending, ""
        return clean_minimax_content(text)
