"""The ``tlsproxy`` heavy role (H.3): Caddy's official image pinned by its index digest, one config
whose upstream comes from the environment and which serves ``tls internal``, and no committed key or
certificate in the image. What is read is the build context ``assemble`` hands to docker.

A digest alone does not say whether it names a multi-architecture index or one architecture's
manifest, and no test here asks a registry. So ``PINNED_MANIFEST`` holds the pinned manifest itself:
its SHA-256 must be the pinned digest, and its content must be an index naming every architecture
the images job builds. Moving the pin moves it too: the zlib-compressed, base64-encoded output of
``docker buildx imagetools inspect --raw <the new reference>``."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from pathlib import Path

import pytest

from ralphd.testing.l2 import images as images_mod
from ralphd.testing.l2.__main__ import ensure_images
from ralphd.testing.l2.placement import Placement
from tests.l2_fakes import FakeDaemon

ROLE = "tlsproxy"
CONFIG = "tlsproxy.Caddyfile"
PINNED = re.compile(r"caddy:[\w.-]+@sha256:[0-9a-f]{64}")
INDEX_TYPES = {"application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json"}
PLATFORMS = {("linux", "amd64"), ("linux", "arm64")}
PINNED_MANIFEST = zlib.decompress(base64.b64decode(
    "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"
    "7uVq6McnE+/kWm/5748FTZ//C38filc="))
# the whole recipe: a further COPY, ADD or RUN is how a key would get into the image
RECIPE = ["ARG BASE", "FROM ${BASE}", f"COPY {CONFIG} /etc/caddy/Caddyfile"]
UPSTREAM = "reverse_proxy {$TLSPROXY_UPSTREAM}"
KEY_SUFFIXES = {".pem", ".key", ".crt", ".cer", ".der", ".p12", ".pfx"}


def statements(text: str) -> list[str]:
    """The lines of a Dockerfile or Caddyfile that say something, stripped."""
    return [s for s in (line.strip() for line in text.splitlines()) if s and not s.startswith("#")]


def digest_of(manifest: bytes) -> str:
    return "sha256:" + hashlib.sha256(manifest).hexdigest()


def pins_an_index(base: str, manifest: bytes) -> bool:
    """Whether ``base`` is pinned by the digest of ``manifest``, a multi-architecture index."""
    if not PINNED.fullmatch(base) or base.partition("@")[2] != digest_of(manifest):
        return False
    body = json.loads(manifest)
    named = {(m["platform"]["os"], m["platform"]["architecture"])
             for m in body.get("manifests", [])}
    return body.get("mediaType") in INDEX_TYPES and named >= PLATFORMS


def faults(base: str, context: dict[str, str], manifest: bytes = PINNED_MANIFEST) -> list[str]:
    """What is wrong with the role: its base reference and its build context's files."""
    found = []
    if not pins_an_index(base, manifest):
        found.append("base")
    if statements(context.get("Dockerfile", "")) != RECIPE:
        found.append("recipe")
    lines = statements(context.get(CONFIG, ""))
    # one directive, no block: `to` or `dynamic` inside one would name further upstreams
    if [s for s in lines if s.startswith(("reverse_proxy", "to ", "dynamic "))] != [UPSTREAM]:
        found.append("upstream")
    if [s for s in lines if s == "tls" or s.startswith("tls ")] != ["tls internal"]:
        found.append("tls")
    if set(context) != {"Dockerfile", CONFIG} or any(
            Path(name).suffix in KEY_SUFFIXES or "-----BEGIN" in text
            for name, text in context.items()):
        found.append("key")
    return found


@pytest.fixture
def role(tmp_path) -> tuple[str, dict[str, str]]:
    ctx = images_mod.assemble(ROLE, tmp_path, wheel=None)
    files = {p.relative_to(ctx).as_posix(): p.read_text() for p in ctx.rglob("*") if p.is_file()}
    return images_mod.ROLES[ROLE]["base"], files


def test_the_role_is_pinned_takes_its_upstream_from_the_environment_and_holds_no_key(role):
    assert faults(*role) == []


def edit(name: str, old: str, new: str):
    def change(base, files):
        assert old in files[name]
        return base, {**files, name: files[name].replace(old, new)}
    return change


def rebase(to):
    return lambda base, files: (to(base), files)


def repin(digest):
    return rebase(lambda base: f"{base.partition('@')[0]}@{digest}")


def child_digest(architecture: str) -> str:
    """The digest of one architecture's own manifest, as the pinned index names it."""
    return next(m["digest"] for m in json.loads(PINNED_MANIFEST)["manifests"]
                if m["platform"]["architecture"] == architecture)


def add(name: str, text: str):
    return lambda base, files: (base, {**files, name: text})


@pytest.mark.parametrize(("change", "fault"), [
    pytest.param(rebase(lambda b: b.partition("@")[0]), "base", id="a-tag-only"),
    pytest.param(rebase(lambda b: b[:-1]), "base", id="a-short-digest"),
    pytest.param(repin(child_digest("amd64")), "base", id="the-amd64-manifest"),
    pytest.param(repin(child_digest("arm64")), "base", id="the-arm64-manifest"),
    pytest.param(repin("sha256:" + "0" * 64), "base", id="a-digest-of-something-else"),
    pytest.param(edit("Dockerfile", "FROM ${BASE}", "FROM caddy:2"), "recipe", id="another-from"),
    pytest.param(edit(CONFIG, "{$TLSPROXY_UPSTREAM}", "controller.example:8765"), "upstream",
                 id="a-literal-upstream"),
    pytest.param(edit(CONFIG, "{$TLSPROXY_UPSTREAM}",
                      "{$TLSPROXY_UPSTREAM} controller.example:8765"), "upstream",
                 id="a-second-upstream"),
    pytest.param(edit(CONFIG, "tls internal", ""), "tls", id="no-tls-internal"),
    pytest.param(edit(CONFIG, "tls internal", "tls /etc/caddy/a.crt /etc/caddy/a.key"), "tls",
                 id="a-supplied-certificate"),
    pytest.param(edit("Dockerfile", "COPY ", "COPY proxy.key /etc/caddy/proxy.key\nCOPY "),
                 "recipe", id="a-key-copied-by-the-recipe"),
    pytest.param(add("proxy.crt", "certificate"), "key", id="a-certificate-in-the-context"),
    pytest.param(add("extra.txt", "-----BEGIN PRIVATE KEY-----\n"), "key", id="pem-text"),
])
def test_each_breach_of_the_role_is_found(role, change, fault):
    assert fault in faults(*change(*role))


IMAGE_MANIFEST = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                  "config": {}, "layers": []}


@pytest.mark.parametrize("body", [
    pytest.param(IMAGE_MANIFEST, id="one-image"),
    pytest.param({**json.loads(PINNED_MANIFEST), "mediaType": IMAGE_MANIFEST["mediaType"]},
                 id="not-typed-as-an-index"),
    pytest.param({**json.loads(PINNED_MANIFEST), "manifests": [
        m for m in json.loads(PINNED_MANIFEST)["manifests"]
        if m["platform"]["architecture"] != "arm64"]}, id="an-index-without-arm64"),
])
def test_a_pin_moved_with_its_manifest_must_still_be_an_index(role, body):
    """The digest is that of the recorded manifest each time: only what the manifest is differs."""
    manifest = json.dumps(body).encode()
    base, files = repin(digest_of(manifest))(*role)
    assert faults(base, files, manifest) == ["base"]


def test_the_images_job_plans_the_role_alone_as_a_heavy_image(tmp_path):
    """``ROLES=tlsproxy``: one heavy role on the pinned base, so no wheel and no other image."""
    plan = ensure_images(Placement.local(), str(tmp_path), work_dir=str(tmp_path / "work"),
                         docker=FakeDaemon().factory, roles=[ROLE], mode="plan", heavy_only=True)
    assert set(plan) == {ROLE} and plan[ROLE]["base"] == images_mod.CADDY_BASE
