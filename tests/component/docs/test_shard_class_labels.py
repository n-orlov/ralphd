"""A shard's label comes from its class (ci/shard-plan.json, ci/extended-plan.json: `light`, `docker`,
`heavy`; `mutation` for ci/mutation.Jenkinsfile's shards) through four site settings, each a build
parameter and the site's RALPHD_CI_* variable: RALPHD_CI_LIGHT_LABEL, RALPHD_CI_DOCKER_LABEL,
RALPHD_CI_HEAVY_LABEL and RALPHD_CI_MUTATION_LABEL. An empty setting keeps the label a shard had before the
classes existed, and a mutation shard with no setting of its own takes the heavy class's label.

The Jenkinsfile's label methods are evaluated from their own text by a small interpreter of the Groovy the
label methods are written in (a call, `params.X`, `env.X`, `?:`, a ternary, `+`, `&&`, `||`, `==`, `!`, `def`,
`if`, `return`), so the test reads the methods the build runs and never a copy of them. Nothing here starts
Jenkins, a node or a process."""

from __future__ import annotations

import importlib.util
import itertools
import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping

import pytest


REPO = Path(__file__).resolve().parents[3]
JENKINSFILE = REPO / "Jenkinsfile"
MUTATION_JENKINSFILE = REPO / "ci" / "mutation.Jenkinsfile"

CLASS_SETTINGS = ("LIGHT_LABEL", "DOCKER_LABEL", "HEAVY_LABEL", "MUTATION_LABEL")
DEFAULT_LABEL = "ralphd-dedicated"


# --- the Groovy the label methods are written in ----------------------------------------------

_TOKEN = re.compile(r"""\s*(?:(?P<str>'(?:[^'\\]|\\.)*')|(?P<id>[A-Za-z_]\w*)|(?P<op>\?:|&&|\|\||==|!=|[?:!+().,\[\]{}=]))""")


def _tokens(text: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    at = 0
    text = text.rstrip()
    while at < len(text):
        m = _TOKEN.match(text, at)
        assert m, f"cannot read Groovy at {text[at:at + 40]!r}"
        kind = m.lastgroup
        value = m.group(kind)
        out.append((kind, value[1:-1] if kind == "str" else value))
        at = m.end()
    return out


def _methods(path: Path) -> dict[str, tuple[list[str], str]]:
    """name -> (parameter names, body text) of the file's top-level `def name(...) {` methods."""
    code = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                     if not line.strip().startswith("//"))
    found = {}
    for m in re.finditer(r"^def (\w+)\(([^)]*)\) \{\n(.*?)^\}$", code, re.S | re.M):
        params = [p.split()[-1] for p in m.group(2).split(",") if p.strip()]
        found[m.group(1)] = (params, m.group(3))
    return found


class _Return(Exception):
    def __init__(self, value: Any) -> None:
        self.value = value


class Groovy:
    """Evaluates one Jenkinsfile's methods against fixed `params` and `env` maps."""

    def __init__(self, path: Path, params: Mapping[str, str], env: Mapping[str, str]) -> None:
        self.methods = _methods(path)
        fields = re.findall(r"^@Field def (\w+) = '([^']*)'$", path.read_text(encoding="utf-8"), re.M)
        self.fields = {**dict(fields), "params": dict(params), "env": dict(env)}
        self.scope: dict[str, Any] = dict(self.fields)

    def call(self, name: str, args: list[Any]) -> Any:
        assert name in self.methods, f"the Jenkinsfile has no method {name}"
        names, body = self.methods[name]
        assert len(names) == len(args), f"{name} takes {len(names)} arguments"
        saved = self.scope
        self.scope = {**self.fields, **dict(zip(names, args))}
        try:
            self._run(_tokens(body))
        except _Return as done:
            return done.value
        finally:
            self.scope = saved
        return None

    # statements: `def x = e`, `return e`, `if (e) { ... }`
    def _run(self, toks: list[tuple[str, str]]) -> None:
        self.toks, self.at = toks, 0
        self._block(until_brace=False)

    def _block(self, until_brace: bool, live: bool = True) -> None:
        while self.at < len(self.toks):
            kind, value = self.toks[self.at]
            if until_brace and value == "}":
                return
            if value == "def":
                name = self.toks[self.at + 1][1]
                assert self.toks[self.at + 2][1] == "=", "a def without its value"
                self.at += 3
                result = self._expr()
                if live:
                    self.scope[name] = result
            elif value == "return":
                self.at += 1
                result = self._expr()
                if live:
                    raise _Return(result)
            elif value == "if":
                self.at += 1
                self._eat("(")
                cond = self._expr()
                self._eat(")")
                self._eat("{")
                self._block(until_brace=True, live=live and self._truthy(cond))
                self._eat("}")
            else:
                raise AssertionError(f"a statement the label methods do not use: {value}")

    def _eat(self, value: str) -> None:
        assert self.toks[self.at][1] == value, f"expected {value!r}, found {self.toks[self.at]!r}"
        self.at += 1

    def _peek(self) -> str:
        return self.toks[self.at][1] if self.at < len(self.toks) else ""

    @staticmethod
    def _truthy(value: Any) -> bool:
        return bool(value)

    # expressions, lowest binding first
    def _expr(self) -> Any:
        left = self._elvis()
        if self._peek() == "?":
            self.at += 1
            then = self._expr()
            self._eat(":")
            other = self._expr()
            return then if self._truthy(left) else other
        return left

    def _elvis(self) -> Any:
        left = self._or()
        if self._peek() == "?:":
            self.at += 1
            right = self._elvis()
            return left if self._truthy(left) else right
        return left

    def _or(self) -> Any:
        left = self._and()
        while self._peek() == "||":
            self.at += 1
            right = self._and()
            left = self._truthy(left) or self._truthy(right)
        return left

    def _and(self) -> Any:
        left = self._eq()
        while self._peek() == "&&":
            self.at += 1
            right = self._eq()
            left = self._truthy(left) and self._truthy(right)
        return left

    def _eq(self) -> Any:
        left = self._add()
        while self._peek() in ("==", "!="):
            op = self.toks[self.at][1]
            self.at += 1
            right = self._add()
            left = (left == right) if op == "==" else (left != right)
        return left

    def _add(self) -> Any:
        left = self._unary()
        while self._peek() == "+":
            self.at += 1
            right = self._unary()
            left = str(left) + str(right)
        return left

    def _unary(self) -> Any:
        if self._peek() == "!":
            self.at += 1
            return not self._truthy(self._unary())
        return self._postfix()

    def _postfix(self) -> Any:
        value = self._primary()
        while self._peek() == ".":
            self.at += 1
            name = self.toks[self.at][1]
            self.at += 1
            if self._peek() == "(":
                self.at += 1
                self._eat(")")
                assert name == "trim", f"a method the label methods do not use: {name}"
                value = value.strip()
            else:
                value = value.get(name) if isinstance(value, dict) else None
        return value

    def _primary(self) -> Any:
        kind, value = self.toks[self.at]
        self.at += 1
        if kind == "str":
            return value
        if value == "(":
            inner = self._expr()
            self._eat(")")
            return inner
        assert kind == "id", f"unexpected {value!r}"
        if self._peek() == "(":
            self.at += 1
            args = []
            while self._peek() != ")":
                args.append(self._expr())
                if self._peek() == ",":
                    self.at += 1
            self._eat(")")
            saved = (self.toks, self.at)
            result = self.call(value, args)
            self.toks, self.at = saved
            return result
        return self.scope.get(value)


def _gate(params: Mapping[str, str] | None = None, env: Mapping[str, str] | None = None) -> Groovy:
    return Groovy(JENKINSFILE, params or {}, env or {})


# --- the launch sha's labels -------------------------------------------------------------------

def launch_shard_label(shard: Mapping[str, Any], params: Mapping[str, str], env: Mapping[str, str]) -> str:
    """What the launch sha (e6734e8e8) resolves for a shard: the extended label for an extended shard whose
    placement is not `gate`; else the docker label for a docker shard and the agent label for the rest, the gate
    workers added to a unit or component shard only."""
    def setting(param: str, site: str) -> str:
        return (params.get(param) or env.get(site) or "").strip()

    agent = setting("AGENT_LABEL", "RALPHD_CI_AGENT_LABEL") or DEFAULT_LABEL
    docker = setting("DOCKER_AGENT_LABEL", "RALPHD_CI_DOCKER_AGENT_LABEL") or agent
    extended = setting("EXTENDED_AGENT_LABEL", "RALPHD_CI_EXTENDED_AGENT_LABEL") or docker
    workers = setting("GATE_WORKER_LABEL", "RALPHD_CI_GATE_WORKER_LABEL")
    if shard.get("ext") and shard.get("placement") != "gate":
        return extended
    own = docker if shard.get("docker") else agent
    if shard.get("ext") or shard.get("docker"):
        return own
    return f"({own}) || ({workers})" if workers else own


# --- the plans' shards, as the Jenkinsfile reads them -----------------------------------------

def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)
    spec.loader.exec_module(module)
    return module


def _plan_shards() -> list[dict[str, Any]]:
    """The checked-in plans' shards in the Jenkinsfile's own field order (ci/jenkins-plan.sh)."""
    shards = []
    gate = _load("shard_plan")
    plan = json.loads((REPO / "ci" / "shard-plan.json").read_text(encoding="utf-8"))
    for line in gate.emit_lines(plan):
        f = line.split("\t")
        shards.append({"id": f[0], "docker": f[3] == "true", "shardClass": f[5]})
    extended = _load("extended_plan")
    plan = json.loads((REPO / "ci" / "extended-plan.json").read_text(encoding="utf-8"))
    for line in extended.emit_lines(plan):
        f = line.split("\t")
        shards.append({"id": f[0], "docker": f[3] == "true", "placement": f[12], "shardClass": f[14], "ext": True})
    return shards


SHARDS = _plan_shards()


def _synthetic_shards() -> list[dict[str, Any]]:
    shards = []
    for cls, docker, ext, placement in itertools.product(("light", "docker", "heavy"), (False, True), (False, True),
                                                         ("gate", "extended")):
        shards.append({"id": f"{cls}-{docker}-{ext}-{placement}", "docker": docker, "ext": ext,
                       "placement": placement if ext else "", "shardClass": cls})
    return shards


ENVIRONMENTS = [
    pytest.param({}, {}, id="nothing-set"),
    pytest.param({"AGENT_LABEL": "a"}, {}, id="agent"),
    pytest.param({"AGENT_LABEL": "a", "DOCKER_AGENT_LABEL": "d"}, {}, id="agent-docker"),
    pytest.param({"AGENT_LABEL": "a", "DOCKER_AGENT_LABEL": "d", "EXTENDED_AGENT_LABEL": "x"}, {}, id="all-three"),
    pytest.param({"GATE_WORKER_LABEL": "w"}, {}, id="gate-workers"),
    pytest.param({}, {"RALPHD_CI_AGENT_LABEL": "site-a", "RALPHD_CI_DOCKER_AGENT_LABEL": "site-d",
                     "RALPHD_CI_EXTENDED_AGENT_LABEL": "site-x", "RALPHD_CI_GATE_WORKER_LABEL": "site-w"},
                 id="site-settings"),
    pytest.param({"AGENT_LABEL": " a "}, {"RALPHD_CI_AGENT_LABEL": "site-a"}, id="parameter-beats-site"),
]


# --- an empty class setting keeps the launch sha's label ------------------------------------------

@pytest.mark.parametrize("params, env", ENVIRONMENTS)
@pytest.mark.parametrize("empty", ["unset", "blank"])
def test_with_every_class_setting_empty_each_shard_resolves_the_label_the_launch_sha_resolves(params, env, empty):
    blank = {name: "  " for name in CLASS_SETTINGS} if empty == "blank" else {}
    site_blank = {f"RALPHD_CI_{name}": "" for name in CLASS_SETTINGS} if empty == "blank" else {}
    gate = _gate({**params, **blank}, {**env, **site_blank})
    wrong = {}
    for shard in SHARDS + _synthetic_shards():
        got = gate.call("shardLabel", [shard])
        want = launch_shard_label(shard, params, env)
        if got != want:
            wrong[shard["id"]] = (got, want)
    assert wrong == {}


def test_the_checked_in_plans_give_the_label_test_every_class():
    classes = {shard["shardClass"] for shard in SHARDS}
    assert {"light", "docker"} <= classes
    assert any(shard.get("ext") for shard in SHARDS)


# --- a set class setting is that class's label ----------------------------------------------------

@pytest.mark.parametrize("cls, setting", [("light", "LIGHT_LABEL"), ("docker", "DOCKER_LABEL"), ("heavy", "HEAVY_LABEL")])
def test_a_class_setting_is_the_label_of_the_shards_of_that_class_only(cls, setting):
    gate = _gate({setting: "pool-" + cls})
    for shard in SHARDS + _synthetic_shards():
        got = gate.call("shardLabel", [shard])
        if shard["shardClass"] == cls:
            assert got == "pool-" + cls, shard["id"]
        else:
            assert got == launch_shard_label(shard, {}, {}), shard["id"]


def test_a_class_setting_comes_from_the_build_parameter_else_the_sites_variable():
    shard = {"id": "e2e-gate-01", "docker": True, "shardClass": "docker"}
    assert _gate({}, {"RALPHD_CI_DOCKER_LABEL": "site-pool"}).call("shardLabel", [shard]) == "site-pool"
    both = _gate({"DOCKER_LABEL": " param-pool "}, {"RALPHD_CI_DOCKER_LABEL": "site-pool"})
    assert both.call("shardLabel", [shard]) == "param-pool"


def test_the_gate_workers_still_join_a_light_class_shard_that_needs_no_docker_host():
    shard = {"id": "unit-01", "docker": False, "shardClass": "light"}
    gate = _gate({"LIGHT_LABEL": "light-pool", "GATE_WORKER_LABEL": "w"})
    assert gate.call("shardLabel", [shard]) == "(light-pool) || (w)"


# --- a mutation shard ------------------------------------------------------------------------------

@pytest.mark.parametrize("params, env, want", [
    pytest.param({}, {}, DEFAULT_LABEL, id="nothing-set-is-the-extended-agents-label"),
    pytest.param({"HEAVY_LABEL": "h"}, {}, "h", id="heavy-set"),
    pytest.param({}, {"RALPHD_CI_HEAVY_LABEL": "site-h"}, "site-h", id="site-heavy-set"),
    pytest.param({"EXTENDED_AGENT_LABEL": "x"}, {}, "x", id="extended-label-only"),
    pytest.param({"HEAVY_LABEL": "h", "EXTENDED_AGENT_LABEL": "x"}, {}, "h", id="heavy-beats-extended"),
])
def test_with_the_mutation_setting_empty_a_mutation_shard_resolves_to_the_heavy_classs_label(params, env, want):
    gate = _gate(params, env)
    assert gate.call("classLabel", ["mutation"]) == want
    heavy = {"id": "heavy-01", "docker": False, "ext": True, "placement": "extended", "shardClass": "heavy"}
    heavy_set = "HEAVY_LABEL" in params or "RALPHD_CI_HEAVY_LABEL" in env
    assert gate.call("shardLabel", [heavy]) == (want if heavy_set else launch_shard_label(heavy, params, env))


@pytest.mark.parametrize("params, env", [
    pytest.param({"MUTATION_LABEL": "m"}, {}, id="parameter"),
    pytest.param({"MUTATION_LABEL": "m", "HEAVY_LABEL": "h"}, {}, id="beats-heavy-parameter"),
    pytest.param({}, {"RALPHD_CI_MUTATION_LABEL": "m", "RALPHD_CI_HEAVY_LABEL": "h"}, id="site-variable"),
])
def test_with_the_mutation_setting_set_to_m_a_mutation_shard_resolves_to_m(params, env):
    assert _gate(params, env).call("classLabel", ["mutation"]) == "m"


def test_the_mutation_setting_names_no_other_class():
    gate = _gate({"MUTATION_LABEL": "m"})
    for shard in SHARDS + _synthetic_shards():
        assert gate.call("shardLabel", [shard]) == launch_shard_label(shard, {}, {}), shard["id"]


def test_the_mutation_pipeline_resolves_the_same_labels_as_the_gate():
    """ci/mutation.Jenkinsfile (its own file, no shared library) answers a mutation shard the same label."""
    for params, env in [({}, {}), ({"HEAVY_LABEL": "h"}, {}), ({"MUTATION_LABEL": "m", "HEAVY_LABEL": "h"}, {}),
                        ({}, {"RALPHD_CI_EXTENDED_AGENT_LABEL": "x"}), ({}, {"RALPHD_CI_MUTATION_LABEL": "m"})]:
        own = Groovy(MUTATION_JENKINSFILE, params, env).call("mutationLabel", [])
        assert own == _gate(params, env).call("classLabel", ["mutation"]), (params, env)


# --- the declarations ------------------------------------------------------------------------------

@pytest.mark.parametrize("name", CLASS_SETTINGS)
def test_each_class_setting_is_an_empty_string_parameter_read_before_the_sites_variable(name):
    code = JENKINSFILE.read_text(encoding="utf-8")
    assert re.search(rf"string\(name: '{name}', defaultValue: ''", code), f"{name} is not an empty string parameter"
    assert f"(params.{name} ?: env.RALPHD_CI_{name} ?: '').trim()" in code


def test_an_unknown_class_has_no_setting_and_keeps_the_label_it_had():
    gate = _gate({"LIGHT_LABEL": "l", "DOCKER_LABEL": "d", "HEAVY_LABEL": "h", "MUTATION_LABEL": "m"})
    shard = {"id": "x", "docker": False, "shardClass": "mystery"}
    assert gate.call("classLabel", ["mystery"]) == ""
    assert gate.call("shardLabel", [shard]) == launch_shard_label(shard, {}, {})


def test_prepare_prepares_a_wheelhouse_for_every_class_setting_that_is_set():
    method = _methods(JENKINSFILE)["stageLabels"][1]
    assert "classLabel(classes[i])" in method
    assert "['light', 'docker', 'heavy']" in method


def test_docs_ci_describes_each_class_setting_in_placement():
    text = (REPO / "docs" / "ci.md").read_text(encoding="utf-8")
    placement = text[text.index("### Placement"):]
    placement = placement[:placement.index("\n### ", 10)] if "\n### " in placement[10:] else placement
    for name in CLASS_SETTINGS:
        assert f"`{name}`" in placement and f"`RALPHD_CI_{name}`" in placement, name
    # The DOCKER_LABEL row's fallback follows the plan placement, as the Jenkinsfile resolves it: an extended
    # docker shard placed on `gate` keeps DOCKER_AGENT_LABEL, one placed on `extended` EXTENDED_AGENT_LABEL.
    row = next(line for line in placement.splitlines() if line.startswith("| `DOCKER_LABEL`"))
    before_gate, after_gate = row.split("on `gate`", 1)
    assert "`DOCKER_AGENT_LABEL`" in before_gate and "`EXTENDED_AGENT_LABEL`" not in before_gate
    assert "`EXTENDED_AGENT_LABEL`" in after_gate.split("placed on `extended`", 1)[0]
    gate = _gate({"DOCKER_AGENT_LABEL": "docker", "EXTENDED_AGENT_LABEL": "extended"})
    ext_docker = [shard for shard in SHARDS if shard.get("ext") and shard["shardClass"] == "docker"]
    by_placement = {shard["placement"] for shard in ext_docker}
    assert {"gate", "extended"} <= by_placement
    for shard in ext_docker:
        want = "docker" if shard["placement"] == "gate" else "extended"
        assert gate.call("shardLabel", [shard]) == want, shard["id"]
