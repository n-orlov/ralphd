"""Two installations on one host (F): two registries, two label prefixes, one docker daemon and
often the same run id. No command of one side touches the other side's containers, run directory
or records, with everything in place or with one thing missing.

Also the run's recorded prefix in the commands that read (F.4), and what they say of a run whose
record is gone (F.2). The hub's delete is in tests/component/hub/test_hub_delete.py.

The engines' APIs are unreachable throughout: what a command learns, it learns from the registry
and from docker."""

from __future__ import annotations

import json
import types

import pytest
import yaml

from ralphd.cli import main as cli
from ralphd.engine.state import DOCKER_REAP_FILE
from tests.docker_boundary import InProcessCtl, add_job_container, fake_docker_installed, stray_listing
from tests.hub_inprocess import seed_run
from tests.launch_record_seed import seed_launch_record

RUN = "r1"
OTHER_ID = "r2"
IMAGE = "ralphd:test"


@pytest.fixture
def fake(tmp_path, monkeypatch):
    # the teardown waits for the engine to shut down: no real wait in a test
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(**{**vars(cli.time), "sleep": lambda seconds: None}))
    monkeypatch.setattr(cli, "api", lambda *a, **kw: cli.die(4, "API unreachable"))
    monkeypatch.delenv("RALPHD_LABEL_PREFIX", raising=False)
    with fake_docker_installed(monkeypatch, tmp_path) as daemon:
        yield daemon


class Side:
    """One installation: its own registry and its `RALPHD_LABEL_PREFIX` (None: unset)."""

    def __init__(self, tmp, capsys, fake, name: str, prefix: str | None, port: int) -> None:
        (tmp / name).mkdir()
        self.ctl = InProcessCtl(tmp / name, capsys, fake)
        self.ctl.keep_containers = True
        self.fake, self.prefix, self.port = fake, prefix, port

    @property
    def label_prefix(self) -> str:
        return self.prefix or "ralphd"

    def env(self, unset: bool = False) -> dict:
        return {} if unset or self.prefix is None else {"RALPHD_LABEL_PREFIX": self.prefix}

    def run(self, *argv: str, unset: bool = False):
        return self.ctl.run(*argv, env=self.env(unset))

    def start(self, run_id: str = RUN, unset: bool = False, state: str | None = "running"):
        res = self.ctl.start(run_id, "--port", str(self.port), "--image", IMAGE, env=self.env(unset))
        if res.returncode == 0 and state:
            self.set_state(state, run_id)
        return res

    def set_state(self, state: str, run_id: str = RUN) -> None:
        (self.ctl.registry / "runs" / run_id / "status.json").write_text(
            json.dumps({"runId": run_id, "state": state, "schemaVersion": 1, "iterationsUsed": 1}))

    def job(self, run_id: str = RUN):
        return self.fake.named(f"{self.label_prefix}-{run_id}")

    def sibling(self, run_id: str = RUN):
        return self.fake.add_container(
            f"{self.label_prefix}-{run_id}-sibling-of-{self.port}",
            labels={f"{self.label_prefix}.run": run_id, f"{self.label_prefix}.role": "sibling"})

    def files(self) -> dict[str, bytes]:
        registry = self.ctl.registry
        return {str(path.relative_to(registry)): path.read_bytes()
                for root in ("runs", "configs")
                for path in (registry / root).rglob("*") if path.is_file()}

    def namespace_file(self, run_id: str = RUN):
        return self.ctl.config_dir(run_id) / "namespace.json"


@pytest.fixture
def sides(tmp_path, capsys, fake):
    def make(a: str | None = "alpha", b: str | None = "beta") -> tuple[Side, Side]:
        return (Side(tmp_path, capsys, fake, "a", a, 45001), Side(tmp_path, capsys, fake, "b", b, 45002))
    return make


def _held(containers) -> list[tuple]:
    return [(c.id, c.name, c.state, dict(c.labels), list(c.binds)) for c in containers]


class Untouched:
    """The other side's containers, run directory and records, as they are now."""

    def __init__(self, side: Side, containers: list) -> None:
        self.side, self.containers = side, containers
        self.held, self.files = _held(containers), side.files()

    def check(self) -> None:
        assert all(c in self.side.fake.containers for c in self.containers)
        assert _held(self.containers) == self.held
        assert self.side.files() == self.files


RESUME = ("resume", RUN, "--image", IMAGE, "--iterations", "+5")

# command -> (the acting side's state, whether its job container runs; None: before `start`)
EVERY_COMMAND = {
    "start": (None, None),
    "status": ("running", True),
    "runs": ("running", True),
    "resume": ("succeeded", False),
    "doctor": ("running", False),
    "doctor-fix": ("running", False),
    "automatic-resume": ("running", False),
    "stop-force": ("running", True),
    "rm-force": ("succeeded", True),
}


def _argv(command: str, side: Side, run_id: str = RUN) -> tuple[str, ...]:
    return {
        "status": ("status", run_id),
        "runs": ("runs",),
        "resume": ("resume", run_id, *RESUME[2:], "--port", str(side.port)),
        "doctor": ("doctor",),
        "doctor-fix": ("doctor", "--fix"),
        "automatic-resume": ("--json", "doctor", "--fix", "--image", IMAGE),
        "stop-force": ("stop", run_id, "--force"),
        "rm-force": ("rm", run_id, "--yes", "--force"),
    }[command]


def _command(side: Side, command: str, run_id: str = RUN, unset: bool = False):
    if command == "start":
        return side.start(run_id, unset=unset, state=None)
    return side.run(*_argv(command, side, run_id), unset=unset)


# --------------------------------------------------------------------------
# everything in place: two prefixes, the same run id, each side in turn
# --------------------------------------------------------------------------
@pytest.mark.parametrize("acting", [0, 1], ids=["from-a", "from-b"])
@pytest.mark.parametrize("command", EVERY_COMMAND)
def test_a_command_of_one_installation_leaves_the_other_alone(sides, fake, command, acting):
    both = sides()
    mine, theirs = both[acting], both[1 - acting]
    assert theirs.start().returncode == 0
    others = Untouched(theirs, [theirs.job(), theirs.sibling()])
    state, running = EVERY_COMMAND[command]
    if state:
        assert mine.start(state=state).returncode == 0
        mine.job().state = "running" if running else "exited"
        mine.sibling()
    mine.ctl.forget()

    res = _command(mine, command)

    others.check()
    for argv in mine.ctl.recorded():
        assert not any(c.id in argv or c.name in argv for c in others.containers), argv
        assert not any(f"{theirs.label_prefix}." in word for word in argv), argv
    if command not in ("doctor", "doctor-fix", "automatic-resume"):   # their rc is the host's checks
        assert res.returncode == 0, (res.stdout, res.stderr)
    if command in ("start", "resume"):
        assert mine.job().state == "running"
    if command == "status":
        assert "(live api: False)" in res.stdout
    if command == "automatic-resume":
        assert json.loads(res.stdout)["autoResume"]["resumed"] == [RUN]
        assert mine.job().state == "running"
    if command in ("stop-force", "rm-force"):
        assert not [c for c in fake.containers if c not in others.containers]


# --------------------------------------------------------------------------
# one thing missing at a time
# --------------------------------------------------------------------------
ACTIONS = ("start", "status", "runs", "resume", "doctor", "doctor-fix", "stop-force", "rm-force")
CASES = ("same-prefix", "prefix-unset", "record-deleted", "id-of-the-other")
# the same prefix is the one case whose prefixes do not differ
SITUATIONS = [(case, other) for case in CASES for other in ("running", "exited", "gone")
              if not (case == "same-prefix" and other == "gone")]

# what each command answers in each case (None: the rc says nothing about the run)
REFUSED_START = 1
ANSWERS = {
    "same-prefix": {"status": 0, "runs": 0, "resume": 5, "stop-force": 5, "rm-force": 5},
    "prefix-unset": {"status": 0, "runs": 0, "resume": 0, "stop-force": 0, "rm-force": 0},
    "record-deleted": {"start": REFUSED_START, "status": 0, "runs": 0, "resume": 5, "stop-force": 5,
                       "rm-force": 5},
    "id-of-the-other": {"start": 0, "status": 3, "runs": 0, "resume": 3, "stop-force": 3, "rm-force": 3},
}


def _missing_one_thing(sides, case: str, other: str, command: str):
    """Both sides as `case` has them, the other's job container `other`: (mine, theirs, run id,
    prefix unset for the command, what of theirs must stay)."""
    unset = case == "prefix-unset"
    if case == "same-prefix":
        mine, theirs = sides("same", "same")
    elif case == "id-of-the-other":
        mine, theirs = sides("alpha", "beta")
    else:   # the other installation holds the default prefix: the one a guess would take
        mine, theirs = sides("alpha", None)
    run_id = OTHER_ID if case == "id-of-the-other" else RUN

    if case == "record-deleted" or (case != "id-of-the-other" and command != "start"):
        # my own run, whose job container is gone: its name is then free for a confusion
        assert mine.start().returncode == 0
        mine.fake.containers.remove(mine.job())
    assert theirs.start(run_id).returncode == 0
    job = theirs.job(run_id)
    kept = [job]
    if case != "same-prefix":
        kept.append(theirs.sibling(run_id))
    if other == "exited":
        job.state = "exited"
    if other == "gone":
        mine.fake.containers.remove(job)
        kept.remove(job)
    if case == "record-deleted":
        mine.namespace_file().unlink()
    return mine, theirs, run_id, unset, kept


@pytest.mark.parametrize("case, other", SITUATIONS)
@pytest.mark.parametrize("command", ACTIONS)
def test_with_one_thing_missing_the_other_installation_is_untouched(sides, fake, command, case, other):
    mine, theirs, run_id, unset, kept = _missing_one_thing(sides, case, other, command)
    others = Untouched(theirs, kept)
    mine.ctl.forget()

    res = _command(mine, command, run_id, unset=unset)

    others.check()
    for argv in mine.ctl.recorded():
        if argv[0] == "rm" or (case != "same-prefix" and argv[0] in ("stop", "kill")):
            assert not any(c.id in argv or c.name in argv for c in kept), argv
    answer = ANSWERS[case].get(command)
    if command == "start" and case in ("same-prefix", "prefix-unset"):
        # a fresh run takes the other's name: docker refuses it while their container holds it
        assert (res.returncode != 0) == (other != "gone"), (res.stdout, res.stderr)
    elif answer == REFUSED_START and command == "start":
        assert res.returncode != 0, res.stdout
    elif answer is not None:
        assert res.returncode == answer, (res.stdout, res.stderr)


def test_an_unset_prefix_does_not_move_a_run_to_the_other_prefix(sides):
    mine, theirs = sides("alpha", None)
    assert mine.start(state="succeeded").returncode == 0
    mine.job().state = "exited"
    assert theirs.start().returncode == 0
    others = Untouched(theirs, [theirs.job(), theirs.sibling()])

    res = _command(mine, "resume", unset=True)

    assert res.returncode == 0, res.stderr
    assert mine.job().state == "running"
    others.check()


def test_automatic_resume_under_a_shared_prefix_is_refused_by_the_owner_check(sides):
    mine, theirs = sides("same", "same")
    assert mine.start().returncode == 0
    mine.fake.containers.remove(mine.job())
    assert theirs.start().returncode == 0
    theirs.job().state = "exited"
    others = Untouched(theirs, [theirs.job()])

    res = _command(mine, "automatic-resume")

    swept = json.loads(res.stdout)["autoResume"]
    assert swept["resumed"] == [] and [f["runId"] for f in swept["failed"]] == [RUN]
    others.check()


# --------------------------------------------------------------------------
# a shared state directory is one installation
# --------------------------------------------------------------------------
def test_a_shared_state_directory_is_one_installation(tmp_path, sides, fake):
    mine, _ = sides("alpha", "beta")
    assert mine.start().returncode == 0
    job = mine.job()
    shared = {"RALPHD_LABEL_PREFIX": "beta"}       # the other prefix over the same registry
    before = mine.files()

    for argv in (("runs",), ("doctor",), ("--json", "doctor", "--fix")):
        res = mine.ctl.run(*argv, env=shared)
        assert not res.stderr.count("is not known"), res.stderr
    report = json.loads(res.stdout)
    assert report["autoResume"]["resumed"] == report["autoResume"]["failed"] == []
    assert report["strayContainers"] == report["danglingRegistryEntries"] == []
    assert fake.containers == [job] and job.state == "running"
    assert mine.files() == before

    assert mine.ctl.run("stop", RUN, "--force", env=shared).returncode == 0
    assert fake.containers == []


# --------------------------------------------------------------------------
# a change of the setting
# --------------------------------------------------------------------------
def _setting(side: Side, prefix: str | None) -> None:
    path = side.ctl.registry / "config.yaml"
    if prefix is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(yaml.safe_dump({"label_prefix": prefix}))


def _solo(sides) -> Side:
    side, _ = sides(None, None)     # its prefix is set in its config.yaml, not in the environment
    return side


@pytest.mark.parametrize("started, changed", [(None, "later"), ("first", None), ("first", "later")],
                         ids=["default-then-set", "set-then-unset", "set-then-changed"])
def test_a_run_keeps_its_prefix_when_the_setting_changes(sides, fake, started, changed):
    side = _solo(sides)
    _setting(side, started)
    assert side.start(state="succeeded").returncode == 0
    name = f"{started or 'ralphd'}-{RUN}"
    _setting(side, changed)
    side.set_state("running")
    fake.named(name).state = "exited"
    side.ctl.forget()

    found = side.run("status", RUN)
    assert f"container: {name} still exists but has exited" in found.stdout, found.stdout
    side.set_state("succeeded")
    res = side.run(*_argv("resume", side))
    assert res.returncode == 0, res.stderr
    assert fake.named(name).state == "running"
    res = side.run("rm", RUN, "--yes", "--force")
    assert res.returncode == 0, res.stderr
    assert fake.containers == [] and not (side.ctl.registry / "runs" / RUN).exists()


@pytest.mark.parametrize("command", ["stop", "resume", "rm"])
def test_an_older_run_is_acted_on_under_a_changed_setting_while_its_container_passes(sides, fake, command):
    side = _solo(sides)
    _setting(side, "later")
    seed_run(side.ctl.registry, RUN)
    seed_launch_record(side.ctl.registry, RUN)
    add_job_container(fake, side.ctl.registry, RUN)

    argv = {"stop": ("stop", RUN), "resume": _argv("resume", side), "rm": ("rm", RUN, "--yes", "--force")}
    res = side.run(*argv[command])

    assert res.returncode == 0, res.stderr
    if command == "rm":
        assert fake.containers == []
    else:
        assert json.loads(side.namespace_file().read_text())["labelPrefix"] == "ralphd"


@pytest.mark.parametrize("command", ["stop", "resume", "rm", "doctor-fix"])
def test_an_older_run_with_no_container_is_not_guessed_about(sides, fake, command):
    side = _solo(sides)
    _setting(side, "later")
    seed_run(side.ctl.registry, RUN, state="running" if command == "doctor-fix" else "succeeded")
    seed_launch_record(side.ctl.registry, RUN)
    before = side.files()

    res = _command(side, "rm-force" if command == "rm" else "stop-force" if command == "stop" else command)

    if command != "doctor-fix":
        assert res.returncode == 5, res.stderr
        assert str(side.namespace_file()) in res.stderr
    assert side.files() == before


def test_automatic_resume_takes_up_an_older_run_whose_container_passes(sides, fake):
    side = _solo(sides)
    _setting(side, "later")
    seed_run(side.ctl.registry, RUN, state="running")
    seed_launch_record(side.ctl.registry, RUN)
    add_job_container(fake, side.ctl.registry, RUN)

    res = side.run(*_argv("automatic-resume", side))

    assert json.loads(res.stdout)["autoResume"]["resumed"] == [RUN], res.stdout
    assert json.loads(side.namespace_file().read_text())["labelPrefix"] == "ralphd"
    assert fake.named(f"ralphd-{RUN}").state == "running"


@pytest.mark.parametrize("unset", [False, True], ids=["setting-kept", "setting-unset"])
def test_a_lost_record_refuses_and_keeps_the_default_prefixs_sibling(sides, fake, unset):
    side = _solo(sides)
    _setting(side, "first")
    assert side.start(state="succeeded").returncode == 0
    fake.containers.remove(fake.named(f"first-{RUN}"))
    side.namespace_file().unlink()
    if unset:
        _setting(side, None)
    default = fake.add_container("a-default-sibling", labels={"ralphd.run": RUN, "ralphd.role": "sibling"})

    res = side.run("rm", RUN, "--yes", "--force")

    assert res.returncode == 5, res.stderr
    assert (side.ctl.registry / "runs" / RUN).is_dir()
    assert fake.containers == [default]


JOB_WITH_A_PRICE = ('iterations: 3\nmodel: "prov/model"\n'
                    'pricing: {"models": {"prov/*": {"input": 1.0, "output": 2.0}}}\n')


# --------------------------------------------------------------------------
# the commands that read use the run's recorded prefix (F.4) ...
# --------------------------------------------------------------------------
@pytest.fixture
def moved(sides):
    """A run started under `alpha`, its installation's setting now `beta`."""
    side = _solo(sides)
    _setting(side, "alpha")
    assert side.start().returncode == 0
    _setting(side, "beta")
    side.ctl.forget()
    return side


def _inspected(side: Side) -> list[str]:
    return [a[-1] for a in side.ctl.recorded() if a[0] == "inspect"]


def test_status_asks_about_the_recorded_name_and_counts_its_siblings(moved, fake):
    fake.add_container("s1", labels={"alpha.run": RUN, "alpha.role": "sibling"})
    fake.add_container("s2", labels={"beta.run": RUN})
    fake.named(f"alpha-{RUN}").state = "exited"

    assert f"container: alpha-{RUN} still exists" in moved.run("status", RUN).stdout
    assert _inspected(moved) == [f"alpha-{RUN}"]

    moved.set_state("succeeded")
    res = moved.run("status", RUN)
    assert "1 container(s) labelled alpha.run=r1" in res.stdout, res.stdout


def test_status_of_a_run_that_never_wrote_one_reads_the_recorded_name(moved, fake):
    (moved.ctl.registry / "runs" / RUN / "status.json").unlink()
    fake.named(f"alpha-{RUN}").state = "exited"
    fake.logs_out = "boom\n"

    res = moved.run("status", RUN)

    assert "boom" in res.stdout, res.stdout
    assert _inspected(moved) and set(_inspected(moved)) == {f"alpha-{RUN}"}
    assert moved.ctl.of("logs")[0][-1] == f"alpha-{RUN}"


def test_doctor_asks_about_the_recorded_name_and_suggests_the_commands_of_the_run(moved, fake):
    fake.named(f"alpha-{RUN}").state = "exited"

    res = moved.run("doctor")

    assert f"{RUN}  container=alpha-{RUN} (exited)" in res.stdout, res.stdout
    assert f"ralphctl resume {RUN}" in res.stdout


def test_doctor_looks_for_strays_under_the_installations_own_prefix_only(moved, fake):
    stray = fake.add_container("x", labels={"beta.run": "gone-run"})
    for prefix in ("alpha", "ralphd"):
        fake.add_container(f"not-{prefix}", labels={f"{prefix}.run": "gone-run"})

    res = moved.run("doctor")

    assert "stray beta.run containers" in res.stdout
    assert f"{stray.id[:12]}  beta.run=gone-run" in res.stdout
    assert "list them with: docker ps -a --filter label=beta.run" in res.stdout
    assert moved.ctl.of("ps") == [stray_listing("beta")]
    assert "alpha.run=" not in res.stdout and "ralphd.run=" not in res.stdout


def test_repair_refuses_the_running_container_of_the_recorded_name(moved):
    res = moved.run("repair", RUN)

    assert res.returncode == 5 and f"container alpha-{RUN} is running" in res.stderr, res.stderr


@pytest.mark.parametrize("running", [True, False])
def test_budget_looks_for_a_live_engine_under_the_recorded_name(moved, fake, running):
    (moved.ctl.config_dir(RUN) / "job.yaml").write_text(JOB_WITH_A_PRICE)
    fake.named(f"alpha-{RUN}").state = "running" if running else "exited"

    res = moved.run("budget", RUN, "--spend", "worker=5")

    assert _inspected(moved) == [f"alpha-{RUN}"]
    # a live engine is asked (and here does not answer); else the caps are recorded
    assert res.returncode == (4 if running else 0), res.stderr


@pytest.mark.parametrize("running", [True, False])
def test_the_midflight_look_of_suggestions_uses_the_recorded_name(moved, fake, running, monkeypatch):
    fake.named(f"alpha-{RUN}").state = "running" if running else "exited"
    monkeypatch.setenv("RALPHD_REGISTRY", str(moved.ctl.registry))
    monkeypatch.setattr(cli, "_suggestions_tree_ties", lambda *a: ["tied"])

    found = cli._suggestions_midflight(moved.ctl.tmp, "hash")

    assert [r["runId"] for r in found] == ([RUN] if running else [])
    assert _inspected(moved) == [f"alpha-{RUN}"]


# --------------------------------------------------------------------------
# ... and say so when the record is lost, asking docker nothing about the run
# --------------------------------------------------------------------------
def _records_of_a_lost_run(side: Side, how: str) -> None:
    if how == "invalid":
        side.namespace_file().write_text("{}")
        return
    side.namespace_file().unlink()
    if how == "older":
        (side.ctl.config_dir(RUN) / DOCKER_REAP_FILE).unlink()


def _asked_about(side: Side, fake) -> list[list[str]]:
    """The docker argv that ask about RUN: by its label, or about one of its containers, by the
    name it has or would have under a prefix, or by its id, whole or short."""
    of_run = [c for c in fake.containers if any(k.endswith(".run") and v == RUN for k, v in c.labels.items())]
    names = {f"{p}-{RUN}" for p in ("alpha", "beta", "ralphd")} | {c.name for c in of_run}
    return [argv for argv in side.ctl.recorded()
            if any(word in names or word.endswith(f".run={RUN}")
                   or len(word) >= 12 and any(c.id.startswith(word) for c in of_run) for word in argv)]


READERS = {
    "status": ("status", RUN),
    "status-json": ("--json", "status", RUN),
    "runs": ("runs",),
    "logs": ("logs", RUN),
    "doctor": ("doctor",),
    "repair": ("repair", RUN),
}


@pytest.mark.parametrize("state", ["running", "succeeded", None])
@pytest.mark.parametrize("how", ["lost", "older", "invalid"])
@pytest.mark.parametrize("command", READERS)
def test_a_command_that_reads_names_the_missing_record_and_asks_docker_nothing(moved, fake, command, how, state):
    if state is None:
        (moved.ctl.registry / "runs" / RUN / "status.json").unlink()
    else:
        moved.set_state(state)
    _records_of_a_lost_run(moved, how)
    # a container of the same run id under every prefix a command could guess, and a sibling
    for prefix in ("ralphd", "beta"):
        fake.add_container(f"{prefix}-{RUN}", labels={f"{prefix}.run": RUN, f"{prefix}.role": "job"})
        fake.add_container(f"{prefix}-s", labels={f"{prefix}.run": RUN, f"{prefix}.role": "sibling"})

    res = moved.run(*READERS[command])

    said = res.stdout if command in ("doctor", "repair") else res.stderr
    assert str(moved.namespace_file()) in said, (res.stdout, res.stderr)
    assert _asked_about(moved, fake) == []


@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("how", ["lost", "invalid"])
@pytest.mark.parametrize("prefix", [None, "alpha"])
def test_doctor_asks_nothing_about_the_containers_of_a_lost_run(sides, fake, prefix, how, state):
    """Its own containers carry the installation's label, so the search for strays lists them."""
    side, _ = sides(prefix, None)
    assert side.start().returncode == 0
    side.job().state = state
    side.sibling()
    stray = fake.add_container("x", labels={f"{side.label_prefix}.run": "gone-run"})
    _records_of_a_lost_run(side, how)
    side.ctl.forget()

    report = json.loads(side.run("--json", "doctor").stdout)

    assert [r["runId"] for r in report["unknownPrefixRuns"]] == [RUN]
    assert str(side.namespace_file()) in report["unknownPrefixRuns"][0]["problem"]
    assert report["strayContainers"] == [{"id": stray.id[:12], "runId": "gone-run"}]
    assert side.ctl.of("ps") == [stray_listing(side.label_prefix)]
    assert _asked_about(side, fake) == []


@pytest.mark.parametrize("argv", [("--set-state", "aborted"), ("--env", "A=b")], ids=["set-state", "env"])
def test_repair_changes_nothing_of_a_run_it_cannot_tell_is_live(moved, argv):
    moved.namespace_file().unlink()
    before = moved.files()

    res = moved.run("repair", RUN, *argv)

    assert res.returncode == 5 and str(moved.namespace_file()) in res.stderr, res.stderr
    assert moved.files() == before and moved.ctl.of("inspect") == []


def test_budget_of_a_run_with_a_lost_record_asks_only_its_engine(moved):
    (moved.ctl.config_dir(RUN) / "job.yaml").write_text(JOB_WITH_A_PRICE)
    moved.namespace_file().unlink()

    res = moved.run("budget", RUN, "--spend", "worker=5")

    assert res.returncode == 4 and str(moved.namespace_file()) in res.stderr, res.stderr
    assert moved.ctl.recorded() == []


def test_suggestions_names_the_missing_record_and_asks_nothing(moved, monkeypatch, capsys):
    moved.namespace_file().unlink()
    monkeypatch.setenv("RALPHD_REGISTRY", str(moved.ctl.registry))
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", "beta")
    monkeypatch.setattr(cli, "_suggestions_tree_ties", lambda *a: ["tied"])

    assert cli._suggestions_midflight(moved.ctl.tmp, "hash") == []

    assert str(moved.namespace_file()) in capsys.readouterr().err
    assert moved.ctl.recorded() == []
