"""What `ralphctl abort`, `stop` and `rm --force` record of an operator's stop (PRD C):
`operator-stop.json` in the run's control directory, which the job does not mount, written before
the marker in the run directory and removed with the run. The hub's delete is in
`tests/component/hub/test_hub_operator_stop_record.py`."""

from __future__ import annotations

import http.client
import json
import shutil
import types
from datetime import datetime

import pytest

from ralphd.cli import main as cli
from tests.docker_boundary import (
    InProcessCtl,
    add_job_container,
    fake_docker_installed,
    job_container_id,
)
from tests.endpoint_seed import CONTAINER_ID, refusing_port, seed_endpoint
from tests.engine_listener import listening
from tests.hub_inprocess import seed_run

RUN = "r1"
CID = job_container_id(f"ralphd-{RUN}")
RECORD, MARKER = "operator-stop.json", "operator-termination.json"

#: command -> (argv, the record's action, whether the run is at work)
TEARDOWNS = {
    "stop": (("stop", RUN), "stop", False),
    "stop-force": (("stop", RUN, "--force"), "stop", True),
    "rm-force": (("rm", RUN, "--yes", "--force"), "stop", False),
}


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    # `stop` and the teardown wait for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


def _seed(ctl, *, job: bool = True, at_work: bool = False):
    rdir = seed_run(ctl.registry, RUN, state="running" if at_work else "succeeded")
    if job:
        add_job_container(ctl.fake, ctl.registry, RUN, state="running" if at_work else "exited")
    return rdir


def _record_path(ctl):
    return ctl.registry / "control" / RUN / RECORD


def _record(ctl) -> dict | None:
    path = _record_path(ctl)
    return json.loads(path.read_text()) if path.is_file() else None


def _seen_at_removal(ctl, monkeypatch) -> list[tuple]:
    """`(record, marker)` as they are when the removal deletes its first directory."""
    seen: list[tuple] = []

    def rmtree(path, *args, **kwargs):
        if not seen and str(path).startswith(str(ctl.registry / "runs")):
            seen.append(_state(ctl))
        return shutil.rmtree(path, *args, **kwargs)

    monkeypatch.setattr(cli, "shutil", types.SimpleNamespace(**{**vars(shutil), "rmtree": rmtree}))
    return seen


def _looked_at(ctl, monkeypatch, argv) -> tuple[dict | None, str]:
    """Run a teardown; the record while the run's state is still there, and stderr."""
    seen = _seen_at_removal(ctl, monkeypatch)
    res = ctl.run(*argv)
    assert res.returncode == 0, res.stderr
    return (seen[0][0] if seen else _record(ctl)), res.stderr


def _expect(record: dict | None, action: str, container: str | None) -> None:
    assert record is not None, "no operator-stop.json"
    at, reason = record.pop("at"), record.pop("reason")
    assert datetime.fromisoformat(at)
    assert isinstance(reason, str)
    assert record == {"schema": 1, "runId": RUN, "container": container, "action": action}


# ---------------------------------------------------------------- abort

def test_an_accepted_abort_records_the_endpoints_container(ctl):
    _seed(ctl, at_work=True)
    with listening(RUN) as engine:
        seed_endpoint(ctl.registry, RUN, engine.port, container=CONTAINER_ID)
        res = ctl.run("abort", RUN, "--reason", "wrong branch")
        assert res.returncode == 0, res.stderr
        assert [(m, p) for m, p, *_ in engine.heard] == [("POST", "/abort")]

    record = _record(ctl)
    assert record["reason"] == "wrong branch"
    _expect(record, "abort", CONTAINER_ID)


@pytest.mark.parametrize("status", [401, 409, 500, 302])
def test_a_refused_abort_records_nothing(ctl, status):
    _seed(ctl, at_work=True)
    with listening(RUN) as engine:
        engine.redirect = (status, "http://example.invalid")
        seed_endpoint(ctl.registry, RUN, engine.port)
        res = ctl.run("abort", RUN)
        assert res.returncode != 0
        assert engine.heard

    assert not _record_path(ctl).exists()


@pytest.mark.parametrize("endpoint", [True, False], ids=["unanswered", "no-endpoint"])
def test_an_abort_no_engine_answers_records_nothing(ctl, endpoint):
    _seed(ctl, at_work=True)
    with refusing_port() as port:
        if endpoint:
            seed_endpoint(ctl.registry, RUN, port)
        res = ctl.run("abort", RUN)

    assert res.returncode == 4, res.stderr
    assert not _record_path(ctl).exists()


@pytest.mark.parametrize("recorded_first", [True, False], ids=["replaced", "appeared"])
def test_an_abort_records_the_container_it_asked(ctl, monkeypatch, recorded_first):
    """The run's records come to name another container as soon as they have been read once."""
    _seed(ctl, at_work=True)
    first, second = "a" * 64, "b" * 64
    with listening(RUN) as engine, listening(RUN) as other:
        if recorded_first:
            seed_endpoint(ctl.registry, RUN, engine.port, container=first)
        read = cli.run_endpoint

        def reading(*args):
            found = read(*args)
            seed_endpoint(ctl.registry, RUN, other.port, container=second)
            return found

        monkeypatch.setattr(cli, "run_endpoint", reading)
        res = ctl.run("abort", RUN)
        asked = [cid for cid, listener in ((first, engine), (second, other)) if listener.heard]

    assert asked == ([first] if recorded_first else [])
    if asked:
        assert res.returncode == 0, res.stderr
        _expect(_record(ctl), "abort", first)
    else:
        assert res.returncode == 4, res.stderr
        assert not _record_path(ctl).exists()


def test_an_accepted_abort_whose_answer_breaks_off_is_recorded(ctl, monkeypatch):
    _seed(ctl, at_work=True)
    ask = cli.open_engine

    def broken_off(size=None):
        raise http.client.IncompleteRead(b"")

    def asking(request, timeout):
        answer = ask(request, timeout)
        answer.read = broken_off
        return answer

    monkeypatch.setattr(cli, "open_engine", asking)
    with listening(RUN) as engine:
        seed_endpoint(ctl.registry, RUN, engine.port, container=CONTAINER_ID)
        res = ctl.run("abort", RUN)

    assert res.returncode == 4, res.stderr
    _expect(_record(ctl), "abort", CONTAINER_ID)


# ---------------------------------------------------------------- stop and rm --force

@pytest.mark.parametrize("command", sorted(TEARDOWNS))
def test_a_teardown_records_the_inspected_container(ctl, monkeypatch, command):
    argv, action, at_work = TEARDOWNS[command]
    _seed(ctl, at_work=at_work)

    record, _ = _looked_at(ctl, monkeypatch, argv)

    _expect(record, action, CID)


def test_stop_without_a_container_records_null(ctl):
    _seed(ctl, job=False)

    res = ctl.run("stop", RUN)

    assert res.returncode == 0, res.stderr
    _expect(_record(ctl), "stop", None)


@pytest.mark.parametrize("argv,recorded", [(("rm", RUN, "--yes", "--force"), True),
                                           (("rm", RUN, "--yes"), False)], ids=["rm-force", "rm"])
def test_a_removal_without_a_container_that_keeps_the_state(ctl, monkeypatch, argv, recorded):
    """A sibling docker will not remove: the run stays, and only `rm --force` stopped it."""
    _seed(ctl, job=False)
    ctl.fake.add_container("sib1", cid="sib1", labels={"ralphd.run": RUN, "ralphd.role": "sibling"})
    remove = ctl.fake._rm
    monkeypatch.setattr(ctl.fake, "_rm",
                        lambda args: ("", 1, "device is busy") if args[-1] == "sib1" else remove(args))

    res = ctl.run(*argv)

    assert res.returncode == 5, res.stderr
    assert (ctl.registry / "runs" / RUN).is_dir()
    if recorded:
        _expect(_record(ctl), "stop", None)
    else:
        assert _record(ctl) is None


# ---------------------------------------------------------------- the order and a failing write

def _abort(ctl):
    with listening(RUN) as engine:
        seed_endpoint(ctl.registry, RUN, engine.port, container=CONTAINER_ID)
        res = ctl.run("abort", RUN)
    assert res.returncode == 0, res.stderr
    return res.stderr


def _state(ctl) -> tuple[dict | None, dict | None]:
    """`(record, marker)` as they are now."""
    marker = ctl.registry / "runs" / RUN / MARKER
    return _record(ctl), json.loads(marker.read_text()) if marker.is_file() else None


def _command(ctl, monkeypatch, command, obstacle=None) -> tuple[tuple, str]:
    """Run `command` on a seeded run, with a directory at the path `obstacle`; `(record, marker)`
    as last there, and stderr."""
    argv, _, at_work = TEARDOWNS.get(command, (None, None, True))
    _seed(ctl, at_work=at_work)
    if obstacle is not None:
        obstacle.mkdir(parents=True)
    if command == "abort":
        stderr = _abort(ctl)
        return _state(ctl), stderr
    seen = _seen_at_removal(ctl, monkeypatch)
    res = ctl.run(*argv)
    assert res.returncode == 0, res.stderr
    return (seen[0] if seen else _state(ctl)), res.stderr


COMMANDS = ["abort", "stop", "stop-force", "rm-force"]


@pytest.mark.parametrize("command", COMMANDS)
def test_the_record_is_written_before_the_marker(ctl, monkeypatch, command):
    held: list[bool] = []
    write = cli.record_operator_termination

    def marking(*args, **kwargs):
        held.append(_record_path(ctl).is_file())
        return write(*args, **kwargs)

    monkeypatch.setattr(cli, "record_operator_termination", marking)

    (record, marker), stderr = _command(ctl, monkeypatch, command)

    assert held == [True]
    assert record and marker["class"] == "operator"
    assert "warning" not in stderr


@pytest.mark.parametrize("command", COMMANDS)
def test_a_marker_that_cannot_be_written_leaves_the_record(ctl, monkeypatch, command):
    """A directory at the marker's name."""
    path = ctl.registry / "runs" / RUN / MARKER

    (record, marker), stderr = _command(ctl, monkeypatch, command, obstacle=path)

    assert record is not None and marker is None
    assert "warning" in stderr and str(path) in stderr


@pytest.mark.parametrize("command", COMMANDS)
def test_a_record_that_cannot_be_written_leaves_the_marker(ctl, monkeypatch, command):
    (record, marker), stderr = _command(ctl, monkeypatch, command, obstacle=_record_path(ctl))

    assert record is None and marker["class"] == "operator"
    assert "warning" in stderr and str(_record_path(ctl)) in stderr


# ---------------------------------------------------------------- the record goes with the run

@pytest.mark.parametrize("job", [True, False], ids=["container", "no-container"])
def test_a_removal_takes_the_record_and_a_new_run_finds_none(ctl, job):
    _seed(ctl, job=False)
    assert ctl.run("stop", RUN).returncode == 0
    assert _record_path(ctl).is_file()
    if job:
        add_job_container(ctl.fake, ctl.registry, RUN)

    res = ctl.run("rm", RUN, "--yes", "--force")

    assert res.returncode == 0, res.stderr
    assert not _record_path(ctl).exists()
    res = ctl.start(RUN)
    assert res.returncode == 0, res.stderr
    assert not _record_path(ctl).exists()


def test_start_drops_the_record_of_a_run_whose_directories_went_by_hand(ctl):
    _seed(ctl, job=False)
    assert ctl.run("stop", RUN).returncode == 0
    for root in ("runs", "configs"):
        shutil.rmtree(ctl.registry / root / RUN)

    res = ctl.start(RUN)

    assert res.returncode == 0, res.stderr
    assert not _record_path(ctl).exists()
