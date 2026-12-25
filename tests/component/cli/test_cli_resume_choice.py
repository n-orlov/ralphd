"""`ralphctl resume` of a run without an intact launch record (PRD v0.44 H.3): refused until the
options give the whole launch choice, and what that choice then puts on the host and moves."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ralphd.cli import main as cli_main
from tests.component.cli.test_cli_launch_lock import (
    lock_file,
    output_of,
    start_argv,
    wait_until_blocked,
)
from tests.component.cli.test_cli_resume_launch_record import (  # noqa: F401
    FORGED,
    NAME,
    RUN,
    _dir,
    _forge_host_json,
    _launched,
    _record,
    _resume,
    _state,
    _values,
    ctl,
)
from tests.component.cli.test_cli_start_on_event import desk  # noqa: F401

CHOICE = ("--no-workspace", "--default-image")


def _old_run(ctl, *argv: str) -> Path:
    """A run whose job container has exited and that has no launch record, with a `host.json`
    that names what the job would like: the record's path."""
    res = ctl.start(RUN, *argv)
    assert res.returncode == 0, res.stderr
    ctl.fake.named(NAME).state = "exited"
    ctl.forget()
    _forge_host_json(ctl, "one")
    path = ctl.config_dir(RUN) / "launch.json"
    path.unlink()
    return path


def _refused(ctl, *argv: str, code: int = 2) -> str:
    """A `resume` that is refused changes nothing and only asks docker about containers."""
    before, asked = _state(ctl), len(ctl.fake.calls)
    res = _resume(ctl, *argv)
    assert res.returncode == code, res.stderr
    assert _state(ctl) == before
    assert all(call[0] == "inspect" for call in ctl.fake.calls[asked:]), ctl.fake.calls[asked:]
    return res.stderr


# -- the choice ----------------------------------------------------------------

@pytest.mark.parametrize("image", [("--image", "job:2"), ("--default-image",)], ids=["image", "default-image"])
@pytest.mark.parametrize("layout", ["unnamed", "named", "none"])
def test_an_old_run_is_resumed_with_what_the_options_choose(ctl, layout, image):
    _old_run(ctl, "--image", "job:1", "--network", "net-1")
    real = _dir(ctl, "real")
    (ctl.tmp / "link").symlink_to(real)
    a, b = _dir(ctl, "repo-a"), _dir(ctl, "repo-b")
    options, mounts, workspace, workspaces = {
        "unnamed": (["--workspace", str(ctl.tmp / "link")], [f"{real}:/workspace"], str(real), {}),
        "named": (["--workspace", f"{a}:a", "--workspace", f"{b}:b"],
                  [f"{a}:/workspace/a", f"{b}:/workspace/b"], None, {"a": str(a), "b": str(b)}),
        "none": (["--no-workspace"], [], None, {}),
    }[layout]
    chosen = "job:2" if image[0] == "--image" else cli_main.DEFAULT_IMAGE

    res = _resume(ctl, *options, *image)

    assert res.returncode == 0, res.stderr
    argv = _launched(ctl)
    assert argv[-1] == chosen
    assert [v for v in _values(argv, "-v") if ":/workspace" in v] == sorted(mounts)
    assert _values(argv, "--network") == [], "the default network, not host.json's"
    assert not [a for a in argv if FORGED in a or "someone-elses" in a]
    record = _record(ctl)
    assert (record["workspace"], record["workspaces"], record["network"]) == (workspace, workspaces, None)
    assert record["image"]["image"] == chosen
    assert record["image"]["imageId"] == ctl.host_json(RUN)["imageId"] is not None
    host = ctl.host_json(RUN)
    assert (host.get("workspace"), host.get("workspaces", {}), host.get("network")) == (workspace, workspaces, None)


def test_the_network_option_is_part_of_the_choice_and_recorded(ctl):
    _old_run(ctl)

    res = _resume(ctl, *CHOICE, "--network", "net-2")

    assert res.returncode == 0, res.stderr
    assert _values(_launched(ctl), "--network") == ["net-2"]
    assert _record(ctl)["network"] == "net-2"


def test_the_llm_wirings_sources_are_resolved_and_recorded_anew(ctl):
    _old_run(ctl)
    keys = _dir(ctl, "keys")
    (ctl.tmp / "keys-link").symlink_to(keys)
    wiring = ctl.config_dir(RUN) / "llm-wiring.json"
    wiring.write_text(json.dumps({"mounts": [f"{ctl.tmp}/keys-link:/keys:ro", "cache:/cache"]}))

    res = _resume(ctl, *CHOICE)

    assert res.returncode == 0, res.stderr
    assert _record(ctl)["mountSources"] == {f"{ctl.tmp}/keys-link": str(keys), "cache": "cache"}


def test_an_emptied_run_directory_is_resumed_with_the_choice_only(ctl):
    _old_run(ctl)
    shutil.rmtree(ctl.registry / "runs" / RUN)
    (ctl.registry / "runs" / RUN).mkdir()

    said = _refused(ctl)
    res = _resume(ctl, *CHOICE)

    assert "is empty" in said and "--no-workspace" in said, said
    assert res.returncode == 0, res.stderr


# -- the refusals --------------------------------------------------------------

def _write(path: Path, text: str) -> None:
    path.write_text(text)


def _symlinked(path: Path) -> None:
    intact = path.with_name("elsewhere.json")
    path.rename(intact)
    path.symlink_to(intact)


SPOILED = {
    "missing": lambda path, doc: path.unlink(),
    "damaged": lambda path, doc: _write(path, "{damaged"),
    "cut-short": lambda path, doc: _write(path, json.dumps(doc)[:len(json.dumps(doc)) // 2]),
    "symlinked": lambda path, doc: _symlinked(path),
    "another-runs": lambda path, doc: _write(path, json.dumps({**doc, "runId": "r2"})),
    "incomplete": lambda path, doc: _write(path, json.dumps({k: v for k, v in doc.items() if k != "image"})),
}


@pytest.mark.parametrize("spoiled", SPOILED)
def test_a_record_that_is_not_intact_is_refused_and_replaced_by_the_choice(ctl, spoiled):
    res = ctl.start(RUN, "--on-event", "true", "--image", "job:1")
    assert res.returncode == 0, res.stderr
    ctl.fake.named(NAME).state = "exited"
    path = ctl.config_dir(RUN) / "launch.json"
    SPOILED[spoiled](path, _record(ctl))

    said = _refused(ctl, "--iterations", "+3", "--no-allow-docker")

    assert f"no intact launch record at {path} (" in said, said
    for option in ("--workspace DIR[:NAME]", "--no-workspace", "--image REF", "--default-image"):
        assert option in said
    assert f"ralphctl resume {RUN} " in said
    assert path.is_symlink() == (spoiled == "symlinked")

    res = _resume(ctl, *CHOICE)

    assert res.returncode == 0, res.stderr
    assert not path.is_symlink() and _record(ctl)["runId"] == RUN


@pytest.mark.parametrize("given, lacks, has", [
    ((), "lacks the workspaces and the image", ()),
    (("--no-workspace",), "lacks the image --", ("--workspace",)),
    (("--workspace", "."), "lacks the image --", ("--workspace",)),
    (("--image", "job:2"), "lacks the workspaces --", ("--image",)),
    (("--default-image",), "lacks the workspaces --", ("--image",)),
], ids=["nothing", "no-workspace", "workspace", "image", "default-image"])
def test_a_partial_choice_is_refused_naming_what_is_missing(ctl, given, lacks, has):
    _old_run(ctl)

    said = _refused(ctl, *given)

    assert lacks in said, said
    added = said.split(f"ralphctl resume {RUN} ")[1]
    for option in ("--workspace", "--image"):
        assert (option in added) == (option not in has), added


@pytest.mark.parametrize("options", [("--workspace", "."), ("--no-workspace",), ("--default-image",)],
                         ids=["workspace", "no-workspace", "default-image"])
def test_an_intact_record_refuses_the_new_options(ctl, options):
    res = ctl.start(RUN, "--on-event", "true")
    assert res.returncode == 0, res.stderr
    ctl.fake.named(NAME).state = "exited"

    said = _refused(ctl, *options)

    assert f"{options[0]} cannot be used" in said and str(ctl.config_dir(RUN) / "launch.json") in said, said


@pytest.mark.parametrize("options, why", [
    (("--workspace", "not-there", "--image", "job:2"), "is not a directory"),
    (("--workspace", "{a}", "--workspace", "{b}:b", "--image", "job:2"), "needs a name"),
    (("--workspace", "{a}:x", "--workspace", "{b}:x", "--image", "job:2"), "a name of its own"),
    (("--workspace", "{a}", "--no-workspace", "--image", "job:2"), "not allowed with"),
    (("--no-workspace", "--default-image", "--image", "job:2"), "not allowed with"),
], ids=["not-a-directory", "unnamed-of-two", "one-name-twice", "both-workspace-options", "both-image-options"])
def test_a_choice_that_start_would_not_take_is_refused(ctl, options, why):
    _old_run(ctl)
    a, b = _dir(ctl, "repo-a"), _dir(ctl, "repo-b")

    said = _refused(ctl, *(option.format(a=a, b=b) for option in options))

    assert why in said, said


@pytest.mark.parametrize("namespace", ["lost", "damaged"])
def test_when_the_prefix_record_refuses_too_one_message_names_both_and_exits_5(ctl, namespace):
    path = _old_run(ctl)
    prefix_record = ctl.config_dir(RUN) / "namespace.json"
    if namespace == "lost":
        prefix_record.unlink()
        ctl.fake.containers.clear()  # one that passed the owner check would settle the prefix
    else:
        prefix_record.write_text("{damaged")

    both = _refused(ctl, code=5)
    one = _refused(ctl, *CHOICE, code=5)

    assert str(prefix_record) in both and str(path) in both, both
    assert "--no-workspace" in both and "--default-image" in both
    assert str(prefix_record) in one and str(path) not in one, one


@pytest.mark.parametrize("options", [(), CHOICE], ids=["no-choice", "choice"])
def test_a_second_resume_that_waited_for_a_start_that_failed_exits_2(desk, options):
    held = desk.hold("on-run")
    desk.hook("on-run", (desk.dir / "on-run").read_text() + "echo no-room >&2; exit 125")
    first = desk.spawn(*start_argv(desk, False))
    desk.marked(held)
    second = desk.spawn("resume", "my-run", *options)
    wait_until_blocked(second, lock_file(desk))
    desk.release()
    first_code, first_err = output_of(first)
    code, err = output_of(second)

    assert first_code == 1 and "no-room" in first_err, first_err
    assert code == 2 and "no intact launch record" in err, err
    assert ("--no-workspace" in err and "--default-image" in err) == (not options), err
    assert len(desk.calls("run")) == 1, "the start's only"
    assert not desk.rdir().exists() and not desk.cdir().exists()


# -- a run whose `start` is not complete: the options are named, and are not enough ---------------

UNFINISHED = ("only-directories", "no-config-directory", "no-job-yaml")


def _unfinished(ctl, how: str) -> Path:
    """What a `start` leaves that was killed early; or a run that lost its `job.yaml`."""
    if how == "no-job-yaml":
        path = _old_run(ctl)
        (path.parent / "job.yaml").unlink()
        return path
    (ctl.registry / "runs" / RUN).mkdir(parents=True)
    path = ctl.config_dir(RUN) / "launch.json"
    if how == "only-directories":
        path.parent.mkdir(parents=True)
    return path


@pytest.mark.parametrize("given, lacks", [
    ((), ("--workspace DIR[:NAME]", "--no-workspace", "--image REF", "--default-image")),
    (("--no-workspace",), ("--image REF", "--default-image")),
    (("--default-image",), ("--workspace DIR[:NAME]", "--no-workspace")),
    (CHOICE, ()),
], ids=["nothing", "no-workspace", "default-image", "whole-choice"])
@pytest.mark.parametrize("how", UNFINISHED)
def test_an_unfinished_start_is_refused_naming_the_options_too(ctl, how, given, lacks):
    path = _unfinished(ctl, how)

    said = _refused(ctl, *given)

    assert f"no intact launch record at {path} (there is no record; " in said, said
    for option in ("--workspace DIR[:NAME]", "--no-workspace", "--image REF", "--default-image"):
        assert (option in said) == (option in lacks), said
    assert (f"Add the options: ralphctl resume {RUN} " in said) == bool(lacks), said
    assert "let its `ralphctl start` end" in said, said


def test_the_prefix_record_and_a_missing_job_yaml_are_named_in_one_message(ctl):
    path = _unfinished(ctl, "no-job-yaml")
    prefix_record = ctl.config_dir(RUN) / "namespace.json"
    prefix_record.write_text("{damaged")

    said = _refused(ctl, *CHOICE, code=5)

    assert str(prefix_record) in said and str(path) in said and "job.yaml" in said, said


# -- the legacy token files ----------------------------------------------------

TOKENS = (".api-token", ".control-token")


def _legacy_layout(ctl) -> dict[str, Path]:
    """An old run whose tokens are in the run directory, where a build before 0.29 wrote them."""
    _old_run(ctl, "--api-token", "auto")
    planted = {}
    for name in TOKENS:
        (ctl.registry / "control" / RUN / name).unlink()
        planted[name] = ctl.registry / "runs" / RUN / name
        planted[name].write_text(f"legacy{name}")
    return planted


def _moved(ctl) -> dict[str, str]:
    return {name: path.read_text() for name in TOKENS
            if (path := ctl.registry / "control" / RUN / name).exists()}


def test_a_failed_docker_run_leaves_the_tokens_moved_and_no_record(ctl, monkeypatch):
    planted = _legacy_layout(ctl)
    monkeypatch.setattr(ctl.fake, "_run", lambda args: ("", 125, "docker: no room"))

    res = _resume(ctl, *CHOICE)

    assert res.returncode == 1 and "no room" in res.stderr, res.stderr
    assert _moved(ctl) == {name: f"legacy{name}" for name in TOKENS}
    assert not [name for name, path in planted.items() if path.exists()]
    assert not (ctl.config_dir(RUN) / "launch.json").exists()


def test_the_record_is_written_once_the_container_is_up_after_the_tokens_moved(ctl, monkeypatch):
    _legacy_layout(ctl)
    seen: list[tuple[bool, dict]] = []
    run = ctl.fake._run

    def answer(args):
        seen.append(((ctl.config_dir(RUN) / "launch.json").exists(), _moved(ctl)))
        return run(args)

    monkeypatch.setattr(ctl.fake, "_run", answer)

    res = _resume(ctl, *CHOICE)

    assert res.returncode == 0, res.stderr
    assert seen == [(False, {name: f"legacy{name}" for name in TOKENS})]
    assert f"RALPHD_CONTROL_TOKEN=legacy{TOKENS[1]}" in _launched(ctl)
    assert (ctl.config_dir(RUN) / "launch.json").is_file()


@pytest.mark.parametrize("options", [(), ("--no-workspace",), ("--workspace", "not-there", "--default-image")],
                         ids=["no-choice", "partial", "not-a-directory"])
def test_a_resume_refused_in_step_1_moves_no_token(ctl, options):
    planted = _legacy_layout(ctl)

    _refused(ctl, *options)

    assert _moved(ctl) == {}
    assert all(path.exists() for path in planted.values())


def test_a_symlinked_control_token_is_deleted_unread(ctl):
    planted = _legacy_layout(ctl)
    target = ctl.tmp / "not-the-jobs"
    target.write_text("a-secret-of-the-host")
    planted[".control-token"].unlink()
    planted[".control-token"].symlink_to(target)

    res = _resume(ctl, *CHOICE)

    assert res.returncode == 0, res.stderr
    assert not planted[".control-token"].is_symlink()
    assert ".control-token" not in _moved(ctl)
    assert not [a for a in _launched(ctl) if "a-secret-of-the-host" in a]
    assert target.read_text() == "a-secret-of-the-host"
