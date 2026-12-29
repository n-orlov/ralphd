"""B.1, B.2: docs/controller-api.md holds the role table and the order of judgement, as the code has them."""

from __future__ import annotations

import re
from pathlib import Path

from ralphd.dist import admin
from ralphd.dist.controller import policy
from ralphd.dist.store import schema2
from tests.component.distributed.test_dist_judgement_order import ROWS

DOC = Path(__file__).resolve().parents[3] / "docs" / "controller-api.md"


def section(text: str, heading: str) -> str:
    found = re.search(rf"^##+ {heading}\n(.*?)(?=^##+ |\Z)", text, re.MULTILINE | re.DOTALL)
    assert found, f"the page has no section {heading!r}"
    return found[1]


def rows(text: str) -> list[list[str]]:
    """The cells of each table row below the header and its rule."""
    lines = [line for line in text.splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def role_table(text: str) -> dict[str, str | None]:
    """The page's action -> lowest role."""
    found: dict[str, str | None] = {}
    for role, actions in rows(section(text, "Roles")):
        needed = None if role == "none needed" else role.strip("`")
        for action in re.findall(r"`([^`]+)`", actions):
            assert action not in found, f"{action} is in two rows"
            found[action] = needed
    return found


def role_differences(text: str) -> list[str]:
    told, held = role_table(text), dict(policy.ACTIONS)
    return sorted(action for action in told.keys() | held.keys() if told.get(action, "?") != held.get(action, "?"))


def test_the_role_table_is_the_code_s():
    text = DOC.read_text(encoding="utf-8")
    assert role_differences(text) == []
    assert {role for role in role_table(text).values() if role} == set(schema2.ROLES)
    for action in policy.RESERVED:
        assert f"`{action}` is reserved" in text


def test_a_planted_difference_of_the_role_table_is_reported():
    text = DOC.read_text(encoding="utf-8")
    assert role_differences(text.replace("`node_revoke`, ", "")) == ["node_revoke"]
    moved = text.replace("`whoami` |", "`whoami`, `submit` |").replace("| `submit`, ", "| ")
    assert role_differences(moved) == ["submit"]


def test_the_order_of_judgement_has_b2_s_steps_and_the_code_s_refusals():
    steps = rows(section(DOC.read_text(encoding="utf-8"), "The order of judgement"))
    assert [step for step, _, _ in steps] == [str(number) for number in range(1, 9)]
    told = [re.findall(r"`(\d{3})` `([a-z_]+)`", refusals) for _, _, refusals in steps]
    assert [[reason for _, reason in step] for step in told] == [
        ["browser_request_refused", "bad_credential_shape", "credential_required", "invalid", "expired", "revoked",
         "wrong_controller"],
        ["not_allowed", "unknown_verb", "unknown_command_kind", "bad_request"],
        ["body_too_large", "content_type_not_json", "bad_request", "request_id_required", "bad_run"],
        ["expired", "revoked"],
        ["command_id_reused"],
        ["run_not_found", "token_not_found", "node_not_found"],
        ["stopped", "held"],
        [],
    ]
    assert [(status, reason) for step in told for status, reason in step if int(status) != admin.STATUS[reason]] == []


def test_the_page_lists_each_refusal_at_the_step_the_order_is_proven_with():
    """The pairs sent to both interfaces meet their refusals in the page's order; step 8 is the verbs' own."""
    steps = rows(section(DOC.read_text(encoding="utf-8"), "The order of judgement"))
    told = {int(step): re.findall(r"`(\d{3})` `([a-z_]+)`", refusals) for step, _, refusals in steps}
    proven = {fault for pair in ROWS.values() for fault in pair if fault.step < 8}
    assert [fault for fault in proven if (str(fault.status), fault.reason) not in told[fault.step]] == []
