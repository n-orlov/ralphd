"""Count the work a piece of code does on files, for tests that compare it at two sizes.

`CountingFilesystem` counts the files opened and the bytes read and written through the seam.
`counted` adds the directories listed, however they are listed, the names `os.listdir` gives, and the
records and frames decoded, while one piece of code runs. `passes` counts those of a loop that waits
for a state, and `settled` waits for a worker's delayed trims by it. Nothing here measures time.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections import Counter
from collections.abc import Iterator
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import Filesystem

OPENED = "files_opened"
READ = "bytes_read"
LISTED = "directories_listed"
NAMES = "names_listed"
DECODED = "records_decoded"


class CountingFilesystem(Filesystem):
    def __init__(self) -> None:
        self.work: Counter[str] = Counter()

    def create(self, path: str) -> int:
        self.work[OPENED] += 1
        return super().create(path)

    def open_append(self, path: str) -> int:
        self.work[OPENED] += 1
        return super().open_append(path)

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        self.work[OPENED] += 1
        return super().create_temp(directory, name)

    def open_read(self, path: str) -> tuple[int, os.stat_result]:
        self.work[OPENED] += 1
        return super().open_read(path)

    def read(self, path: str) -> bytes:
        data = super().read(path)
        self.work[READ] += len(data)
        return data

    def read_range(self, fd: int, start: int, stop: int) -> bytes:
        data = super().read_range(fd, start, stop)
        self.work[READ] += len(data)
        return data


def passes(most: int, awaited: str) -> Iterator[int]:
    """`next` of it is for each pass of a loop that waits for a state, `awaited`: it fails after `most`."""
    yield from range(most)
    raise AssertionError(f"{most} passes, and still not so: {awaited}")


async def settled(records: Any, most: int = 100_000) -> None:
    """Until no delayed trim of a worker's `records` runs: each takes a step in one or two passes."""
    turn = passes(most, "no delayed trim runs")
    while getattr(records, "_trimming", None):
        next(turn)
        await asyncio.sleep(0)


@contextlib.contextmanager
def counted(fs: CountingFilesystem) -> Iterator[Counter[str]]:
    """The work done while the block runs; the counter is filled when it ends."""
    import pytest  # a test's to call: the module is imported without it

    found: Counter[str] = Counter()
    with pytest.MonkeyPatch.context() as patch:
        for name in ("listdir", "scandir"):

            def listed(*args, _list=getattr(os, name), **kwargs):
                fs.work[LISTED] += 1
                entries = _list(*args, **kwargs)
                if isinstance(entries, list):  # `scandir` gives its entries one at a time
                    fs.work[NAMES] += len(entries)
                return entries

            patch.setattr(os, name, listed)
        decode = codec.decode_canonical

        def decoded(*args, **kwargs):
            fs.work[DECODED] += 1
            return decode(*args, **kwargs)

        patch.setattr(codec, "decode_canonical", decoded)
        before = Counter(fs.work)
        yield found
        found.update(fs.work - before)
