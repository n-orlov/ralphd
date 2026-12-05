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
from tests.l2_fakes import FakeDaemon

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


def hashes(s: ImageSet) -> dict[str, str]:
    return {r: p.hash for r, p in s.planned.items()}


def test_the_same_context_gives_the_same_tag_in_any_work_directory(tmp_path):
    a = plan(tmp_path, "one")
    b = plan(tmp_path, "two")
    assert hashes(a) == hashes(b)
    assert [a.tag(r) for r in a.planned] == [b.tag(r) for r in b.planned]


def test_one_changed_byte_of_the_wheel_gives_new_tags_for_the_roles_that_carry_it(tmp_path):
    before = hashes(plan(tmp_path, "one"))
    after = hashes(plan(tmp_path, "two", w=wheel(tmp_path, b"wheel-bytez")))
    changed = sorted(r for r in before if before[r] != after[r])
    assert changed == ["cli", "worker"]


def test_one_changed_byte_of_the_controller_source_moves_the_controller_and_worker_only(
        tmp_path, monkeypatch):
    before = hashes(plan(tmp_path, "one"))
    copy = tmp_path / "control"
    shutil.copytree(images_mod.CONTROL, copy)
    monkeypatch.setattr(images_mod, "CONTROL", copy)
    assert hashes(plan(tmp_path, "same")) == before
    with open(copy / "common.py", "a") as fh:
        fh.write(" ")
    after = hashes(plan(tmp_path, "two"))
    assert sorted(r for r in before if before[r] != after[r]) == ["controller", "worker"]


def test_the_base_image_digest_is_an_input_to_every_tag(tmp_path):
    before = hashes(plan(tmp_path, "one"))
    moved = FakeDaemon(bases={**BASES, "python:3.12-slim": "sha256:" + "c" * 64})
    after = hashes(plan(tmp_path, "two", daemon=moved))
    assert sorted(r for r in before if before[r] != after[r]) == ["cli", "controller", "worker"]


def test_the_executable_bit_is_an_input(tmp_path, monkeypatch):
    before = hashes(plan(tmp_path, "one"))
    copy = tmp_path / "images"
    shutil.copytree(images_mod.IMAGES, copy)
    monkeypatch.setattr(images_mod, "IMAGES", copy)
    (copy / "l2client.py").chmod(0o755)
    after = hashes(plan(tmp_path, "two"))
    assert sorted(r for r in before if before[r] != after[r]) == ["cli"]


def registry_placement(**extra) -> Placement:
    return Placement.from_doc({"endpoints": {"a": ""}, "roles": dict.fromkeys(
        ("controller", "cli", "git", "worker-1", "worker-2"), "a"),
        "registry": "registry.invalid:5000", **extra})


def test_ensure_does_nothing_when_the_endpoint_already_has_the_tag(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon)
    daemon.state.setdefault("", {"containers": {}, "networks": {}, "volumes": {},
                                 "images": set()})["images"].update(s.refs().values())
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"local"}
    assert not daemon.commands("build") and not daemon.commands("pull")
    assert not daemon.commands("buildx")


def test_ensure_pulls_when_the_manifest_list_has_the_endpoints_platform(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    for ref in s.refs().values():
        daemon.registry[ref] = {"linux/amd64", "linux/arm64"}
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"pulled"}
    assert len(daemon.commands("pull")) == len(recs)
    assert not daemon.commands("build") and not daemon.commands("buildx", "build")


def test_ensure_builds_when_the_tag_exists_only_for_other_platforms(tmp_path):
    daemon = FakeDaemon(bases=BASES)                    # an amd64 endpoint
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    for ref in s.refs().values():
        daemon.registry[ref] = {"linux/arm64"}          # a bare "manifest exists" says yes
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"built"}
    assert not daemon.commands("pull")
    built = daemon.commands("buildx", "build")
    assert len(built) == len(recs)
    for _, args in built:
        assert args[args.index("--platform") + 1] == "linux/amd64,linux/arm64"
        assert "--push" in args
    assert all(r["widened_from"] == ["linux/arm64"] for r in recs)


def test_ensure_builds_for_the_endpoints_platform_when_the_registry_has_no_such_tag(tmp_path):
    daemon = FakeDaemon(arch={"": "aarch64"}, bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon, placement=registry_placement())
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"built"}
    assert all(r["platforms"] == ["linux/arm64"] for r in recs)
    assert not daemon.commands("pull")


def test_ensure_with_no_registry_builds_on_the_endpoints_own_daemon(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon)
    assert s.placement.registry is None
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"built"}
    assert len(daemon.commands("build")) == len(recs)
    assert not daemon.commands("buildx") and not daemon.commands("pull")
    for _, args in daemon.commands("build"):
        assert args[args.index("--platform") + 1] == "linux/amd64"
    # the second call finds every tag in the daemon
    assert {r["path"] for r in s.ensure()} == {"local"}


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
    dockerfile = repo / "src/ralphd/testing/l2/images/worker-pipuser.Dockerfile"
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


def lane_repo(tmp_path: Path, browser: str = "FROM scratch\n", tier: str = "FROM scratch\n") -> Path:
    repo = tmp_path / "repo"
    for name, text in (("browser", browser), ("docker-tier", tier)):
        (repo / "ci" / name).mkdir(parents=True, exist_ok=True)
        (repo / "ci" / name / "Dockerfile").write_text(text)
    return repo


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
    assert set(refs) == set(images_mod.ROLES) | set(images_mod.LANE_DIRS)
    assert {"worker-pipx", "worker-selfdev", "lane-browser", "lane-docker-tier"} <= set(refs)
    assert first == len(refs)
    assert again == refs
    assert len(daemon.commands("build")) == first      # nothing built the second time
    assert not daemon.commands("buildx") and not daemon.commands("push")


def test_named_roles_build_only_those_images_with_the_tags_a_full_prepare_gives_them(
        tmp_path, monkeypatch):
    """`images --role R ...` (the arm64 worker's image step) plans and builds only the named roles
    and lane images, and tags each exactly as the unrestricted run does, so either run's image
    satisfies the other."""
    from ralphd.testing.l2.__main__ import ensure_images
    monkeypatch.setenv(images_mod.WHEEL_ENV, str(wheel(tmp_path)))
    repo = lane_repo(tmp_path)
    wanted = [*images_mod.STACK_ROLES, "lane-docker-tier"]
    daemon = FakeDaemon(bases=ALL_BASES)
    some = ensure_images(Placement.local(), str(repo), work_dir=str(tmp_path / "w"),
                         docker=daemon.factory, roles=wanted)
    assert sorted(some) == sorted(wanted)
    assert len(daemon.commands("build")) == len(wanted)
    every = ensure_images(Placement.local(), str(repo), work_dir=str(tmp_path / "w2"),
                          docker=FakeDaemon(bases=ALL_BASES).factory)
    assert {role: every[role] for role in wanted} == some


@pytest.mark.parametrize("roles,message", [
    (["controller", "worker-arm"], r"unknown role\(s\) \['worker-arm'\]"),
    (["lane-docker-tier"], "names no L2 role"),
])
def test_named_roles_must_be_known_and_include_an_l2_role(tmp_path, monkeypatch, roles, message):
    from ralphd.testing.l2.__main__ import ensure_images
    monkeypatch.setenv(images_mod.WHEEL_ENV, str(wheel(tmp_path)))
    daemon = FakeDaemon(bases=ALL_BASES)
    with pytest.raises(SystemExit, match=message):
        ensure_images(Placement.local(), str(lane_repo(tmp_path)), work_dir=str(tmp_path / "w"),
                      docker=daemon.factory, roles=roles)
    assert not daemon.commands("build")


def test_prepare_pushes_only_when_a_registry_is_set(tmp_path, monkeypatch):
    from ralphd.testing.l2.__main__ import ensure_images
    monkeypatch.setenv(images_mod.WHEEL_ENV, str(wheel(tmp_path)))
    daemon = FakeDaemon(bases=ALL_BASES)
    ensure_images(registry_placement(), str(lane_repo(tmp_path)), work_dir=str(tmp_path / "w"),
                  docker=daemon.factory)
    pushed = daemon.commands("buildx", "build")
    assert pushed and all("--push" in args for _, args in pushed)
    assert not daemon.commands("build")


def test_a_stage_that_must_not_build_fails_on_a_missing_image_and_names_it(tmp_path, monkeypatch):
    monkeypatch.setenv(images_mod.NO_BUILD_ENV, "1")
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon)
    with pytest.raises(RuntimeError, match=r"image l2/[a-z-]+:[0-9a-f]+ is not on endpoint local"):
        s.ensure()
    assert not daemon.commands("build") and not daemon.commands("buildx")


def test_a_stage_that_must_not_build_uses_what_the_daemon_has_and_pulls_from_the_registry(
        tmp_path, monkeypatch):
    monkeypatch.setenv(images_mod.NO_BUILD_ENV, "1")
    daemon = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "one", daemon=daemon)
    daemon.state.setdefault("", {"containers": {}, "networks": {}, "volumes": {},
                                 "images": set()})["images"].update(s.refs().values())
    assert {r["path"] for r in s.ensure()} == {"local"}
    pulled = FakeDaemon(bases=BASES)
    s = plan(tmp_path, "two", daemon=pulled, placement=registry_placement())
    for ref in s.refs().values():
        pulled.registry[ref] = {"linux/amd64"}
    assert {r["path"] for r in s.ensure()} == {"pulled"}
    assert not pulled.commands("build") and not pulled.commands("buildx", "build")


def test_the_registry_parameter_reaches_a_session_through_the_environment(monkeypatch):
    env = {"RALPHD_L2_REGISTRY": "registry.invalid:5000"}
    assert Placement.load(env=env).registry == "registry.invalid:5000"
    assert Placement.load(env={"RALPHD_L2_REGISTRY": ""}).registry is None
    assert Placement.load(env={}).registry is None


# --- publish platforms: Prepare builds on one agent for the shards of both architectures ----------

BOTH = frozenset({"linux/amd64", "linux/arm64"})


@pytest.mark.parametrize("prepare_arch,cold_arch", [("x86_64", "aarch64"), ("aarch64", "x86_64")])
def test_a_cold_agent_of_the_other_architecture_pulls_every_image_prepare_published(
        tmp_path, monkeypatch, prepare_arch, cold_arch):
    """Prepare's real path (`ensure_images`, what `python -m ralphd.testing.l2 images` runs) on one
    architecture, with a registry and the publish platforms the image step passes, then a cold
    daemon of the other architecture that must not build: it pulls every role and lane image,
    among them the controller, the worker and the docker-tier lane the e2e-gate shards run."""
    from ralphd.testing.l2.__main__ import ensure_images
    monkeypatch.setenv(images_mod.WHEEL_ENV, str(wheel(tmp_path)))
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, "linux/amd64,linux/arm64")
    prepare = FakeDaemon(arch={"": prepare_arch}, bases=ALL_BASES)
    refs = ensure_images(registry_placement(), str(lane_repo(tmp_path)),
                         work_dir=str(tmp_path / "w"), docker=prepare.factory)
    assert {"controller", "worker", "lane-docker-tier"} <= set(refs)
    assert {prepare.registry[ref] == set(BOTH) for ref in refs.values()} == {True}

    monkeypatch.delenv(images_mod.PLATFORMS_ENV)
    monkeypatch.setenv(images_mod.NO_BUILD_ENV, "1")
    cold = FakeDaemon(arch={"": cold_arch}, bases=ALL_BASES)
    cold.registry = prepare.registry                     # the one registry both agents reach
    s = ImageSet.plan(registry_placement(), roles=list(images_mod.ROLES),
                      work_dir=tmp_path / "cold", docker=cold.factory)
    for role in images_mod.LANE_DIRS:
        s.plan_lane(role, lane_repo(tmp_path))
    assert s.refs() == refs, "the cold agent computes the tags Prepare pushed"
    d = cold.factory("", "local")
    recs = [s.ensure_role(d, role) for role in s.planned]
    assert {r["path"] for r in recs} == {"pulled"}
    assert not cold.commands("build") and not cold.commands("buildx", "build")


def test_publish_platforms_rebuild_a_local_tag_the_registry_serves_for_one_platform_only(tmp_path):
    daemon = FakeDaemon(bases=BASES)                    # an amd64 endpoint
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, platforms=BOTH)
    daemon.state.setdefault("", {"containers": {}, "networks": {}, "volumes": {},
                                 "images": set()})["images"].update(s.refs().values())
    for ref in s.refs().values():
        daemon.registry[ref] = {"linux/amd64"}
    recs = s.ensure()
    assert {r["path"] for r in recs} == {"built"}
    for _, args in daemon.commands("buildx", "build"):
        assert args[args.index("--platform") + 1] == "linux/amd64,linux/arm64"
        assert "--push" in args
    # served for both now: the next ensure neither builds nor pulls
    assert {r["path"] for r in s.ensure()} == {"local"}
    assert len(daemon.commands("buildx", "build")) == len(recs)
    assert not daemon.commands("pull")


def test_publish_platforms_need_a_registry(tmp_path):
    with pytest.raises(ValueError, match="need a registry"):
        ImageSet.plan(Placement.local(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=FakeDaemon(bases=BASES).factory, platforms=BOTH)


def test_publish_platforms_come_from_the_environment_and_refuse_a_malformed_member(monkeypatch):
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, " linux/amd64, linux/aarch64 ,")
    s = ImageSet(registry_placement(), {}, docker=FakeDaemon(bases=BASES).factory)
    assert s.platforms == BOTH
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, "linux/amd64,arm64")
    with pytest.raises(ValueError, match="'arm64' is not an <os>/<arch> platform"):
        ImageSet(registry_placement(), {}, docker=FakeDaemon(bases=BASES).factory)
    monkeypatch.setenv(images_mod.PLATFORMS_ENV, "")
    assert ImageSet(Placement.local(), {}).platforms == frozenset()


def test_a_stage_that_must_not_build_ignores_the_publish_platforms(tmp_path, monkeypatch):
    monkeypatch.setenv(images_mod.NO_BUILD_ENV, "1")
    daemon = FakeDaemon(arch={"": "aarch64"}, bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, platforms=BOTH)
    for ref in s.refs().values():
        daemon.registry[ref] = {"linux/arm64"}
    assert {r["path"] for r in s.ensure()} == {"pulled"}
    assert not daemon.commands("buildx", "build")


def test_a_half_builds_one_platform_natively_and_merge_makes_the_tag_out_of_the_halves(tmp_path):
    """The split build: each architecture is built on its own node, with no emulation, and
    pushed as `<tag>-<arch>`; merge then serves both from `<tag>` and moves no layer."""
    amd, arm = FakeDaemon(bases=BASES), FakeDaemon(arch={"": "aarch64"}, bases=BASES)
    arm.registry = amd.registry
    roles = ["controller", "worker"]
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
    assert amd.registry[s_amd.half_ref("worker", "linux/arm64")] == {"linux/arm64"}
    assert s_amd.ref("worker") not in amd.registry
    for role in roles:
        assert s_amd.merge_role(amd.factory("", "local"), role)["path"] == "merged"
        assert amd.registry[s_amd.ref(role)] == set(BOTH)
        assert s_amd.merge_role(amd.factory("", "local"), role)["path"] == "registry"
    # a half the registry already has, or whose tag already serves it, is not built again
    n = len(amd.commands("buildx", "build")) + len(arm.commands("buildx", "build"))
    assert s_amd.ensure_half(amd.factory("", "local"), "worker", "linux/amd64")["path"] == "registry"
    assert len(amd.commands("buildx", "build")) + len(arm.commands("buildx", "build")) == n


def test_a_half_refuses_the_other_architecture_instead_of_emulating_it(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, roles=["controller"], platforms=BOTH)
    with pytest.raises(RuntimeError, match="built natively"):
        s.ensure_half(daemon.factory("", "local"), "controller", "linux/arm64")


def test_merge_keeps_the_manifest_an_earlier_amd64_only_build_pushed(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, roles=["controller"], platforms=BOTH)
    d = daemon.factory("", "local")
    daemon.registry[s.ref("controller")] = {"linux/amd64"}
    daemon.registry[s.half_ref("controller", "linux/arm64")] = {"linux/arm64"}
    assert s.merge_role(d, "controller")["path"] == "merged"
    assert daemon.registry[s.ref("controller")] == set(BOTH)
    daemon.registry.pop(s.half_ref("controller", "linux/arm64"))
    daemon.registry[s.ref("controller")] = {"linux/amd64"}
    with pytest.raises(RuntimeError, match="no linux/arm64 half"):
        s.merge_role(d, "controller")


def test_a_pinned_plan_fixes_the_base_and_refuses_a_tag_that_differs(tmp_path):
    first = plan(tmp_path, "one")
    moved = FakeDaemon(bases={**BASES, "python:3.12-slim": "sha256:" + "c" * 64})
    again = ImageSet.plan(Placement.local(), wheel=wheel(tmp_path), work_dir=tmp_path / "two",
                          docker=moved.factory, pinned=first.plan_record())
    assert hashes(again) == hashes(first), "the pinned base wins over the node's own pull"
    with pytest.raises(RuntimeError, match="differs between the nodes"):
        ImageSet.plan(Placement.local(), wheel=wheel(tmp_path, b"other"), work_dir=tmp_path / "three",
                      docker=moved.factory, pinned=first.plan_record())


def test_a_single_platform_build_pushes_with_the_registry_layer_cache(tmp_path):
    daemon = FakeDaemon(bases=BASES)
    s = ImageSet.plan(registry_placement(), wheel=wheel(tmp_path), work_dir=tmp_path / "w",
                      docker=daemon.factory, roles=["controller"])
    d = daemon.factory("", "local")
    s.ensure_half(d, "controller", "linux/amd64")
    (_, args), = daemon.commands("buildx", "build")
    assert "registry.invalid:5000/l2/cache-controller-amd64" in " ".join(args)
    assert "--cache-to" in args and "--cache-from" in args


def test_the_dependency_layer_file_equals_pyprojects_dependencies():
    import tomllib
    repo = Path(__file__).resolve().parents[3]
    deps = tomllib.loads((repo / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = [ln for ln in (images_mod.IMAGES / "requirements-ralphd.txt").read_text().splitlines()
             if ln.strip() and not ln.startswith("#")]
    assert lines == deps


def test_every_image_that_carries_the_wheel_installs_it_last_without_dependencies():
    for role, spec in images_mod.ROLES.items():
        if "wheels" not in spec["copy"]:
            continue
        text = (images_mod.IMAGES / f"{role}.Dockerfile").read_text()
        assert "requirements-ralphd.txt" in spec["copy"]
        assert text.index("requirements-ralphd.txt") < text.index("COPY wheels/"), role
        assert "--no-deps" in text or "--find-links /tmp/deps" in text, role
