"""The launch record `launch.json` in a run's config directory (H.2): its one validator, used on
read and on write, and the two writes of `ralphctl start`."""

from __future__ import annotations

import copy
import errno
import json
import os
import shutil
from pathlib import Path

import pytest

from ralphd.cli import main as cli
from ralphd.cli import ui_server
from ralphd.engine.state import (
    LAUNCH_FILE,
    LaunchRecordError,
    read_launch_record,
    write_launch_record,
)
from tests.docker_boundary import InProcessCtl, fake_docker_installed, fake_image_id

RUN = "r1"
IMAGE = "ralphd:test"
FULL_ID = "sha256:" + "a" * 64
RECORD = {
    "schema": 1,
    "runId": RUN,
    "workspace": "/srv/work",
    "workspaces": {},
    "image": {"image": IMAGE, "imageId": None, "imageSource": "pinned", "imageHash": None,
              "imageBase": None, "imageDockerfile": None},
    "network": None,
    "mountSources": {"/srv/keys": "/srv/real-keys", "cache": "cache"},
}
WIRING = {"mode": "p", "env": {},
          "mounts": ["/srv/keys:/keys:ro", "cache:/cache", "/anonymous"]}


@pytest.fixture
def ctl(tmp_path, monkeypatch, capsys):
    with fake_docker_installed(monkeypatch, tmp_path) as fake:
        runner = InProcessCtl(tmp_path, capsys, fake)
        runner.keep_containers = True
        yield runner


@pytest.fixture
def cdir(tmp_path):
    path = tmp_path / "config"
    path.mkdir()
    (path / "llm-wiring.json").write_text(json.dumps(WIRING))
    return path


def _with(change) -> str:
    record = copy.deepcopy(RECORD)
    change(record)
    return json.dumps(record)


def _set(key, value, inside: str | None = None) -> str:
    return _with(lambda r: (r[inside] if inside else r).__setitem__(key, value))


def _drop(key, inside: str | None = None) -> str:
    return _with(lambda r: (r[inside] if inside else r).pop(key))


DAMAGED = {
    "damaged": ("{\x00nonsense", "not JSON"),
    "cut short": (json.dumps(RECORD)[:60], "not JSON"),
    "nested too deeply": ("[" * 60000, "not JSON"),
    "not an object": ("[1]", "not a JSON object"),
    "over 64 KiB": (_set("later", "x" * 65536), "larger than 64 KiB"),
    "another run's": (_set("runId", "r2"), "another run ('r2')"),
    "runId not a string": (_set("runId", 7), "runId"),
    "no schema": (_drop("schema"), "schema"),
    "schema 2": (_set("schema", 2), "schema"),
    "schema true": (_set("schema", True), "schema"),
    "no runId": (_drop("runId"), "runId"),
    **{f"no {key}": (_drop(key), f"it has no {key}")
       for key in ("workspace", "workspaces", "image", "network", "mountSources")},
    "workspace a number": (_set("workspace", 1), "workspace"),
    "workspace relative": (_set("workspace", "work"), "workspace"),
    "workspaces a list": (_set("workspaces", []), "workspaces"),
    "workspaces relative": (_with(lambda r: r.update(workspace=None, workspaces={"a": "w"})),
                            "workspaces"),
    "workspaces bad name": (_with(lambda r: r.update(workspace=None, workspaces={"a/b": "/w"})),
                            "workspaces"),
    "workspace and workspaces": (_set("workspaces", {"a": "/w"}), "both"),
    "image a string": (_set("image", IMAGE), "image is not an object"),
    **{f"image without {key}": (_drop(key, "image"), f"image has no {key}")
       for key in RECORD["image"]},
    **{f"image's {key} a number": (_set(key, 1, "image"), f"image's {key}")
       for key in RECORD["image"]},
    "image reference null": (_set("image", None, "image"), "no reference"),
    "image reference empty": (_set("image", "", "image"), "no reference"),
    "network a number": (_set("network", 5), "network"),
    "network empty": (_set("network", ""), "network"),
    "mountSources a list": (_set("mountSources", []), "mountSources"),
    "mount source to a number": (_set("cache", 3, "mountSources"), "mountSources"),
    "mount source to a relative path": (_set("/srv/keys", "keys", "mountSources"),
                                        "mountSources"),
    "relative source unresolved": (_set("../keys", "../keys", "mountSources"), "mountSources"),
    "volume mapped elsewhere": (_set("cache", "/srv/cache", "mountSources"), "mountSources"),
    "no entry for a wiring path": (_drop("/srv/keys", "mountSources"),
                                   "no mountSources entry for the LLM wiring's mount of /srv/keys"),
    "no entry for a wiring volume": (_drop("cache", "mountSources"), "mount of cache"),
}


@pytest.mark.parametrize("text, reason", DAMAGED.values(), ids=DAMAGED.keys())
def test_a_record_that_is_not_intact_says_why(cdir, text, reason):
    (cdir / LAUNCH_FILE).write_text(text)

    record, problem = read_launch_record(cdir, RUN)

    assert record is None
    assert reason in problem


def test_a_missing_record(cdir):
    assert read_launch_record(cdir, RUN) == (None, "there is no record")


def test_a_symlink_to_an_intact_record_is_not_followed(cdir, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(RECORD))
    (cdir / LAUNCH_FILE).symlink_to(target)

    assert read_launch_record(cdir, RUN) == (None, "it is a symbolic link")


@pytest.mark.parametrize("make", [os.mkdir, os.mkfifo], ids=["directory", "fifo"])
def test_only_a_regular_file_is_read(cdir, make):
    make(cdir / LAUNCH_FILE)

    assert read_launch_record(cdir, RUN) == (None, "it is not a regular file")


@pytest.mark.parametrize("wiring", ['{"mounts": "x:/y"}', '{"mounts": [1]}', "[]"])
def test_wiring_whose_mounts_cannot_be_listed_leaves_no_record_intact(cdir, wiring):
    (cdir / LAUNCH_FILE).write_text(json.dumps(RECORD))
    (cdir / "llm-wiring.json").write_text(wiring)

    assert read_launch_record(cdir, RUN) == (None, "the LLM wiring's mounts cannot be read")


def test_an_intact_record_is_read_with_a_field_this_version_does_not_know(cdir):
    written = {**RECORD, "later": {"a": 1}, "image": {**RECORD["image"], "later": 2}}
    (cdir / LAUNCH_FILE).write_text(json.dumps(written))

    assert read_launch_record(cdir, RUN) == (written, None)


def test_without_wiring_no_mount_source_is_asked_for(cdir):
    (cdir / "llm-wiring.json").unlink()
    write_launch_record(cdir, RUN, {**RECORD, "mountSources": {}})

    assert read_launch_record(cdir, RUN)[1] is None


def test_the_writer_replaces_a_temporary_file_an_interrupted_write_left(cdir):
    (cdir / f"{LAUNCH_FILE}.tmp").write_text("{half")
    assert read_launch_record(cdir, RUN) == (None, "there is no record")

    write_launch_record(cdir, RUN, RECORD)

    assert read_launch_record(cdir, RUN) == (RECORD, None)
    assert not (cdir / f"{LAUNCH_FILE}.tmp").exists()


@pytest.mark.parametrize("record, reason", [
    ({**RECORD, "runId": "r2"}, "another run"),
    ({**RECORD, "mountSources": {}}, "no mountSources entry"),
    ({**RECORD, "later": "x" * 65536}, "larger than 64 KiB"),
])
def test_the_writer_refuses_what_it_could_not_read_back(cdir, record, reason):
    write_launch_record(cdir, RUN, RECORD)
    before = (cdir / LAUNCH_FILE).read_bytes()

    with pytest.raises(LaunchRecordError, match=reason):
        write_launch_record(cdir, RUN, record)

    assert (cdir / LAUNCH_FILE).read_bytes() == before


def test_the_size_limit_counts_the_image_id_at_its_full_length(cdir):
    def size(record) -> int:
        return len(json.dumps(record, indent=2) + "\n")

    full = {**RECORD, "image": {**RECORD["image"], "imageId": FULL_ID}, "later": ""}
    full["later"] = "x" * (64 * 1024 - size(full))
    null = {**full, "image": RECORD["image"]}

    write_launch_record(cdir, RUN, null)
    write_launch_record(cdir, RUN, full)
    assert read_launch_record(cdir, RUN) == (full, None)
    over = {**null, "later": full["later"] + "x"}
    assert size(over) < 64 * 1024
    with pytest.raises(LaunchRecordError, match="larger than 64 KiB"):
        write_launch_record(cdir, RUN, over)


def _image_id_record(image_id, size: int) -> dict:
    """A record holding `image_id` that is `size` bytes as JSON with a full id in its place."""
    record = {**RECORD, "image": {**RECORD["image"], "imageId": FULL_ID}, "later": ""}
    record["later"] = "x" * (size - len(json.dumps(record, indent=2) + "\n"))
    return {**record, "image": {**RECORD["image"], "imageId": image_id}}


def _write_direction(cdir, record) -> str | None:
    try:
        write_launch_record(cdir, RUN, record)
    except LaunchRecordError as exc:
        assert not (cdir / LAUNCH_FILE).exists()
        return str(exc)
    assert read_launch_record(cdir, RUN) == (record, None)
    return None


def _read_direction(cdir, record) -> str | None:
    (cdir / LAUNCH_FILE).write_text(json.dumps(record, indent=2) + "\n")
    read, why = read_launch_record(cdir, RUN)
    assert read == (None if why else record)
    return why


@pytest.mark.parametrize("direction", [_write_direction, _read_direction],
                         ids=["write", "read"])
@pytest.mark.parametrize("image_id", [None, FULL_ID, "sha256:abc"],
                         ids=["null", "full", "short"])
@pytest.mark.parametrize("size, reason", [(65536, None), (65537, "it is larger than 64 KiB")])
def test_both_directions_count_the_image_id_at_its_full_length(cdir, direction, image_id,
                                                               size, reason):
    assert direction(cdir, _image_id_record(image_id, size)) == reason


@pytest.mark.parametrize("image_id", [None, "é" * 20], ids=["null", "raw non-ASCII"])
@pytest.mark.parametrize("over", [0, 1])
def test_a_compact_record_is_read_under_the_same_size_rule(cdir, image_id, over):
    """A record this version did not serialize: one line, UTF-8, no escapes."""
    def stored(record) -> bytes:
        return json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode()

    record = {**RECORD, "image": {**RECORD["image"], "imageId": image_id}, "later": ""}
    counted = len(stored(record)) - len(stored(image_id)) + len(stored(FULL_ID))
    record["later"] = "x" * (65536 + over - counted)
    (cdir / LAUNCH_FILE).write_bytes(stored(record))

    assert read_launch_record(cdir, RUN) == (
        (None, "it is larger than 64 KiB") if over else (record, None))


@pytest.mark.parametrize("over", [0, 1])
def test_an_image_id_longer_than_a_full_one_counts_at_its_own_length(cdir, over):
    long_id = FULL_ID + "a" * 100
    record = _image_id_record(long_id, 65536 - 100 + over)
    reason = "it is larger than 64 KiB" if over else None

    assert _write_direction(cdir, record) == reason
    assert _read_direction(cdir, record) == reason


def _escaped(text: str) -> str:
    return '"' + "".join(f"\\u{ord(c):04x}" for c in text) + '"'


# An image id as Python holds it, and as JSON may spell it: one string has several spellings.
SPELLINGS = {
    "explicit surrogate pair": ("\ud83d\ude00", '"\\ud83d\\ude00"'),
    "one character, escaped as a pair": ("\U0001f600", '"\\ud83d\\ude00"'),
    "lone surrogate": ("\ud83d", '"\\ud83d"'),
    "escaped non-ASCII": ("\u00e9" * 5, '"' + "\\u00e9" * 5 + '"'),
    "escaped to the full length and more": ("\u00e9" * 12, '"' + "\\u00e9" * 12 + '"'),
    "quotes and control characters": ('"\n\x00', '"\\"\\n\\u0000"'),
    "empty": ("", '""'),
}


@pytest.mark.parametrize("over", [0, 1])
@pytest.mark.parametrize("name", SPELLINGS)  # a surrogate as a parameter breaks allure's report
def test_both_directions_count_an_image_id_as_it_is_stored(cdir, name, over):
    """The writer and the reader agree on the same bytes, whatever the id's spelling."""
    image_id, spelling = SPELLINGS[name]
    counted = 65536 + over - max(0, len(spelling) - len(json.dumps(FULL_ID)))
    record = _image_id_record(image_id, counted)
    text = json.dumps(record, indent=2) + "\n"
    assert spelling in text
    reason = "it is larger than 64 KiB" if over else None

    if over:
        with pytest.raises(LaunchRecordError, match=reason):
            write_launch_record(cdir, RUN, record)
        assert not (cdir / LAUNCH_FILE).exists()
        (cdir / LAUNCH_FILE).write_text(text)
    else:
        write_launch_record(cdir, RUN, record)
        assert (cdir / LAUNCH_FILE).read_text() == text

    assert read_launch_record(cdir, RUN) == (None if over else json.loads(text), reason)


@pytest.mark.parametrize("over", [0, 1])
@pytest.mark.parametrize("stored_id", [_escaped("sha256:abc"), _escaped("ab"), _escaped(FULL_ID)],
                         ids=["short", "shorter than a full id", "full"])
def test_an_escaped_image_id_among_other_members_is_counted_as_it_is_stored(cdir, stored_id, over):
    """Another writer's file: `imageId` also a key elsewhere, a repeated member (the last one
    counts), whitespace anywhere."""
    image = json.dumps({k: v for k, v in RECORD["image"].items() if k != "imageId"})
    rest = json.dumps({k: v for k, v in RECORD.items() if k != "image"})
    text = (' {"imageId": "x", "image" : {"imageId": null}, "later": "PAD",\n "image" :\t'
            '{ "imageId": null, "imag\\u0065Id" : ' + stored_id + " , "
            + image[1:] + " , " + rest[1:] + "\n")
    counted = len(text) - len("PAD") + max(0, len(json.dumps(FULL_ID)) - len(stored_id))
    text = text.replace("PAD", "x" * (65536 + over - counted))
    (cdir / LAUNCH_FILE).write_text(text)

    assert read_launch_record(cdir, RUN) == (
        (None, "it is larger than 64 KiB") if over else (json.loads(text), None))


# ------------------------------------------------------------------ `ralphctl start`

def _start(ctl, *argv: str, returncode: int = 0):
    res = ctl.start(RUN, "--port", "45000", "--image", IMAGE, *argv)
    assert res.returncode == returncode, res.stderr
    return res


def _record(ctl) -> dict:
    record, problem = read_launch_record(ctl.config_dir(RUN), RUN)
    assert problem is None, problem
    return record


def _linked(tmp_path, name: str):
    """A directory given through a symlink: (the link, the directory)."""
    real = tmp_path / f"real-{name}"
    real.mkdir()
    link = tmp_path / f"link-{name}"
    link.symlink_to(real)
    return link, real


def test_start_writes_before_docker_run_and_again_with_the_observed_id(ctl, tmp_path, monkeypatch):
    workspace, real = _linked(tmp_path, "ws")
    keys, real_keys = _linked(tmp_path, "keys")
    ctl.write_profile("p", {"mounts": [f"{keys}:/keys:ro", "cache:/cache"]})
    at_run: list[tuple] = []
    run = ctl.fake._run

    def spy(args):
        at_run.append(read_launch_record(ctl.config_dir(RUN), RUN))
        return run(args)

    monkeypatch.setattr(ctl.fake, "_run", spy)

    _start(ctl, "--llm", "p", "--workspace", str(workspace), "--network", "net1")

    expected = {
        "schema": 1,
        "runId": RUN,
        "workspace": str(real),
        "workspaces": {},
        "image": {"image": IMAGE, "imageId": None, "imageSource": "pinned", "imageHash": None,
                  "imageBase": None, "imageDockerfile": None},
        "network": "net1",
        "mountSources": {str(keys): str(real_keys), "cache": "cache"},
    }
    assert at_run == [(expected, None)]
    expected["image"]["imageId"] = fake_image_id(IMAGE)
    assert _record(ctl) == expected
    assert ctl.host_json(RUN)["imageId"] == fake_image_id(IMAGE)


def test_a_relative_mount_source_is_resolved_as_docker_reads_it(tmp_path, monkeypatch):
    (tmp_path / "keys").mkdir()
    (tmp_path / "cwd").mkdir()
    monkeypatch.chdir(tmp_path / "cwd")

    assert cli._resolved_mount_sources(["../keys:/keys", "cache:/cache"]) == {
        "../keys": str((tmp_path / "keys").resolve()), "cache": "cache"}


def test_start_records_named_workspaces_resolved(ctl, tmp_path):
    a, real_a = _linked(tmp_path, "a")
    b, real_b = _linked(tmp_path, "b")

    _start(ctl, "--workspace", f"{a}:one", "--workspace", f"{b}:two")

    record = _record(ctl)
    assert record["workspace"] is None
    assert record["workspaces"] == {"one": str(real_a), "two": str(real_b)}
    assert record["network"] is None and record["mountSources"] == {}


def test_a_record_that_could_not_be_read_back_ends_start_before_docker_run(ctl, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    specs = [arg for i in range(400) for arg in ("--workspace", f"{workspace}:{i:0200}")]

    res = _start(ctl, *specs, returncode=2)

    assert "the launch record cannot be written: it is larger than 64 KiB" in res.stderr
    assert ctl.of("run") == []
    assert not ctl.config_dir(RUN).exists()
    assert not (ctl.registry / "runs" / RUN).exists()


def test_a_failed_second_write_keeps_the_record_written_before_docker_run(ctl, monkeypatch):
    write = cli.write_launch_record
    calls: list[int] = []

    def once(*args):
        calls.append(1)
        if len(calls) > 1:
            raise OSError("disk full")
        write(*args)

    monkeypatch.setattr(cli, "write_launch_record", once)

    res = _start(ctl)

    assert "the image id was not added to the launch record: disk full" in res.stderr
    assert _record(ctl)["image"]["imageId"] is None


def _nothing_left(ctl) -> bool:
    return not any((ctl.registry / kind / RUN).exists()
                   for kind in ("runs", "configs", "control"))


def _raising(ctl, monkeypatch, error: BaseException, *, cid: str | None = None) -> list[bool]:
    """`docker run` raises `error` in the CLI, after its client wrote `cid`. Gives whether the
    launch record was there at each `docker run`."""
    at_run: list[bool] = []

    def run(args):
        at_run.append((ctl.config_dir(RUN) / LAUNCH_FILE).exists())
        if cid:
            Path(args[args.index("--cidfile") + 1]).write_text(cid)
        raise error

    monkeypatch.setattr(ctl.fake, "_run", run)
    return at_run


def test_a_failed_docker_run_leaves_no_record(ctl, monkeypatch):
    monkeypatch.setattr(ctl.fake, "_run", lambda args: ("", 125, "docker: refused"))

    res = _start(ctl, returncode=1)

    assert "docker run failed: docker: refused" in res.stderr
    assert _nothing_left(ctl)


@pytest.mark.parametrize("on_event", [(), ("--on-event", "true")], ids=["plain", "on-event"])
@pytest.mark.parametrize("error, reason", [
    (PermissionError(errno.EACCES, "Permission denied", "docker"), "Permission denied"),
    (OSError(errno.E2BIG, "Argument list too long", "docker"), "Argument list too long"),
    (ValueError("embedded null byte"), "embedded null byte"),
], ids=["not executable", "arguments too long", "a NUL in an argument"])
def test_a_docker_client_that_cannot_be_executed_leaves_no_record(ctl, monkeypatch, error, reason,
                                                                  on_event):
    at_run = _raising(ctl, monkeypatch, error)

    res = _start(ctl, *on_event, returncode=1)

    assert at_run == [True]
    assert "docker run failed: " in res.stderr and reason in res.stderr
    assert _nothing_left(ctl)


def test_an_interrupted_docker_run_leaves_no_record(ctl, monkeypatch):
    at_run = _raising(ctl, monkeypatch, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        ctl.start(RUN, "--port", "45000", "--image", IMAGE)

    assert at_run == [True]
    assert _nothing_left(ctl)


def _made_then(ctl, monkeypatch, end) -> list[str]:
    """`docker run` makes its container, then does `end()`. Gives the containers' ids."""
    run = ctl.fake._run
    made: list[str] = []

    def spy(args):
        run(args)
        made.append(ctl.fake.containers[-1].id)
        return end()

    monkeypatch.setattr(ctl.fake, "_run", spy)
    return made


def _interrupt(*args, **kwargs):
    raise KeyboardInterrupt


@pytest.mark.parametrize("on_event", [(), ("--on-event", "true")], ids=["plain", "on-event"])
def test_an_interrupt_after_the_container_was_created_leaves_neither(ctl, monkeypatch, on_event):
    made = _made_then(ctl, monkeypatch, _interrupt)
    ctl.fake.add_container("bystander")

    with pytest.raises(KeyboardInterrupt):
        ctl.start(RUN, "--port", "45000", "--image", IMAGE, *on_event)

    assert ctl.of("rm") == [["rm", "-f", made[0]]]
    assert [c.name for c in ctl.fake.containers] == ["bystander"]
    assert _nothing_left(ctl)


def test_an_interrupt_with_an_id_but_no_container_leaves_no_record(ctl, monkeypatch):
    _raising(ctl, monkeypatch, KeyboardInterrupt(), cid="c" * 64)

    with pytest.raises(KeyboardInterrupt):
        ctl.start(RUN, "--port", "45000", "--image", IMAGE)

    assert _nothing_left(ctl)


def test_a_failed_docker_run_that_made_a_container_removes_it(ctl, monkeypatch):
    made = _made_then(ctl, monkeypatch, lambda: ("", 127, "docker: cannot start"))

    _start(ctl, returncode=1)

    assert ctl.of("rm") == [["rm", "-f", made[0]]]
    assert ctl.fake.containers == [] and _nothing_left(ctl)


@pytest.mark.parametrize("step", ["write_run_namespace", "_image_record_fields"])
def test_a_start_that_fails_once_its_container_is_up_leaves_neither(ctl, monkeypatch, step):
    real = getattr(cli, step)

    def fails(*args):
        if ctl.fake.containers:
            raise KeyboardInterrupt
        return real(*args)

    monkeypatch.setattr(cli, step, fails)

    with pytest.raises(KeyboardInterrupt):
        ctl.start(RUN, "--port", "45000", "--image", IMAGE)

    assert len(ctl.of("run")) == 1
    assert ctl.fake.containers == [] and _nothing_left(ctl)


def test_a_failed_start_whose_container_stays_leaves_the_run_without_a_record(ctl, monkeypatch,
                                                                              capsys):
    made = _made_then(ctl, monkeypatch, _interrupt)
    ctl.fake.rm_error = "Error response from daemon: busy"

    with pytest.raises(KeyboardInterrupt):
        ctl.start(RUN, "--port", "45000", "--image", IMAGE)

    assert not (ctl.config_dir(RUN) / LAUNCH_FILE).exists()
    assert (ctl.registry / "runs" / RUN).is_dir()
    err = capsys.readouterr().err
    assert "busy" in err and f"docker rm -f {made[0][:12]}; ralphctl rm {RUN} --force" in err

    ctl.fake.rm_error = None
    ctl.fake(["rm", "-f", made[0][:12]])
    res = ctl.run("rm", RUN, "--force", "--yes")

    assert res.returncode == 0, res.stderr
    assert not (ctl.registry / "runs" / RUN).exists() and not ctl.config_dir(RUN).exists()


def test_a_resume_whose_docker_client_cannot_be_executed_says_so(ctl, monkeypatch):
    _start(ctl)
    _finish(ctl)
    _raising(ctl, monkeypatch, PermissionError(errno.EACCES, "Permission denied", "docker"))

    res = ctl.run("resume", RUN, "--port", "45000")

    assert res.returncode == 1
    assert "docker run failed: " in res.stderr and "Permission denied" in res.stderr
    assert ctl.config_dir(RUN).is_dir()


def _leftover(ctl) -> None:
    """A run of this id whose run directory is gone and whose config directory is not."""
    _start(ctl, "--network", "old")
    shutil.rmtree(ctl.registry / "runs" / RUN)
    ctl.fake.containers.clear()


def test_a_start_that_fails_early_leaves_no_record_of_an_earlier_run(ctl):
    _leftover(ctl)

    _start(ctl, "--workspace", "/nonexistent/ws", returncode=2)

    assert not (ctl.config_dir(RUN) / LAUNCH_FILE).exists()


def test_a_start_whose_image_cannot_be_built_leaves_no_record_of_an_earlier_run(ctl, monkeypatch):
    _leftover(ctl)
    monkeypatch.setattr(cli, "resolve_job_image", lambda *a, **kw: cli.die(1, "no image"))

    _start(ctl, returncode=1)

    assert not (ctl.config_dir(RUN) / LAUNCH_FILE).exists()


def test_a_start_of_an_id_in_use_leaves_that_runs_record(ctl):
    _start(ctl, "--network", "old")

    _start(ctl, returncode=2)

    assert _record(ctl)["network"] == "old"


def test_a_reused_id_gets_a_fresh_record(ctl):
    _leftover(ctl)

    _start(ctl, "--network", "new")

    assert _record(ctl)["network"] == "new"


def test_rm_removes_the_record_with_the_config_directory(ctl):
    _start(ctl)
    _finish(ctl)

    res = ctl.run("rm", RUN, "--force", "--yes")

    assert res.returncode == 0, res.stderr
    assert not ctl.config_dir(RUN).exists()


def test_the_hubs_delete_removes_the_record_with_the_config_directory(ctl, monkeypatch):
    _start(ctl)
    _finish(ctl)
    monkeypatch.setenv("RALPHD_REGISTRY", str(ctl.registry))

    status, body = ui_server.delete_run(ctl.registry, RUN)

    assert status == 200, body
    assert not ctl.config_dir(RUN).exists()


def _finish(ctl) -> None:
    (ctl.registry / "runs" / RUN / "status.json").write_text(
        json.dumps({"runId": RUN, "state": "succeeded"}))
    for c in ctl.fake.containers:
        c.state = "exited"
