"""The hub's delete endpoint -- `DELETE /api/runs/<id>` (task 030, #19).

One-command delete from the hub: the same removal `ralphctl rm --force`
performs (job container, siblings, run dir, job config dir), behind a gate
that is deliberately STRICTER than the CLI's -- a recorded terminal state, or
a 409 naming the reason and touching nothing at all.

Three tiers, in the house style:

* an in-process unit tier on `ui_server.deletion_refusal`, the gate's wording
  and its one policy decision;
* the hub tier: the hub's own server, served in this process over a temp
  registry, with an in-process docker (`tests/docker_boundary.py`'s
  `FakeDocker`) answering the CLI's docker calls, so the precise docker argv
  and what survives a refusal are assertions rather than claims -- including
  that the hub's argv is `ralphctl rm --force`'s own argv modulo the run id.

The one real-daemon case (a run started for real, then deleted through the
hub's HTTP endpoint) lives in `tests/e2e/test_hub_delete_docker.py`.
"""

from __future__ import annotations

import json
import shutil
import types

import pytest

from ralphd.cli import main as cli_main
from ralphd.cli import ui_server
from ralphd.engine.state import NONTERMINAL_STATES, TERMINAL_STATES, write_docker_reap, write_run_namespace
from tests.docker_boundary import (
    REAP_CASES,
    add_job_container,
    add_siblings,
    job_container_id,
    reap_listing,
)
from tests.engine_listener import listening
from tests.hub_inprocess import seed_run as _seed


def rm_targets(rec: list[list[str]]) -> list[str]:
    return [a[2] for a in rec if a[:2] == ["rm", "-f"]]


# --------------------------------------------------------------------------
# unit tier: the gate and its wording
# --------------------------------------------------------------------------
@pytest.mark.parametrize("state", TERMINAL_STATES)
def test_a_terminal_run_may_be_deleted(state):
    assert ui_server.deletion_refusal({"state": state}) is None


@pytest.mark.parametrize("state", [s for s in NONTERMINAL_STATES if s != "finishing"])
def test_an_active_run_is_refused_with_its_state_named(state):
    reason = ui_server.deletion_refusal({"state": state})
    assert reason == ui_server.DELETE_REFUSED_ACTIVE.format(state=state)
    assert state in reason


def test_a_finishing_run_is_refused_with_finishing_wording_not_still_active():
    """Task 013 (#56): `finishing` is its OWN sentence -- the verdict is
    already settled and on disk, so "abort or stop it first"
    (`DELETE_REFUSED_ACTIVE`) would be a lie about a run with nothing left to
    abort. The refusal names the state as `finishing`, not the generic
    active wording."""
    reason = ui_server.deletion_refusal({"state": "finishing"})
    assert reason == ui_server.DELETE_REFUSED_FINISHING
    assert reason != ui_server.DELETE_REFUSED_ACTIVE.format(state="finishing")
    assert "finishing" in reason
    assert "abort" not in reason


@pytest.mark.parametrize("status", [
    {},                                 # no status.json / no state key
    {"state": None},
    {"state": ""},
    {"state": "wat"},                   # unrecognized by this build
    {"state": "SUCCEEDED"},             # not the recorded spelling
])
def test_a_state_we_cannot_read_is_not_permission(status):
    """`unknown is not zero` with teeth: an absent, empty or unrecognized
    state is refused in its own words -- neither silently deleted nor
    mislabelled as an active run."""
    reason = ui_server.deletion_refusal(status)
    assert reason
    assert reason != ui_server.DELETE_REFUSED_ACTIVE.format(
        state=status.get("state"))
    assert reason == ui_server.DELETE_REFUSED_UNKNOWN.format(
        state=status.get("state") or ui_server.UNKNOWN_STATE)


def test_the_unknown_refusal_points_at_the_cli_escape_hatch():
    """The hub refuses what the CLI can still do, so it says so."""
    reason = ui_server.deletion_refusal({})
    assert ui_server.UNKNOWN_STATE in reason
    assert "rm --force" in reason


def test_the_gate_is_stricter_than_the_cli_on_a_zombie_run_dir():
    """`ralphctl rm --force` deletes a run dir recording `running` whose
    container is already gone (tests/test_cli_rm_force.py); a one-click
    button in a browser must not, because the hub cannot establish the job
    is over."""
    assert ui_server.deletion_refusal({"state": "running"})


# --------------------------------------------------------------------------
# hub tier: the endpoint, over an in-process docker
# --------------------------------------------------------------------------
def test_delete_stops_the_container_then_removes_everything(make_hub):
    """The headline case: a finished run whose container record is still
    around is gone -- container, sibling, run dir, config dir -- in one
    HTTP call, and it leaves the run list."""
    hub = make_hub(container=True, siblings=('sib1', 'sib2'))
    hub.seed("hub-done", state="succeeded")
    assert "hub-done" in hub.run_ids()

    code, body = hub.delete("hub-done")

    assert code == 200, body
    assert body == {"removed": "hub-done", "stoppedContainer": True}
    rec = hub.recorded()
    assert ["rm", "-f", job_container_id("ralphd-hub-done")] in rec
    assert reap_listing("hub-done") in rec
    assert ["rm", "-f", "sib1"] in rec
    assert ["rm", "-f", "sib2"] in rec
    # #7 discipline unchanged: host-side reaping filters on the run id ALONE
    assert not any(a.startswith("label=ralphd.role") for argv in rec for a in argv)
    assert not hub.run_dir("hub-done").exists()
    assert not hub.config_dir("hub-done").exists()
    assert hub.run_ids() == []


def test_delete_of_a_run_with_no_container_still_reaps_siblings(make_hub):
    hub = make_hub(siblings=('sib7',))
    hub.seed("hub-nocont", state="failed")

    code, body = hub.delete("hub-nocont")

    assert code == 200, body
    assert body == {"removed": "hub-nocont", "stoppedContainer": False}
    rec = hub.recorded()
    assert ["rm", "-f", job_container_id("ralphd-hub-nocont")] not in rec
    assert ["rm", "-f", "sib7"] in rec          # siblings still reaped
    assert not hub.run_dir("hub-nocont").exists()
    assert not hub.config_dir("hub-nocont").exists()


def test_delete_uses_the_cli_removal_sequence(make_hub):
    """The hub does not grow a second teardown: the docker calls it makes are
    `ralphctl rm --force`'s calls, in `rm --force`'s order (which task 029
    already pins to `stop`'s)."""
    hub = make_hub(container=True, siblings=('sibA',))
    hub.seed("hub-seq", state="succeeded")
    hub.delete("hub-seq")
    hub_argv = hub.recorded()

    hub.ctl.forget()
    _seed(hub.registry, "cli-seq", state="succeeded")
    add_job_container(hub.fake, hub.registry, "cli-seq")
    res = hub.ctl.run("rm", "cli-seq", "--yes", "--force")
    assert res.returncode == 0, res.stderr
    cli_argv = hub.recorded()

    # identical modulo the run id each surface was given
    ids = [job_container_id(f"ralphd-{run}") for run in ("hub-seq", "cli-seq")]
    assert [[x.replace("hub-seq", "cli-seq").replace(*ids) for x in a] for a in hub_argv] \
        == cli_argv


@pytest.mark.parametrize("state", sorted(NONTERMINAL_STATES))
def test_delete_refuses_an_active_run_and_touches_nothing(make_hub, state):
    """During the reflect unwind (`finishing`) the 409 names the run as
    finishing, matching `deletion_refusal`'s dedicated sentence -- not the
    generic "still active" wording the other nonterminal states get."""
    hub = make_hub(container=True, siblings=('sib1',))
    hub.seed(f"hub-{state}", state=state)

    code, body = hub.delete(f"hub-{state}")

    assert code == 409
    assert body["error"] == (ui_server.DELETE_REFUSED_FINISHING if state == "finishing"
                             else ui_server.DELETE_REFUSED_ACTIVE.format(state=state))
    assert body == {"error": body["error"], "runId": f"hub-{state}",
                    "state": state}
    # not even a `docker inspect`: a refusal is decided from the recorded
    # state alone
    assert hub.recorded() == []
    assert (hub.run_dir(f"hub-{state}") / "status.json").exists()
    assert hub.config_dir(f"hub-{state}").exists()
    assert f"hub-{state}" in hub.run_ids()


def test_an_idle_finished_run_with_a_live_container_is_still_deletable(make_hub):
    """Fact 3 (PRD): `on_complete: idle` keeps a finished run's container up
    ON PURPOSE. The gate must key on the recorded STATE (the engine no
    longer has work to do), never on whether the container happens to still
    be running -- otherwise every `on_complete: idle` run becomes
    permanently undeletable the moment requirement A's `finishing` state
    lands. This is the regression the obvious "refuse while a container is
    up" fix would introduce."""
    hub = make_hub(container=True, siblings=('sib-idle',))
    rdir = hub.seed("hub-idle-done", state="succeeded")
    cdir = hub.config_dir("hub-idle-done")
    (cdir / "job.yaml").write_text("iterations: 3\non_complete: idle\n")

    assert "hub-idle-done" in hub.run_ids()
    code, body = hub.delete("hub-idle-done")

    assert code == 200, body
    assert body == {"removed": "hub-idle-done", "stoppedContainer": True}
    assert ["rm", "-f", job_container_id("ralphd-hub-idle-done")] in hub.recorded()
    assert not rdir.exists()
    assert not cdir.exists()


@pytest.mark.parametrize("kwargs,named", [
    ({"state": None}, ui_server.UNKNOWN_STATE),        # no status.json at all
    ({"status": "{ this is not json"}, ui_server.UNKNOWN_STATE),  # unreadable
    ({"status": json.dumps({"state": "wat"})}, "wat"),  # unrecognized state
])
def test_delete_refuses_when_it_cannot_establish_the_job_is_over(
        make_hub, kwargs, named):
    hub = make_hub(container=True)
    hub.seed("hub-mystery", **kwargs)

    code, body = hub.delete("hub-mystery")

    assert code == 409
    assert body["error"] == ui_server.DELETE_REFUSED_UNKNOWN.format(state=named)
    assert hub.recorded() == []
    assert hub.run_dir("hub-mystery").exists()
    assert hub.config_dir("hub-mystery").exists()


def test_delete_refuses_when_docker_cannot_say_whether_the_container_exists(make_hub):
    """E.2: a daemon that refuses (the client ran, the answer was not a
    missing-container response) leaves the container unknown, and a run whose
    container is unknown is not deleted -- container teardown, siblings and
    both directories are left alone."""
    hub = make_hub(container=True, siblings=('sibU',))
    hub.seed("hub-unknown", state="succeeded")
    hub.fake.inspect_error = "Cannot connect to the Docker daemon. Is it running?"

    code, body = hub.delete("hub-unknown")

    assert code == 409
    assert body["error"] == ui_server.DELETE_REFUSED_CONTAINER_UNKNOWN
    assert rm_targets(hub.recorded()) == []
    assert hub.run_dir("hub-unknown").exists()
    assert hub.config_dir("hub-unknown").exists()


# --------------------------------------------------------------------------
# F.3: the container under the run's name must be this run's, in this registry
# --------------------------------------------------------------------------
FOREIGN = {
    "missing label": {"labels": {}},
    "another run's label": {"labels": {"ralphd.run": "hub-other", "ralphd.role": "job"}},
    "another registry's bind": {"binds": ["/elsewhere/runs/hub-theirs:/run/ralphd"]},
    "no bind": {"binds": []},
}


def _owned(hub, monkeypatch, run_id: str = "hub-theirs"):
    """A finished run, its job container, and the engine calls made from here on."""
    hub.seed(run_id, state="succeeded")
    calls: list[str] = []
    monkeypatch.setattr(cli_main, "api", lambda run, method, path, *a, **kw: calls.append(path))
    return hub.fake.named(f"ralphd-{run_id}"), calls


def _assert_refused(hub, calls, run_id: str = "hub-theirs") -> str:
    held = [(c.id, c.name, c.state) for c in hub.fake.containers]
    job = (hub.config_dir(run_id) / "job.yaml").read_text()

    code, body = hub.delete(run_id)

    assert code == 409, body
    assert hub.recorded() == [["inspect", "--type", "container", f"ralphd-{run_id}"]]
    assert calls == []
    assert [(c.id, c.name, c.state) for c in hub.fake.containers] == held
    assert (hub.config_dir(run_id) / "job.yaml").read_text() == job
    assert hub.run_dir(run_id).exists()
    return body["error"]


@pytest.mark.parametrize("case", FOREIGN)
def test_delete_refuses_a_container_that_fails_the_owner_check(make_hub, monkeypatch, case):
    hub = make_hub(container=True, siblings=('sibF',))
    container, calls = _owned(hub, monkeypatch)
    for attribute, value in FOREIGN[case].items():
        setattr(container, attribute, value)

    error = _assert_refused(hub, calls)

    assert "ralphd-hub-theirs" in error and f"docker rm -f {container.id[:12]}" in error


def test_delete_of_an_unanswered_inspection_calls_no_engine_and_removes_nothing(make_hub, monkeypatch):
    hub = make_hub(container=True, siblings=('sibF',))
    _, calls = _owned(hub, monkeypatch)
    hub.fake.inspect_error = "permission denied"

    assert _assert_refused(hub, calls) == ui_server.DELETE_REFUSED_CONTAINER_UNKNOWN


def test_delete_passes_a_symlinked_registry(make_hub, monkeypatch, tmp_path):
    hub = make_hub(container=True)
    container, _ = _owned(hub, monkeypatch)
    link = tmp_path / "link"
    link.symlink_to(hub.registry)
    container.binds = [f"{link}/runs/hub-theirs:/run/ralphd"]

    code, body = hub.delete("hub-theirs")

    assert code == 200, body
    assert ["rm", "-f", container.id] in hub.recorded()


def test_delete_passes_the_recorded_id_with_a_rewritten_bind(make_hub, monkeypatch):
    hub = make_hub(container=True)
    container, _ = _owned(hub, monkeypatch)
    container.binds = ["/rewritten/elsewhere:/run/ralphd"]
    write_run_namespace(hub.config_dir("hub-theirs"), "ralphd", container.id)

    code, body = hub.delete("hub-theirs")

    assert code == 200, body
    assert ["rm", "-f", container.id] in hub.recorded()


@pytest.mark.parametrize("there", [True, False])
def test_delete_of_a_run_that_lost_its_record(make_hub, monkeypatch, there):
    hub = make_hub(container=True)
    _, calls = _owned(hub, monkeypatch)
    write_docker_reap(hub.config_dir("hub-theirs"), "caller", "start")
    if not there:
        hub.fake.containers.clear()
        error = _assert_refused(hub, calls)
        assert str(hub.config_dir("hub-theirs") / "namespace.json") in error
        assert '{"labelPrefix": ' in error
        return

    code, body = hub.delete("hub-theirs")

    assert code == 200, body
    assert not hub.config_dir("hub-theirs").exists()


def test_delete_keeps_the_run_when_the_container_cannot_be_removed(make_hub):
    hub = make_hub(container=True, siblings=('sibS',))
    hub.seed("hub-stuck", state="succeeded")
    hub.fake.rm_error = "Error response from daemon: removal already in progress"

    code, body = hub.delete("hub-stuck")

    assert code == 500
    assert "could not remove container ralphd-hub-stuck" in body["error"]
    assert ["rm", "-f", "sibS"] not in hub.recorded()
    assert hub.run_dir("hub-stuck").exists()
    assert hub.config_dir("hub-stuck").exists()


# --------------------------------------------------------------------------
# F.3: the order of a removal, and the reap's own check
# --------------------------------------------------------------------------
def _sibling(hub, run_id: str, name: str, **labels):
    """A container of the fake daemon with this run's label (`make_hub(siblings=...)` only
    scripts what `ps` prints, which holds no labels and cannot be removed)."""
    return hub.fake.add_container(name, cid=name, labels={
        "ralphd.run": run_id, **{f"ralphd.{key}": value for key, value in labels.items()}})


def _steps(hub, monkeypatch) -> list[tuple]:
    """Every step of a delete, in the order it was taken."""
    steps: list[tuple] = []
    answer, rmtree = hub.fake._answer, shutil.rmtree

    def docker(argv):
        steps.append((argv[0], argv[-1] if argv[0] in ("inspect", "rm") else None))
        return answer(argv)

    def remove(path, *args, **kwargs):
        if str(path).startswith(str(hub.registry)):
            steps.append(("rmtree", path.parent.name))
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(hub.fake, "_answer", docker)
    monkeypatch.setattr(cli_main, "shutil", types.SimpleNamespace(**{**vars(shutil), "rmtree": remove}))
    monkeypatch.setattr(cli_main, "api", lambda run, method, path, *a, **kw: steps.append(("api", path)))
    monkeypatch.setattr(cli_main, "_forget_callbacks", lambda run: steps.append(("callbacks", run)))
    return steps


@pytest.mark.parametrize("there", [True, False], ids=["job container", "no job container"])
def test_delete_goes_check_teardown_directories_callbacks(make_hub, monkeypatch, there):
    hub = make_hub(container=True)
    hub.seed("hub-order", state="succeeded")
    _sibling(hub, "hub-order", "sibO", role="sibling")
    name = "ralphd-hub-order"
    if not there:
        hub.fake.containers.remove(hub.fake.named(name))
    steps = _steps(hub, monkeypatch)

    code, body = hub.delete("hub-order")

    assert code == 200, body
    teardown = [("api", "/shutdown"), ("rm", job_container_id(name))] if there else []
    assert steps == [("inspect", name), ("ps", None), *teardown, ("ps", None), ("rm", "sibO"),
                     ("rmtree", "runs"), ("rmtree", "configs"), ("callbacks", "hub-order")]


@pytest.mark.parametrize("there", [True, False], ids=["job container", "no job container"])
def test_delete_keeps_the_run_and_its_callbacks_when_the_reap_fails_part_way(make_hub, monkeypatch, there):
    hub = make_hub(container=True)
    hub.seed("hub-part", state="succeeded")
    for name in ("sib1", "sib2"):
        _sibling(hub, "hub-part", name, role="sibling")
    if not there:
        hub.fake.containers.remove(hub.fake.named("ralphd-hub-part"))
    remove = hub.fake._rm
    monkeypatch.setattr(hub.fake, "_rm", lambda args: ("", 1, "Error: device or resource busy")
                        if args[-1] == "sib2" else remove(args))
    steps = _steps(hub, monkeypatch)

    code, body = hub.delete("hub-part")

    assert code == 500, body
    assert "device or resource busy" in body["error"] and "was not deleted" in body["error"]
    assert [c.id for c in hub.fake.containers] == ["sib2"]
    assert not [s for s in steps if s[0] in ("rmtree", "callbacks")]
    assert hub.run_dir("hub-part").exists() and hub.config_dir("hub-part").exists()


def test_delete_refuses_a_job_role_container_that_fails_the_check(make_hub, monkeypatch):
    hub = make_hub(container=True)
    _, calls = _owned(hub, monkeypatch)
    _sibling(hub, "hub-theirs", "nested", role="job")
    held = [c.id for c in hub.fake.containers]

    code, body = hub.delete("hub-theirs")

    assert code == 409, body
    assert "has the role job" in body["error"] and "nested" in body["error"]
    assert calls == [] and [c.id for c in hub.fake.containers] == held
    assert hub.run_dir("hub-theirs").exists() and hub.config_dir("hub-theirs").exists()


@pytest.mark.parametrize("there", [True, False], ids=["job container", "no job container"])
def test_delete_refuses_a_job_role_container_that_appears_at_the_reap(make_hub, monkeypatch, there):
    hub = make_hub(container=True)
    hub.seed("hub-late", state="succeeded")
    _sibling(hub, "hub-late", "sibL", role="sibling")
    if not there:
        hub.fake.containers.remove(hub.fake.named("ralphd-hub-late"))
    listing, asked = hub.fake._ps, []

    def ps(args):
        asked.append(args)
        if len(asked) == 2:
            _sibling(hub, "hub-late", "nested", role="job")
        return listing(args)

    monkeypatch.setattr(hub.fake, "_ps", ps)
    steps = _steps(hub, monkeypatch)

    code, body = hub.delete("hub-late")

    assert code == 409, body
    assert "has the role job" in body["error"] and "was not deleted" in body["error"]
    assert [c.id for c in hub.fake.containers] == ["sibL", "nested"]
    assert not [s for s in steps if s[0] in ("rmtree", "callbacks")]
    assert hub.run_dir("hub-late").exists() and hub.config_dir("hub-late").exists()


def test_delete_leaves_a_kept_job_role_container_out(make_hub):
    hub = make_hub(container=True)
    hub.seed("hub-kept", state="succeeded")
    _sibling(hub, "hub-kept", "nested", role="job", reap="no")
    _sibling(hub, "hub-kept", "sibK", role="sibling")

    code, body = hub.delete("hub-kept")

    assert code == 200, body
    assert [c.id for c in hub.fake.containers] == ["nested"]


def _delete_siblings(make_hub, reap, extra=None) -> tuple[set[str], set[str], set[str], dict]:
    """Delete a finished run with the three siblings of PRD A.5: the ids removed (the job container's
    as "job"), the ids that remain, the siblings' ids and the answer."""
    hub = make_hub(container=True)
    hub.seed("hub-reap", state="succeeded")
    siblings = add_siblings(hub.fake, "hub-reap", reap, extra=extra)
    job = job_container_id("ralphd-hub-reap")
    before = {c.id for c in hub.fake.containers}

    code, body = hub.delete("hub-reap")

    assert code == 200, body
    left = {c.id for c in hub.fake.containers}
    return {"job" if cid == job else cid for cid in before - left}, left, siblings, body


@pytest.mark.parametrize("reap", [None, "caller"], ids=["no proxy", "caller"])
def test_delete_removes_the_sibling_labelled_in_full_only(make_hub, reap):
    """`full`, `bare` and `role`: labelled by their caller in full, not at all, with the role only."""
    removed, remaining, _, body = _delete_siblings(make_hub, reap)

    assert removed == {"full", "job"}
    assert remaining == {"bare", "role"}
    kept = body.get("keptContainers", [])
    # only a container that carries the run's label is found, and so named
    assert sorted(c["id"] for c in kept) == (["bare", "role"] if reap else [])


@pytest.mark.parametrize("case", REAP_CASES)
def test_delete_takes_what_the_labels_of_each_docker_reap_leave_it(make_hub, case):
    reap, extra, taken = REAP_CASES[case]

    removed, remaining, siblings, _ = _delete_siblings(make_hub, reap, extra)

    assert removed == taken | {"job"}
    assert remaining == siblings - taken


def test_delete_with_a_listing_that_fails_removes_nothing(make_hub):
    hub = make_hub(container=True)
    hub.seed("hub-blind", state="succeeded")
    add_siblings(hub.fake, "hub-blind", "all")
    before = [c.id for c in hub.fake.containers]
    hub.fake.ps_error = "Cannot connect to the Docker daemon. Is the docker daemon running?"

    code, body = hub.delete("hub-blind")

    assert code == 409, body
    assert "cannot list the containers" in body["error"]
    assert [c.id for c in hub.fake.containers] == before
    assert hub.run_dir("hub-blind").exists() and hub.config_dir("hub-blind").exists()


def test_delete_of_an_unknown_run_is_404(make_hub):
    hub = make_hub(container=True)
    code, body = hub.delete("hub-ghost")
    assert code == 404
    assert "not found" in body["error"]
    assert hub.recorded() == []


@pytest.mark.parametrize("run_id", [
    "..", "%2e%2e", "%2e%2e%2f%2e%2e", "%2fetc", ".",
])
def test_delete_refuses_a_traversal_shaped_run_id(make_hub, run_id):
    """The id arrives as one URL segment and ends up at `shutil.rmtree`:
    anything that is not the plain name of a direct child of
    `<registry>/runs` is a 404, and the registry survives intact."""
    hub = make_hub(container=True)
    hub.seed("hub-keep", state="succeeded")

    code, _ = hub.delete(run_id)

    assert code == 404
    assert hub.recorded() == []
    assert hub.run_dir("hub-keep").exists()
    assert (hub.registry / "runs").is_dir()
    assert (hub.registry / "configs").is_dir()


def test_delete_is_not_offered_on_other_paths(make_hub):
    hub = make_hub(container=True)
    hub.seed("hub-paths", state="succeeded")
    for path in ("/api/runs", "/api/runs/hub-paths/logs",
                 "/api/runs/hub-paths/iterations/1", "/api/nope"):
        code, body = hub.server.delete(path)
        assert code == 404, (path, body)
    assert hub.run_dir("hub-paths").exists()
    assert hub.recorded() == []


def test_a_deleted_run_is_gone_from_the_detail_view_too(make_hub):
    hub = make_hub()
    hub.seed("hub-detail", state="aborted")
    code, _ = hub.server.get("/api/runs/hub-detail")
    assert code == 200
    assert hub.delete("hub-detail")[0] == 200
    code, body = hub.server.get("/api/runs/hub-detail")
    assert code == 404
    assert "not found" in body["error"]


def test_deleting_one_run_leaves_the_others_alone(make_hub):
    hub = make_hub(siblings=('sib1',))
    for rid_ in ("hub-a", "hub-b", "hub-c"):
        hub.seed(rid_, state="succeeded")

    assert hub.delete("hub-b")[0] == 200

    assert sorted(hub.run_ids()) == ["hub-a", "hub-c"]
    assert hub.run_dir("hub-a").exists()
    assert hub.config_dir("hub-c").exists()
    # the reaping filter named the deleted run only
    assert reap_listing("hub-b") in hub.recorded()
    assert not any("hub-a" in a or "hub-c" in a
                   for argv in hub.recorded() for a in argv)


# --------------------------------------------------------------------------
# F: two installations on one daemon -- the hub deletes its own run only
# --------------------------------------------------------------------------
OTHER = "hub-twin"


def _installation(hub_fake, registry, prefix: str, run_id: str, *, state: str = "succeeded"):
    """A finished run as `start` of an installation with `prefix` leaves it, with its job
    container and one sibling."""
    _seed(registry, run_id, state=state)
    cdir = registry / "configs" / run_id
    write_run_namespace(cdir, prefix, None)
    write_docker_reap(cdir, "caller", "start")
    job = add_job_container(hub_fake, registry, run_id, prefix=prefix)
    sibling = hub_fake.add_container(f"{prefix}-{run_id}-sibling-{registry.name}",
                                     labels={f"{prefix}.run": run_id, f"{prefix}.role": "sibling"})
    return job, sibling


def _files(registry) -> dict:
    return {str(p.relative_to(registry)): p.read_bytes() for p in registry.rglob("*") if p.is_file()}


def _held(containers) -> list:
    return [(c.id, c.name, c.state, dict(c.labels), list(c.binds)) for c in containers]


@pytest.mark.parametrize("mine, theirs", [("alpha", "ralphd"), ("ralphd", "alpha"), ("alpha", "beta")])
def test_delete_leaves_another_installations_run_of_the_same_id_alone(make_hub, monkeypatch, tmp_path,
                                                                      mine, theirs):
    hub = make_hub()
    monkeypatch.setenv("RALPHD_LABEL_PREFIX", mine)
    other = tmp_path / "other-registry"
    my_containers = _installation(hub.fake, hub.registry, mine, OTHER)
    their_containers = _installation(hub.fake, other, theirs, OTHER, state="running")
    held, files = _held(their_containers), _files(other)

    code, body = hub.delete(OTHER)

    assert code == 200, body
    assert hub.fake.containers == list(their_containers)
    assert not any(c in hub.fake.containers for c in my_containers)
    assert _held(their_containers) == held and _files(other) == files
    assert not hub.run_dir(OTHER).exists()


# the same prefix is the one case whose prefixes do not differ, so it has no "job container gone"
@pytest.mark.parametrize("case, other_state", [
    (case, state) for case in ("same-prefix", "prefix-unset", "record-deleted", "id-of-the-other")
    for state in ("running", "exited", "gone") if (case, state) != ("same-prefix", "gone")])
def test_delete_with_one_thing_missing_leaves_the_other_installation_alone(make_hub, monkeypatch, tmp_path,
                                                                          case, other_state):
    mine, theirs = {"same-prefix": ("same", "same"), "prefix-unset": ("alpha", "ralphd"),
                    "record-deleted": ("alpha", "ralphd"), "id-of-the-other": ("alpha", "beta")}[case]
    hub = make_hub()
    if case != "prefix-unset":
        monkeypatch.setenv("RALPHD_LABEL_PREFIX", mine)
    else:
        monkeypatch.delenv("RALPHD_LABEL_PREFIX", raising=False)
    other = tmp_path / "other-registry"
    if case != "id-of-the-other":
        # this installation's run, whose own job container is gone: the name is free for a confusion
        job, _ = _installation(hub.fake, hub.registry, mine, OTHER)
        hub.fake.containers.remove(job)
        if case == "same-prefix":
            hub.fake.containers.clear()
    their_job, their_sibling = _installation(hub.fake, other, theirs, OTHER)
    kept = [their_job] if case == "same-prefix" else [their_job, their_sibling]
    if other_state == "exited":
        their_job.state = "exited"
    if other_state == "gone":
        hub.fake.containers.remove(their_job)
        kept.remove(their_job)
    if case == "record-deleted":
        (hub.config_dir(OTHER) / "namespace.json").unlink()
    held, files = _held(kept), _files(other)

    code, body = hub.delete(OTHER)

    # the run is this registry's own except in the last case; a lost record or a container under
    # the run's name that another installation holds refuses
    expected = {"same-prefix": 409, "prefix-unset": 200, "record-deleted": 409, "id-of-the-other": 404}
    assert code == expected[case], body
    assert all(c in hub.fake.containers for c in kept)
    assert _held(kept) == held and _files(other) == files
    assert hub.run_dir(OTHER).exists() == (case in ("same-prefix", "record-deleted"))


# --------------------------------------------------------------------------
# a run without an endpoint: no request to any engine, the same gates
# --------------------------------------------------------------------------
@pytest.fixture
def decoy_run(make_hub):
    """Seed a run whose `host.json` names a listener and which has no endpoint record: the hub,
    the listener and the run's job container."""
    with listening("hub-lost") as decoy:
        def make(state: str = "succeeded"):
            hub = make_hub(container=True)
            rdir = hub.seed("hub-lost", state=state)
            (rdir / "host.json").write_text(json.dumps({"runId": "hub-lost", "apiUrl": decoy.url}))
            control = hub.registry / "control" / "hub-lost"
            control.mkdir(parents=True)
            (control / ".control-token").write_text("dummy-token\n")
            assert not (hub.config_dir("hub-lost") / "endpoint.json").exists()
            return hub, decoy, hub.fake.named("ralphd-hub-lost")

        yield make


def test_delete_without_an_endpoint_asks_no_engine_and_removes_the_container(decoy_run, capsys):
    hub, decoy, job = decoy_run()

    code, body = hub.delete("hub-lost")

    assert code == 200, body
    assert ["rm", "-f", job.id] in hub.recorded()
    assert decoy.heard == []
    assert "endpoint" not in capsys.readouterr().err
    assert not hub.run_dir("hub-lost").exists()


@pytest.mark.parametrize("gate, said", [
    ("at work", "still active"),
    ("owner", "is not the container of run"),
    ("reap", "has the role job"),
])
def test_delete_without_an_endpoint_keeps_its_gates(decoy_run, gate, said):
    hub, decoy, job = decoy_run("running" if gate == "at work" else "succeeded")
    if gate == "owner":
        job.labels = {}
    if gate == "reap":
        _sibling(hub, "hub-lost", "nested", role="job")
    held = [c.id for c in hub.fake.containers]

    code, body = hub.delete("hub-lost")

    assert code == 409, body
    assert said in body["error"]
    assert [c.id for c in hub.fake.containers] == held
    assert hub.run_dir("hub-lost").exists()
    assert decoy.heard == []
