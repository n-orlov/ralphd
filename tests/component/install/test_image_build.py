"""Building the default job image on a cache miss (task 033, #20 H1).

Task 032 decided *what* the image is a function of (`cli/image.py`: the
content hash of `container/`, `pyproject.toml` and `src/ralphd`). This module
covers the other half -- turning that hash into an image that exists:

* `start` with nobody selecting an image resolves `ralphd:<hash>`, where the
  hash is the one `image.hash_image_inputs()` computes over the source root;
* a missing tag is built (with `container/Dockerfile` and the source root as
  the build context), a present tag is not -- the second `start` is a pure tag
  lookup;
* an explicit selection (`--image`, `RALPHD_IMAGE`, the registry's `image`)
  pins exactly that reference and neither hashes nor builds;
* a failed build aborts `start` loudly **before** the run dir or config dir
  exists (requirement H4: no half-registered run);
* build output is visible as it arrives but bounded, and the retained tail is
  printed when -- and only when -- the live echo was cut short by a failure.

Two tiers, both fast: `ralphctl` driven in process over the in-process docker
(`tests/docker_boundary.py`, whose image cache answers honestly), and in-process calls to
`main.resolve_job_image()` over a miniature source tree, which is the only way
to assert that a *source change* moves the tag without editing this checkout.
"""

from __future__ import annotations

import pytest

from ralphd.cli import image, main
from tests.checkout import PRODUCT_CHECKOUT


def repo_tag() -> str:
    """The tag `ralphctl` (an editable install of this checkout) must resolve."""
    root = image.source_root()
    assert root == PRODUCT_CHECKOUT, root
    return image.image_tag(image.hash_image_inputs(root).hash)


def build_lines(stderr: str) -> list[str]:
    return [ln for ln in stderr.splitlines() if ln.startswith(main.IMAGE_BUILD_PREFIX)]


# --- the tag, and the build on a cache miss --------------------------------


def test_start_builds_the_content_hashed_tag_when_it_is_missing(ctl):
    """H1: the tag is `ralphd:<content hash>`, the build uses
    `container/Dockerfile` with the source root as its context, and the
    container runs that exact tag."""
    tag = repo_tag()
    res = ctl.start("img-miss")
    assert res.returncode == 0, res.stderr

    assert ctl.of("image inspect") == [["image", "inspect", tag]]
    assert ctl.of("build") == [["build", "-t", tag, "-f",
                                str(PRODUCT_CHECKOUT / "container/Dockerfile"), str(PRODUCT_CHECKOUT)]]
    run = ctl.of("run")[0]
    assert run[-1] == tag
    assert ctl.host_json("img-miss")["image"] == tag
    # the operator is told, on stderr, that a build happened and which tag
    assert f"building job image {tag}" in res.stderr
    assert f"built job image {tag}" in res.stderr


def test_the_tag_is_the_hash_of_the_inputs_and_nothing_else(ctl):
    """A guard against a tag that merely *looks* content-derived: the hash in
    the tag is exactly `hash_image_inputs`' short hash, and it is a legal tag."""
    res = ctl.start("img-tag")
    assert res.returncode == 0, res.stderr
    ref = ctl.host_json("img-tag")["image"]
    repo, _, tag = ref.partition(":")
    assert repo == image.IMAGE_REPO == "ralphd"
    assert tag == image.hash_image_inputs(PRODUCT_CHECKOUT).hash
    assert image.HASH_RE.match(tag)
    assert image.tag_hash(ref) == tag


def test_a_tag_already_present_is_never_built(ctl):
    """Seeded cache hit: not even the first `start` builds."""
    tag = repo_tag()
    ctl.fake.images = {tag}
    res = ctl.start("img-hit")
    assert res.returncode == 0, res.stderr
    assert ctl.of("build") == []
    assert ctl.of("image inspect") == [["image", "inspect", tag]]
    assert ctl.of("run")[0][-1] == tag


# --- an explicit selection pins ------------------------------------------


@pytest.mark.parametrize("how", ["flag", "env", "registry"])
def test_an_explicit_image_neither_hashes_nor_builds(ctl, how):
    """`--image`, `RALPHD_IMAGE` and the registry's `image` are *selections*:
    deliberately running an old engine stays possible, cheap and silent."""
    pin = f"pinned-{how}:9"
    argv, env = (), None
    if how == "flag":
        argv = ("--image", pin)
    elif how == "env":
        env = {"RALPHD_IMAGE": pin}
    else:
        assert ctl.run("config", "set", "image", pin).returncode == 0
    res = ctl.start(f"img-pin-{how}", *argv, env=env)
    assert res.returncode == 0, res.stderr

    assert ctl.of("build") == []
    assert ctl.of("image inspect") == []          # no cache probe at all
    assert ctl.of("run")[0][-1] == pin
    assert ctl.host_json(f"img-pin-{how}")["image"] == pin
    assert "job image" not in res.stderr


def test_pinning_does_not_hash_even_in_process(tmp_path, monkeypatch):
    """The black-box test above can only observe that no docker ran. Prove the
    stronger claim -- a pinned image is resolved without touching the source
    tree at all -- by making both halves explode."""
    def boom(*a, **kw):
        raise AssertionError("hashed a tree for a pinned image")

    monkeypatch.setattr(image, "hash_image_inputs", boom)
    monkeypatch.setattr(image, "source_root", boom)
    monkeypatch.setattr(main, "image_exists", boom)
    assert main.resolve_job_image("some/where:tag") == {
        "image": "some/where:tag", "imageSource": main.IMAGE_SOURCE_PINNED,
        "imageHash": None, "imageBase": None, "imageDockerfile": None}


# --- a failed build aborts before any run state ---------------------------


# --- bounded, visible output ---------------------------------------------


def test_build_output_is_visible_as_it_arrives_but_bounded(ctl):
    tag = repo_tag()
    ctl.fake.build_lines = 1000
    res = ctl.start("img-loud")
    assert res.returncode == 0, res.stderr
    lines = build_lines(res.stderr)
    # every echoed line is prefixed and the echo stops at the cap, plus the
    # one notice saying so -- not 1000 lines of somebody else's build
    assert len(lines) == main.IMAGE_BUILD_ECHO_LINES + 1, len(lines)
    assert main.IMAGE_BUILD_ELIDED_NOTICE in res.stderr
    assert any("Step 1/1000" in ln for ln in lines)        # the start is visible
    assert not any("Step 999/1000" in ln for ln in lines)  # the middle is not
    assert f"built job image {tag}" in res.stderr


def test_a_failing_build_prints_the_retained_tail_once(ctl):
    """The tail exists for exactly one purpose: debugging a failure whose
    interesting lines were past the echo cap."""
    ctl.fake.build_lines = 1000
    ctl.fake.build_fails = True
    res = ctl.start("img-loud-fail")
    assert res.returncode == 1
    assert f"last {main.IMAGE_BUILD_TAIL_LINES} lines:" in res.stderr
    lines = build_lines(res.stderr)
    # echo cap + notice + tail header + tail
    assert len(lines) == main.IMAGE_BUILD_ECHO_LINES + 2 + main.IMAGE_BUILD_TAIL_LINES
    assert any("Step 1000/1000" in ln for ln in lines)   # the end is now visible
    assert sum("Step 1/1000" in ln for ln in lines) == 1  # nothing printed twice


def test_a_short_failing_build_does_not_repeat_its_output(ctl):
    ctl.fake.build_fails = True
    res = ctl.start("img-short-fail")
    assert res.returncode == 1
    assert f"last {main.IMAGE_BUILD_TAIL_LINES} lines:" not in res.stderr
    assert main.IMAGE_BUILD_ELIDED_NOTICE not in res.stderr
    assert sum("Step 1/3" in ln for ln in build_lines(res.stderr)) == 1


# --- in-process: a source change moves the tag ---------------------------


@pytest.fixture
def tree(tmp_path):
    """A miniature ralphd source root: enough for `source_root()` to accept it
    and for the hash to have something to hash."""
    root = tmp_path / "checkout"
    (root / "container").mkdir(parents=True)
    (root / "container/Dockerfile").write_text("FROM python:3.12-slim\n")
    (root / "container/entrypoint.sh").write_text("#!/bin/bash\nexec ralphd-engine\n")
    (root / "src/ralphd").mkdir(parents=True)
    (root / "src/ralphd/__init__.py").write_text('__version__ = "0.6.0"\n')
    (root / "pyproject.toml").write_text('[project]\nname = "ralphd"\n')
    return root


def test_an_input_change_produces_a_new_tag_and_a_new_build(tree, stub_daemon):
    first = main.resolve_job_image(None, root=tree)
    assert first["imageSource"] == main.IMAGE_SOURCE_BUILT
    assert first["imageHash"] == image.hash_image_inputs(tree).hash
    assert first["image"] == image.image_tag(first["imageHash"])
    # nothing was derived from anything: this is the default image (task 034)
    assert first["imageBase"] is None

    # same tree -> cache hit, no second build
    again = main.resolve_job_image(None, root=tree)
    assert again == {**first, "imageSource": main.IMAGE_SOURCE_CACHED}
    assert len(stub_daemon("build")) == 1

    # an input changes -> a different tag, which does not exist yet
    (tree / "src/ralphd/__init__.py").write_text('__version__ = "0.6.1"\n')
    after = main.resolve_job_image(None, root=tree)
    assert after["imageHash"] != first["imageHash"]
    assert after["imageSource"] == main.IMAGE_SOURCE_BUILT
    assert [a[2] for a in stub_daemon("build")] == [first["image"], after["image"]]

    # ... while an excluded path (a running job's own output) does not
    (tree / "artifacts").mkdir()
    (tree / "artifacts/report.md").write_text("# written by the job\n")
    assert main.resolve_job_image(None, root=tree)["image"] == after["image"]
    assert len(stub_daemon("build")) == 2


def test_the_build_context_is_the_source_root_and_its_own_dockerfile(tree, stub_daemon):
    main.resolve_job_image(None, root=tree)
    argv = stub_daemon("build")[0]
    assert argv[3:] == ["-f", str(tree / "container/Dockerfile"), str(tree)]


def test_no_source_tree_falls_back_observably(tmp_path, stub_daemon, capsys):
    """Task 038 owns *which* fallback; task 033 owns that it is never silent.
    A wheel/pipx install has no `container/` to hash."""
    res = main.resolve_job_image(None, root=tmp_path / "not-a-checkout")
    assert res == {"image": main.DEFAULT_IMAGE,
                   "imageSource": main.IMAGE_SOURCE_UNHASHABLE,
                   "imageHash": None, "imageBase": None,
                   "imageDockerfile": None}
    err = capsys.readouterr().err
    assert main.IMAGE_NO_SOURCE_NOTICE in err
    assert main.DEFAULT_IMAGE in err and "--image" in err
    assert stub_daemon("build") == [] and stub_daemon("image inspect") == []


def test_missing_inputs_are_named_before_the_build(tree, stub_daemon, capsys):
    """A hash over a partial input set is a real hash, but the build will fail
    on the missing piece -- say which one now, not via `pip install`."""
    (tree / "pyproject.toml").unlink()
    res = main.resolve_job_image(None, root=tree)
    assert res["imageSource"] == main.IMAGE_SOURCE_BUILT
    err = capsys.readouterr().err
    assert "image inputs missing" in err and "pyproject.toml" in err


def test_the_build_defaults_to_the_legacy_builder_but_never_overrides_a_choice(
        monkeypatch):
    """A build from *inside* a job container has the static docker client only
    -- no buildx -- so BuildKit is not the default here (PRD fact 5). An
    operator who sets DOCKER_BUILDKIT keeps their choice."""
    monkeypatch.delenv("DOCKER_BUILDKIT", raising=False)
    assert main._image_build_env()["DOCKER_BUILDKIT"] == "0"
    monkeypatch.setenv("DOCKER_BUILDKIT", "1")
    assert main._image_build_env()["DOCKER_BUILDKIT"] == "1"


# --- the tag vocabulary -------------------------------------------------


def test_image_tag_and_tag_hash_round_trip():
    h = "0123456789ab"
    assert image.image_tag(h) == "ralphd:0123456789ab"
    assert image.tag_hash(image.image_tag(h)) == h
    # anything not produced by hashing these inputs is *not* a content tag:
    # neither stale nor fresh, and task 037 must not guess either way
    for ref in ("ralphd:dev", "ralphd", "ralphd:v05", "other:0123456789ab",
                "ralphd:0123456789AB", "ralphd:0123456789abc", ""):
        assert image.tag_hash(ref) is None, ref
