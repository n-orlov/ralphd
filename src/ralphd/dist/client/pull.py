"""``artifacts pull`` and ``show`` (PRD G.1, E.4): a file of a run, whole and of one version, or nothing.

A download that is cut goes on where it was with ``Range`` and ``If-Range`` on the first answer's
``ETag``; a ``200`` in answer to that is another version, or a controller that takes no range, and the
file starts again. A ``206`` is taken only when it says that same tag, is the range that was asked for, of
the first answer's length, and its body exactly that and whole; one that says neither a length nor chunks
must also come to the end of its connection. `pull` writes beside each destination and
renames into place what came whole, and never outside the directory it was given, whatever names the
controller lists."""

from __future__ import annotations

import io
import os
import re
import secrets
import time
from collections.abc import Callable
from email.message import Message
from http.client import HTTPResponse, parse_headers
from typing import Any, BinaryIO
from urllib.parse import quote

from ralphd.dist.client.failure import REFUSED, UNREACHABLE, Failed, Refusal
from ralphd.dist.client.session import Session

# attempts in a row that bring nothing further before the download is given up
ATTEMPTS = 12
# and in all, which only a file that changes again and again comes to
MOST_ATTEMPTS = 100
FIRST_DELAY = 0.1
MOST_DELAY = 2.0
CHUNK = 1 << 16
_STRONG = re.compile(r'"[\x21\x23-\x7e\x80-\xff]*"\Z')
# a number may begin with any count of zeros; what has more digits after them is no file's length
_NUMBER = r"0*([0-9]{1,19})"
# the unit's name in any case, and a `*` where the whole length is left unsaid
_RANGE = re.compile(rf"(?i:bytes) {_NUMBER}-{_NUMBER}/(?:{_NUMBER}|\*)\Z")
_LENGTH = re.compile(rf"{_NUMBER}\Z")
# the lines of a body in chunks, by the grammar of RFC 9112. Before a chunk: its size, and extensions, which
# mean nothing here, each a name and perhaps a value. After the last one: fields, and lines that go on a field
_TOKEN = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+"
_QUOTED = rb'"(?:[\t !\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\t\x20-\x7e\x80-\xff])*"'
_EXTENSION = rb"[ \t]*;[ \t]*" + _TOKEN + rb"(?:[ \t]*=[ \t]*(?:" + _TOKEN + rb"|" + _QUOTED + rb"))?"
_CHUNK = re.compile(rb"0*([0-9A-Fa-f]{1,16})(?:" + _EXTENSION + rb")*\r\n\Z")
_VALUE = rb"[\t\x20-\x7e\x80-\xff]*\r\n\Z"
_FIELD = re.compile(_TOKEN + rb":" + _VALUE)
_FOLDED = re.compile(rb"[ \t]" + _VALUE)
_FOLD = re.compile(r"\r?\n[ \t]+")
MOST_LINE = 1 << 16
MOST_TRAILERS = 100
# control characters, and the halves of pairs, which are no part of a file's name
_UNUSABLE = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


class _Cut(Exception):
    pass


def download(session: Session, path: str, out: BinaryIO, sleep: Callable[[float], None] = time.sleep) -> int:
    """Write the file at `path` into `out`, which is empty, and say how long it is."""
    etag = total = None
    have = furthest = attempts = in_all = 0
    delay = FIRST_DELAY
    while True:
        headers = {"Connection": "close"}  # so that what follows a body is seen
        if have and etag is not None:
            headers |= {"Range": f"bytes={have}-", "If-Range": etag}
        else:
            have = 0
            out.seek(0)
            out.truncate()
        resumed = "Range" in headers
        try:
            answer = session.open(path, headers)
            if answer.status == 206 and resumed:
                length = _ranged(answer, etag, have, total)
            elif answer.status == 200:
                length = total = _length(answer)
                etag = _tag(answer)
                have = 0
                out.seek(0)
                out.truncate()
            else:
                raise session.refused(answer)
            try:
                have += _body(answer, length, out)
            except _Cut as cut:
                have += cut.args[0]
                if answer.status == 206:
                    raise _fault("sent a part that is shorter than its range") from None
            else:
                return have
            finally:
                session.close()
            failed = Failed(UNREACHABLE, f"{session.target.address} cut the download")
        except Failed as raised:
            session.close()
            if isinstance(raised, _Fault) or raised.code != UNREACHABLE:
                raise
            if isinstance(raised, Refusal) and not _waits(raised, in_all):
                raise
            failed = raised
        in_all += 1
        if have > furthest:
            furthest, attempts, delay = have, 0, FIRST_DELAY
        attempts += 1
        if attempts >= ATTEMPTS or in_all >= MOST_ATTEMPTS:
            raise failed
        sleep(delay)
        delay = min(delay * 2, MOST_DELAY)


def _waits(refused: Refusal, cuts: int) -> bool:
    """Whether to ask again after `refused`: a controller that is busy, or one whose node was lost while
    the file was being read. A node that was away all along is not waited for."""
    return refused.status == 503 and (cuts > 0 or refused.document.get("reason") == "busy")


class _Fault(Failed):
    """An answer that is wrong, which asking again would not make right."""


def _fault(what: str) -> _Fault:
    return _Fault(UNREACHABLE, f"the controller {what}: the file is not taken")


def _said(headers: Message, name: str) -> list[str]:
    """What each header `name` of an answer says, without the blanks that may stand around a value, and
    with one for each place where it goes on in another line."""
    return [_FOLD.sub(" ", value).strip(" \t") for value in headers.get_all(name) or []]


def _length(answer: HTTPResponse) -> int:
    said = _said(answer.headers, "Content-Length")
    found = _LENGTH.match(said[0]) if len(said) == 1 else None
    if found is None or _said(answer.headers, "Transfer-Encoding"):
        raise _fault("did not say how long the body is")
    return int(found[1])


def _tag(answer: HTTPResponse) -> str | None:
    """The one strong entity tag that the answer says its file has; None when it says none, or several."""
    said = _said(answer.headers, "ETag")
    return said[0] if len(said) == 1 and _STRONG.match(said[0]) else None


def _ranged(answer: HTTPResponse, etag: str | None, have: int, total: int | None) -> int:
    """The length of a ``206`` that is what was asked: all from `have` of the version `etag` of a file of
    `total` bytes. The range says how long the body is, so that a ``Content-Length`` may be left out, as it
    is when something on the way sends the body in chunks."""
    if answer.headers.get_payload():  # a line that is no header, and all after it: another tag may be there
        raise _fault("sent a part whose head is not well formed")
    if _tag(answer) != etag:
        raise _fault("sent a part without the entity tag of the version it was to go on with")
    said = _said(answer.headers, "Content-Range")
    found = _RANGE.match(said[0]) if len(said) == 1 else None
    if found is None:
        raise _fault("sent a part without one well formed Content-Range")
    start, end = int(found[1]), int(found[2])
    if start != have:
        raise _fault("sent a part from another place than the one asked for")
    if total is None or (found[3] is not None and int(found[3]) != total):
        raise _fault("sent a part of a file of another length")
    if end != total - 1:
        raise _fault("sent another part than the one asked for")
    coding = [value.lower() for value in _said(answer.headers, "Transfer-Encoding")]
    if coding not in ([], ["chunked"]):
        raise _fault("sent a part in a transfer coding that was not asked for")
    if _said(answer.headers, "Content-Length") and _length(answer) != end - start + 1:
        raise _fault("sent a part whose length is not its range's")
    return end - start + 1


class _Chunks:
    """The body of a ``206`` that is sent in chunks. ``http.client`` would take one whose end is missing for
    whole. Here it ends only with the chunk of size zero and the empty line after the trailers, and what is
    cut or malformed before that is a fault."""

    def __init__(self, stream: BinaryIO, etag: str | None) -> None:
        self.stream = stream
        self.etag = etag
        self.left: int | None = None  # of the chunk that is read; None before the first
        self.ended = False

    def read1(self, most: int) -> bytes:
        if not self.left and not self.ended:
            self._next()
        if self.ended:
            return b""
        part = self.stream.read1(min(most, self.left))
        if not part:
            raise _fault("cut a part that it sent in chunks")
        self.left -= len(part)
        return part

    def _line(self) -> bytes:
        line = self.stream.readline(MOST_LINE)
        if not line.endswith(b"\r\n"):
            raise _fault("sent a part whose chunks are cut or malformed")
        return line

    def _next(self) -> None:
        if self.left is not None and self._line() != b"\r\n":
            raise _fault("sent a part whose chunks are malformed")
        found = _CHUNK.match(self._line())
        if found is None:
            raise _fault("sent a part whose chunks are malformed")
        self.left = int(found[1], 16)
        if self.left:
            return
        lines: list[bytes] = []
        while (line := self._line()) != b"\r\n":
            if not (_FIELD.match(line) or (lines and _FOLDED.match(line))):
                raise _fault("sent a part whose trailers are malformed")
            lines.append(line)
            if len(lines) == MOST_TRAILERS:
                raise _fault("sent a part that does not end")
        trailers = parse_headers(io.BytesIO(b"".join(lines) + line))
        if _said(trailers, "ETag") not in ([], [self.etag]):
            raise _fault("sent a part that ends with another entity tag")
        self.ended = True


def _body(answer: HTTPResponse, length: int, out: BinaryIO) -> int:
    """Copy the body's `length` bytes to `out`. ``_Cut`` of how many came when not all did, or when chunks
    did not come to their end. Nothing may follow them: the connection was asked to be closed after them.
    Where the answer says neither a length nor chunks, the connection's end is the body's, and is read."""
    came = 0
    chunked = bool(_said(answer.headers, "Transfer-Encoding"))
    ends_with_connection = not chunked and not _said(answer.headers, "Content-Length")
    stream = _Chunks(answer.fp, _tag(answer)) if chunked else answer.fp
    while came < length:
        try:
            part = stream.read1(min(CHUNK, length - came))
        except OSError:
            part = b""
        if not part:
            raise _Cut(came)
        out.write(part)
        came += len(part)
    try:
        more = stream.read1(1)
    except OSError:
        if chunked:
            raise _Cut(came) from None
        if ends_with_connection:
            raise _fault("did not end a part that it sent without its length") from None
        more = b""  # the body is whole by its length, however the connection ends
    if more:
        raise _fault("sent more than the body's length")
    return came


def url_of(run: str, name: str) -> str:
    return f"/api/v1/runs/{quote(run, safe='')}/artifacts/{quote(name, safe='/')}"


def parts_of(name: Any) -> list[str]:
    """The parts of an artifact's name, each a file's own name: none leads out of where it is put."""
    parts = name.split("/") if isinstance(name, str) else [""]
    if any(part in ("", ".", "..") or _UNUSABLE.search(part) for part in parts):
        raise Failed(REFUSED, "an artifact's name would lead out of the destination: nothing was pulled")
    return parts


def names_of(session: Session, run: str) -> list[dict[str, Any]]:
    """The run's artifacts as the controller lists them."""
    pages = session.pages(f"/api/v1/runs/{quote(run, safe='')}/artifacts")
    return [item for page in pages for item in page]


def pull(session: Session, run: str, destination: str) -> list[dict[str, Any]]:
    """Each artifact of `run` under `destination`, by its name there, and what was written."""
    listed = [item.get("name") if isinstance(item, dict) else None for item in names_of(session, run)]
    wanted = [(name, parts_of(name)) for name in listed]
    os.makedirs(destination, exist_ok=True)
    root = os.open(destination, os.O_RDONLY | os.O_DIRECTORY)
    try:
        written = []
        for name, parts in wanted:
            parent = _directory(root, parts[:-1])
            try:
                size = _file(session, url_of(run, name), parent, parts[-1])
            finally:
                os.close(parent)
            written.append({"name": name, "size": size})
        return written
    finally:
        os.close(root)


def _directory(root: int, parts: list[str]) -> int:
    """The directory `parts` below `root`, made where it is not there; no link is followed to it."""
    at = os.dup(root)
    try:
        for part in parts:
            try:
                os.mkdir(part, dir_fd=at)
            except FileExistsError:
                pass
            below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=at)
            os.close(at)
            at = below
    except BaseException:
        os.close(at)
        raise
    return at


def _file(session: Session, path: str, parent: int, name: str) -> int:
    temporary = f".part-{secrets.token_hex(8)}"
    handle = os.open(temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=parent)
    try:
        with os.fdopen(handle, "w+b") as out:
            size = download(session, path, out)
        # a link of the destination's name is replaced, not written through
        os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(temporary, dir_fd=parent)
        except FileNotFoundError:
            pass
    return size
