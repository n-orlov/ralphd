"""What the client writes to standard output (PRD G.1). When that is a terminal and ``--raw`` is not given,
every terminal control character in what is written is escaped, so that nothing a run produced moves the
cursor, rewrites a line or sends the terminal a command. Elsewhere the bytes are written as they came."""

from __future__ import annotations

import codecs
import json
import re
import sys
from typing import Any

# C0, DEL, C1, and the surrogate a byte that is no UTF-8 is decoded to; `_TEXT` keeps newlines and tabs
_TEXT = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\udc80-\udcff]")
_FIELD = re.compile("[\x00-\x1f\x7f-\x9f\udc80-\udcff]")
# what `json.dumps` leaves unescaped of them; its own newlines are the document's
_JSON = re.compile("[\x7f-\x9f]")


def _byte(found: re.Match[str]) -> str:
    code = ord(found[0])
    return f"\\x{code - 0xdc00 if code >= 0xdc80 else code:02x}"


def one_line(message: str) -> str:
    """`message`, for standard error, with its control characters escaped: parts of it come from outside."""
    return _FIELD.sub(_byte, message)


class Out:
    """Standard output as one command writes to it."""

    def __init__(self, *, raw: bool = False) -> None:
        self.stream = sys.stdout
        self.escapes = not raw and self.stream.isatty()
        # a character may come in two pieces
        self._decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")

    def _put(self, data: bytes) -> None:
        self.stream.flush()
        self.stream.buffer.write(data)
        self.stream.buffer.flush()

    def _encoded(self, text: str) -> None:
        self._put(text.encode("utf-8", "backslashreplace"))

    def data(self, data: bytes) -> None:
        """The next bytes of what a run produced; `end` follows the last of them."""
        if self.escapes:
            self._encoded(_TEXT.sub(_byte, self._decoder.decode(data)))
        else:
            self._put(data)

    def end(self) -> None:
        if self.escapes:
            self._encoded(_TEXT.sub(_byte, self._decoder.decode(b"", True)))
            self._decoder.reset()

    def text(self, text: str) -> None:
        """A text of several lines, ended with a newline."""
        if self.escapes:
            text = _TEXT.sub(_byte, text)
        self._encoded(text if text.endswith("\n") or not text else text + "\n")

    def field(self, value: Any) -> str:
        """`value` as a part of one line."""
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return _FIELD.sub(_byte, text) if self.escapes else text

    def line(self, text: str) -> None:
        """A line whose parts from elsewhere went through `field`."""
        self._encoded(text + "\n")

    def document(self, document: Any) -> None:
        """A JSON document on one line. Escaped for a terminal it is the same document."""
        text = json.dumps(document, ensure_ascii=False)
        if self.escapes:
            text = _JSON.sub(lambda found: f"\\u{ord(found[0]):04x}", text)
        self._encoded(text + "\n")
