"""worker.md steers a deferral toward what is observable (PRD E.7, #329/#335).

Three passages, each its own named test so deleting one fails a test that says
which guidance went missing:

* prefer an object-valued `until` condition over a guessed ISO-8601 time when
  the thing waited on is observable;
* prefer `untilTasks` over fixing inline when a measuring task goes red;
* set `needsOperator` when waiting for a person, not for a build.
"""

from __future__ import annotations

import re
from pathlib import Path

WORKER = (Path(__file__).resolve().parents[2]
          / "src" / "ralphd" / "prompts" / "worker.md")


def _section(heading: str) -> str:
    text = WORKER.read_text()
    match = re.search(rf"^### {re.escape(heading)}\n(.*?)(?=^#{{2,3}} |\Z)",
                      text, re.S | re.M)
    assert match, f"worker.md has no `### {heading}` section"
    return match.group(1)


def test_worker_md_prefers_an_until_condition_over_a_guessed_time():
    body = _section("Deferring on a condition: `until`")
    assert "Prefer a condition over a guessed time" in body
    assert "observable" in body
    assert '"until": {"cmd":' in body
    for key in ("pollEvery", "max", "deferredUntil"):
        assert key in body, f"the `until` passage must name `{key}`"


def test_worker_md_prefers_until_tasks_over_inline_fixing_when_a_measure_goes_red():
    body = _section("Deferring behind tasks: `untilTasks`")
    assert re.search(r"measuring task goes red", body)
    assert re.search(r"prefer\s+`untilTasks`\s+over\s+fixing\s+the\s+problem\s+"
                     r"inline", body)


def test_worker_md_sets_needs_operator_for_a_person_and_not_for_a_build():
    body = _section("Waiting for a person: `needsOperator`")
    assert re.search(r"wait for is a person", body)
    assert '"needsOperator": true' in body
    assert re.search(r"Do\s+not\s+set\s+it\s+for\s+a\s+build", body)
