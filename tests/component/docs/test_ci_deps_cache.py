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
    """A loopback server answering every GET with ``status``; ``hits`` counts the requests. With
    ``location``, the answer is a redirect there, and that path answers 204."""

    def __init__(self, status: int, location: str = ""):
        outer = self
        self.hits = 0
        self.paths: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                outer.hits += 1
                outer.paths.append(self.path)
                if location and self.path == location:
                    self.send_response(204)
                else:
                    self.send_response(status)
                    if location:
                        self.send_header("Location", location)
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


def test_a_redirect_is_not_followed_it_is_the_one_answer_and_not_a_2xx():
    """One request per build: a health URL that redirects (even to a 2xx) is answered by its 3xx,
    which is not a 2xx, so the build falls back."""
    with HealthServer(302, location="/ok") as server:
        chosen, err = decide(settings(server.url))
    assert server.hits == 1 and server.paths == ["/healthz"]
    assert chosen == {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}
    assert len(err.splitlines()) == 1 and "HTTP 302" in err and "public package indexes" in err


def test_the_health_request_is_one_bounded_get(monkeypatch):
    seen: list[tuple[str, float | None]] = []

    class Opener:
        def open(self, url, timeout=None):
            seen.append((url, timeout))
            raise OSError("refused")

    handlers: list[tuple] = []

    def build_opener(*hs):
        handlers.append(hs)
        return Opener()

    monkeypatch.setattr(deps_cache.urllib.request, "build_opener", build_opener)
    assert deps_cache.probe("http://127.0.0.1:9/h") == 0
    assert seen == [("http://127.0.0.1:9/h", deps_cache.HEALTH_TIMEOUT)]
    assert 0 < deps_cache.HEALTH_TIMEOUT <= 10
    (hs,) = handlers
    assert any(issubclass(h, deps_cache.urllib.request.HTTPRedirectHandler) for h in hs)


class TrickleServer:
    """A loopback server that answers the status line and then one byte of a header every ``gap`` seconds,
    never ending it (one line, so no header-count or line-length limit of the client ends it early): each
    pause is shorter than a socket timeout, so only a bound on the whole request ends it. ``sent`` counts
    the trickled bytes."""

    def __init__(self, gap: float):
        self.gap, self.sent = gap, 0
        self.stop = threading.Event()
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}/healthz"
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            try:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nX-Trickle: ")
                while not self.stop.wait(self.gap):
                    conn.sendall(b"a")
                    self.sent += 1
            except OSError:
                pass

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.sock.close()
        self.thread.join(5)


def bounded_in_a_thread(fn, limit: float = 30.0):
    """Run ``fn`` in a daemon thread: (whether it returned within ``limit`` seconds, its result)."""
    out: list = []
    t = threading.Thread(target=lambda: out.append(fn()), daemon=True)
    t.start()
    t.join(limit)
    return (not t.is_alive()), (out[0] if out else None)


def test_the_health_request_is_bounded_in_total_time_not_per_read():
    """A health URL that trickles its headers, each pause well inside the socket timeout, is cut off
    at the bound on the whole request: no answer, so the build falls back (it never waits as long as
    the server likes, and it never takes the 200 it started to send)."""
    bound = 0.5
    with TrickleServer(gap=bound / 10) as server:
        returned, status = bounded_in_a_thread(lambda: deps_cache.probe(server.url, bound))
        assert returned, "the health request outlived its bound while the server trickled its headers"
        assert status == 0
    with TrickleServer(gap=bound / 10) as server:
        out, err = io.StringIO(), io.StringIO()
        returned, code = bounded_in_a_thread(lambda: deps_cache.main(
            ["decide"], env=settings(server.url), out=out, err=err,
            fetch=lambda url: deps_cache.probe(url, bound)))
        assert returned and code == 0
    assert out.getvalue().splitlines() == ["CI_DEPS_PIP_INDEX_URL=", "CI_DEPS_NPM_REGISTRY="]
    assert len(err.getvalue().splitlines()) == 1 and "no answer" in err.getvalue()


def test_an_answer_not_complete_within_the_bound_is_no_answer_and_one_within_it_is_the_answer():
    hold = threading.Event()
    try:
        assert deps_cache.probe("http://127.0.0.1:9/h", 0.05, get=lambda url, t: hold.wait() and 200) == 0
    finally:
        hold.set()
    assert deps_cache.probe("http://127.0.0.1:9/h", 30.0, get=lambda url, t: 204) == 204
    seen: list[float] = []
    deps_cache.probe("http://127.0.0.1:9/h", get=lambda url, t: seen.append(t) or 200)
    assert seen == [deps_cache.HEALTH_TIMEOUT]  # the socket's own timeout is the same bound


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


def test_the_images_job_a_build_triggers_takes_that_builds_decision_and_asks_nothing():
    """On a registry miss Prepare runs the images job: it hands over its own decision (a fallback
    included, as empty indexes), and the images job uses it without a health request or a site value."""
    trigger = JENKINSFILE[JENKINSFILE.index("build job: imagesJob()"):]
    trigger = trigger[: trigger.index("]") + 1]
    assert "string(name: 'DEPS_PIP_INDEX_URL', value: env.CI_DEPS_PIP_INDEX_URL ?: '')" in trigger
    assert "string(name: 'DEPS_NPM_REGISTRY', value: env.CI_DEPS_NPM_REGISTRY ?: '')" in trigger
    assert "booleanParam(name: 'DEPS_DECIDED', value: true)" in trigger
    assert "DEPS_HEALTH_URL" not in trigger
    prepare = JENKINSFILE[JENKINSFILE.index("stage('Prepare')"):]
    assert prepare.index("decideDepsCache()") < prepare.index("prepareImages()")
    body = IMAGES_JENKINSFILE[IMAGES_JENKINSFILE.index("def decideDepsCache()"):]
    body = body[: body.index("\n}\n")]
    inherited = body[body.index("if (params.DEPS_DECIDED) {"):]
    inherited = inherited[: inherited.index("\n  }\n")]
    assert body.index("if (params.DEPS_DECIDED) {") < body.index("ci/jenkins-deps-cache.sh")
    assert "env.CI_DEPS_PIP_INDEX_URL = (params.DEPS_PIP_INDEX_URL ?: '').trim()" in inherited
    assert "env.CI_DEPS_NPM_REGISTRY = (params.DEPS_NPM_REGISTRY ?: '').trim()" in inherited
    assert "return" in inherited and "jenkins-deps-cache" not in inherited
    assert "RALPHD_CI" not in inherited and "depsPipIndexUrl" not in inherited  # no site value
    assert "booleanParam(name: 'DEPS_DECIDED', defaultValue: false" in IMAGES_JENKINSFILE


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


def test_the_image_builds_take_the_chosen_registry_as_a_build_argument(tmp_path, monkeypatch):
    script = (REPO / "ci" / "jenkins-images.sh").read_text()
    assert 'CI_DEPS_PIP_INDEX_URL="${CI_DEPS_PIP_INDEX_URL:-}"' in script
    assert 'CI_DEPS_NPM_REGISTRY="${CI_DEPS_NPM_REGISTRY:-}"' in script
    assert "decideDepsCache" in IMAGES_JENKINSFILE
    bases = {"python:3.12-slim-bookworm": "sha256:" + "a" * 64}

    runs = iter(range(20))

    def build_args(env: dict[str, str], role: str) -> list[str]:
        for var in images_mod.DEPS_BUILD_ARGS:
            monkeypatch.delenv(var, raising=False)
        for var, value in env.items():
            monkeypatch.setenv(var, value)
        daemon = FakeDaemon(bases=bases)
        s = ImageSet(Placement.local(), {}, docker=daemon.factory)
        s._work = tmp_path / f"w{next(runs)}"
        if role == images_mod.JOB_BASE_ROLE:
            s.plan_job_base(REPO)
        else:
            s.plan_lane(role, REPO)
        s.ensure_role(daemon.factory("", "local"), role)
        (_, args), = daemon.commands("build")
        return args[:-1]  # the context directory is the run's own

    for role in (images_mod.JOB_BASE_ROLE, "lane-browser"):
        chosen = build_args({"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": CACHE_NPM}, role)
        assert chosen[chosen.index(f"NPM_REGISTRY={CACHE_NPM}") - 1] == "--build-arg", role
        if role == images_mod.JOB_BASE_ROLE:  # the job base pip-installs the dependencies: from the chosen index
            assert chosen[chosen.index(f"PIP_INDEX_URL={CACHE_PIP}") - 1] == "--build-arg", role
        else:  # the browser lane image installs nothing from pip's index
            assert not any("PIP_INDEX_URL" in a for a in chosen), role
        public = build_args({}, role)
        assert not any("PIP_INDEX_URL" in a or "NPM_REGISTRY" in a for a in public), role
        assert build_args({"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}, role) == public


def test_a_published_image_built_through_the_cache_carries_no_provenance_naming_it(tmp_path, monkeypatch):
    """A buildx provenance attestation records the build arguments: a push with the cache's registry
    turns it off, a push with the public defaults is the push it always was."""
    monkeypatch.setenv(images_mod.NO_CACHE_ENV, "1")

    def push(env: dict[str, str]) -> list[str]:
        for var in images_mod.DEPS_BUILD_ARGS:
            monkeypatch.delenv(var, raising=False)
        for var, value in env.items():
            monkeypatch.setenv(var, value)
        daemon = FakeDaemon()
        s = ImageSet(Placement.local(), {}, docker=daemon.factory)
        s._work = tmp_path / f"p{len(env)}"
        s.plan_lane("lane-browser", REPO)
        s._buildx_push(daemon.factory("", "local"), "lane-browser", ["linux/amd64"],
                       "registry.example.invalid/l2/lane-browser:t")
        (_, args), = daemon.commands("buildx", "build")
        return args

    cached = push({"CI_DEPS_NPM_REGISTRY": CACHE_NPM})
    assert f"NPM_REGISTRY={CACHE_NPM}" in cached and "--provenance=false" in cached
    public = push({})
    assert "--provenance=false" not in public and not any("NPM_REGISTRY" in a for a in public)


def test_an_argument_only_goes_to_a_dockerfile_that_declares_it(tmp_path):
    (tmp_path / "Dockerfile").write_text("FROM scratch\nARG NPM_REGISTRY=https://registry.npmjs.org\n")
    env = {"CI_DEPS_PIP_INDEX_URL": CACHE_PIP, "CI_DEPS_NPM_REGISTRY": CACHE_NPM}
    assert images_mod.deps_build_args(tmp_path, env) == ["--build-arg", f"NPM_REGISTRY={CACHE_NPM}"]
    assert images_mod.deps_build_args(tmp_path, {}) == []


def stages(text: str) -> list[dict]:
    """``text``'s build stages, in order: each its name (or None), the image or stage it is FROM, and its
    instructions after the FROM. An ARG before the first FROM is global: it reaches only FROM lines, no stage."""
    out: list[dict] = []
    for st in (st.strip() for st in images_mod._instructions(text)):
        words = st.split()
        if words[0].upper() == "FROM":
            name = words[3] if len(words) >= 4 and words[2].upper() == "AS" else None
            out.append({"name": name, "from": words[1], "steps": []})
        elif not out:
            assert words[0].upper() == "ARG", st
        else:
            out[-1]["steps"].append(st)
    return out


def lineage(all_stages: list[dict]) -> list[dict]:
    """The final stage and every stage it is built FROM: what the image's config history records (each
    RUN of these, with the ARGs in scope at that point). A stage only copied from is not in it."""
    by_name = {st["name"]: st for st in all_stages if st["name"]}
    chain = [all_stages[-1]]
    while chain[-1]["from"] in by_name:
        chain.append(by_name[chain[-1]["from"]])
    return chain


def declared(stage: dict) -> set[str]:
    return {st.split()[1].split("=", 1)[0] for st in stage["steps"] if st.split()[0].upper() == "ARG"}


DOCKERFILES = {
    "container/Dockerfile": (REPO / "container/Dockerfile").read_text(),
    "ci/browser/Dockerfile": (REPO / "ci/browser/Dockerfile").read_text(),
    # the job base ImageSet publishes: container/Dockerfile's head plus the pinned installs
    "job-base": images_mod.job_base_recipe((REPO / "container/Dockerfile").read_text(), ["fastapi>=0.110"]),
    # what the docker tier builds on the job base: the tail, the base standing in for the head's last stage
    "job-tail": images_mod.job_tail_recipe((REPO / "container/Dockerfile").read_text(),
                                           "registry.example.invalid/l2/job-base:t"),
}


@pytest.mark.parametrize("path", ["container/Dockerfile", "ci/browser/Dockerfile"])
def test_the_two_dockerfiles_take_the_registry_as_an_arg_defaulting_to_the_public_one(path):
    all_stages = stages(DOCKERFILES[path])
    npm = [st for st in all_stages if "ARG NPM_REGISTRY=https://registry.npmjs.org" in st["steps"]]
    assert len(npm) == 1 and npm[0]["name"], f"{path}: one named stage declares the registry ARG"
    installs = [(stage["name"], st) for stage in all_stages for st in stage["steps"] if "npm install" in st]
    assert installs and all(name == npm[0]["name"] for name, _ in installs), path
    assert all('--registry "${NPM_REGISTRY}"' in st for _, st in installs), path
    assert not any("registry.npmjs.org" in st for stage in all_stages for st in stage["steps"]
                   if st.startswith("RUN")), path
    copies = [st for stage in lineage(all_stages) for st in stage["steps"]
              if st.startswith(f"COPY --from={npm[0]['name']} ")]
    assert copies, f"{path}: the image (its final stage's lineage) copies the packages out of the npm stage"


@pytest.mark.parametrize("path", ["container/Dockerfile", "job-base", "job-tail"])
def test_every_pip_install_of_the_job_image_takes_the_index_as_an_arg_defaulting_to_the_public_one(path):
    """The job image, the job base derived from it and the tail built on that base install their Python
    packages in one stage that alone declares `ARG PIP_INDEX_URL` (default: pip's public index) and passes
    it to pip explicitly; the image copies that stage's prefix in."""
    all_stages = stages(DOCKERFILES[path])
    pip = [st for st in all_stages if f"ARG PIP_INDEX_URL={PUBLIC_PIP}" in st["steps"]]
    assert len(pip) == 1 and pip[0]["name"], f"{path}: one named stage declares the pip index ARG"
    assert not any("PIP_INDEX_URL" in declared(st) for st in all_stages if st is not pip[0]), path
    installs = [(stage["name"], st) for stage in all_stages for st in stage["steps"] if "pip install" in st]
    assert installs and all(name == pip[0]["name"] for name, _ in installs), (path, installs)
    assert all('--index-url "${PIP_INDEX_URL}"' in st and "--prefix /opt/pip-prefix" in st for _, st in installs)
    assert f"COPY --from={pip[0]['name']} /opt/pip-prefix/ /usr/local/" in all_stages[-1]["steps"], path


def test_the_browser_image_installs_nothing_from_pips_index():
    assert "pip install" not in DOCKERFILES["ci/browser/Dockerfile"]
    assert "PIP_INDEX_URL" not in DOCKERFILES["ci/browser/Dockerfile"]


@pytest.mark.parametrize("path", list(DOCKERFILES))
def test_no_cache_value_reaches_the_image_config_history_env_or_labels(path):
    """A build argument is recorded, with its value, in the history of every RUN of the stage that
    declares it, and an image's history is its final stage's lineage. So neither index argument is
    declared anywhere in that lineage, and no ENV or LABEL names one."""
    chain = lineage(stages(DOCKERFILES[path]))
    for stage in chain:
        assert not declared(stage) & {"NPM_REGISTRY", "PIP_INDEX_URL"}, (path, stage["name"])
        for st in stage["steps"]:
            if st.split(None, 1)[0].upper() in ("ENV", "LABEL"):
                assert "PIP_INDEX_URL" not in st and "NPM_REGISTRY" not in st and "index" not in st.lower(), st
                assert "CI_DEPS" not in st and "${" not in st, st
    if path != "job-tail":  # the tail installs no npm package: the base it is built on did
        assert any("NPM_REGISTRY" in declared(st) for st in stages(DOCKERFILES[path])), path
    if path != "ci/browser/Dockerfile":
        assert any("PIP_INDEX_URL" in declared(st) for st in stages(DOCKERFILES[path])), path


def test_the_job_recipe_splits_at_the_checkout_not_at_a_copy_out_of_a_stage():
    """The checkout is first copied in the pip-packages stage, built FROM the head's last stage: the tail
    is that stage onward, and it builds on the job base with the base standing in for that stage."""
    head, tail = images_mod.split_job_recipe(DOCKERFILES["container/Dockerfile"])
    assert tail.startswith("FROM runtime AS pip-packages\n")
    assert stages(head)[-1]["name"] == "runtime"
    assert DOCKERFILES["job-tail"] == f"FROM registry.example.invalid/l2/job-base:t AS runtime\n{tail}"
    assert "COPY --from=npm-packages" in head
    single = "FROM python:3.12-slim\nRUN true\nCOPY . /opt/ralphd\nRUN pip install /opt/ralphd\n"
    assert images_mod.split_job_recipe(single) == ("FROM python:3.12-slim\nRUN true\n",
                                                  "COPY . /opt/ralphd\nRUN pip install /opt/ralphd\n")
    assert images_mod.job_tail_recipe(single, "b:t") == "FROM b:t\nCOPY . /opt/ralphd\nRUN pip install /opt/ralphd\n"
    with pytest.raises(ValueError, match="not the last stage"):
        images_mod.split_job_recipe("FROM a AS one\nRUN true\nFROM a AS two\nRUN true\n"
                                    "FROM one AS p\nCOPY . /x\n")
    assert not any(images_mod._copies_context(st) for st in images_mod._instructions(head))
    assert images_mod._copies_context("COPY . /opt/x\n") and images_mod._copies_context("ADD a b\n")
    assert not images_mod._copies_context("COPY --from=npm-packages /a /b\n")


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


# --- the images job's base recipes (base-controller, base-worker, base-cli and the six variant bases) ------------
# Each is built by the images job (ci/images.Jenkinsfile -> ci/jenkins-images.sh -> ImageSet.ensure_half, the
# published path) and, with no registry, by ImageSet.ensure_role on the node itself (the local path).

BASE_ROLES = sorted(r for r in images_mod.ROLES if r.startswith("base-"))
BASE_RECIPES = {r: (images_mod.IMAGES / f"{r[5:]}.base.Dockerfile").read_text() for r in BASE_ROLES}
# one pip invocation that reaches an index: `pip install`, `pip download`, `<venv>/bin/pip install`, `python -m pip ...`
PIP_CALL = re.compile(r"(?:\bpip3?|-m\s+pip)\s+(?:install|download)\b")


def test_the_images_job_base_recipes_are_the_nine_bases():
    assert {"base-controller", "base-worker", "base-cli", "base-worker-pipuser"} <= set(BASE_ROLES)
    assert len(BASE_ROLES) == 9, BASE_ROLES
    assert all(images_mod.is_heavy(r) for r in BASE_ROLES)


@pytest.mark.parametrize("role", BASE_ROLES)
def test_every_network_pip_install_and_download_of_a_base_recipe_takes_the_index_as_an_arg_defaulting_to_the_public_one(
        role):
    """Every pip install and download of a base recipe is in the one named stage that declares `ARG PIP_INDEX_URL`
    (default: pip's public index) and passes it to that pip call explicitly; the image copies that stage's result."""
    all_stages = stages(BASE_RECIPES[role])
    pip = [st for st in all_stages if f"ARG PIP_INDEX_URL={PUBLIC_PIP}" in st["steps"]]
    assert len(pip) == 1 and pip[0]["name"], f"{role}: one named stage declares the pip index ARG"
    assert not any("PIP_INDEX_URL" in declared(st) for st in all_stages if st is not pip[0]), role
    calls = [(stage["name"], call) for stage in all_stages for st in stage["steps"] if st.startswith("RUN")
             for call in re.split(r"&&|;", st) if PIP_CALL.search(call)]
    assert calls, role
    for name, call in calls:
        assert name == pip[0]["name"], (role, call)
        assert '--index-url "${PIP_INDEX_URL}"' in call, (role, call)
    assert not any("pypi.org" in st for stage in all_stages for st in stage["steps"] if st.startswith("RUN")), role
    copies = [st for stage in lineage(all_stages) for st in stage["steps"]
              if st.startswith(f"COPY --from={pip[0]['name']} ")]
    assert copies, f"{role}: the image (its final stage's lineage) copies what the pip stage installed"


@pytest.mark.parametrize("role", BASE_ROLES)
def test_no_index_reaches_a_published_base_images_config_or_history(role):
    """The image's history is its final stage's lineage, and a build argument is recorded with its value in each
    RUN of a stage that declares it: no stage of that lineage declares or reads an index, and no ENV or LABEL
    names one."""
    for stage in lineage(stages(BASE_RECIPES[role])):
        assert not declared(stage) & {"NPM_REGISTRY", "PIP_INDEX_URL"}, (role, stage["name"])
        for st in stage["steps"]:
            assert "PIP_INDEX_URL" not in st and "NPM_REGISTRY" not in st and "CI_DEPS" not in st, (role, st)
            if st.split(None, 1)[0].upper() in ("ENV", "LABEL"):
                assert "index" not in st.lower(), (role, st)


def _base_builds(tmp_path: Path, monkeypatch, env: dict[str, str], tag: str) -> dict[str, dict]:
    """Every base role built the two ways ImageSet builds one, on a fake daemon, with ``env`` as CI's choice: the
    images job's published half (``ensure_half``: buildx build --push) and the no-registry build on the node itself
    (``ensure_role``: docker build). Returns, per role, both argument lists (the context directory dropped) and the
    tag the plan gave the role."""
    monkeypatch.setenv(images_mod.NO_CACHE_ENV, "1")  # one buildx call per half, no registry layer cache
    for var in images_mod.DEPS_BUILD_ARGS:
        monkeypatch.delenv(var, raising=False)
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    whl = tmp_path / f"{tag}.whl"
    whl.write_bytes(b"wheel-bytes")
    published = FakeDaemon()
    reg = Placement.from_doc({"endpoints": {"a": ""}, "roles": dict.fromkeys(
        ("controller", "cli", "git", "worker-1", "worker-2"), "a"), "registry": "registry.example.invalid:5000"})
    s = ImageSet.plan(reg, wheel=whl, work_dir=tmp_path / f"{tag}-pub", docker=published.factory,
                      roles=BASE_ROLES, platforms=frozenset({"linux/amd64", "linux/arm64"}))
    local = FakeDaemon()
    s_local = ImageSet.plan(Placement.local(), wheel=whl, work_dir=tmp_path / f"{tag}-local", docker=local.factory,
                            roles=BASE_ROLES)
    out = {}
    for role in BASE_ROLES:
        s.ensure_half(published.factory("", "local"), role, "linux/amd64")
        s_local.ensure_role(local.factory("", "local"), role)
        out[role] = {"tag": s.tag(role), "local_tag": s_local.tag(role)}
    pushes, builds = published.commands("buildx", "build"), local.commands("build")
    assert len(pushes) == len(builds) == len(BASE_ROLES)
    for role, (_, push), (_, build) in zip(BASE_ROLES, pushes, builds):
        assert f"BASE={s.planned[role].base}" in push and f"BASE={s_local.planned[role].base}" in build, role
        out[role] |= {"push": push[:-1], "build": build[:-1]}
    return out


def test_the_images_job_builds_every_base_from_the_chosen_index_and_the_public_default_on_fallback(
        tmp_path, monkeypatch):
    """The real launch paths of the base builds take Prepare's decision: with a cache chosen, each base build and
    push carries `--build-arg PIP_INDEX_URL=<cache>` (and a push turns provenance off, which would record it); on
    the fallback (empty, as Prepare prints it, or unset) no index argument is given, so the recipe's public
    default stays in effect, and the push is the push it always was. The tags are the same either way."""
    chosen = _base_builds(tmp_path, monkeypatch, {"CI_DEPS_PIP_INDEX_URL": CACHE_PIP,
                                                  "CI_DEPS_NPM_REGISTRY": CACHE_NPM}, "cache")
    fallback = _base_builds(tmp_path, monkeypatch, {"CI_DEPS_PIP_INDEX_URL": "", "CI_DEPS_NPM_REGISTRY": ""}, "fb")
    unset = _base_builds(tmp_path, monkeypatch, {}, "unset")
    for role in BASE_ROLES:
        for path in ("push", "build"):
            args = chosen[role][path]
            assert args[args.index(f"PIP_INDEX_URL={CACHE_PIP}") - 1] == "--build-arg", (role, path)
            assert not any("NPM_REGISTRY" in a for a in args), (role, path, "a base installs nothing from npm")
            assert not any("PIP_INDEX_URL" in a or "NPM_REGISTRY" in a for a in fallback[role][path]), (role, path)
            assert fallback[role][path] == unset[role][path], (role, path)
        assert "--provenance=false" in chosen[role]["push"], role
        assert "--provenance=false" not in fallback[role]["push"], role
        assert chosen[role]["tag"] == fallback[role]["tag"] == unset[role]["tag"], role
        assert chosen[role]["local_tag"] == fallback[role]["local_tag"], role
        assert CACHE_PIP not in chosen[role]["tag"]
