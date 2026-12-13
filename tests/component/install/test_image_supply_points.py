"""The three ways a job image is supplied -- the default content-hashed tag, `--base-image`, and
`--dockerfile` -- share the same promises, so each is one table whose case ids name the supply
point (a failing case reads `[base-image]`, not a line number):

* a repeat `start` is a pure tag lookup that builds nothing more;
* a failed build aborts `start` before any run or config dir exists, and the run id stays free;
* a failed build in `resolve_job_image` records no tag, so a retry builds it again;
* conflicting supply keys, and an unusable supply, are refused (exit 2) before a build or a run.

What is specific to one supply point (the tag it hashes, the recipe it generates, the precedence
of its keys) stays in test_image_build.py, test_image_derived.py and test_image_dockerfile.py.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.checkout import PRODUCT_CHECKOUT
from tests.component.install.test_image_build import repo_tag
from tests.component.install.test_image_derived import BASE, checkout, derived_tag_for  # noqa: F401
from tests.component.install.test_image_dockerfile import RECIPE, base_tag_for, derived_from_recipe

from ralphd.cli import image, main

SUPPLY_POINTS = ("default", "base-image", "dockerfile")


@pytest.fixture
def recipe(tmp_path) -> Path:
    ctx = tmp_path / "ci"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text(RECIPE)
    return ctx / "Dockerfile"


def _supply(kind: str, recipe: Path) -> tuple[tuple[str, ...], str, list[str]]:
    """`start`'s extra argv, the image a run ends up on, and the names a build failure must
    carry (what failed to build)."""
    if kind == "default":
        return (), repo_tag(), [repo_tag()]
    if kind == "base-image":
        tag = derived_tag_for(PRODUCT_CHECKOUT, BASE)
        return ("--base-image", BASE), tag, [tag, BASE]
    return (("--dockerfile", str(recipe)), derived_from_recipe(PRODUCT_CHECKOUT, recipe),
            [base_tag_for(recipe)])


@pytest.mark.parametrize("kind", SUPPLY_POINTS)
def test_a_second_start_builds_nothing_more(ctl, recipe, kind):
    argv, tag, _names = _supply(kind, recipe)
    first = ctl.start("sp-one", *argv)
    built = len(ctl.of("build"))
    second = ctl.start("sp-two", *argv)
    assert (first.returncode, second.returncode) == (0, 0), second.stderr

    assert built == (2 if kind == "dockerfile" else 1), ctl.recorded()
    assert len(ctl.of("build")) == built, "the second start is a tag lookup"
    assert [a[-1] for a in ctl.of("run")] == [tag, tag]
    for phrase in ("building job image", "building base image", "deriving job image"):
        assert phrase not in second.stderr
    assert ctl.host_json("sp-two")["image"] == tag


@pytest.mark.parametrize("kind", SUPPLY_POINTS)
def test_a_failed_build_aborts_start_before_any_run_state_exists(ctl, recipe, kind):
    """H4: no half-registered run. The exit is loud (names what failed to build and the fact that
    nothing was created), no container starts, and the run id stays free for the retry."""
    argv, tag, names = _supply(kind, recipe)
    ctl.fake.build_fails = True
    res = ctl.start("sp-fail", *argv)
    assert res.returncode == 1, res.stdout + res.stderr
    assert "build failed" in res.stderr and "No run state was created" in res.stderr
    assert all(name in res.stderr for name in names)
    assert "--image" in res.stderr          # the escape hatch is named
    assert ctl.of("run") == [], ctl.recorded()
    assert not (ctl.registry / "runs" / "sp-fail").exists()
    assert not (ctl.registry / "configs" / "sp-fail").exists()
    assert json.loads(ctl.run("--json", "runs").stdout) == []

    ctl.fake.build_fails = False
    ok = ctl.start("sp-fail", *argv)
    assert ok.returncode == 0, ok.stderr
    assert ctl.host_json("sp-fail")["image"] == tag


@pytest.mark.parametrize("kind", SUPPLY_POINTS)
def test_a_failed_build_records_no_tag_so_a_retry_builds_again(
        kind, checkout, recipe, fake_docker, capsys):
    root = checkout
    kwargs, names = {
        "default": ({}, []),
        "base-image": ({"base": BASE}, [BASE, str(checkout)]),
        "dockerfile": ({"dockerfile": str(recipe)}, [str(recipe.resolve())]),
    }[kind]
    fake_docker.build_fails = True
    with pytest.raises(SystemExit) as e:
        main.resolve_job_image(None, root=root, **kwargs)
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "build failed" in err and all(name in err for name in names)
    assert len(fake_docker.calls_of("build")) == 1, "a failed base build stops before deriving"

    fake_docker.build_fails = False
    assert main.resolve_job_image(None, root=root, **kwargs)["imageSource"] \
        == main.IMAGE_SOURCE_BUILT


@pytest.mark.parametrize("case", [
    "base-and-pin", "base-and-dockerfile", "dockerfile-and-pin", "unusable-dockerfile",
    "no-source-tree-base", "no-source-tree-dockerfile",
])
def test_resolving_refuses_before_any_docker_call(case, checkout, recipe, tmp_path, fake_docker,
                                                  capsys):
    """Conflicting or unusable supply is a usage error (exit 2), and a supply that cannot be built
    without a source tree is an error (exit 1) -- never a fallback, and never a docker call."""
    root = checkout
    code, kwargs, shown = {
        "base-and-pin": (2, {"image": "pinned:9", "base": BASE}, [main.IMAGE_BASE_AND_PIN_NOTICE]),
        "base-and-dockerfile": (2, {"base": BASE, "dockerfile": str(recipe)},
                                [main.IMAGE_BASE_AND_DOCKERFILE_NOTICE]),
        "dockerfile-and-pin": (2, {"image": "pinned:9", "dockerfile": str(recipe)},
                               [main.IMAGE_BASE_AND_PIN_NOTICE, "--dockerfile"]),
        "unusable-dockerfile": (2, {"dockerfile": str(tmp_path / "nope")},
                                ["cannot build a base image from", "nope"]),
        "no-source-tree-base": (1, {"base": BASE}, [BASE, image.SOURCE_MARKER, "--image"]),
        "no-source-tree-dockerfile": (1, {"dockerfile": str(recipe)},
                                      [str(recipe), image.SOURCE_MARKER, "--image"]),
    }[case]
    if case.startswith("no-source-tree"):
        root = tmp_path / "not-a-checkout"
    with pytest.raises(SystemExit) as e:
        main.resolve_job_image(kwargs.pop("image", None), root=root, **kwargs)
    assert e.value.code == code
    err = capsys.readouterr().err
    assert all(text in err for text in shown), err
    assert fake_docker.calls == []


def test_start_refuses_conflicting_or_unusable_supply_with_no_run_state(ctl, recipe, tmp_path):
    """The command-line half: each refusal exits 2 before a build, a run or any run state."""
    refusals = {
        "base-and-flag-pin": (("--base-image", BASE, "--image", "pinned:9"), None),
        "base-and-env-pin": (("--base-image", BASE), {"RALPHD_IMAGE": "pinned:9"}),
        "dockerfile-and-base": (("--dockerfile", str(recipe), "--base-image", BASE), None),
        "dockerfile-and-env-pin": (("--dockerfile", str(recipe)), {"RALPHD_IMAGE": "pinned:9"}),
        "unusable-base": (("--base-image", "ubuntu:24.04 && whoami"), None),
        "unusable-dockerfile": (("--dockerfile", str(tmp_path / "missing")), None),
    }
    for name, (argv, env) in refusals.items():
        res = ctl.start(f"refused-{name}", *argv, env=env)
        assert res.returncode == 2, f"{name}: {res.stdout}{res.stderr}"
        assert not (ctl.registry / "runs" / f"refused-{name}").exists(), name
    assert ctl.of("build") == [] and ctl.of("run") == []
