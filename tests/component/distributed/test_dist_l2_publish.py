"""What a heavy L2 base is published as. A registry may serve OCI media types alone and refuse
Docker's manifest, and a single-platform push without provenance sends Docker's unless it asks for
OCI: every push asks. A fake docker daemon answers every call: no docker, no network."""

from __future__ import annotations

import pytest

from ralphd.testing.l2 import images as images_mod
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from tests.l2_fakes import FakeDaemon

pytestmark = pytest.mark.component

BASES = {"python:3.12-slim": "sha256:" + "a" * 64, "alpine:3.21": "sha256:" + "b" * 64}
CACHE = "https://deps.example.invalid/pypi/"


@pytest.mark.parametrize("cache", ["", CACHE], ids=["public-index", "through-a-cache"])
def test_every_push_of_a_native_half_asks_for_oci_media_types(tmp_path, monkeypatch, cache) -> None:
    for var in images_mod.DEPS_BUILD_ARGS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv(images_mod.NO_CACHE_ENV, raising=False)
    if cache:
        monkeypatch.setenv("CI_DEPS_PIP_INDEX_URL", cache)
    wheel = tmp_path / "ralphd-0.0.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel-bytes")
    daemon = FakeDaemon(bases=BASES)
    placement = Placement.from_doc({"endpoints": {"a": ""}, "roles": dict.fromkeys(
        ("controller", "cli", "git", "worker-1", "worker-2"), "a"), "registry": "registry.invalid:5000"})
    images = ImageSet.plan(placement, wheel=wheel, work_dir=tmp_path / "work", docker=daemon.factory)
    role = "base-controller"

    images.ensure_half(daemon.factory("", "local"), role, "linux/amd64")

    pushes = [args for _, args in daemon.commands("buildx", "build") if "--push" in args]
    assert pushes, "the half was not pushed"
    for args in pushes:
        assert args[args.index("--output") + 1] == "type=image,oci-mediatypes=true", args
