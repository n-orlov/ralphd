"""ci/py_image_index.py (PRD E.6, steer 002 item 2): the pinned python image the unit, component and
lint stages run in must resolve to a multi-architecture index, so an arm64 agent and an amd64 agent
each pull their own image from the one reference. A single architecture's manifest digest is an
offence, and the Prepare image step is what runs the check. No network: `docker manifest inspect`
is a shell stub on PATH that prints a hand-written registry answer."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("py_image_index", REPO / "ci" / "py_image_index.py")
index = importlib.util.module_from_spec(_spec)
sys.modules["py_image_index"] = index
_spec.loader.exec_module(index)

IMAGES_SCRIPT = REPO / "ci" / "jenkins-images.sh"
JENKINSFILE = REPO / "Jenkinsfile"
LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
SINGLE = "application/vnd.docker.distribution.manifest.v2+json"


def _index(media=LIST, *platforms):
    return {"schemaVersion": 2, "mediaType": media,
            "manifests": [{"mediaType": SINGLE, "digest": "sha256:" + "0" * 64,
                           "platform": {"os": os_, "architecture": arch}} for os_, arch in platforms]}


BOTH = (("linux", "amd64"), ("linux", "arm64"))


@pytest.mark.parametrize("media", [LIST, OCI_INDEX])
def test_an_index_that_serves_amd64_and_arm64_passes(media):
    assert index.problems(_index(media, *BOTH, ("linux", "arm"))) == []


@pytest.mark.parametrize("name,doc,needle", [
    ("single-manifest", {"schemaVersion": 2, "mediaType": SINGLE, "config": {}, "layers": []}, "single manifest"),
    ("no-media-type", {"manifests": []}, "single manifest"),
    ("index-without-a-manifests-list", {"mediaType": LIST}, "single manifest"),
    ("index-without-arm64", _index(LIST, ("linux", "amd64"), ("linux", "arm")), "linux/arm64"),
    ("index-without-amd64", _index(LIST, ("linux", "arm64")), "linux/amd64"),
    ("windows-only-arm64", _index(LIST, ("linux", "amd64"), ("windows", "arm64")), "linux/arm64"),
    ("entry-without-a-platform", {"mediaType": LIST, "manifests": [{"digest": "sha256:x"}]}, "linux/amd64"),
    ("not-an-object", ["mediaType"], "not a JSON object"),
    ("null", None, "not a JSON object"),
])
def test_anything_but_a_two_architecture_index_is_an_offence(name, doc, needle):
    found = index.problems(doc)
    assert found and any(needle in line for line in found), (name, found)


def _fake_docker(tmp_path: Path, answer: str, status: int = 0) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "answer.json").write_text(answer)
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\n[ "$1 $2" = "manifest inspect" ] || exit 9\n'
                      f'cat "{tmp_path}/answer.json"\nexit {status}\n')
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def _run(tmp_path, monkeypatch, answer, status=0, ref="python:3.12.3@sha256:abc"):
    monkeypatch.setattr(index.time, "sleep", lambda s: None)
    monkeypatch.setenv("PATH", _fake_docker(tmp_path, answer, status)["PATH"])
    return index.main(["py_image_index.py", ref])


def test_the_script_exits_zero_for_an_index(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, json.dumps(_index(LIST, *BOTH))) == 0


def test_the_script_exits_nonzero_naming_the_reference_for_a_single_architecture_digest(tmp_path, monkeypatch, capsys):
    ref = "python@sha256:" + "a" * 64
    assert _run(tmp_path, monkeypatch, json.dumps({"mediaType": SINGLE}), ref=ref) == 1
    err = capsys.readouterr().err
    assert ref in err and "multi-architecture index" in err


def test_a_registry_that_cannot_answer_fails_closed(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as stop:
        _run(tmp_path, monkeypatch, "", status=1)
    assert "failed 3 times" in str(stop.value)


def test_a_wrong_argument_count_is_a_usage_error():
    assert index.main(["py_image_index.py"]) == 2


# The Prepare image step is what runs the check, on the pinned reference, before the build.
def check_the_image_step_requires_an_index(script_text: str) -> list[str]:
    code = "\n".join(l for l in script_text.splitlines() if not l.lstrip().startswith("#"))
    problems = []
    if not re.search(r'python ci/py_image_index\.py "\$PY_IMAGE"', code):
        problems.append("the image step does not run ci/py_image_index.py on $PY_IMAGE")
    elif code.find("ci/py_image_index.py") > code.find("ralphd.testing.l2 images"):
        problems.append("the image step checks $PY_IMAGE only after ImageSet ran")
    if '-e PY_IMAGE="$image"' not in code:
        problems.append("the image step does not hand $PY_IMAGE to its container")
    if re.search(r'py_image_index\.py[^\n]*(\|\|\s*(true|:)|\|\s*\w)', code):
        problems.append("the image step ignores the result of ci/py_image_index.py")
    return problems


def test_the_prepare_image_step_requires_the_pinned_image_to_be_an_index():
    assert check_the_image_step_requires_an_index(IMAGES_SCRIPT.read_text()) == []


@pytest.mark.parametrize("name,old,new", [
    ("check-removed", '  python ci/py_image_index.py "$PY_IMAGE" >&2\n', ""),
    ("check-after-the-build", '  python ci/py_image_index.py "$PY_IMAGE" >&2\n', ""),
    ("result-ignored", 'python ci/py_image_index.py "$PY_IMAGE" >&2', 'python ci/py_image_index.py "$PY_IMAGE" >&2 || true'),
    ("image-not-passed", ' -e PY_IMAGE="$image"', ""),
])
def test_a_planted_image_step_that_does_not_require_an_index_fails(name, old, new):
    text = IMAGES_SCRIPT.read_text()
    assert old in text
    planted = text.replace(old, new, 1)
    if name == "check-after-the-build":
        run = '  "$work/venv/bin/python" -m ralphd.testing.l2 images --repo "$work/src" --work-dir "$work/ctx" "$@"\n'
        assert run in planted
        planted = planted.replace(run, run + '  python ci/py_image_index.py "$PY_IMAGE" >&2\n', 1)
    assert check_the_image_step_requires_an_index(planted), name


def test_the_jenkinsfile_pins_python_by_digest_and_the_check_covers_it():
    pinned = re.search(r"^\s+PY_IMAGE = '([^']+)'", JENKINSFILE.read_text(), re.M).group(1)
    assert re.fullmatch(r"python:[\w.]+@sha256:[0-9a-f]{64}", pinned), pinned
    assert check_the_image_step_requires_an_index(IMAGES_SCRIPT.read_text()) == []
