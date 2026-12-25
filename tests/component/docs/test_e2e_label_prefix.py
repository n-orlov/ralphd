"""PRD A.7: the e2e modules that run `ralphctl` on the host's daemon do it under a label prefix of
their own (`tests/e2e/nested_prefix.py`), and give it neither the default run nor role label.

The modules are read, not run: they need a docker daemon. A module runs `ralphctl` through the shared
`Ctl` (its environment), through an environment of its own that names the registry, or through a
launcher container's `-e` options. Each of the three has to name the nested prefix. The default run
and role labels stay only on a container labelled for the outer run to reap: the outer run's id with
`ralphd.run`, and the role `sibling` beside it.
"""

from __future__ import annotations

import ast
from itertools import pairwise
from pathlib import Path

import pytest

from tests.e2e import nested_prefix

E2E = Path(__file__).resolve().parents[2] / "e2e"

LISTED = (
    "test_docker_sibling_e2e.py",
    "test_control_plane_auth_docker.py",
    "test_tasks_record_docker.py",
    "test_run_secrets_key_store_docker.py",
    "test_commit_scan_hooks_docker.py",
    "test_engine_uid_docker.py",
    "test_engine_uid_config_owner_mismatch_docker.py",
    "test_steer_docker.py",
    "test_root_owned_record_operability_docker.py",
    "test_hub_delete_docker.py",
    "test_llm_test_pi_docker.py",
)

PREFIX_VAR = "RALPHD_LABEL_PREFIX"
# the calls that may name `RALPHCTL` in their command: each is checked for its `env=`
RUNNERS = {"subprocess.run", "subprocess.Popen", "subprocess.call", "subprocess.check_call",
           "subprocess.check_output"}
OUTER_RUN_IDS = {"RALPHD_RUN_ID", "os.environ.get('RALPHD_RUN_ID', 'local-dev')"}


def _docstrings(tree: ast.AST) -> set[int]:
    return {id(node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}


def _is_outer_run_label(node: ast.AST) -> bool:
    """`f"ralphd.run={<the outer run's id>}"`."""
    if not isinstance(node, ast.JoinedStr) or len(node.values) != 2:
        return False
    head, value = node.values
    return (isinstance(head, ast.Constant) and head.value == "ralphd.run="
            and isinstance(value, ast.FormattedValue)
            and ast.unparse(value.value) in OUTER_RUN_IDS)


def _names_prefix(env: ast.Dict) -> bool:
    return any(isinstance(key, ast.Constant) and key.value == PREFIX_VAR
               and ast.unparse(value) == "NESTED_PREFIX"
               for key, value in zip(env.keys, env.values))


def _has_key(env: ast.Dict, name: str) -> bool:
    return any(isinstance(key, ast.Constant) and key.value == name for key in env.keys)


def _text_head(node: ast.AST) -> str:
    if isinstance(node, ast.JoinedStr) and node.values:
        node = node.values[0]
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _runs_ralphctl_directly(call: ast.Call) -> bool:
    name = ast.unparse(call.func)
    if name in ("call_ralphctl_in_process", "ui"):
        return True
    if name in RUNNERS and call.args:
        return any(isinstance(n, ast.Name) and n.id == "RALPHCTL"
                   or isinstance(n, ast.Constant) and n.value == "ralphctl"
                   for n in ast.walk(call.args[0]))
    return False


def violations(source: str) -> list[str]:
    tree = ast.parse(source)
    found: list[str] = []
    docstrings = _docstrings(tree)

    def report(node: ast.AST, why: str) -> None:
        found.append(f"line {node.lineno}: {why}")

    # names bound to an environment that names the prefix
    good_envs = {"NESTED_ENV"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict) \
                and _names_prefix(node.value):
            good_envs.update(t.id for t in node.targets if isinstance(t, ast.Name))

    def env_is_good(env: ast.expr) -> bool:
        if isinstance(env, ast.Name):
            return env.id in good_envs
        if isinstance(env, ast.Dict) and _names_prefix(env):
            return True
        # derived from the shared `Ctl`'s environment, which this check reads too
        return any(isinstance(n, ast.Attribute) and n.attr == "env" for n in ast.walk(env))

    # `RALPHCTL` and "ralphctl" stand only where the check sees the environment that goes with them
    seen_where_checked: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _runs_ralphctl_directly(node) and node.args:
            seen_where_checked.update(id(n) for n in ast.walk(node.args[0]))
        elif isinstance(node, ast.List):
            seen_where_checked.update(
                id(value) for option, value in pairwise(node.elts)
                if _text_head(option) == "--entrypoint")

    labelled_for_the_outer_run: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            outer = [e for e in node.elts if _is_outer_run_label(e)]
            if outer:
                labelled_for_the_outer_run.update(id(e.values[0]) for e in outer)
                labelled_for_the_outer_run.update(
                    id(e) for e in node.elts
                    if isinstance(e, ast.Constant) and e.value == "ralphd.role=sibling")

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            if (_has_key(node, "RALPHD_REGISTRY") or _has_key(node, PREFIX_VAR)) \
                    and not _names_prefix(node):
                report(node, "an environment for ralphctl without the nested prefix")
        elif isinstance(node, ast.List):
            heads = [_text_head(e) for e in node.elts]
            launcher = any(a == "--entrypoint" and b == "ralphctl"
                           for a, b in pairwise(heads))
            if launcher or any(h.startswith("RALPHD_REGISTRY=") for h in heads):
                wanted = f"f'{PREFIX_VAR}={{NESTED_PREFIX}}'"
                if wanted not in (ast.unparse(e) for e in node.elts):
                    report(node, "a launcher of ralphctl without the nested prefix")
        elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
            if ast.unparse(node.slice) in ("'RALPHD_REGISTRY'", f"'{PREFIX_VAR}'"):
                report(node, "set the registry and the prefix in one dict literal")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            module = getattr(node, "module", None) or ""
            names = [f"{module}.{a.name}" if module else a.name for a in node.names]
            if any(n == "ralphd.cli" or n.startswith("ralphd.cli.") for n in names):
                report(node, "runs ralphctl where the check cannot see its environment")
        elif isinstance(node, ast.Name) and node.id == "RALPHCTL" \
                and isinstance(node.ctx, ast.Load) and id(node) not in seen_where_checked:
            report(node, "runs ralphctl where the check cannot see its environment")
        elif isinstance(node, ast.Call):
            if ast.unparse(node.func).endswith(".pop") and node.args \
                    and ast.unparse(node.args[0]) == f"'{PREFIX_VAR}'":
                report(node, "drops the nested prefix")
            env = next((k.value for k in node.keywords if k.arg == "env"), None)
            if _runs_ralphctl_directly(node):
                if env is None or not env_is_good(env):
                    report(node, "runs ralphctl without the nested prefix")
            elif env is not None and isinstance(node.func, ast.Attribute) \
                    and ast.unparse(node.func.value).lower().startswith("ctl") \
                    and not env_is_good(env):
                report(node, "runs ralphctl without the nested prefix")
            if any(k.arg == "RALPHD_REGISTRY" for k in node.keywords) \
                    or (ast.unparse(node.func).endswith("setenv") and node.args
                        and ast.unparse(node.args[0]) == "'RALPHD_REGISTRY'"):
                report(node, "set the registry and the prefix in one dict literal")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings:
            text = node.value
            if text == "ralphctl" and id(node) not in seen_where_checked:
                report(node, "runs ralphctl where the check cannot see its environment")
            if (text in ("ralphd.run", "ralphd.role") or "ralphd.run=" in text
                    or "ralphd.role=" in text) and id(node) not in labelled_for_the_outer_run:
                report(node, "the default run or role label, not for the outer run")
        elif isinstance(node, ast.JoinedStr):
            if _text_head(node) == "ralphd-" and len(node.values) > 1:
                report(node, "a job container under the default prefix")
    return found


def test_the_nested_prefix_is_neither_the_default_nor_the_outer_runs():
    from ralphd import siblings

    for outer in (None, "ralphd", "nested", "acme"):
        environ = {} if outer is None else {"RALPHD_RUN_LABEL_PREFIX": outer}
        prefix = nested_prefix.nested_prefix(environ)
        assert siblings.valid_label_prefix(prefix), prefix
        assert prefix not in ("ralphd", outer), (prefix, outer)


def test_the_helpers_name_and_label_under_the_nested_prefix():
    prefix = nested_prefix.NESTED_PREFIX
    assert nested_prefix.nested_name("r1") == f"{prefix}-r1"
    assert nested_prefix.nested_labels("r1", "sibling") == [
        "--label", f"{prefix}.run=r1", "--label", f"{prefix}.role=sibling"]
    assert nested_prefix.NESTED_ENV == {PREFIX_VAR: prefix}


@pytest.mark.parametrize("module", LISTED)
def test_a_listed_module_runs_ralphctl_under_the_nested_prefix(module):
    source = (E2E / module).read_text()
    # a module of the list that runs no ralphctl at all would pass for nothing
    assert any(mark in source for mark in
               ("Ctl", "ctl", "RALPHCTL", "call_ralphctl_in_process")), module
    assert violations(source) == []


# One change to a listed module's source each; the check has to report every one.
BROKEN = [
    ("test_docker_sibling_e2e.py", '"RALPHD_LABEL_PREFIX": NESTED_PREFIX,', ""),
    ("test_docker_sibling_e2e.py", '"RALPHD_LABEL_PREFIX": NESTED_PREFIX,',
     '"RALPHD_LABEL_PREFIX": "ralphd",'),
    ("test_docker_sibling_e2e.py", "env=env or self.env,", ""),
    ("test_docker_sibling_e2e.py", "nested_name(run_id))", 'f"ralphd-{run_id}")'),
    ("test_hub_delete_docker.py", "ui(registry, env=NESTED_ENV)", "ui(registry)"),
    ("test_hub_delete_docker.py", "env=env, capture_output", "capture_output"),
    ("test_hub_delete_docker.py", '*nested_labels(run_id, "sibling")',
     '"--label", f"ralphd.run={run_id}", "--label", "ralphd.role=sibling"'),
    ("test_root_owned_record_operability_docker.py", "env=NESTED_ENV", "env={}"),
    ("test_engine_uid_config_owner_mismatch_docker.py",
     '"-e", f"RALPHD_LABEL_PREFIX={NESTED_PREFIX}",', ""),
    ("test_llm_test_pi_docker.py", 'os.environ["KEEP_PREFIX"] + ".role=sibling"',
     '"ralphd.role=sibling"'),
    ("test_control_plane_auth_docker.py", '"--label", "ralphd.role=sibling", "--entrypoint"',
     '"--label", "ralphd.role=job", "--entrypoint"'),
    ("test_hub_delete_docker.py", "res = subprocess.run(\n            [str(RALPHCTL), ",
     "cmd = [str(RALPHCTL)]\n        res = subprocess.run(\n            cmd + ["),
    ("test_control_plane_auth_docker.py", 'env={**ctl_obj.env, "HOME": str(home)}',
     'env={**ctl_obj.env, "RALPHD_LABEL_PREFIX": "ralphd"}'),
    ("test_docker_sibling_e2e.py", "        self.cleanup: list[str] = []",
     '        self.env.pop("RALPHD_LABEL_PREFIX")\n        self.cleanup: list[str] = []'),
    ("test_steer_docker.py", "from tests.event_wait import scaled",
     "from ralphd.cli import main as cli_main\nfrom tests.event_wait import scaled"),
]


@pytest.mark.parametrize("module,old,new", BROKEN,
                         ids=[f"{m.removesuffix('.py')}-{i}" for i, (m, _, _) in enumerate(BROKEN)])
def test_the_check_reports_a_module_without_the_prefix_or_with_a_default_label(module, old, new):
    source = (E2E / module).read_text()
    assert old in source
    assert violations(source.replace(old, new)) != []
