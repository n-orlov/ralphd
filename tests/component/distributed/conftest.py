"""The oracle J5 over every delivery a distributed component test makes to a controller in its own
process: what each delivery commits is the causes `ralphd.testing.distfake.causes` requires of it and
no other (PRD F). A test whose controller commits anything else errors at its teardown.

A delivery is handed over as the link server hands it: a frame of a node's link with the installation
that node is registered with. The two receivers of a message that knows no link's order may be called
alone (`ALONE`).
"""

from __future__ import annotations

import contextlib
import copy
import os
import resource
import time
from typing import Any

import pytest

from ralphd.dist.controller.ledger import Ledger
from ralphd.dist.protocol import seam, upgrade
from ralphd.dist.store import journal, reading
from ralphd.testing.distfake import arrivals, needs
from ralphd.testing.distfake.causes import Causes
from ralphd.testing.distfake.observer import Catalogue, Durable, Observer, counted
from tests.component.distributed import journalled, stores_agree

ALONE = ("apply_hello", "receive_frame")  # of no link, or outside its link's order


def receivers() -> tuple[tuple[object, str, int], ...]:
    """What hands the controller a message: (owner, name, position of the message). Imported when
    asked, for they need `websockets`."""
    from ralphd.dist.controller import assignments, links, manifest_transition

    return (
        (links, "accept_hello", 2),
        (links, "receive", 4),
        (manifest_transition, "apply_hello", 1),
        (assignments, "receive_frame", 4),
    )


class _Followed:
    """One catalogue, the oracle that follows it and what the oracle was told."""

    def __init__(self) -> None:
        self.causes = Causes(Catalogue())
        self.tap: list[dict[str, Any]] = []
        self.controller: object = None
        self.links: dict[str, tuple[int, int]] = {}  # node -> the link and attempt told of

    def write(self, event: str, **fields: Any) -> None:
        self.tap.append({"event": event, "actor": "controller", **fields})

    def follow(self, controller: Any) -> None:
        """Tell of the links as they stand: a test installs and drops some by itself."""
        if controller is not self.controller:
            self.write("process_death")
            self.controller, self.links = controller, {}
        standing = {node: (one.link, one.attempt) for node, one in controller.links.items()}
        for node, (link, attempt) in self.links.items():
            if standing.get(node) != (link, attempt):
                self.write("link_end", node=node, link=link, attempt=attempt)
        for node, (link, attempt) in standing.items():
            if self.links.get(node) != (link, attempt):
                self.write("link_acceptance", node=node, link=link, attempt=attempt)
        self.links = standing


class Judging:
    """J5 over every delivery one test makes to its controllers, whichever receiver it is handed to.

    The catalogue is the delivery's own ledger's. It is read before and after each, so what the test
    commits by itself in between is nobody's delivery. Before, all that the judgement looks at is read
    (`Causes.named`), and after, the causes. `found` keeps what J5 names, but for a delivery made with a
    guard disabled, which is followed and not judged. Every ledger's catalogue counts its transactions, so
    of a delivery that raised it is known which commits were made.
    """

    def __init__(self) -> None:
        self.found: list[str] = []
        self.judged = 0
        # a test that compares the catalogue's files byte for byte stops the count first: it writes too
        self.counting = True
        # a test that measures the pace of many deliveries sets it: the connection the catalogue is read
        # through stays open from one delivery to the next. What is read and judged stays the same
        self.keeping = False
        self._kept: dict[str, Observer] = {}  # by the catalogue's path
        self._followed: dict[str, _Followed] = {}  # by the catalogue's path
        self._paths: dict[int, tuple[object, str]] = {}  # of each ledger, by its id, itself kept alive
        self._inside = False

    def watch(self, patch: pytest.MonkeyPatch) -> None:
        begin = Ledger.__init__

        def opened(ledger, conn, **options) -> None:
            # asked before the ledger bars its connection from all but reading rows
            [path] = [file for _, name, file in conn.execute("PRAGMA database_list") if name == "main"]
            self._paths[id(ledger)] = ledger, os.path.realpath(path)
            begin(ledger, counted(conn, counting=lambda: self.counting), **options)

        patch.setattr(Ledger, "__init__", opened)
        for owner, name, position in receivers():
            patch.setattr(owner, name, self._watched(name, getattr(owner, name), position))

    def _watched(self, name, real, position):
        def receive(*args):
            if self._inside:
                return real(*args)  # passed on by the receiver that is being judged
            self._inside = True
            try:
                return self._judge(name, args, args[position], lambda: real(*args))
            finally:
                self._inside = False

        return receive

    def _judge(self, name: str, args: tuple, message: str | bytes, call):
        ledger = args[0] if name == "apply_hello" else args[1]
        _, path = self._paths[id(ledger)]
        fields = arrivals.fields_of(message) if isinstance(message, str) else {}
        alone = name in ALONE
        one = _Followed() if alone else self._followed.setdefault(path, _Followed())
        if name != "apply_hello":
            one.follow(args[0])
        if alone and type(fields.get("number")) is int:
            fields = {**fields, "number": 1}
        observer = self._kept.pop(path, None) or Observer(path)
        try:
            # a delivery's cost must not grow with the history, or a test of the link's pace measures this
            one.causes.before = observer.catalogue(one.causes.named(fields))
            handed = observer.admission()
            try:
                answer = call()
            except BaseException:
                # judged as a controller's that died in it, and unknown to what follows it here
                last = _Followed()
                last.causes, last.tap = copy.deepcopy(one.causes), [*one.tap]
                last.write("delivery", frame=fields, admission=handed)
                last.write("process_death", admission=observer.admission())
                self._judged(message, last.causes.observe(Durable(observer.causes()), last.tap))
                raise
            one.write("delivery", frame=fields)
            self._judged(message, one.causes.observe(Durable(observer.causes()), one.tap))
        finally:
            if self.keeping:
                self._kept[path] = observer
            else:
                observer.close()
        return answer

    def close(self) -> None:
        for observer in self._kept.values():
            observer.close()

    def _judged(self, message: str | bytes, problems: list[str]) -> None:
        if not seam.disabled_ids():
            self.judged += 1
            self.found += [f"{problem}: {message!r}" for problem in problems]


def _cpu_seconds() -> float:
    """The CPU time of this process and of the children it has waited for."""
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + children.ru_utime + children.ru_stime


@pytest.fixture(autouse=True)
def cpu_time(request):
    """Each item's CPU time, in the junit report beside its wall time. An item that records its own keeps
    that one."""
    started = _cpu_seconds()
    yield
    if all(name != "cpu_seconds" for name, _ in request.node.user_properties):
        request.node.user_properties.append(("cpu_seconds", f"{_cpu_seconds() - started:.2f}"))


@pytest.fixture(scope="package", autouse=True)
def unheard_controllers():
    """The controllers that ran in a child process with no test's watch over them (`outside_every_test`)."""
    with pytest.MonkeyPatch.context() as patch:
        yield from stores_agree.outside_every_test(patch)


@pytest.fixture(autouse=True)
def agreeing_stores(request, monkeypatch, unheard_controllers):
    """The end of every test: each journal and catalogue it leaves agree (P.2.4, `distfake.replay`). A
    test of the stores that makes them disagree on purpose says so (`damaged`)."""
    root = request.getfixturevalue("tmp_path") if "tmp_path" in request.fixturenames else None
    yield from stores_agree.to_the_end(root, monkeypatch)
    assert unheard_controllers() == []


@pytest.fixture
def journals_alone(agreeing_stores):
    """For a test of the journal itself, which makes no catalogue beside it. Elsewhere one is missed."""
    agreeing_stores.journals_alone = True


@pytest.fixture(autouse=True)
def kept_journals(monkeypatch, agreeing_stores):
    """A ledger that a test composes keeps the journal and the mark beside its catalogue."""
    begin, transition = Ledger.__init__, Ledger.transition
    catalogues: dict[int, tuple[object, str]] = {}  # of each ledger, by its id, itself kept alive
    # the journals opened for them, each with the file it was opened on
    writers: list[tuple[journal.Writer, os.stat_result]] = []

    def opened(ledger, conn, **options) -> None:
        [path] = [file for _, name, file in conn.execute("PRAGMA database_list") if name == "main"]
        catalogues[id(ledger)] = ledger, path
        if "records" not in options:
            options["records"] = None  # a connection that the ledger refuses: nothing is kept for it
            if conn.isolation_level is None:
                options["records"] = journalled.records(path, conn)
                writer = options["records"].journal
                writers.append((writer, os.fstat(writer._fd)))
                agreeing_stores.note(journalled.ensure(path)[0], path)
        begin(ledger, conn, **options)

    def planted(ledger, decide):
        _, path = catalogues.get(id(ledger), (ledger, None))
        return transition(ledger, decide if path is None else journalled.says(path, decide))

    monkeypatch.setattr(Ledger, "__init__", opened)
    monkeypatch.setattr(Ledger, "transition", planted)
    read = reading.read

    def caught_up(paths, **given):
        # the product's own start over a catalogue that the test planted rows in
        if paths.journal == journal.path_in(journalled.directories(paths.catalogue)["journal_dir"]):
            with contextlib.suppress(Exception):  # what cannot be read is the start's to refuse
                journalled.catch_up(paths.catalogue)
        return read(paths, **given)

    monkeypatch.setattr(reading, "read", caught_up)
    yield
    # a process that runs thousands of tests keeps no journal open behind them
    for writer, opened_on in writers:
        with contextlib.suppress(OSError):  # a test may have closed it itself
            if os.path.samestat(os.fstat(writer._fd), opened_on):
                os.close(writer._fd)


@pytest.fixture
def launch_grants():
    """`launch_grants(launches, *assignments)`: the right to launch, for a test that composes a worker's
    launches without the controller and the link that give it (`journalled.launch_grant`)."""
    return journalled.launch_grant


# the modules that judge the format marks themselves: nothing is marked for them
_JUDGE_MARKS = frozenset({"test_dist_format_marks", "test_dist_format_value", "test_dist_format_value_kills"})


@pytest.fixture(autouse=True)
def format_marks(request, monkeypatch):
    """A state directory or run root that a test made by hand gets the mark that `--init` would have made
    it with, as the process that keeps it comes to judge it."""
    if request.module.__name__.rpartition(".")[2] in _JUDGE_MARKS or needs.websockets_missing():
        return
    from ralphd.dist.launcher.launcher import Launcher
    from ralphd.dist.worker.records import WorkerRecords

    def marked(directory: str, name: str) -> None:
        path = os.path.join(directory, name)
        if os.path.isdir(directory) and not os.path.lexists(path):
            upgrade.write_mark(path)

    opened, required = Launcher.open, WorkerRecords._require_format

    def open_marked(launcher) -> None:
        marked(os.fspath(launcher.run_root), upgrade.RUN_ROOT_MARK)
        opened(launcher)

    def require_marked(records):
        marked(records.state_dir, upgrade.STATE_MARK)
        return required(records)

    monkeypatch.setattr(Launcher, "open", open_marked)
    monkeypatch.setattr(WorkerRecords, "_require_format", require_marked)


@pytest.fixture(autouse=True)
def judging(kept_journals, monkeypatch):
    """The oracle's watch over the test. A test that shows it at work clears its `found`."""
    one = Judging()
    if not needs.websockets_missing():
        one.watch(monkeypatch)
    yield one
    one.close()
    assert one.found == []
