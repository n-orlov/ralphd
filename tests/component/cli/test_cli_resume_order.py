"""The order of `resume`, and of the resume that `doctor --fix` runs (PRD v0.44 H.2, A.4).

Step 1 checks, in this order, the running container, the prefix record, the owner of the
container, the launch record, the image the record names, the mounted paths, and with docker
access the socket and the image. A refusal there changes nothing. Steps 2 to 4 remove the old
container, check the paths again, add the callbacks' launch, run the container, record it for
the callbacks and release their lock, and then write `namespace.json`, `launch.json` and
`host.json`."""

from __future__ import annotations

import itertools
import json
import socket
from pathlib import Path

import pytest

from ralphd.cli import callbacks_register
from ralphd.cli import main as cli
from ralphd.engine.state import LaunchLock, LaunchLockHeld, take_launch_lock
from tests.component.cli.test_cli_auto_resume_launch_record import (
    SPENT,
    _changing,
    _dangling,
    _guard,
    _launches,
    _sweep,
)
from tests.component.cli.test_cli_resume_launch_record import (  # noqa: F401
    NAME,
    RUN,
    _another_installations_container,
    _dir,
    _resume,
    _started,
    _state,
    ctl,
)
from tests.component.cli.test_cli_resume_paths import _between_the_checks, _swap

IMAGE = "job:1"
LABEL = {"ralphd.docker-proxy": "1"}
COMMANDS = ["resume", "doctor"]


@pytest.fixture
def docker_sock(ctl, monkeypatch):
    path = ctl.tmp / "docker.sock"
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind(str(path))
        monkeypatch.setenv("RALPHD_DOCKER_SOCK", str(path))
        yield path


@pytest.fixture
def run(ctl, docker_sock):
    """A registered run with docker access, a strict `docker_reap`, a workspace and an image that
    runs the proxy, whose job container has exited."""
    ctl.fake.images = {IMAGE}
    ctl.fake.image_labels[IMAGE] = LABEL
    workspace = _dir(ctl, "ws")
    _started(ctl, "--allow-docker", "--docker-reap", "all", "--image", IMAGE,
             "--workspace", str(workspace), "--on-event", "true")
    return ctl


# -- one fault for each check of step 1, in the order of the checks -------------------

def _running(ctl, monkeypatch) -> None:
    ctl.fake.named(NAME).state = "running"


def _prefix_record(ctl, monkeypatch) -> None:
    (ctl.config_dir(RUN) / "namespace.json").write_text("{damaged")


def _invalid_prefix(ctl, monkeypatch) -> None:
    (ctl.config_dir(RUN) / "namespace.json").write_text(
        json.dumps({"labelPrefix": "not valid", "containerId": None}))


def _lost_prefix_record(ctl, monkeypatch) -> None:
    (ctl.config_dir(RUN) / "namespace.json").unlink()


def _owner(ctl, monkeypatch) -> None:
    _another_installations_container(ctl)


def _launch_record(ctl, monkeypatch) -> None:
    (ctl.config_dir(RUN) / "launch.json").write_text("{cut")


def _gone_image(ctl, monkeypatch) -> None:
    with (ctl.config_dir(RUN) / "job.yaml").open("a") as job:
        job.write('dockerfile: "/ci/Dockerfile"\n')
    ctl.fake.images = set()


def _changed_path(ctl, monkeypatch) -> None:
    _swap(ctl, ctl.tmp / "ws")


def _socket(ctl, monkeypatch) -> None:
    monkeypatch.setenv("RALPHD_DOCKER_SOCK", str(ctl.tmp / "absent.sock"))


def _image(ctl, monkeypatch) -> None:
    ctl.fake.image_labels.pop(IMAGE)


# name: (the fault, the exit status, what the refusal says)
FAULTS = {
    "running": (_running, 5, "is still running"),
    "prefix record": (_prefix_record, 5, f"the label prefix of run {RUN} is not known"),
    "owner": (_owner, 5, "is not the container of run"),
    "launch record": (_launch_record, 2, "no intact launch record at"),
    "gone image": (_gone_image, 2, "is gone from this daemon"),
    "changed path": (_changed_path, 2, "resolves to"),
    "socket": (_socket, 2, "docker socket"),
    "image": (_image, 2, "lacks the label ralphd.docker-proxy=1"),
}
# A container that is not the run's is not the run's running container, so these two are never
# both wrong. A running container beside a record that cannot be read has a test of its own.
# Every other pair is here.
PAIRS = [pair for pair in itertools.combinations(FAULTS, 2)
         if pair not in (("running", "owner"), ("running", "prefix record"))]


def _expected(faults: tuple[str, ...]) -> tuple[int, list[str]]:
    """The exit status of a run with `faults` and the refusals it is told: that of the earliest
    check, except that the prefix record's and the launch record's come together."""
    order = [name for name in FAULTS if name in faults]
    said = order[:1]
    if order[0] == "prefix record" and "launch record" in order:
        said.append("launch record")
    return FAULTS[order[0]][1], said


def _put_in(faults: tuple[str, ...]) -> list:
    return [FAULTS[name][0] for name in FAULTS if name in faults]


def _refusal(run, monkeypatch, command: str, faults: list) -> tuple[int, str]:
    """Put `faults` in and resume by `command`: the exit status and what was said. Nothing of the
    run changes, and docker is asked to change nothing."""
    before: list = []

    def break_it() -> None:
        for fault in faults:
            fault(run, monkeypatch)
        before.append((_state(run), len(run.fake.calls)))

    if command == "resume":
        break_it()
        res = _resume(run, "--iterations", "+3")
        code, said = res.returncode, res.stderr
    else:
        _dangling(run)
        _guard(run).write_text(json.dumps(SPENT))
        sweep = cli._auto_resume_dangling

        def listed_then_broken(args, dangling):
            assert [entry["runId"] for entry in dangling] == [RUN]
            break_it()
            return sweep(args, dangling)

        monkeypatch.setattr(cli, "_auto_resume_dangling", listed_then_broken)
        swept, _ = _sweep(run)
        assert swept["resumed"] == swept["gaveUp"] == swept["waiting"] == [], swept
        [entry] = swept["failed"]
        code, said = entry["exitCode"], entry["error"]
        assert entry["command"].startswith(f"ralphctl resume {RUN}"), entry
    [(state, asked)] = before
    assert _state(run) == state
    assert not _changing(run.fake.calls[asked:])
    return code, said


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("fault", FAULTS)
def test_each_check_of_step_1_refuses_and_changes_nothing(run, monkeypatch, command, fault):
    files = [run.config_dir(RUN) / name for name in
             ("job.yaml", "namespace.json", "docker-access.json", "launch.json")]
    assert all(path.is_file() for path in files), "what a refusal has to leave as it was"
    assert list((run.tmp / "callbacks").rglob("*.json")), "the run is registered"

    code, said = _refusal(run, monkeypatch, command, _put_in((fault,)))

    assert (code, FAULTS[fault][2] in said) == (FAULTS[fault][1], True), said


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("faults", PAIRS, ids=[" + ".join(pair) for pair in PAIRS])
def test_two_faults_get_the_refusal_of_the_earlier_check(run, monkeypatch, command, faults):
    expected, told = _expected(faults)

    code, said = _refusal(run, monkeypatch, command, _put_in(faults))

    assert code == expected, said
    assert [name for name in faults if FAULTS[name][2] in said] == told, said
    if len(told) == 2:
        assert said.count("ralphctl: ") <= 1, "one message"


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("unreadable", [_prefix_record, _invalid_prefix],
                         ids=["damaged", "invalid"])
def test_a_running_container_beside_an_unreadable_prefix_record_gets_the_records_refusal(
        run, monkeypatch, command, unreadable):
    """The one pair that does not get the earlier check's refusal: the container's name comes from
    the record, and no command guesses a prefix (F.2)."""
    code, said = _refusal(run, monkeypatch, command, [_running, unreadable])

    assert code == 5, said
    assert FAULTS["prefix record"][2] in said and FAULTS["running"][2] not in said, said
    assert str(run.config_dir(RUN) / "namespace.json") in said


@pytest.mark.parametrize("command", COMMANDS)
def test_a_running_container_is_found_without_the_lost_prefix_record(run, monkeypatch, command):
    """A lost record is no unreadable one: the container is looked for as `ralphd-<run-id>`."""
    code, said = _refusal(run, monkeypatch, command, [_running, _lost_prefix_record])

    assert code == 5 and FAULTS["running"][2] in said, said
    assert FAULTS["prefix record"][2] not in said


def test_the_image_refusal_of_automatic_resume_says_what_to_add(run, monkeypatch):
    _image(run, monkeypatch)
    _dangling(run)

    swept, _ = _sweep(run)

    [entry] = swept["failed"]
    assert entry["command"] == f"ralphctl resume {RUN} --image REF"


# -- an image that step 1 cannot obtain or inspect -------------------------------------


def _inspecting(ctl, monkeypatch, asked, reply: tuple[str, int, str]) -> None:
    """Docker answers `reply` to each image inspection whose argv `asked` takes."""
    answer = ctl.fake._answer

    def answered(argv):
        if argv[:2] == ["image", "inspect"] and asked(argv):
            return reply
        return answer(argv)

    monkeypatch.setattr(ctl.fake, "_answer", answered)


def _labels_answer(*reply):
    """The fault that every question for an image's labels, also after a pull, gets `reply`."""
    return lambda ctl, monkeypatch: _inspecting(
        ctl, monkeypatch, lambda argv: "{{json .Config.Labels}}" in argv, reply)


_labels_unreadable = _labels_answer("", 1, "could not inspect image labels")
_labels_not_json = _labels_answer("not labels\n", 0, "")


def _as_caller(fault):
    """`fault` under the `docker_reap` that would run an image without the label, with a warning."""
    def put_in(ctl, monkeypatch) -> None:
        cli.write_docker_reap(ctl.config_dir(RUN), "caller", "start")
        fault(ctl, monkeypatch)

    return put_in


def _unpullable(ctl, monkeypatch) -> None:
    _labels_unreadable(ctl, monkeypatch)
    ctl.fake.pull_error = "manifest unknown"


def _rebuildable(ctl) -> None:
    """The record's image is gone, and job.yaml holds a `base_image` recipe to rebuild it from."""
    with (ctl.config_dir(RUN) / "job.yaml").open("a") as job:
        job.write('base_image: "base:1"\n')
    ctl.fake.images = set()


def _underivable(ctl, monkeypatch) -> None:
    """The tag of the `base_image` rebuild cannot be worked out."""
    _rebuildable(ctl)

    def unreadable(*args, **kwargs):
        raise PermissionError("image inputs are unreadable")

    monkeypatch.setattr(cli.image, "derive", unreadable)


def _no_source_to_derive(ctl, monkeypatch) -> None:
    """This install has nothing to rebuild the `base_image` derivative from."""
    _rebuildable(ctl)
    supply = cli.image.InputsSupply(kind=cli.image.INPUTS_NONE)
    monkeypatch.setattr(cli.image, "find_inputs", lambda root: supply)


def _derivative_unknown(ctl, monkeypatch) -> None:
    """Docker does not say whether the `base_image` derivative is built."""
    _rebuildable(ctl)
    _inspecting(ctl, monkeypatch, lambda argv: argv[-1].startswith("ralphd-derived:"),
                ("", 1, "daemon is overloaded"))


def _recorded_unknown(ctl, monkeypatch) -> None:
    """Docker does not say whether the record's image is here; were it gone, it could be rebuilt."""
    _rebuildable(ctl)
    _inspecting(ctl, monkeypatch, lambda argv: argv[-1] == IMAGE, ("", 1, "daemon is overloaded"))


def _recorded_unknown_without_a_recipe(ctl, monkeypatch) -> None:
    _inspecting(ctl, monkeypatch, lambda argv: True, ("", 1, "daemon is overloaded"))


def _recorded_id_unknown(ctl, monkeypatch) -> None:
    """The record's reference has moved, and docker does not say whether its id is still here."""
    ctl.fake.image_ids[IMAGE] = "sha256:" + "9" * 64
    _inspecting(ctl, monkeypatch, lambda argv: argv[-1].startswith("sha256:"),
                ("", 1, "daemon is overloaded"))


def _id_answer(asked, answer: str):
    """The fault that docker answers `answer` for the id of each image whose reference `asked`
    takes."""
    return lambda ctl, monkeypatch: _inspecting(
        ctl, monkeypatch, lambda argv: "{{.Id}}" in argv and asked(argv[-1]), (answer, 0, ""))


def _derivative_id_unreadable(ctl, monkeypatch) -> None:
    _derivative_id_answering("<no value>")(ctl, monkeypatch)


def _derivative_id_answering(answer: str):
    def put_in(ctl, monkeypatch) -> None:
        _rebuildable(ctl)
        _id_answer(lambda ref: ref.startswith("ralphd-derived:"), answer + "\n")(ctl, monkeypatch)

    return put_in


def _recorded_id_unreadable(ctl, monkeypatch) -> None:
    _recorded_id_answering("")(ctl, monkeypatch)


def _recorded_id_answering(answer: str):
    """The record's reference has moved, and docker answers `answer` for the recorded id."""
    def put_in(ctl, monkeypatch) -> None:
        ctl.fake.image_ids[IMAGE] = "sha256:" + "9" * 64
        _id_answer(lambda ref: ref.startswith("sha256:"), answer + "\n")(ctl, monkeypatch)

    return put_in


def _recorded_id(ctl) -> str:
    return json.loads((ctl.config_dir(RUN) / "launch.json").read_text())["image"]["imageId"]


def _moved_and_answering(answer: str):
    """The record's id is here and fine, and docker answers `answer` for its reference's id."""
    def put_in(ctl, monkeypatch) -> None:
        recorded = _recorded_id(ctl)
        ctl.fake.images.add(recorded)
        ctl.fake.image_labels[recorded] = LABEL
        _id_answer(lambda ref: ref == IMAGE, answer + "\n")(ctl, monkeypatch)

    return put_in


#: Answers that are neither docker's `sha256:<64 hex>` nor Podman's bare 64 hex.
MALFORMED_IDS = {
    "of 65 digits": "sha256:" + "2" * 65,
    "of 63 digits": "sha256:" + "2" * 63,
    "of 128 digits": "sha256:" + "2" * 128,
    "bare, of 65 digits": "2" * 65,
    "of another algorithm": "sha512:" + "2" * 64,
    "with two algorithms": "sha256:sha256:" + "2" * 64,
}


NOT_AN_ID = "failed: its answer is not an image id"
NOT_LABELS = f"docker image inspect {IMAGE} failed: its answer is not the image's labels"
UNAVAILABLE = {
    "pull": (_unpullable, f"docker pull {IMAGE} failed: manifest unknown"),
    "inspect": (_labels_unreadable,
                f"docker image inspect {IMAGE} failed: could not inspect image labels"),
    "derive": (_underivable, "cannot derive a job image from base base:1: image inputs are "),
    "labels not JSON": (_labels_not_json, f"{NOT_LABELS}: 'not labels'"),
    "labels not JSON, docker_reap caller": (_as_caller(_labels_not_json), NOT_LABELS),
    "labels cut short": (_labels_answer('{"ralphd.docker-proxy":', 0, ""), NOT_LABELS),
    "labels a list": (_labels_answer('["ralphd.docker-proxy=1"]\n', 0, ""), NOT_LABELS),
    **{f"label value {value}, docker_reap caller": (
        _as_caller(_labels_answer(json.dumps({name: value}) + "\n", 0, "")), NOT_LABELS)
       for name, value in [("ralphd.docker-proxy", ["1"]), ("ralphd.docker-proxy", 1),
                           ("ralphd.docker-proxy", None), ("ralphd.docker-proxy", {"1": "1"}),
                           ("maintainer", True)]},
    "label value beside a good one": (
        _labels_answer(json.dumps({**LABEL, "maintainer": ["me"]}) + "\n", 0, ""), NOT_LABELS),
    "labels nested too deep": (_labels_answer('{"a":' * 200_000, 0, ""), NOT_LABELS),
    "no answer": (_labels_answer("", 0, ""), NOT_LABELS),
    "nothing to derive from": (_no_source_to_derive, "no ralphd source to layer on"),
    "derivative": (_derivative_unknown, "failed: daemon is overloaded"),
    "recorded": (_recorded_unknown, f"docker image inspect {IMAGE} failed: daemon is overloaded"),
    "recorded, no recipe": (_recorded_unknown_without_a_recipe,
                            f"docker image inspect {IMAGE} failed: daemon is overloaded"),
    "recorded id": (_recorded_id_unknown, "failed: daemon is overloaded"),
    "reference's id not an id": (
        _id_answer(lambda ref: True, "<no value>\n"), f"{NOT_AN_ID}: '<no value>'"),
    "reference's id empty": (
        _id_answer(lambda ref: ref == IMAGE, "\n"),
        f"docker image inspect {IMAGE} {NOT_AN_ID}: ''"),
    "recorded id not an id": (_recorded_id_unreadable, f"{NOT_AN_ID}: ''"),
    "derivative's id not an id": (_derivative_id_unreadable, f"{NOT_AN_ID}: '<no value>'"),
    **{f"reference's id {case}": (
        _id_answer(lambda ref: ref == IMAGE, answer + "\n"),
        f"docker image inspect {IMAGE} {NOT_AN_ID}: '{answer[:12]}")
       for case, answer in MALFORMED_IDS.items()},
    "moved reference's id of 65 digits, recorded id here": (
        _moved_and_answering("sha256:" + "2" * 65),
        f"docker image inspect {IMAGE} {NOT_AN_ID}: 'sha256:222"),
    "recorded id of 65 digits": (
        _recorded_id_answering("sha256:" + "2" * 65), f"{NOT_AN_ID}: 'sha256:222"),
    "derivative's id of 65 digits": (
        _derivative_id_answering("sha256:" + "2" * 65), f"{NOT_AN_ID}: 'sha256:222"),
}


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("cause", UNAVAILABLE)
def test_an_image_that_cannot_be_checked_is_a_step_1_refusal(run, monkeypatch, command, cause):
    fault, diagnostic = UNAVAILABLE[cause]

    code, said = _refusal(run, monkeypatch, command, [fault])

    assert code == 2 and diagnostic in said and "nothing was changed" in said, said


def test_an_image_whose_labels_are_null_has_none(run, monkeypatch):
    """Docker's answer for an image without labels is no failed inspection."""
    _labels_answer("null\n", 0, "")(run, monkeypatch)

    code, said = _refusal(run, monkeypatch, "resume", [])

    assert code == 2 and "lacks the label ralphd.docker-proxy=1" in said, said


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("labels", [None, {}, {"maintainer": "me"}, {"ralphd.docker-proxy": ""}],
                         ids=json.dumps)
def test_a_readable_answer_without_the_label_still_runs_under_docker_reap_caller(
        run, monkeypatch, command, labels):
    """Only an answer that is not labels is refused; an older image keeps its warning (A.4)."""
    _as_caller(_labels_answer(json.dumps(labels) + "\n", 0, ""))(run, monkeypatch)
    steps, _ = _recording(run, monkeypatch)

    code, said = _relaunch(run, command)

    assert code == 0, said
    assert steps.count("docker run") == 1


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("algorithm", ["sha256:", ""], ids=["docker", "podman"])
def test_an_image_id_of_64_digits_is_one(run, monkeypatch, command, algorithm):
    run.fake.image_ids[IMAGE] = algorithm + "9" * 64
    steps, _ = _recording(run, monkeypatch)

    code, said = _relaunch(run, command)

    assert code == 0, said
    assert steps.count("docker run") == 1


def test_a_moved_image_whose_recorded_id_is_here_needs_no_answer_for_its_reference(
        run, monkeypatch):
    recorded = _recorded_id(run)
    run.fake.images.add(recorded)
    run.fake.image_labels[recorded] = LABEL
    _inspecting(run, monkeypatch, lambda argv: argv[-1] == IMAGE, ("", 1, "daemon is overloaded"))

    res = _resume(run)

    assert res.returncode == 0, res.stderr
    assert recorded in run.of("run")[-1]


@pytest.mark.parametrize("launch_record", [True, False], ids=["--image", "--default-image"])
def test_a_chosen_image_that_cannot_be_pulled_is_a_step_1_refusal(run, launch_record):
    if launch_record:
        reference, options = "job:unavailable", ["--image", "job:unavailable"]
    else:
        (run.config_dir(RUN) / "launch.json").unlink()
        reference, options = cli.DEFAULT_IMAGE, ["--no-workspace", "--default-image"]
    run.fake.pull_error = "manifest unknown"
    before = _state(run)

    res = _resume(run, *options)

    assert res.returncode == 2, res.stderr
    assert f"docker pull {reference} failed: manifest unknown" in res.stderr
    assert _state(run) == before
    assert not run.of("run") and not run.of("rm")
    assert run.of("pull") == [["pull", reference]]


# -- a relaunch, in order --------------------------------------------------------------

def _recording(ctl, monkeypatch) -> tuple[list[str], list]:
    """The steps of a relaunch as they happen, and the run's state when step 1 has passed."""
    steps: list[str] = []
    passed: list = []

    def noting(owner, name: str, step, *, when=lambda *args: True) -> None:
        real = getattr(owner, name)

        def call(*args, **kwargs):
            answer = real(*args, **kwargs)
            if when(*args):
                steps.append(step)
            return answer

        monkeypatch.setattr(owner, name, call)

    check = cli._check_resume

    def step_1(*args, **kwargs):
        before = _state(ctl)
        plan = check(*args, **kwargs)
        assert _state(ctl) == before, "step 1 writes nothing"
        steps.append("step 1's checks passed")
        passed.append(plan)
        return plan

    monkeypatch.setattr(cli, "_check_resume", step_1)
    noting(cli, "_path_problem", "path check")
    noting(cli, "_replace_proxy_socket_dir", "socket directory")
    noting(callbacks_register.Launches, "add", "callbacks' launch")
    noting(cli, "_write_observed_launch_record", "launch.json")
    noting(cli, "write_in_run_dir", "host.json", when=lambda rdir, name, *a: name == "host.json")
    noting(ctl.fake, "_rm", "old container removed")
    noting(ctl.fake, "_run", "docker run", when=lambda args: "-d" in args)
    return steps, passed


def _relaunch(ctl, command: str) -> tuple[int, str]:
    """Resume by `command`: the exit status and what was said."""
    if command == "resume":
        res = _resume(ctl)
        return res.returncode, res.stderr
    _dangling(ctl)
    swept, _ = _sweep(ctl)
    if swept["resumed"] == [RUN]:
        return 0, ""
    [entry] = swept["failed"]
    said = entry["error"]
    assert said.startswith("resume exited "), entry
    return int(said.removeprefix("resume exited ").partition(":")[0]), said


@pytest.mark.parametrize("command", COMMANDS)
def test_a_relaunch_goes_through_the_steps_in_order(run, monkeypatch, command):
    launched = len(_launches(run))
    steps, _ = _recording(run, monkeypatch)

    code, said = _relaunch(run, command)

    assert code == 0, said
    assert steps == ["path check", "step 1's checks passed", "old container removed",
                     "socket directory", "path check", "callbacks' launch", "docker run",
                     "launch.json", "host.json"]
    assert len(_launches(run)) == launched + 1


def _recording_step_4(ctl, monkeypatch) -> tuple[list[str], list[bool]]:
    """`_recording`, with every write and release after `docker run` too, and whether the
    launch lock was held at each write of `namespace.json`."""
    steps, _ = _recording(ctl, monkeypatch)
    held: list[bool] = []

    def noting(owner, name: str, step: str, *, when=lambda *args: True) -> None:
        real = getattr(owner, name)

        def call(*args, **kwargs):
            noted = when(*args)  # before the call: a release forgets what it held
            answer = real(*args, **kwargs)
            if noted:
                steps.append(step)
            return answer

        monkeypatch.setattr(owner, name, call)

    write = cli.write_run_namespace

    def locked_write(cdir, *args):
        try:
            take_launch_lock(cdir, wait=False).release()
            held.append(False)
        except LaunchLockHeld:
            held.append(True)
        return write(cdir, *args)

    monkeypatch.setattr(cli, "write_run_namespace", locked_write)
    launches = callbacks_register.Launches
    noting(launches, "container", "callbacks' container")
    noting(launches, "release", "callbacks' lock released",
           when=lambda self: self._lock is not None)
    noting(cli, "write_run_namespace", "namespace.json")
    noting(cli, "write_docker_reap", "docker_reap")
    noting(cli, "_write_docker_access_setting", "docker access record")
    noting(launches, "ensure_process", "callbacks' process")
    noting(LaunchLock, "release", "launch lock released", when=lambda self: self.held)
    return steps, held


@pytest.mark.parametrize("case", [*COMMANDS, "resume with a docker flag",
                                  "first resume of an old run"])
def test_step_4_records_the_callbacks_container_before_namespace_json(run, monkeypatch, case):
    options: list[str] = []
    if case == "resume with a docker flag":
        options = ["--allow-docker", "--docker-reap", "all-but-kept"]
    elif case == "first resume of an old run":
        (run.config_dir(RUN) / "launch.json").unlink()
        options = ["--workspace", str(run.tmp / "ws"), "--image", IMAGE]
    steps, held = _recording_step_4(run, monkeypatch)

    if case == "doctor":
        code, said = _relaunch(run, case)
    else:
        res = _resume(run, *options)
        code, said = res.returncode, res.stderr

    assert code == 0, said
    flagged = ["docker access record"] if "--allow-docker" in options else []
    assert steps[steps.index("docker run") + 1:] == [
        "callbacks' container", "callbacks' lock released", "namespace.json", "docker_reap",
        *flagged, "launch.json", "host.json", "callbacks' process", "launch lock released"]
    assert held == [True]


def _kept(ctl) -> dict:
    """The docker access record, the launch record and the callbacks' launch."""
    paths = [ctl.config_dir(RUN) / "docker-access.json", ctl.config_dir(RUN) / "launch.json",
             *sorted((ctl.tmp / "callbacks").rglob("*.json"))]
    return {str(path): Path(path).read_bytes() for path in paths}


@pytest.mark.parametrize("command", COMMANDS)
def test_a_path_swapped_after_step_1_is_refused_in_step_3(run, monkeypatch, command):
    kept, host = _kept(run), run.host_json(RUN)
    steps, _ = _recording(run, monkeypatch)
    done = _between_the_checks(run, monkeypatch, lambda: _swap(run, run.tmp / "ws"))

    code, said = _relaunch(run, command)

    assert done and code == 2 and str(run.tmp / "ws") in said, said
    assert steps[-2:] == ["socket directory", "path check"], "nothing was launched"
    assert _kept(run) == kept and run.host_json(RUN) == host


@pytest.mark.parametrize("command", COMMANDS)
def test_an_old_container_that_cannot_be_removed_starts_nothing(run, monkeypatch, command):
    kept, host = _kept(run), run.host_json(RUN)
    steps, _ = _recording(run, monkeypatch)
    run.fake.rm_error = "device or resource busy"
    launched = len(_launches(run))

    code, said = _relaunch(run, command)

    assert code == 1 and "could not remove the old container" in said, said
    assert "device or resource busy" in said
    assert steps == ["path check", "step 1's checks passed", "old container removed"]
    assert len(_launches(run)) == launched and run.fake.named(NAME) is not None
    assert _kept(run) == kept and run.host_json(RUN) == host
