"""Count all the work one step of a worker makes, for tests that compare it at two sizes.

`Pace` counts, while its `counting` block runs, every byte read and written, file opened, synced and
renamed and path looked at through the durable seam (every `Filesystem`, the real one too), every
directory listed and name listed however it is listed, every record decoded, every launcher query
of a launcher given to `launcher`, and every entry read out of a container that `watch` has put a
counting one in the place of. What a delayed trim of the records given to `apart` does in its steps
is counted in `trims`, everything else in `work`. Nothing here measures time.

A counting container counts what is walked through Python's own protocol and the entries that are
asked for one by one. What CPython copies from one set into another without that is not seen.
"""

from __future__ import annotations

import contextlib
import os
from collections import Counter, OrderedDict, deque
from collections.abc import Iterator
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import Filesystem

READ = "bytes_read"
WRITTEN = "bytes_written"
OPENED = "files_opened"
SYNCED = "files_synced"
RENAMED = "files_renamed"
LOOKED = "paths_looked_at"
LISTED = "directories_listed"
NAMES = "names_listed"
DECODED = "records_decoded"
QUERIES = "launcher_queries"
VISITED = "entries_visited"

# the operations of the seam that are counted by one each
_ONCE = {
    "create": OPENED, "open_append": OPENED, "create_temp": OPENED, "open_read": OPENED,
    "fsync": SYNCED, "fsync_dir": SYNCED, "rename": RENAMED, "rename_new": RENAMED,
    "lstat": LOOKED, "stat_at": LOOKED,
}
CONTAINERS = (dict, set, list, deque, OrderedDict, Counter)


class Pace:
    def __init__(self) -> None:
        self.work: Counter[str] = Counter()
        self.trims: Counter[str] = Counter()
        self._into: Counter[str] | None = None  # None: nothing is counted now
        self._classes: dict[type, type] = {}
        self._watched: list[tuple[object, str, object]] = []

    def add(self, what: str, much: int = 1) -> None:
        if self._into is not None and much:
            self._into[what] += much

    @contextlib.contextmanager
    def counting(self) -> Iterator[None]:
        """Count into empty counters what is done while the block runs."""
        import pytest  # a test's to call: the module is imported without it

        self.work.clear()
        self.trims.clear()
        pace = self
        with pytest.MonkeyPatch.context() as patch:

            def once(method, what):
                def counted(fs, *args, **kwargs):
                    pace.add(what)
                    return method(fs, *args, **kwargs)

                return counted

            for name, what in _ONCE.items():
                patch.setattr(Filesystem, name, once(getattr(Filesystem, name), what))

            def read(fs, path, _read=Filesystem.read):
                data = _read(fs, path)
                pace.add(READ, len(data))
                return data

            def read_range(fs, fd, start, stop, _read=Filesystem.read_range):
                data = _read(fs, fd, start, stop)
                pace.add(READ, len(data))
                return data

            def write(fs, fd, data, _write=Filesystem.write):
                pace.add(WRITTEN, len(data))
                _write(fs, fd, data)

            for name, method in (("read", read), ("read_range", read_range), ("write", write)):
                patch.setattr(Filesystem, name, method)
            for name in ("listdir", "scandir"):

                def listed(*args, _list=getattr(os, name), **kwargs):
                    pace.add(LISTED)
                    entries = _list(*args, **kwargs)
                    if isinstance(entries, list):  # `scandir` gives its entries one at a time
                        pace.add(NAMES, len(entries))
                    return entries

                patch.setattr(os, name, listed)
            for name in ("decode", "decode_canonical"):

                def decoded(*args, _decode=getattr(codec, name), **kwargs):
                    pace.add(DECODED)
                    return _decode(*args, **kwargs)

                patch.setattr(codec, name, decoded)
            self._into = self.work
            try:
                yield
            finally:
                self._into = None

    def apart(self, records: Any) -> None:
        """Count what the steps of the delayed trims of `records` do in `trims`."""
        step = getattr(records, "_trim_step", None)
        if step is None:
            return

        def stepped(*args, **kwargs):
            before = self._into
            if before is not None:
                self._into = self.trims
            try:
                return step(*args, **kwargs)
            finally:
                self._into = before

        records._trim_step = stepped

    def launcher(self, launcher: Any) -> None:
        """Count every query and request of `launcher`, a stand-in."""
        for name in ("query", "request"):

            async def asked(*args, _ask=getattr(launcher, name), **kwargs):
                self.add(QUERIES)
                return await _ask(*args, **kwargs)

            setattr(launcher, name, asked)

    # ---- memory --------------------------------------------------------------------------------------

    def watch(self, *holders: object) -> None:
        """Put a counting container in the place of every one that each of `holders` keeps, and of
        those that are kept in these."""
        for holder in holders:
            for name, value in list(vars(holder).items()):
                if type(value) in CONTAINERS:
                    counted = self.counted(value)
                    setattr(holder, name, counted)
                    self._watched.append((holder, name, counted))

    def check_watched(self, most: int = 4) -> None:
        """Every container that `watch` put in is still the one its holder keeps, or one with at most
        `most` entries stands in its place: one that hands over what was gathered in it starts anew."""
        for holder, name, counted in self._watched:
            found = getattr(holder, name)
            assert found is counted or len(found) <= most, f"{name} was replaced, and is not counted"

    def counted(self, value: Any) -> Any:
        """`value` as a container that counts; the containers it holds too."""
        base = type(value)
        made = self._classes.get(base)
        if made is None:
            made = self._classes[base] = self._counting(base)
        if base is deque:
            found = made(value, value.maxlen)
        else:
            found = made(value)
        if isinstance(found, dict):
            for key, entry in list(dict.items(found)):
                # a nested plain dict is a record that may be encoded, except in the judged lines
                if type(entry) in (set, list, deque) or (type(entry) is dict and _keyed_by_bytes(entry)):
                    dict.__setitem__(found, key, self.counted(entry))
        return found

    def _counting(self, base: type) -> type:
        pace = self

        def walking(method):
            def walk(container, *args):
                for entry in method(container, *args):
                    pace.add(VISITED)
                    yield entry

            return walk

        def asked(method):
            def one(container, key, *args):
                found = method(container, key, *args)
                pace.add(VISITED, len(found) if isinstance(key, slice) else 1)
                return found

            return one

        def whole(method):
            def all_of_it(container, *args):
                pace.add(VISITED, len(container) + sum(len(one) for one in args if hasattr(one, "__len__")))
                return method(container, *args)

            return all_of_it

        class View:
            def __init__(self, container, method) -> None:
                self.container, self.method = container, method

            def __len__(self) -> int:
                return len(self.container)

            def __iter__(self):
                return walking(lambda container: iter(self.method(container)))(self.container)

            def __reversed__(self):
                return walking(lambda container: reversed(self.method(container)))(self.container)

        methods: dict[str, Any] = {"__iter__": walking(base.__iter__)}
        if hasattr(base, "__reversed__"):
            methods["__reversed__"] = walking(base.__reversed__)
        for name in ("__getitem__", "get", "pop"):
            if hasattr(base, name) and not (name == "pop" and base in (list, set, deque)):
                methods[name] = asked(getattr(base, name))
        if base in (list, deque):
            methods["__contains__"] = whole(base.__contains__)
            methods["index"] = whole(base.index)
        else:
            methods["__contains__"] = asked(base.__contains__)
        if base is set:
            for name in (
                "__or__", "__ror__", "__and__", "__rand__", "__sub__", "__rsub__", "__xor__", "union",
                "intersection", "difference", "symmetric_difference", "copy",
            ):
                methods[name] = whole(getattr(base, name))
        if issubclass(base, dict):
            for name in ("keys", "values", "items"):
                methods[name] = lambda container, method=getattr(base, name): View(container, method)
            methods["copy"] = whole(base.copy)
        return type(f"Counted{base.__name__}", (base,), methods)


def _keyed_by_bytes(entry: dict) -> bool:
    return bool(entry) and all(isinstance(key, bytes) for key in entry)
