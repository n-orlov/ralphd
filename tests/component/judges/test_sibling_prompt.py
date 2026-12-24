"""The prompt's "Docker siblings" section under each label prefix and `docker_reap` value (A.5, A.6,
F.4): it names only the run's own prefix, says which containers will be reaped, hands out a removal
command that leaves `<prefix>.reap=no`, and labels an image build only under the default prefix.

That the command does what it says is shown on a daemon by
`tests/e2e/test_sibling_cleanup_job_safe.py`.
"""

from __future__ import annotations

import re

import pytest

from ralphd.engine.loop import LoopSupervisor

PREFIXES = ("ralphd", "acme")
REAP_VALUES = (None, "caller", "all", "all-but-kept")  # None: the variable is not set


@pytest.fixture
def render(monkeypatch):
    def note(prefix: str, reap: str | None) -> str:
        env = {"RALPHD_HOST_WORKSPACE": "/host/ws", "RALPHD_HOST_RUN_DIR": "/host/run",
               "RALPHD_RUN_ID": "sib-note", "RALPHD_SELF_CONTAINER_ID": f"{prefix}-sib-note",
               # the launcher sets the prefix only when it is not the default
               "RALPHD_RUN_LABEL_PREFIX": None if prefix == "ralphd" else prefix,
               "RALPHD_DOCKER_REAP": reap}
        for key, value in env.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)
        return LoopSupervisor._docker_siblings_note()

    return note


def _reaped(note: str) -> str:
    (line,) = [line for line in note.splitlines() if line.startswith("- **What gets reaped:**")]
    return line


@pytest.mark.parametrize("reap", REAP_VALUES)
@pytest.mark.parametrize("prefix", PREFIXES)
def test_every_label_of_the_note_starts_with_the_runs_prefix(render, prefix, reap):
    note = render(prefix, reap)
    named = set(re.findall(r"([a-z][a-z0-9_.]*)\.(?:run|role|reap|keep)\b(?![.(/-])", note))
    named.discard("ci")  # `ci/run.sh` and friends
    assert named == {prefix}, named
    if prefix != "ralphd":
        assert not re.search(r"ralphd[.-]", note), "the default prefix is another installation's"


@pytest.mark.parametrize("reap", REAP_VALUES)
@pytest.mark.parametrize("prefix", PREFIXES)
def test_the_removal_command_keeps_both_filters_and_skips_reap_no_from_one_listing(
        render, prefix, reap):
    note = render(prefix, reap)
    (command,) = re.findall(r"- remove: `([^`]*)`", note)
    assert command == (
        f"docker ps -a --filter label={prefix}.run=$RALPHD_RUN_ID "
        f"--filter label={prefix}.role=sibling "
        f"--format '{{{{.ID}}}} {{{{.Label \"{prefix}.reap\"}}}}' "
        "| awk '$2 != \"no\" {print $1}' | xargs -r docker rm -f")


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("reap", (None, "caller"))
def test_by_default_the_note_says_which_containers_with_the_labels_are_kept(render, prefix, reap):
    line = _reaped(render(prefix, reap))
    assert f"labelled both `{prefix}.run` with this run's id and `{prefix}.role=sibling`" in line
    assert (f"`ralphctl stop`/`rm` remove those labelled `{prefix}.run` with this run's id, "
            "whatever their role") in line
    # neither reap takes a container that matches its filter and is labelled `reap=no`, as one the
    # job created with the role label only is
    assert (f"Both leave every container labelled `{prefix}.reap=no`, even one that carries those "
            "labels") in line
    assert (f"gets `{prefix}.reap=no` and is left on the host, also when you label it "
            f"`{prefix}.role=sibling`") in line
    assert "every container labelled `" + prefix + ".run`" not in line
    assert f"{prefix}.keep" not in line


@pytest.mark.parametrize("prefix", PREFIXES)
def test_under_all_every_container_is_reaped_and_keep_is_ignored(render, prefix):
    line = _reaped(render(prefix, "all"))
    assert "every container you create through this docker socket" in line
    assert "whatever labels you give it" in line
    assert f"`{prefix}.keep` is ignored" in line
    assert "reap=no" not in line


@pytest.mark.parametrize("prefix", PREFIXES)
def test_under_all_but_kept_the_note_says_how_to_keep_one(render, prefix):
    line = _reaped(render(prefix, "all-but-kept"))
    assert "every container you create through this docker socket" in line
    assert (f"except one you create with `--label {prefix}.keep=1`: it is labelled "
            f"`{prefix}.reap=no` and left on the host") in line


@pytest.mark.parametrize("reap", REAP_VALUES)
def test_an_image_build_is_labelled_under_the_default_prefix(render, reap):
    note = render("ralphd", reap)
    assert "`docker build -t <repo>-ci --label ralphd.run=$RALPHD_RUN_ID ci/`" in note
    assert "label them too" in note


@pytest.mark.parametrize("reap", REAP_VALUES)
def test_an_image_build_carries_no_label_under_another_prefix(render, reap):
    note = render("acme", reap)
    assert "`docker build -t <repo>-ci ci/`" in note
    assert "label them too" not in note
    for line in note.splitlines():
        if "docker build" in line:
            (command,) = re.findall(r"`(docker build[^`]*)`", line)
            assert "--label" not in command
