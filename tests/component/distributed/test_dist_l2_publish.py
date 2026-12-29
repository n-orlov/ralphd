"""What a heavy L2 base is published as. A registry may serve OCI media types alone and refuse
Docker's manifest, and a single-platform push without provenance sends Docker's unless it asks for
OCI: every push asks. A fake docker daemon answers every call: no docker, no network."""

from __future__ import annotations

import json

import pytest

from ralphd.testing.l2 import images as images_mod
from ralphd.testing.l2.docker import Result
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from tests.l2_fakes import FakeDaemon

pytestmark = pytest.mark.component

BASES = {"python:3.12-slim": "sha256:" + "a" * 64, "alpine:3.21": "sha256:" + "b" * 64}
CACHE = "https://deps.example.invalid/pypi/"


def _planned(tmp_path, daemon) -> ImageSet:
    wheel = tmp_path / "ralphd-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel-bytes")
    placement = Placement.from_doc({"endpoints": {"a": ""}, "roles": dict.fromkeys(
        ("controller", "cli", "git", "worker-1", "worker-2"), "a"), "registry": "registry.invalid:5000"})
    return ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path / "work", docker=daemon.factory)


def _one_image_manifest(daemon: FakeDaemon, tags: dict[str, str]) -> None:
    """The registry holds each of ``tags`` (ref -> platform) as a single-platform push without
    provenance leaves it: one image manifest and no list, its platform named by the config alone."""
    for ref, platform in tags.items():
        daemon.registry[ref] = {platform}

    def inspect(host, args):
        if args[:3] != ["buildx", "imagetools", "inspect"] or args[-1] not in tags:
            return None
        os_, _, arch = tags[args[-1]].partition("/")
        if "--raw" in args:
            return Result(0, json.dumps({"schemaVersion": 2, "config": {}, "layers": []}))
        return Result(0, json.dumps({"manifest": {"digest": f"sha256:{os_}-{arch}"},
                                     "image": {"os": os_, "architecture": arch}}))

    daemon.fail.append(inspect)


@pytest.mark.parametrize("cache", ["", CACHE], ids=["public-index", "through-a-cache"])
def test_every_push_of_a_native_half_asks_for_oci_media_types(tmp_path, monkeypatch, cache) -> None:
    for var in images_mod.DEPS_BUILD_ARGS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv(images_mod.NO_CACHE_ENV, raising=False)
    if cache:
        monkeypatch.setenv("CI_DEPS_PIP_INDEX_URL", cache)
    daemon = FakeDaemon(bases=BASES)
    images = _planned(tmp_path, daemon)
    role = "base-controller"

    images.ensure_half(daemon.factory("", "local"), role, "linux/amd64")

    pushes = [args for _, args in daemon.commands("buildx", "build") if "--push" in args]
    assert pushes, "the half was not pushed"
    for args in pushes:
        assert args[args.index("--output") + 1] == "type=image,oci-mediatypes=true", args


BOTH = {"linux/amd64", "linux/arm64"}


def test_halves_that_are_one_image_manifest_each_are_found_and_merged(tmp_path) -> None:
    daemon = FakeDaemon(bases=BASES)
    images = _planned(tmp_path, daemon)
    role = "base-controller"
    halves = {images.half_ref(role, p): p for p in sorted(BOTH)}
    _one_image_manifest(daemon, halves)
    d = daemon.factory("", "local")

    assert images.ensure_half(d, role, "linux/amd64")["path"] == "half-registry"
    assert images.merge_role(d, role, BOTH)["path"] == "merged"

    [(_, create)] = daemon.commands("buildx", "imagetools", "create")
    assert create[create.index("-t") + 2:] == list(halves)
    assert daemon.registry[images.ref(role)] == BOTH


def test_a_tag_that_is_one_image_manifest_is_kept_by_its_digest_when_merging(tmp_path) -> None:
    daemon = FakeDaemon(bases=BASES)
    images = _planned(tmp_path, daemon)
    role = "base-controller"
    ref, arm = images.ref(role), images.half_ref(role, "linux/arm64")
    _one_image_manifest(daemon, {ref: "linux/amd64", arm: "linux/arm64"})

    assert images.merge_role(daemon.factory("", "local"), role, BOTH)["path"] == "merged"

    [(_, create)] = daemon.commands("buildx", "imagetools", "create")
    assert create[create.index("-t") + 2:] == [f"{ref.rpartition(':')[0]}@sha256:linux-amd64", arm]
