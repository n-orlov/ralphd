"""The ``tlsproxy`` heavy role (H.3): Caddy's official image pinned by its index digest, one config
whose upstream comes from the environment and which serves ``tls internal``, and no committed key or
certificate in the image. What is read is the build context ``assemble`` hands to docker."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ralphd.testing.l2 import images as images_mod
from ralphd.testing.l2.__main__ import ensure_images
from ralphd.testing.l2.placement import Placement
from tests.l2_fakes import FakeDaemon

ROLE = "tlsproxy"
CONFIG = "tlsproxy.Caddyfile"
PINNED = re.compile(r"caddy:[\w.-]+@sha256:[0-9a-f]{64}")
# the whole recipe: a further COPY, ADD or RUN is how a key would get into the image
RECIPE = ["ARG BASE", "FROM ${BASE}", f"COPY {CONFIG} /etc/caddy/Caddyfile"]
UPSTREAM = "reverse_proxy {$TLSPROXY_UPSTREAM}"
KEY_SUFFIXES = {".pem", ".key", ".crt", ".cer", ".der", ".p12", ".pfx"}


def statements(text: str) -> list[str]:
    """The lines of a Dockerfile or Caddyfile that say something, stripped."""
    return [s for s in (line.strip() for line in text.splitlines()) if s and not s.startswith("#")]


def faults(base: str, context: dict[str, str]) -> list[str]:
    """What is wrong with the role: its base reference and its build context's files."""
    found = []
    if not PINNED.fullmatch(base):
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


def add(name: str, text: str):
    return lambda base, files: (base, {**files, name: text})


@pytest.mark.parametrize(("change", "fault"), [
    pytest.param(rebase(lambda b: b.partition("@")[0]), "base", id="a-tag-only"),
    pytest.param(rebase(lambda b: b[:-1]), "base", id="a-short-digest"),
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


def test_the_images_job_plans_the_role_alone_as_a_heavy_image(tmp_path):
    """``ROLES=tlsproxy``: one heavy role on the pinned base, so no wheel and no other image."""
    plan = ensure_images(Placement.local(), str(tmp_path), work_dir=str(tmp_path / "work"),
                         docker=FakeDaemon().factory, roles=[ROLE], mode="plan", heavy_only=True)
    assert set(plan) == {ROLE} and plan[ROLE]["base"] == images_mod.CADDY_BASE
