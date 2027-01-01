"""The witnesses of ``private_directories``, ``node_names_are_bounded`` and ``journal_lock``: the real
start of each process, with only its serving replaced, and the real admin interface."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import start
from ralphd.dist.launcher import server
from ralphd.dist.lock import try_lock_directory
from ralphd.dist.protocol import codec
from ralphd.dist.worker import start as worker_start
from ralphd.testing.distfake import nominated
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures
from tests.component.distributed import journalled

pytestmark = pytest.mark.component

# bytes, not characters: each is one byte over or exactly at the bound with fewer characters than it
LONG_NODE = "é" * 128
LONG_IDENTITY = "€" * 85 + "x"
FITTING_NODE = "é" * 127 + "x"
FITTING_IDENTITY = "€" * 85


class Processes:
    """The configurations of the three processes under one directory, every directory closed, and
    what each start got to serve."""

    def __init__(self, root: Path, monkeypatch) -> None:
        self.root = root
        self.served: list[str] = []
        for name in ("data", "admin", "sockets", "runs"):
            (root / name).mkdir(mode=0o700)

        async def serving(launcher, socket_path) -> None:
            self.served.append("launcher")

        monkeypatch.setattr(server, "serve_forever", serving)

    async def _controller(self, controller, config, ledger) -> None:
        self.served.append("controller")

    async def _worker(self, worker, config, installation) -> None:
        self.served.append("worker")

    def _written(self, name: str, config: dict) -> str:
        path = self.root / f"{name}.json"
        path.write_bytes(codec.canonical_dumps(config))
        return str(path)

    def controller(self, *flags: str, catalogue: str = "catalogue.db", stores: dict | None = None) -> int:
        """`stores` are the directories of the journal and of the mark, by default those of `catalogue`."""
        config = {
            "listen_host": "127.0.0.1", "listen_port": 0, "catalogue": str(self.root / "data" / catalogue),
            **(stores or journalled.directories(self.root / "data" / catalogue)),
            "admin_socket": str(self.root / "admin" / "s"), "heartbeat_interval": 5, "heartbeat_deadline": 15,
            "auth": "none", "node_auth": "none",
        }
        return start.main([*flags, self._written("controller", config)], serve=self._controller)

    def worker(self, *flags: str, state: str = "state", run_root: str = "worker-runs", node: str = "node-a") -> int:
        config = {
            "node": node, "controller_url": "ws://127.0.0.1:9", "state_dir": str(self.root / state),
            "run_root": str(self.root / run_root), "launcher_socket": str(self.root / "sockets" / "l"),
            "heartbeat_interval": 5, "heartbeat_deadline": 15, "backoff_base": 1, "backoff_ceiling": 30,
            "retransmit_interval": 2,
        }
        return worker_start.main([*flags, self._written("worker", config)], serve=self._worker)

    def launcher(self) -> int:
        config = {
            "socket": str(self.root / "sockets" / "l"), "run_root": str(self.root / "runs"),
            "engine_command": ["engine"], "launch_timeout": 10,
        }
        return server.main([self._written("launcher", config)])

    def tree(self) -> dict[str, tuple[int, bytes | None]]:
        """Everything the starts may have opened or created: the configurations apart."""
        return {
            str(path.relative_to(self.root)): (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
            for path in self.root.rglob("*")
            if not (path.parent == self.root and path.suffix == ".json")
        }


# variant -> the process, the directory opened for its start, and the directory opened for its `--init`
PAIRS: dict[str, tuple[str, str, str | None]] = {
    "controller_catalogue": ("controller", "data", "data"),
    "controller_admin_socket": ("controller", "admin", "admin"),
    "worker_state": ("worker", "state", "fresh-state"),
    "worker_run_root": ("worker", "worker-runs", "fresh-runs"),
    "worker_launcher_socket": ("worker", "sockets", "sockets"),
    "launcher_socket": ("launcher", "sockets", None),
    "launcher_run_root": ("launcher", "runs", None),
}


def _anothers(patch: pytest.MonkeyPatch, directory: Path) -> None:
    """Make `directory` read as another user's: no test can give one away."""
    real = os.stat

    def stat(path, *args, **kwargs):
        found = real(path, *args, **kwargs)
        if path != str(directory):
            return found
        fields = list(found)
        fields[4] = found.st_uid + 1  # st_uid
        return os.stat_result(fields)

    patch.setattr(os, "stat", stat)


@pytest.mark.parametrize("variant", list(PAIRS))
def test_guard_private_directories(short, capsys, monkeypatch, variant: str) -> None:  # noqa: F811
    """Refusal: a directory open to group or others, or another user's, at a start and at ``--init``."""
    process, started, initialised = PAIRS[variant]
    one = Processes(short, monkeypatch)
    assert one.controller("--init") == 0
    assert one.worker("--init") == 0
    run = getattr(one, process)
    forms = {"start": (run, short / started)}
    if initialised is not None:
        fresh = {
            "controller": {"catalogue": "fresh.db"},
            "worker": {"state": "fresh-state", "run_root": "fresh-runs"},
        }[process]
        if initialised.startswith("fresh-"):
            (short / initialised).mkdir(mode=0o700)
        forms["init"] = (lambda: run("--init", **fresh), short / initialised)
    capsys.readouterr()

    answers, expected = {}, {}
    with nominated.transition():
        for form, (call, directory) in forms.items():
            for opened in ("group", "others", "anothers"):
                with monkeypatch.context() as patch:
                    if opened == "anothers":
                        _anothers(patch, directory)
                    else:
                        directory.chmod({"group": 0o750, "others": 0o705}[opened])
                    before = one.tree()
                    status = call()
                    named = f"{process}: directory_not_private: {directory} " in capsys.readouterr().err
                    answers[form, opened] = (status, named, one.tree() == before)
                    expected[form, opened] = (start.EXIT_REFUSED, True, True)
                    directory.chmod(0o700)

    assert (answers, one.served) == (expected, []), (
        "refusal: a directory open to others or another user's was not refused directory_not_private"
    )

    assert run() == 0, capsys.readouterr().err  # closed again, the same start goes through
    assert one.served == [process]


@pytest.mark.parametrize("variant", ["a_byte_too_long"])
def test_guard_node_names_are_bounded(short, capsys, monkeypatch, variant: str) -> None:  # noqa: F811
    """Refusal: a node name or an identity of 256 bytes, wherever one is taken."""
    assert [len(name.encode()) for name in (LONG_NODE, LONG_IDENTITY, FITTING_NODE, FITTING_IDENTITY)] == [
        256, 256, 255, 255,
    ]
    one = Processes(short, monkeypatch)
    assert one.worker("--init") == 0
    served = Served(short)
    record = short / "state" / worker_start.IDENTITY_FILE
    marker = short / "worker-runs" / ".installation"
    identity = record.read_bytes()

    def identified(name: str) -> None:
        for path in (record, marker):
            path.write_bytes(codec.canonical_dumps({"identity": name}))

    try:
        capsys.readouterr()
        with nominated.transition():
            replies = [
                served.ask("register", node=LONG_NODE, identity="inst-a"),
                served.ask("register", node="node-a", identity=LONG_IDENTITY),
                served.ask("submit", run="run-1", payload={}, node=LONG_NODE),
            ]
            configured = [
                (one.worker(*flags, state=state, node=LONG_NODE), "worker: bad config: node is " in capsys.readouterr().err)
                for flags, state in ((("--init",), "long-state"), ((), "state"))
            ]
            identified(LONG_IDENTITY)
            kept = (one.worker(), "worker: installation_missing: " in capsys.readouterr().err)

        assert (replies, configured, kept, one.served) == (
            [refused("bad_request", 400)] * 3,
            [(worker_start.EXIT_BAD_CONFIG, True)] * 2,
            (worker_start.EXIT_REFUSED, True),
            [],
        ), "refusal: a name of 256 bytes was not refused bad_request"
        assert not (short / "long-state").exists()
        assert served.rows("SELECT * FROM nodes") + served.rows("SELECT * FROM jobs") == []

        assert served.ask("register", node=FITTING_NODE, identity=FITTING_IDENTITY) == {
            "ok": True, "node": FITTING_NODE,
        }
        assert served.ask("submit", run="run-1", payload={}, node=FITTING_NODE)["ok"] is True
        identified(FITTING_IDENTITY)
        assert one.worker(node=FITTING_NODE) == 0, capsys.readouterr().err
        record.write_bytes(identity)
        marker.write_bytes(identity)
        assert one.worker("--init", state="fit-state", run_root="fit-runs", node=FITTING_NODE) == 0
        assert one.served == ["worker"]
    finally:
        served.conn.close()


@pytest.mark.parametrize("variant", ["a_second_controller_on_the_journal"])
def test_guard_journal_lock(short, capsys, monkeypatch, variant: str) -> None:  # noqa: F811
    """Refusal: beside a controller that holds the journal, another with a catalogue of its own."""
    one = Processes(short, monkeypatch)
    stores = {"journal_dir": str(short / "journal"), "marks_dir": str(short / "marks")}
    assert one.controller("--init", stores=stores) == 0
    capsys.readouterr()

    with try_lock_directory(stores["journal_dir"]):
        before = one.tree()
        with nominated.transition():
            status = one.controller("--init", catalogue="other.db", stores=stores)
        named = "controller: controller_locked: " in capsys.readouterr().err
        unchanged = one.tree() == before

    assert (status, named, unchanged) == (start.EXIT_REFUSED, True, True), (
        "refusal: a second controller on the journal was not refused controller_locked"
    )
