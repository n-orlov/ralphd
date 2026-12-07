"""CI's site dependency cache (docs/ci.md "The dependency cache"): Prepare takes one decision per build, from
one bounded health request, and every install path takes only that decision. Loopback servers and a fake
docker daemon stand in for a site: no real cache, no docker, no network beyond 127.0.0.1."""

from __future__ import annotations

import http.server
import importlib.util
import inspect
import io
import re
import socket
import sys
import threading
from pathlib import Path

import pytest

from ralphd.testing.l2 import images as images_mod
from ralphd.testing.l2.images import ImageSet
from ralphd.testing.l2.placement import Placement
from tests.l2_fakes import FakeDaemon

REPO = Path(__file__).resolve().parents[3]


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


deps_cache = load("deps_cache")
wheelhouse = load("wheelhouse")

JENKINSFILE = (REPO / "Jenkinsfile").read_text()
IMAGES_JENKINSFILE = (REPO / "ci" / "images.Jenkinsfile").read_text()
CACHE_PIP = "http://cache.example.invalid/pypi/simple"
CACHE_NPM = "http://cache.example.invalid/npm/"
PUBLIC_PIP = "https://pypi.org/simple"
PUBLIC_NPM = "https://registry.npmjs.org"


class HealthServer:
    """A loopback server answering every GET with ``status``; ``hits`` counts the requests."""

    def __init__(self, status: int):
        outer = self
        self.hits = 0

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.hits += 1
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/healthz"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)


def decide(env: dict[str, str]) -> tuple[dict[str, str], str]:
    """Run `ci/deps_cache.py decide` in process on ``env``: (the chosen values, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    assert deps_cache.main(["decide"], env=env, out=out, err=err) == 0
    chosen = dict(line.split("=", 1) for line in out.getvalue().splitlines())
    return chosen, err.getvalue()


def settings(health: str = "") -> dict[str, str]:
    return {"DEPS_PIP_INDEX_URL": CACHE_PIP, "DEPS_NPM_REGISTRY": CACHE_NPM, "DEPS_HEALTH_URL": health}


def test_a_configured_and_healthy_cache_is_used():
    with HealthServer(200) as server:
        chosen, err = decide(settings(server.url))
    assert chosen == {"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": CACHE_NPM}
    assert server.hits == 1 and err == ""


def test_a_configured_cache_that_is_down_logs_the_fallback_line_and_uses_the_public_indexes():
    with HealthServer(503) as down:
        chosen, err = decide(settings(down.url))
    assert chosen == {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}
    assert down.hits == 1
    assert len(err.splitlines()) == 1 and "public package indexes" in err and "HTTP 503" in err
    with socket.socket() as s:  # a closed port: nothing answers
        s.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{s.getsockname()[1]}/healthz"
    chosen, err = decide(settings(closed))
    assert chosen == {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}
    assert len(err.splitlines()) == 1 and "no answer" in err


def test_a_cache_that_is_not_configured_makes_no_health_request_and_uses_the_public_indexes():
    with HealthServer(200) as server:
        chosen, err = decide({"DEPS_HEALTH_URL": server.url})
    assert chosen == {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}
    assert server.hits == 0 and err == ""


def test_a_cache_with_no_health_url_is_used_unchecked():
    chosen, err = decide({"DEPS_PIP_INDEX_URL": CACHE_PIP})
    assert chosen == {"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": ""}
    assert err == ""


def test_the_health_request_is_one_bounded_get():
    seen: list[tuple[str, float | None]] = []
    real = deps_cache.urllib.request.urlopen

    def fake(url, timeout=None):
        seen.append((url, timeout))
        raise OSError("refused")

    deps_cache.urllib.request.urlopen = fake
    try:
        assert deps_cache.probe("http://127.0.0.1:9/h") == 0
    finally:
        deps_cache.urllib.request.urlopen = real
    assert seen == [("http://127.0.0.1:9/h", deps_cache.HEALTH_TIMEOUT)]
    assert 0 < deps_cache.HEALTH_TIMEOUT <= 10


def elvis(text: str, function: str, params: dict[str, str], env: dict[str, str]) -> str:
    """The Jenkinsfile's own `(params.X ?: env.Y ?: '').trim()` for ``function``, evaluated."""
    body = text[text.index(f"def {function}()"):]
    body = body[: body.index("\n}\n")]
    m = re.search(r"return \(params\.(\w+) \?: env\.(\w+) \?: ''\)\.trim\(\)", body)
    assert m, f"{function} is not `params.X ?: env.RALPHD_CI_X`: {body}"
    return (params.get(m[1]) or env.get(m[2]) or "").strip()


@pytest.mark.parametrize("text", [JENKINSFILE, IMAGES_JENKINSFILE], ids=["Jenkinsfile", "images.Jenkinsfile"])
@pytest.mark.parametrize("function,param,site", [
    ("depsPipIndexUrl", "DEPS_PIP_INDEX_URL", "RALPHD_CI_PIP_INDEX_URL"),
    ("depsNpmRegistry", "DEPS_NPM_REGISTRY", "RALPHD_CI_NPM_REGISTRY"),
    ("depsHealthUrl", "DEPS_HEALTH_URL", "RALPHD_CI_DEPS_HEALTH_URL"),
])
def test_a_build_parameter_overrides_the_site_value(text, function, param, site):
    body = text[text.index(f"def {function}()"):]
    assert f"params.{param} ?: env.{site}" in body[: body.index("\n}\n")]
    assert elvis(text, function, {param: "http://127.0.0.1:1/p"}, {site: CACHE_PIP}) == "http://127.0.0.1:1/p"
    assert elvis(text, function, {}, {site: CACHE_PIP}) == CACHE_PIP
    assert elvis(text, function, {param: ""}, {site: CACHE_PIP}) == CACHE_PIP
    assert elvis(text, function, {}, {}) == ""
    assert param in text.split("parameters {", 1)[1], f"{param} is a build parameter"


def test_prepare_decides_once_before_anything_reaches_an_index():
    prepare = JENKINSFILE[JENKINSFILE.index("stage('Prepare')"):]
    assert prepare.count("decideDepsCache()") == 1
    assert prepare.index("decideDepsCache()") < prepare.index("ci/jenkins-wheelhouse.sh build")
    assert prepare.index("decideDepsCache()") < prepare.index("prepareImages()")
    body = JENKINSFILE[JENKINSFILE.index("def decideDepsCache()"):]
    body = body[: body.index("\n}\n")]
    assert "ci/jenkins-deps-cache.sh" in body and "CI_DEPS_DECIDED" in body
    assert "this build uses the public package indexes" in body  # a check that cannot run falls back too
    images = IMAGES_JENKINSFILE[IMAGES_JENKINSFILE.index("def onNode("):]
    assert images.index("decideDepsCache()") < images.index("ci/jenkins-wheelhouse.sh build")


def test_the_wheelhouse_build_is_given_the_chosen_index_explicitly(tmp_path, monkeypatch):
    script = (REPO / "ci" / "jenkins-wheelhouse.sh").read_text()
    assert '--index-url "${CI_DEPS_PIP_INDEX_URL:-}"' in script
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname="d"\nversion="1"\ndependencies=["requests>=2"]\n')
    argvs: list[list[str]] = []
    monkeypatch.setattr(wheelhouse, "_run", lambda argv, **kw: argvs.append(argv))
    assert wheelhouse.main(["build", "--root", str(root), "--out", str(tmp_path / "a"),
                            "--index-url", CACHE_PIP]) == 0
    assert wheelhouse.main(["build", "--root", str(root), "--out", str(tmp_path / "b"),
                            "--index-url", ""]) == 0
    with_cache, public = argvs
    assert with_cache[with_cache.index("--index-url") + 1] == CACHE_PIP
    assert "--index-url" not in public


def test_the_image_builds_take_the_chosen_indexes_as_build_arguments(tmp_path, monkeypatch):
    script = (REPO / "ci" / "jenkins-images.sh").read_text()
    assert 'CI_DEPS_PIP_INDEX_URL="${CI_DEPS_PIP_INDEX_URL:-}"' in script
    assert 'CI_DEPS_NPM_REGISTRY="${CI_DEPS_NPM_REGISTRY:-}"' in script
    assert "decideDepsCache" in IMAGES_JENKINSFILE
    bases = {"python:3.12-slim-bookworm": "sha256:" + "a" * 64}

    runs = iter(range(10))

    def build_args(env: dict[str, str]) -> list[str]:
        for var in images_mod.DEPS_BUILD_ARGS:
            monkeypatch.delenv(var, raising=False)
        for var, value in env.items():
            monkeypatch.setenv(var, value)
        daemon = FakeDaemon(bases=bases)
        s = ImageSet(Placement.local(), {}, docker=daemon.factory)
        s._work = tmp_path / f"w{next(runs)}"
        s.plan_job_base(REPO)
        s.ensure_role(daemon.factory("", "local"), images_mod.JOB_BASE_ROLE)
        (_, args), = daemon.commands("build")
        return args[:-1]  # the context directory is the run's own

    chosen = build_args({"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": CACHE_NPM})
    assert f"PIP_INDEX_URL={CACHE_PIP}" in chosen and f"NPM_REGISTRY={CACHE_NPM}" in chosen
    public = build_args({})
    assert not any("PIP_INDEX_URL" in a or "NPM_REGISTRY" in a for a in public)
    assert build_args({"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}) == public


def test_an_argument_only_goes_to_a_dockerfile_that_declares_it(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM scratch\nARG NPM_REGISTRY=https://registry.npmjs.org\n")
    env = {"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": CACHE_NPM}
    assert images_mod.deps_build_args(tmp_path, env) == ["--build-arg", f"NPM_REGISTRY={CACHE_NPM}"]
    assert images_mod.deps_build_args(tmp_path, {}) == []


def instructions(path: str) -> list[str]:
    return [st.strip() for st in images_mod._instructions((REPO / path).read_text())]


def test_the_two_dockerfiles_take_the_indexes_as_args_defaulting_to_the_public_ones():
    job = instructions("container/Dockerfile")
    browser = instructions("ci/browser/Dockerfile")
    assert "ARG PIP_INDEX_URL=https://pypi.org/simple" in job
    assert "ARG NPM_REGISTRY=https://registry.npmjs.org" in job
    assert "ARG NPM_REGISTRY=https://registry.npmjs.org" in browser
    assert not any(st.startswith("ARG PIP_INDEX_URL") for st in browser)  # it installs nothing from pip
    for name, steps in (("container", job), ("browser", browser)):
        npm = [st for st in steps if "npm install" in st]
        assert npm and all('--registry "${NPM_REGISTRY}"' in st for st in npm), name
        assert not any("registry.npmjs.org" in st for st in steps if st.startswith("RUN")), name
    pip = [st for st in job if st.startswith("RUN pip install")]
    assert pip and all('--index-url "${PIP_INDEX_URL}"' in st for st in pip)


@pytest.mark.parametrize("path", ["container/Dockerfile", "ci/browser/Dockerfile"])
def test_no_dockerfile_keeps_a_cache_value_in_an_env_or_a_label(path):
    for st in instructions(path):
        if st.split(None, 1)[0].upper() in ("ENV", "LABEL"):
            assert "PIP_INDEX_URL" not in st and "NPM_REGISTRY" not in st and "index" not in st.lower(), st
            assert "CI_DEPS" not in st and "${" not in st, st


def test_the_hash_inputs_of_the_wheelhouse_and_the_images_exclude_the_index_settings(tmp_path, monkeypatch):
    names = ("index", "registry", "deps", "pip", "npm")
    for fn in (wheelhouse.lock_hash, wheelhouse.name, images_mod.tree_hash):
        assert not [p for p in inspect.signature(fn).parameters if any(n in p.lower() for n in names)], fn
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname="d"\nversion="1"\ndependencies=["requests>=2"]\n')
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text("FROM scratch\nARG PIP_INDEX_URL=https://pypi.org/simple\n")
    before = (wheelhouse.lock_hash(root), wheelhouse.name(root), images_mod.tree_hash(ctx, "base@sha256:1"))
    for var, value in (("CI_DEPS_PIP_INDEX_URL", CACHE_PIP), ("CI_DEPS_NPM_REGISTRY", CACHE_NPM),
                       ("DEPS_PIP_INDEX_URL", CACHE_PIP), ("DEPS_NPM_REGISTRY", CACHE_NPM),
                       ("DEPS_HEALTH_URL", "http://127.0.0.1:9/h"), ("PIP_INDEX_URL", CACHE_PIP)):
        monkeypatch.setenv(var, value)
    after = (wheelhouse.lock_hash(root), wheelhouse.name(root), images_mod.tree_hash(ctx, "base@sha256:1"))
    assert after == before
    src = inspect.getsource(wheelhouse.lock_hash) + inspect.getsource(images_mod.tree_hash)
    assert "environ" not in src and "CI_DEPS" not in src
