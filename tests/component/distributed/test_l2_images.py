"""L2 ImageSet (PRD D.1): tags are content hashes over the build context and its base image's
digest, and `ensure` pulls only when the endpoint's platform is in the registry's manifest list.
A fake docker daemon answers every call: no docker, no network."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from ralphd.testing.l2 import images as images_mod
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from ralphd.testing.l2.docker import Result
from tests.l2_fakes import FakeDaemon

BOTH = frozenset({"linux/amd64", "linux/arm64"})
BASES = {"python:3.12-slim": "sha256:" + "a" * 64, "alpine:3.21": "sha256:" + "b" * 64}


def wheel(tmp_path: Path, body: bytes = b"wheel-bytes") -> Path:
    d = tmp_path / "wheel"
    d.mkdir(exist_ok=True)
    p = d / "ralphd-0.0.0-py3-none-any.whl"
    p.write_bytes(body)
    return p


def plan(tmp_path: Path, name: str, *, w: Path | None = None, daemon: FakeDaemon | None = None,
         placement: Placement | None = None) -> ImageSet:
    placement = placement or Placement.local()
    daemon = daemon or FakeDaemon(bases=BASES)
    return ImageSet.plan(placement, wheel=w or wheel(tmp_path), work_dir=tmp_path / name,
                         docker=daemon.factory)


def heavy(s: ImageSet) -> list[str]:
    return [r for r in s.planned if images_mod.is_heavy(r)]


def hashes(s: ImageSet) -> dict[str, str]:
    return {r: p.hash for r, p in s.planned.items()}


def _same_context_other_directory(tmp_path, monkeypatch):
    a, b = plan(tmp_path, "one"), plan(tmp_path, "two")
    assert [a.tag(r) for r in a.planned] == [b.tag(r) for r in b.planned]
    return hashes(a), hashes(b)


def _one_byte_of_the_wheel(tmp_path, monkeypatch):
    return hashes(plan(tmp_path, "one")), hashes(plan(
        tmp_path, "two", w=wheel(tmp_path, b"wheel-bytez")))


def _one_byte_of_the_controller_source(tmp_path, monkeypatch):
    before = hashes(plan(tmp_path, "one"))
    copy = tmp_path / "control"
    shutil.copytree(images_mod.CONTROL, copy)
    monkeypatch.setattr(images_mod, "CONTROL", copy)
    assert hashes(plan(tmp_path, "same")) == before
    with open(copy / "common.py", "a") as fh:
        fh.write(" ")
    return before, hashes(plan(tmp_path, "two"))


def _a_moved_base_pin(tmp_path, monkeypatch):
    assert all("@sha256:" in spec["base"] for spec in images_mod.ROLES.values())
    before = hashes(plan(tmp_path, "one"))
    pin = images_mod.ROLES["base-controller"]["base"]
    monkeypatch.setitem(images_mod.ROLES["base-controller"], "base", pin[:-1] + "0")
    return before, hashes(plan(tmp_path, "two"))


def _the_executable_bit(tmp_path, monkeypatch):
    before = hashes(plan(tmp_path, "one"))
    copy = tmp_path / "images"
    shutil.copytree(images_mod.IMAGES, copy)
    monkeypatch.setattr(images_mod, "IMAGES", copy)
    (copy / "l2client.py").chmod(0o755)
    return before, hashes(plan(tmp_path, "two"))


@pytest.mark.parametrize(("change", "moved"), [
    pytest.param(_same_context_other_directory, [], id="the-same-context-in-another-directory"),
    # a new wheel moves the roles that carry it, no base tag, and not the git image
    pytest.param(_one_byte_of_the_wheel, ["cli", "worker"], id="one-byte-of-the-wheel"),
    pytest.param(_one_byte_of_the_controller_source, ["controller", "worker"],
                 id="one-byte-of-the-controller-source"),
    pytest.param(_a_moved_base_pin, ["base-controller", "controller"], id="a-moved-base-pin"),
    pytest.param(_the_executable_bit, ["cli"], id="the-executable-bit"),
])
def test_an_input_change_moves_the_tags_of_exactly_the_roles_built_from_it(
        tmp_path, monkeypatch, change, moved):
    before, after = change(tmp_path, monkeypatch)
    assert sorted(r for r in before if before[r] != after[r]) == moved


def registry_placement(**extra) -> Placement:
    return Placement.from_doc({"endpoints": {"a": ""}, "roles": dict.fromkeys(
        ("controller", "cli", "git", "worker-1", "worker-2"), "a"),
        "registry": "registry.invalid:5000", **extra})


def test_ensure_pulls_the_bases_and_builds_each_top_from_them_locally(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    for role in heavy(s):
        daemon.registry[s.ref(role)] = {"linux/amd64", "linux/arm64"}
    recs = s.ensure()
    assert {r["role"]: r["path"] for r in recs} == {"git": "pulled", "controller": "built",
                                                    "worker": "built", "cli": "built"}
    assert len(daemon.commands("pull")) == len(heavy(s))
    built = daemon.commands("build")
    assert len(built) == 3 and not daemon.commands("buildx", "build")
    for _, args in built:
        assert args[args.index("--platform") + 1] == "linux/amd64"
        assert any(a.startswith("BASE=registry.invalid:5000/l2/base-") for a in args)


def test_a_base_that_exists_only_for_another_platform_gets_a_native_half_and_a_merge(tmp_path):
    daemon = FakeDaemon(bases=BASES)                    # an amd64 endpoint
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    for role in heavy(s):
        daemon.registry[s.ref(role)] = {"linux/arm64"}  # a bare "manifest exists" says yes
    s.ensure()
    built = daemon.commands("buildx", "build")
    assert len(built) == len(heavy(s))
    for _, args in built:
        assert args[args.index("--platform") + 1] == "linux/amd64", "never the other architecture"
        assert "--push" in args
    assert all(daemon.registry[s.ref(r)] == set(BOTH) for r in heavy(s))


def test_ensure_builds_the_bases_for_the_endpoints_platform_when_the_registry_has_none(tmp_path):
    daemon = FakeDaemon(arch={"": "aarch64"}, bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"built"}
    pushed = daemon.commands("buildx", "build")
    assert len(pushed) == len(heavy(s))
    assert {args[args.index("--platform") + 1] for _, args in pushed} == {"linux/arm64"}
    assert not daemon.commands("pull")


def test_ensure_with_no_registry_builds_on_the_endpoints_own_daemon(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon)
    assert s.placement.registry is None
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"built"}
    assert len(daemon.commands("build")) == len(s.planned)    # each base, then each top on it
    assert not daemon.commands("buildx") and not daemon.commands("pull")
    for _, args in daemon.commands("build"):
        assert args[args.index("--platform") + 1] == "linux/amd64"
    # the second call finds every tag in the daemon, and asks it for nothing
    built = len(daemon.commands("build"))
    assert {r["path"] for r in s.ensure()} == {"local"}
    assert len(daemon.commands("build")) == built
    assert not daemon.commands("buildx") and not daemon.commands("pull")
    # an endpoint that already holds the tags (put there, not built here) is left alone as well
    held = FakeDaemon(bases=BASES)
    other = plan(tmp_path, "two", daemon=held)
    held.state.setdefault("", {"containers": {}, "networks": {}, "volumes": {},
                               "images": set()})["images"].update(other.refs().values())
    assert {r["path"] for r in other.ensure()} == {"local"}
    assert not held.commands("build") and not held.commands("pull")
    assert not held.commands("buildx")


def test_ensure_asks_each_endpoint_only_for_the_images_its_roles_run(tmp_path):
    placement = Placement.from_doc({
        "endpoints": {"a": "", "b": "ssh://b.invalid"},
        "roles": {"controller": "a", "cli": "a", "git": "a", "worker-1": "a", "worker-2": "b"}})
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=placement)
    on_b = [r for r in s.ensure(["b"])]
    assert [r["role"] for r in on_b] == ["worker"]


def test_a_wheel_less_plan_for_a_role_that_needs_one_names_the_missing_input(tmp_path,
                                                                             monkeypatch):
    monkeypatch.delenv(images_mod.WHEEL_ENV, raising=False)
    monkeypatch.setattr(images_mod, "PKG", tmp_path)      # no checkout to build a wheel from
    with pytest.raises(ValueError, match="wheel"):
        ImageSet.plan(Placement.local(), work_dir=tmp_path / "w", docker=FakeDaemon(
            bases=BASES).factory)


def test_a_rebuilt_wheel_with_new_zip_timestamps_keeps_the_tag(tmp_path):
    import zipfile

    def build(name: str, stamp: tuple) -> Path:
        d = tmp_path / name
        d.mkdir()
        p = d / "ralphd-0.0.0-py3-none-any.whl"
        with zipfile.ZipFile(p, "w") as z:
            for member, body in (("ralphd/a.py", b"A"), ("ralphd-0.0.0.dist-info/RECORD", b"R")):
                z.writestr(zipfile.ZipInfo(member, date_time=stamp), body)
        return p

    one = hashes(plan(tmp_path, "one", w=build("w1", (2020, 2, 2, 0, 0, 0))))
    two = hashes(plan(tmp_path, "two", w=build("w2", (2026, 12, 1, 9, 9, 8))))
    assert one == two


def test_the_decoy_provider_of_the_hostile_home_is_declared_by_no_fixture():
    """The ``pipuser`` variant's ambient ``models.json`` declares a provider nothing in the run
    names, so a read of it could not pass for the wrong reason (the dev-layout script's own
    guarantee, now the variant's). The name appears in the variant's Dockerfile and its own node
    and nowhere else in the tests or the product."""
    repo = Path(__file__).resolve().parents[3]
    dockerfile = repo / "src/ralphd/testing/l2/images/worker-pipuser.base.Dockerfile"
    marker = '"providers": {"'
    text = dockerfile.read_text()
    name = text[text.index(marker) + len(marker):].split('"', 1)[0]
    assert name.startswith("l2-") and name.endswith("-decoy-provider"), name
    allowed = {dockerfile, repo / "tests/e2e/test_l2_install_variants_docker.py"}
    hits = [p for root in (repo / "tests", repo / "src") for p in root.rglob("*")
            if p.is_file() and p.suffix in {".py", ".yaml", ".yml", ".json", ".sh", ".Dockerfile"}
            and p not in allowed and p != Path(__file__) and name in p.read_text(errors="ignore")]
    assert hits == [], f"{name!r} is used outside its variant: {hits}"
    assert name in (repo / "tests/e2e/test_l2_install_variants_docker.py").read_text()


# --- the CI Prepare stage: every image once, through ImageSet (PRD E.6) --------------------------

ALL_BASES = {**BASES, **{b: "sha256:" + f"{i:x}" * 64 for i, b in enumerate(
    sorted(set(images_mod.VARIANT_BASES.values()) - set(BASES)), start=1)}}


JOB_RECIPE = ("FROM python:3.12-slim\n# system packages\nRUN apt-get update \\\n"
              "    && apt-get install -y git\n\nCOPY . /opt/ralphd\nRUN pip install /opt/ralphd\n"
              "ARG SDK=1.0\nRUN pip install --no-cache-dir \"sdk==${SDK}\"\nWORKDIR /workspace\n")
# the real recipe's FROM, which JOB_BASE_FROM_PINS pins: what a registry build needs
PINNED_JOB_RECIPE = JOB_RECIPE.replace("FROM python:3.12-slim\n", "FROM python:3.12-slim-bookworm\n")
PYPROJECT = '[project]\nname = "ralphd"\ndependencies = ["fastapi>=0.110", "pyyaml>=6.0"]\n'


def lane_repo(tmp_path: Path, browser: str = "FROM scratch\n", tier: str = "FROM scratch\n",
              job: str = JOB_RECIPE) -> Path:
    repo = tmp_path / "repo"
    for name, text in (("browser", browser), ("docker-tier", tier)):
        (repo / "ci" / name).mkdir(parents=True, exist_ok=True)
        (repo / "ci" / name / "Dockerfile").write_text(text)
    (repo / "container").mkdir(parents=True, exist_ok=True)
    (repo / "container" / "Dockerfile").write_text(job)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "engine.py").write_text("ENGINE = 1\n")
    (repo / "pyproject.toml").write_text(PYPROJECT)
    return repo


def test_the_job_base_is_tagged_by_the_recipes_head_and_the_pins_never_the_sources(tmp_path):
    """The docker tier's job base (container/Dockerfile up to its copy of the checkout, plus the
    pyproject dependencies and the tail's pinned installs) is one more role: its tag moves with
    the head, a dependency pin and the base digest, never with a source file or the tail."""
    def tag(repo: Path, work: str, bases=BASES) -> str:
        s = ImageSet(Placement.local(), {}, docker=FakeDaemon(bases=bases).factory)
        s._work = tmp_path / work
        s.plan_job_base(repo)
        return s.tag(images_mod.JOB_BASE_ROLE)
    repo = lane_repo(tmp_path)
    base = tag(repo, "one")
    assert base == tag(repo, "two")
    (repo / "src" / "engine.py").write_text("ENGINE = 2\n")
    (repo / "container" / "Dockerfile").write_text(JOB_RECIPE + "EXPOSE 7777\n")
    assert tag(repo, "three") == base
    (repo / "pyproject.toml").write_text(PYPROJECT.replace("fastapi>=0.110", "fastapi>=0.111"))
    assert tag(repo, "four") != base
    (repo / "pyproject.toml").write_text(PYPROJECT)
    (repo / "container" / "Dockerfile").write_text(
        JOB_RECIPE.replace("ARG SDK=1.0", "ARG SDK=1.1"))
    assert tag(repo, "five") != base
    (repo / "container" / "Dockerfile").write_text(JOB_RECIPE)
    assert tag(repo, "six", {**BASES, "python:3.12-slim": "sha256:" + "c" * 64}) != base


def test_the_job_base_recipe_is_the_head_plus_the_dependency_installs():
    head, tail = images_mod.split_job_recipe(JOB_RECIPE)
    assert head == "FROM python:3.12-slim\nRUN apt-get update \\\n    && apt-get install -y git\n"
    assert tail.startswith("COPY . /opt/ralphd\n")
    recipe = images_mod.job_base_recipe(JOB_RECIPE, ["fastapi>=0.110"])
    assert recipe == head + (
        "COPY requirements-job.txt /tmp/requirements-job.txt\n"
        "RUN pip install --no-cache-dir -r /tmp/requirements-job.txt\n"
        "ARG SDK=1.0\nRUN pip install --no-cache-dir \"sdk==${SDK}\"\n")
    with pytest.raises(ValueError, match="no COPY"):
        images_mod.split_job_recipe("FROM python:3.12-slim\nRUN true\n")


def test_the_real_job_recipe_splits_with_nothing_copied_into_its_head():
    """container/Dockerfile's head builds without a context: the job base's context holds only
    the derived recipe and the dependency list."""
    repo = Path(__file__).resolve().parents[3]
    head, tail = images_mod.split_job_recipe((repo / images_mod.JOB_DOCKERFILE).read_text())
    steps = images_mod._instructions(head)
    stage_names = {st.split()[3] for st in steps
                   if st.split()[0].upper() == "FROM" and len(st.split()) >= 4 and st.split()[2].upper() == "AS"}
    for st in steps:
        if st.split(None, 1)[0].upper() in ("COPY", "ADD"):
            # only a copy out of one of the head's own stages (the npm packages), never of the context
            assert st.split()[0].upper() == "COPY" and st.split()[1].startswith("--from="), st
            assert st.split()[1][len("--from="):] in stage_names, st
    # the tail is the stage that first copies the checkout, built FROM the head's last stage, and onward
    last = [st.split() for st in steps if st.split()[0].upper() == "FROM"][-1]
    assert tail.split()[:2] == ["FROM", last[3]], (tail.splitlines()[0], last)
    first_copy = next(st for st in images_mod._instructions(tail) if images_mod._copies_context(st))
    assert "/opt/ralphd" in first_copy, first_copy


def test_a_lane_image_is_tagged_by_the_hash_of_its_directory_and_base(tmp_path):
    def tags(repo: Path, work: str) -> dict[str, str]:
        s = ImageSet(Placement.local(), {}, docker=FakeDaemon(bases=BASES).factory)
        s._work = tmp_path / work
        for role in images_mod.LANE_DIRS:
            s.plan_lane(role, repo)
        return {r: s.tag(r) for r in s.planned}
    base = tags(lane_repo(tmp_path), "one")
    assert base == tags(lane_repo(tmp_path), "two")
    assert set(base) == {"lane-browser", "lane-docker-tier"}
    changed = tags(lane_repo(tmp_path, browser="FROM scratch\nRUN true\n"), "three")
    assert changed["lane-browser"] != base["lane-browser"]
    assert changed["lane-docker-tier"] == base["lane-docker-tier"]
    rebased = tags(lane_repo(tmp_path, tier="FROM busybox\n"), "four")
    assert rebased["lane-docker-tier"] != base["lane-docker-tier"]


def test_prepare_builds_every_role_and_lane_image_once_and_a_second_run_builds_none(
        tmp_path, monkeypatch):
    from ralphd.testing.l2.__main__ import ensure_images
    daemon = FakeDaemon(bases=ALL_BASES)
    repo = lane_repo(tmp_path)
    # the wheel the roles carry comes from RALPHD_L2_WHEEL, so no build backend runs here
    monkeypatch.setenv(images_mod.WHEEL_ENV, str(wheel(tmp_path)))
    refs = ensure_images(Placement.local(), str(repo), work_dir=str(tmp_path / "w"),
                         docker=daemon.factory)
    first = len(daemon.commands("build"))
    again = ensure_images(Placement.local(), str(repo), work_dir=str(tmp_path / "w2"),
                          docker=daemon.factory)
    assert set(refs) == set(images_mod.ROLES) | set(images_mod.LANE_DIRS) | {images_mod.JOB_BASE_ROLE}
    assert {"worker-pipx", "worker-selfdev", "lane-browser", "lane-docker-tier",
            "job-base"} <= set(refs)
    assert first == len(refs)
    assert again == refs
    assert len(daemon.commands("build")) == first      # nothing built the second time
    assert not daemon.commands("buildx") and not daemon.commands("push")


def test_named_roles_build_only_those_images_with_the_tags_a_full_prepare_gives_them(
        tmp_path, monkeypatch):
    """`images --role R ...` plans and builds only the named roles (and their bases) and lane
    images, and tags each exactly as the unrestricted run does, so either run's image satisfies
    the other."""
    from ralphd.testing.l2.__main__ import ensure_images
    monkeypatch.setenv(images_mod.WHEEL_ENV, str(wheel(tmp_path)))
    repo = lane_repo(tmp_path)
    wanted = [*images_mod.STACK_ROLES, "lane-docker-tier"]
    daemon = FakeDaemon(bases=ALL_BASES)
    some = ensure_images(Placement.local(), str(repo), work_dir=str(tmp_path / "w"),
                         docker=daemon.factory, roles=wanted)
    assert sorted(some) == sorted([*wanted, "base-controller", "base-worker", "base-cli"])
    assert len(daemon.commands("build")) == len(some)
    every = ensure_images(Placement.local(), str(repo), work_dir=str(tmp_path / "w2"),
                          docker=FakeDaemon(bases=ALL_BASES).factory)
    assert {role: every[role] for role in some} == some


@pytest.mark.parametrize("cold_arch", ["x86_64", "aarch64"])
def test_a_cold_agent_of_either_architecture_only_pulls_bases_and_builds_thin_tops(
        tmp_path, monkeypatch, cold_arch):
    """The images job's real path (`ensure_images` half on each architecture, then merge, heavy
    images only: no wheel, no source), then a cold daemon of either architecture that must not
    build a base: it pulls each base and builds only the tops."""
    from ralphd.testing.l2.__main__ import ensure_images
    amd, arm = FakeDaemon(bases=ALL_BASES), FakeDaemon(arch={"": "aarch64"}, bases=ALL_BASES)
    arm.registry = amd.registry
    repo = lane_repo(tmp_path, job=PINNED_JOB_RECIPE)
    for d, plat, name in ((amd, "linux/amd64", "a"), (arm, "linux/arm64", "b")):
        ensure_images(registry_placement(), str(repo), work_dir=str(tmp_path / name),
                      docker=d.factory, platforms=BOTH, mode="half", half=plat, heavy_only=True)
        assert not (tmp_path / name / "wheel").exists(), "a base needs no wheel"
    refs = ensure_images(registry_placement(), str(repo), work_dir=str(tmp_path / "m"),
                         docker=amd.factory, platforms=BOTH, mode="merge", heavy_only=True)
    assert {"base-worker", "git", "lane-docker-tier"} <= set(refs)
    assert {amd.registry[ref] == set(BOTH) for ref in refs.values()} == {True}
    assert not any(args[args.index("--platform") + 1] == "linux/amd64,linux/arm64"
                   for d in (amd, arm) for _, args in d.commands("buildx", "build")), "no emulation"

    monkeypatch.setenv(images_mod.NO_BUILD_ENV, "1")
    cold = FakeDaemon(arch={"": cold_arch}, bases=ALL_BASES)
    cold.registry = amd.registry                         # the one registry both agents reach
    s = ImageSet.plan(registry_placement(), roles=list(images_mod.ROLES), wheel=wheel(tmp_path),
                      work_dir=tmp_path / "cold", docker=cold.factory)
    for role in images_mod.LANE_DIRS:
        s.plan_lane(role, repo)
    s.plan_job_base(repo)
    assert set(refs.values()) <= set(s.refs().values()), "the cold agent computes the base tags"
    d = cold.factory("", "local")
    paths = {role: s.ensure_role(d, role)["path"] for role in s.planned}
    assert {paths[r] for r in heavy(s)} == {"pulled"}
    assert {paths[r] for r in s.planned if r not in heavy(s)} == {"built"}
    assert not cold.commands("buildx", "build")


def test_ensure_never_emulates_another_architecture(tmp_path):
    daemon = FakeDaemon(bases=BASES)                    # an amd64 endpoint
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, platforms=BOTH)
    with pytest.raises(RuntimeError, match="never emulated"):
        s.ensure()
    assert not daemon.commands("buildx", "build") and not daemon.commands("build")


def test_publish_platforms_need_a_registry_and_come_from_the_environment_or_refuse_a_malformed_one(
        tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="need a registry"):
        ImageSet.plan(Placement.local(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=FakeDaemon(bases=BASES).factory, platforms=BOTH)
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, " linux/amd64, linux/aarch64 ,")
    s = ImageSet(registry_placement(), {}, docker=FakeDaemon(bases=BASES).factory)
    assert s.platforms == BOTH
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, "linux/amd64,arm64")
    with pytest.raises(ValueError, match="'arm64' is not an <os>/<arch> platform"):
        ImageSet(registry_placement(), {}, docker=FakeDaemon(bases=BASES).factory)
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, "")
    assert ImageSet(Placement.local(), {}).platforms == frozenset()


def test_a_half_builds_one_platform_natively_and_merge_makes_the_tag_out_of_the_halves(tmp_path):
    """The split build: each architecture is built on its own node, with no emulation, and
    pushed as `<tag>-<arch>`; merge then serves both from `<tag>` and moves no layer."""
    amd, arm = FakeDaemon(bases=BASES), FakeDaemon(arch={"": "aarch64"}, bases=BASES)
    arm.registry = amd.registry
    roles = ["base-controller", "base-worker"]
    sets = []
    for d, name in ((amd, "a"), (arm, "b")):
        sets.append(ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / name,
                                  docker=d.factory, roles=roles, platforms=BOTH))
    (s_amd, s_arm) = sets
    for role in roles:
        s_amd.ensure_half(amd.factory("", "local"), role, "linux/amd64")
        s_arm.ensure_half(arm.factory("", "local"), role, "linux/arm64")
    for d in (amd, arm):
        for _, args in d.commands("buildx", "build"):
            plat = args[args.index("--platform") + 1]
            assert plat in ("linux/amd64", "linux/arm64"), "never a platform list"
    assert amd.registry[s_amd.half_ref("base-worker", "linux/arm64")] == {"linux/arm64"}
    assert s_amd.ref("base-worker") not in amd.registry
    for role in roles:
        assert s_amd.merge_role(amd.factory("", "local"), role)["path"] == "merged"
        assert amd.registry[s_amd.ref(role)] == set(BOTH)
        assert s_amd.merge_role(amd.factory("", "local"), role)["path"] == "registry"
    # a half the registry already has, or whose tag already serves it, is not built again
    n = len(amd.commands("buildx", "build")) + len(arm.commands("buildx", "build"))
    assert s_amd.ensure_half(amd.factory("", "local"), "base-worker", "linux/amd64")["path"] == "registry"
    assert len(amd.commands("buildx", "build")) + len(arm.commands("buildx", "build")) == n


def test_a_half_refuses_the_other_architecture_instead_of_emulating_it(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, roles=["controller"], platforms=BOTH)
    with pytest.raises(RuntimeError, match="built natively"):
        s.ensure_half(daemon.factory("", "local"), "base-controller", "linux/arm64")


def test_merge_keeps_the_manifest_an_earlier_amd64_only_build_pushed(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, roles=["controller"], platforms=BOTH)
    d = daemon.factory("", "local")
    daemon.registry[s.ref("base-controller")] = {"linux/amd64"}
    daemon.registry[s.half_ref("base-controller", "linux/arm64")] = {"linux/arm64"}
    assert s.merge_role(d, "base-controller")["path"] == "merged"
    assert daemon.registry[s.ref("base-controller")] == set(BOTH)
    daemon.registry.pop(s.half_ref("base-controller", "linux/arm64"))
    daemon.registry[s.ref("base-controller")] = {"linux/amd64"}
    with pytest.raises(RuntimeError, match="no linux/arm64 half"):
        s.merge_role(d, "base-controller")


def test_a_pinned_plan_fixes_an_unpinned_base_and_refuses_a_tag_that_differs(tmp_path, monkeypatch):
    monkeypatch.setitem(images_mod.ROLES["base-controller"], "base", "python:3.12-slim")
    first = plan(tmp_path, "one")
    moved = FakeDaemon(bases={**BASES, "python:3.12-slim": "sha256:" + "c" * 64})
    again = ImageSet.plan(Placement.local(), wheel=wheel(tmp_path), work_dir=tmp_path / "two",
                          docker=moved.factory, pinned=first.plan_record())
    assert hashes(again) == hashes(first), "the pinned base wins over the node's own pull"
    assert hashes(plan(tmp_path, "three", daemon=moved)) != hashes(first)
    rec = first.plan_record()
    rec["base-controller"]["hash"] = "0" * 20
    with pytest.raises(RuntimeError, match="differs between the nodes"):
        ImageSet.plan(Placement.local(), wheel=wheel(tmp_path), work_dir=tmp_path / "four",
                      docker=moved.factory, pinned=rec)


def test_a_single_platform_build_pushes_with_the_registry_layer_cache(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, roles=["controller"])
    d = daemon.factory("", "local")
    s.ensure_half(d, "base-controller", "linux/amd64")
    (_, args), = daemon.commands("buildx", "build")
    assert "registry.invalid:5000/l2/cache-base-controller-amd64" in " ".join(args)
    assert "--cache-to" in args and "--cache-from" in args


def test_the_dependency_layer_file_equals_pyprojects_dependencies():
    import tomllib
    repo = Path(__file__).resolve().parents[3]
    deps = tomllib.loads((repo / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = [ln for ln in (images_mod.IMAGES / "requirements-ralphd.txt").read_text().splitlines()
             if ln.strip() and not ln.startswith("#")]
    assert lines == deps


def test_every_top_installs_the_wheel_without_dependencies_on_a_base_that_holds_them():
    for role, spec in images_mod.ROLES.items():
        if "wheels" not in spec["copy"]:
            continue
        top = (images_mod.IMAGES / f"{role}.Dockerfile").read_text()
        base = (images_mod.IMAGES / f"{spec['onbase'].removeprefix('base-')}.base.Dockerfile").read_text()
        base_copy = images_mod.ROLES[spec["onbase"]]["copy"]
        assert "--no-deps" in top or "--find-links /tmp/deps" in top, role
        assert "-r /tmp" not in top and "requirements-" not in "\n".join(
            ln for ln in top.splitlines() if not ln.startswith("#")), f"{role}: the dependencies belong to the base"
        assert "COPY wheels" not in base and ".whl" not in base, f"{role}: no wheel in the base"
        if "requirements-ralphd.txt" in base_copy:
            assert "requirements-ralphd.txt" in base, role
    assert [images_mod.ROLES[r]["onbase"] for r in ("dist-controller", "dist-worker")] == [
        "base-controller", "base-worker"]


def test_the_missing_heavy_roles_are_what_the_registry_does_not_serve(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    assert s.missing(daemon.factory("", "local")) == sorted(heavy(s))
    for role in heavy(s):
        daemon.registry[s.ref(role)] = {"linux/amd64"}
    d = daemon.factory("", "local")
    assert s.missing(d) == []
    assert s.missing(d, BOTH) == sorted(heavy(s)), "arm64 asked for, only amd64 served"
    assert plan(tmp_path, "two").missing(d) == [], "without a registry nothing is published"




def test_force_rebuilds_a_base_the_registry_already_serves(tmp_path, monkeypatch):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    d = daemon.factory("", "local")
    s.ensure_half(d, "base-controller", "linux/amd64")
    daemon.registry[s.ref("base-controller")] = {"linux/amd64"}
    assert s.ensure_half(d, "base-controller", "linux/amd64")["path"] == "registry"
    monkeypatch.setenv(images_mod.FORCE_ENV, "1")
    assert s.ensure_half(d, "base-controller", "linux/amd64")["path"] == "built"


def test_the_published_job_base_tag_never_depends_on_what_a_node_last_pulled_and_needs_a_pin(
        tmp_path):
    """The images job's halves and its merge run on different nodes, whose daemons may hold
    different digests for container/Dockerfile's FROM tag: the job base must hash the pinned digest
    on each, or the merge looks for a half no node pushed."""
    tag_ref = "python:3.12-slim-bookworm"
    def tag(digit: str) -> str:
        daemon = FakeDaemon(bases={**ALL_BASES, tag_ref: "sha256:" + digit * 64})
        s = ImageSet(registry_placement(), {}, docker=daemon.factory)
        s._work = tmp_path / digit
        s.plan_job_base(lane_repo(tmp_path, job=PINNED_JOB_RECIPE))
        return s.planned[images_mod.JOB_BASE_ROLE].base
    assert tag("c") == tag("d") == images_mod.JOB_BASE_FROM_PINS[tag_ref]
    unpinned = ImageSet(registry_placement(), {}, docker=FakeDaemon(bases=BASES).factory)
    unpinned._work = tmp_path / "w"
    with pytest.raises(ValueError, match="JOB_BASE_FROM_PINS does not pin"):
        unpinned.plan_job_base(lane_repo(tmp_path))


def test_a_tag_the_registry_says_is_not_found_costs_one_round_trip():
    """Check and Prepare ask for every heavy role: a definite "not found" must not be asked again
    through the slower `docker manifest inspect` fallback."""
    calls = []

    class Stub:
        def run(self, *args, check=True):
            calls.append(args[0])
            return Result(1, "", "ERROR: registry.invalid:5000/l2/git:x: not found\n")
    assert images_mod.platform_digests(Stub(), "registry.invalid:5000/l2/git:x") is None
    assert calls == ["buildx"]


def _publish_platforms_are_ignored(tmp_path, daemon, s):
    for role in heavy(s):
        daemon.registry[s.ref(role)] = {"linux/arm64"}
    assert {r["role"]: r["path"] for r in s.ensure()} == {
        "git": "pulled", "controller": "built", "worker": "built", "cli": "built"}
    assert not daemon.commands("buildx", "build")


def _the_daemon_pulls_when_the_container_cannot_resolve_the_registry(tmp_path, daemon, s):
    """A lane container has no host network: a client-side `imagetools inspect` of a tailnet
    registry fails to resolve, while the daemon (on the host's resolver) pulls fine. The stage
    must take the pull, not report the published image missing."""
    daemon.fail.append(lambda host, args: Result(
        1, "", "dial tcp: lookup registry.invalid: no such host")
        if args[:2] in (["buildx", "imagetools"], ["manifest", "inspect"]) else None)
    for role in heavy(s):
        daemon.registry[s.ref(role)] = {"linux/amd64", "linux/arm64"}
    assert {r["path"] for r in s.ensure() if r["role"] in heavy(s)} == {"pulled"}


def _a_tag_without_its_platform_is_refused(tmp_path, daemon, s):
    for role in heavy(s):
        daemon.registry[s.ref(role)] = {"linux/arm64"}
    with pytest.raises(RuntimeError, match="is not on endpoint"):
        s.ensure()


@pytest.mark.parametrize(("check", "arch", "platforms"), [
    pytest.param(_publish_platforms_are_ignored, "aarch64", BOTH,
                 id="ignores-the-publish-platforms"),
    pytest.param(_the_daemon_pulls_when_the_container_cannot_resolve_the_registry, "x86_64", None,
                 id="pulls-through-the-daemon-when-its-container-cannot-resolve-the-registry"),
    pytest.param(_a_tag_without_its_platform_is_refused, "x86_64", None,
                 id="still-refuses-a-tag-without-its-platform"),
])
def test_a_stage_that_must_not_build(tmp_path, monkeypatch, check, arch, platforms):
    monkeypatch.setenv(images_mod.NO_BUILD_ENV, "1")
    daemon = FakeDaemon(arch={"": arch}, bases=BASES)
    kw = {"platforms": platforms} if platforms else {}
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, **kw)
    check(tmp_path, daemon, s)
