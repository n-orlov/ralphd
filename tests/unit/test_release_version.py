"""v0.39 G, v0.40 G, v0.41 G, v0.44 G, v0.45 H: the package version is the one this wave ships, in both places a
build reads it (`pyproject.toml` and `ralphd.__version__`), and the version
`docs/api.md` shows for `GET /version` is the same one."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

import ralphd

ROOT = Path(__file__).resolve().parent.parent.parent
RELEASE = "0.45.0"


def test_pyproject_and_the_package_name_the_same_release(capsys):
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert meta["project"]["version"] == RELEASE
    assert ralphd.__version__ == RELEASE
    # Both executables print the release, and `GET /version` serves the same
    # literal (not a second copy of it).
    from ralphd.cli.main import build_parser
    from ralphd.engine.api import API_VERSION
    from ralphd.engine.main import build_arg_parser

    for parser in (build_parser(), build_arg_parser()):
        with pytest.raises(SystemExit) as stop:
            parser.parse_args(["--version"])
        assert stop.value.code == 0
        assert capsys.readouterr().out.strip().endswith(RELEASE)
    api = (ROOT / "src" / "ralphd" / "engine" / "api.py").read_text()
    assert 'return {"ralphd": __version__, "api": API_VERSION}' in api
    assert API_VERSION == 1


def test_the_api_doc_shows_the_released_version():
    text = (ROOT / "docs" / "api.md").read_text()
    shown = re.search(r'`GET /version` → `\{"ralphd": "([^"]+)"', text)
    assert shown and shown.group(1) == RELEASE
    # No shipped file spells another package version.
    for rel in ("pyproject.toml", "src/ralphd/__init__.py", "docs/api.md"):
        for hit in re.findall(r'(?:__version__ = |^version = |"ralphd": )"([^"]+)"',
                              (ROOT / rel).read_text(), re.MULTILINE):
            assert hit == RELEASE, (rel, hit)
    # The two documents that introduce the package name this release too.
    assert f"`ralphd` (version {RELEASE}, " in (ROOT / "README.md").read_text()
    assert (f"**Implementation snapshot:** `{RELEASE}`."
            in (ROOT / "docs" / "solution-tech-spec.md").read_text())
    # The roadmap's newest shipped entry is this release; the superseded 0.40.1 spelling is gone everywhere
    # the release is reported (operator ruling: main already shipped v0.40.2, so 0.40.1 would go backwards).
    roadmap = (ROOT / "docs" / "roadmap.md").read_text()
    assert roadmap.split("## Shipped\n\n", 1)[1].startswith(f"- v{RELEASE} \u2014 ")
    for rel in ("pyproject.toml", "src/ralphd/__init__.py", "docs/api.md", "docs/roadmap.md"):
        assert "0.40.1" not in (ROOT / rel).read_text(), rel


# v0.39 G: the four documents describe the wave in the present tense.
DOC_NEEDLES = {
    "SPEC.md": ["spend_caps", "spend:<hat>:approach", "spend:total",
                "spend.interrupted", "spend.warning", "spend.exhausted",
                "budget <run> --spend", "`spendCaps`",
                "codex_gateway_not_configured", "CLAUDE_CODE_MIN_VERSION",
                "CODEX_MIN_VERSION"],
    "docs/cli.md": ["spend_caps", "--spend-approach", "spend:<hat>:approach",
                    "interrupted", "of a spend-`exhausted` run",
                    "2.1.312", "0.156.1"],
    "docs/api.md": ["spendCaps", "spend.warning", "spend.exhausted",
                    "spend.interrupted", "spend:total",
                    "codex_gateway_not_configured"],
    "docs/solution-tech-spec.md": [
        "spend_caps", "spend:<hat>:approach", "spend.interrupted",
        "spend.warning", "`spendCaps`", "--spend-approach", "interrupt",
        "codex_gateway_not_configured", "2.1.312", "0.156.1"],
}


@pytest.mark.parametrize("doc", sorted(DOC_NEEDLES))
def test_the_documents_describe_spend_caps_and_the_minimums(doc):
    text = (ROOT / doc).read_text()
    missing = [n for n in DOC_NEEDLES[doc] if n not in text]
    assert not missing, f"{doc} does not mention {missing}"


# v0.40 G: the same four documents describe provider caps in the present tense.
PROVIDER_NEEDLES = {
    "SPEC.md": ["spend:<provider>", "spend:<provider>:approach", "kind: provider",
                "inert", "aigw-openai", "`providers`"],
    "docs/cli.md": ["spend:<provider>", "spend:<provider>:approach",
                    "kind: provider", "inert", "aigw-openai",
                    "providers in use"],
    "docs/api.md": ["spend:<provider>", "spend:<provider>:approach",
                    "kind: provider", "inert", "aigw-openai"],
    "docs/solution-tech-spec.md": [
        "spend:<provider>", "spend:<provider>:approach", "`kind`", "inert",
        "check_key", "lineup_hats", "provider counters"],
}


@pytest.mark.parametrize("doc", sorted(PROVIDER_NEEDLES))
def test_the_documents_describe_provider_spend_caps(doc):
    text = (ROOT / doc).read_text()
    missing = [n for n in PROVIDER_NEEDLES[doc] if n not in text]
    assert not missing, f"{doc} does not mention {missing}"


# v0.41 G: the documents describe dead ends, the resolver, the new deferral
# conditions, the --no-detach exit, the record_write fault and the dependency
# cache in the present tense, each name spelled exactly as the code spells it.
DEAD_END_NEEDLES = {
    "SPEC.md": ["--dead-end", "dead_end", "dead_end_resolutions", "deadEnd",
                "dead_end.detected", "dead_end.resolved", "dead_end.escalated",
                "`resolver`", "defer_behind_tasks_cap", "untilTasks", "until",
                "releasedBy", "task.deferred_until_tasks",
                "task.deferral_released", "task.deferral_condition_met",
                "task.deferral_timed_out", "record_write"],
    "docs/cli.md": ["--dead-end", "dead_end", "dead_end_resolutions", "deadEnd",
                    "releasedBy", "task.deferral_released", "--no-detach",
                    "status.json"],
    "docs/api.md": ["dead_end", "dead_end_resolutions", "deadEnd",
                    "dead_end.detected", "dead_end.resolved",
                    "dead_end.escalated", "defer_behind_tasks_cap",
                    "untilTasks", "until", "releasedBy",
                    "task.deferred_until_tasks", "task.deferral_released",
                    "task.deferral_condition_met", "task.deferral_timed_out",
                    "record_write"],
    "docs/solution-tech-spec.md": ["dead_end", "record_write",
                                   "dead_end.detected", "dead_end.resolved",
                                   "dead_end.escalated"],
    "docs/ci.md": ["DEPS_PIP_INDEX_URL", "DEPS_NPM_REGISTRY", "DEPS_HEALTH_URL",
                   "RALPHD_CI_PIP_INDEX_URL", "RALPHD_CI_NPM_REGISTRY",
                   "RALPHD_CI_DEPS_HEALTH_URL"],
    "src/ralphd/prompts/worker.md": ["untilTasks", "until", "releasedBy",
                                     "defer_behind_tasks_cap"],
    "src/ralphd/prompts/resolver.md": ["plan_edit", "petition", "escalate",
                                       "supersedes", "unreachable",
                                       "no_selectable", "stagnation",
                                       "validation_exhausted"],
}


@pytest.mark.parametrize("doc", sorted(DEAD_END_NEEDLES))
def test_the_documents_describe_dead_ends_deferrals_and_the_new_settings(doc):
    text = (ROOT / doc).read_text()
    missing = [n for n in DEAD_END_NEEDLES[doc] if n not in text]
    assert not missing, f"{doc} does not mention {missing}"


# Every one of the fifteen names is spelled in the documents exactly as the
# code spells it: each is found in the source (not merely in the prose).
FIFTEEN_NAMES = ("--dead-end", "dead_end", "dead_end_resolutions",
                 "defer_behind_tasks_cap", "untilTasks", "until", "releasedBy",
                 "record_write", "dead_end.detected", "dead_end.resolved",
                 "dead_end.escalated", "task.deferred_until_tasks",
                 "task.deferral_released", "task.deferral_condition_met",
                 "task.deferral_timed_out")
DOCUMENTS = ("SPEC.md", "docs/cli.md", "docs/api.md",
             "docs/solution-tech-spec.md", "docs/ci.md",
             "src/ralphd/prompts/worker.md", "src/ralphd/prompts/resolver.md")


def test_the_fifteen_names_are_spelled_as_the_code_spells_them():
    src = "\n".join(p.read_text() for p in sorted((ROOT / "src" / "ralphd").rglob("*"))
                    if p.suffix in (".py", ".md") and p.is_file())
    docs = "\n".join((ROOT / d).read_text() for d in DOCUMENTS)
    for name in FIFTEEN_NAMES:
        assert name in src, f"{name} is not spelled in the code"
        assert name in docs, f"{name} is not documented"
