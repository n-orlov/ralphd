"""F.2's guard inventory: `ralphd.dist.controller.guards.GUARDS` against a map written apart from it,
against every id the page and the code name, and against each witness's own run.

The expected map below is copied from F.2, never derived from the registry. `test_guard_inventory`
calls each witness as pytest would, with its module's fixtures, and asks the seam whether the guard's
decision was reached.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import itertools
import re
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.guards import CATEGORIES, GUARDS, REFUSAL, Witness
from ralphd.dist.protocol import seam

pytestmark = pytest.mark.component

REPO = Path(__file__).resolve().parents[3]
DOC = REPO / "docs" / "distributed.md"
SOURCE = REPO / "src" / "ralphd"

# ---- the expected map -------------------------------------------------------------------------------

# F.2's table without its two oracle controls: guard (two where the row names two), variant, category
ROWS = """
final_mark_equals_source death_before_mark J5
mark_required empty_source_no_mark drain
ingest_within_mark ingest_before_mark_fsync J2
source_before_identity live_before_source J5
seq_gap_is_contradiction gap_beyond_settled_final J5
seq_gap_is_contradiction gap J5
nothing_above_final event_after_settlement J2
worker_refuses_live_predecessor first_grant J5
worker_refuses_live_predecessor resend_after_cut J5
worker_refuses_live_predecessor resend_to_restarted_worker J5
answer_from_evidence premature_ok_at_forward J3
command_admission never_spawned J3
command_admission matched_still_pending J3
durable_negative_answer lost_superseded J3
command_state_at_send authority_ends_before_send drain
id_bound_once second_binding J3
finished_record_answer abort_after_finish J3
signal_proves_abort signalled_without_exit_record J3
retry_keeps_command_id retry_drops_id J3
entry_agrees_with_launcher wrong_outcome J5
entry_agrees_with_launcher never_started_flipped J5
frame_agrees_with_launcher finished_frame J5
tuple_validated final_below_committed_valid_evidence J5
first_tuple_final second_tuple J5
tuple_validated+entry_agrees_with_launcher null_evidence_wrong_outcome J5
every_entry_cause wrong_outcome_and_intruder J5
unlisted_pair_holds own_engine_lock J5
never_started_tuple invalid_payload_refusal drain
hold_admission abort_result_under_hold J7
causes_before_apply+entry_agrees_with_launcher lost_acceptance_then_null_evidence J7
causes_before_apply result_conflict J7
stop_records_every_cause two_stop_causes J5
held_evidence_still_judged history_conflict_under_hold J5
no_start_without_frame pending_under_hold J7
no_start_without_frame restart_starts_pending J1
log_every_foreign_lock pending_lock_lost_hello drain
observation_beside_any_record intruder_after_finished J5
evidence_logged_before_send worker_death_before_hello_holder_releases drain
missing_record_holds running drain
missing_record_after_tuple completion_pending J5
settled_orphan_record_missing identical_orphan J5
orphan_command_entries orphan_entry J5
manifest_self_consistent pending_beside_finished_tuple J5
manifest_self_consistent two_final_tuples J7
manifest_self_consistent two_results J7
drop_superseded_hello older_link J5
payload_digest_check changed_payload J5
impostor_refused impostor_hello J5
withdraw_on_failed_scan empty_manifest_misread J5
failed_scan_counts_attempt watermark J5
header_before_withdrawal header_precedes J5
first_binding_needs_empty_manifest unbound_with_entries J5
welcome_names_own_only own_runs_only J5
ack_range_check ack_above J5
ack_refusal_reported ack_above_holds J5
ack_refusal_reported welcome_position_above J5
abort_request_retried abort_lost drain
abort_reissued_at_start parked_abort drain
reissue_every_start lost_across_second_crash drain
reissue_every_start launcher_then_crash drain
probe_before_never_started holder_before_cancel_probe J5
abort_bars_launch controller_restart J8
unmatched_exit_ambiguous exit_before_identity J5
starting_before_spawn no_wal_double_spawn J1
live_vs_completion_pending live_record J5
lock_read_by_holder later_epoch_holder J5
scan_until_stable launcher_lock_race J5
live_vs_never_started live_then_cancelled J6
readopt_pending_live pending_with_live_engine J5
ledger_atomic dispatch_race J4
dispose_refused_frames held_frame drain
end_link_on_dead_frame invalid_frame drain
end_link_on_dead_frame invalid_frame drain
owned_by_reporter crossed_result J5
owned_by_reporter foreign_assignment_entry J5
owned_by_reporter foreign_completion J5
missing_check_own_only cross_counted J5
"""

# F.2's text on the guards outside the table
OUTSIDE = {
    "drain": "event_ack_recovery",
    "J1": "resend_only_if_assignable send_revalidates",
    "J2": "link_order prefix_verified_before_send",
    "J3": "unfinished_is_final abort_effect_per_id epoch_check welcome_binding",
    "J4": "resume_needs_verdict",
    "J5": "lock_held_across_decision record_equality manifest_digest_check other_root_is_copy "
    "final_not_below_buffered launcher_scoped launcher_probe_serialized failed_scan_header_only",
    "J6": "launcher_start_reconcile pidfd_signal completion_built_from_evidence",
    "J7": "holds_never_lift stop_admission stop_terminal",
}
# the refusals each of the refusal guards gives, as the page's refusal matrix names them
REFUSALS = {
    "abort_needs_live_link": "abort_unavailable_offline abort_not_accepted already_finished",
    "codec_before_compare": "codec",
    "command_refused_offline": "node_unreachable",
    "owner_check": "run_owned",
    "run_root_binding": "launcher_mismatch",
    "welcome_catalogue_check": "catalogue_mismatch",
    "worker_locked": "worker_locked",
}
TABLE_WITNESSES = 77  # 76 rows, row 72 with a command variant beside its event one


def expected_map() -> dict[str, list[tuple]]:
    """Guard id -> what each of its witnesses must show: (variant, category) for a table guard,
    (category, codes) for any other."""
    found: dict[str, list[tuple]] = {}
    for line in ROWS.strip().splitlines():
        guards, variant, category = line.split()
        for guard in guards.split("+"):
            found.setdefault(guard, []).append((variant, category))
    for category, ids in OUTSIDE.items():
        for guard in ids.split():
            assert guard not in found
            found[guard] = [(category, ())]
    for guard, codes in REFUSALS.items():
        assert guard not in found
        found[guard] = [(REFUSAL, tuple(codes.split()))]
    return found


def split_node(node: str) -> tuple[str, str, str | None]:
    """A witness node as (module, function, variant)."""
    found = re.fullmatch(r"(test_\w+)\.py::(test_\w+)(?:\[(.+)\])?", node)
    assert found, f"not a witness node: {node}"
    return found[1], found[2], found[3]


def declared_map(registry: dict[str, tuple[Witness, ...]]) -> dict[str, list[tuple]]:
    """The registry in the expected map's terms."""
    outside = {guard for ids in OUTSIDE.values() for guard in ids.split()} | set(REFUSALS)
    found = {}
    for guard, witnesses in registry.items():
        if guard in outside:
            found[guard] = [(one.category, one.codes) for one in witnesses]
            continue
        shown = []
        for one in witnesses:
            _, function, variant = split_node(one.node)
            assert function.startswith("test_guard_") and not one.codes, one
            shown.append((variant, one.category))
        found[guard] = shown
    return found


def differences(declared: dict[str, list[tuple]], expected: dict[str, list[tuple]]) -> list[str]:
    return [
        f"{guard}: the registry says {sorted(declared.get(guard, []))}, expected {sorted(expected.get(guard, []))}"
        for guard in sorted(set(declared) | set(expected))
        if sorted(declared.get(guard, [])) != sorted(expected.get(guard, []))
    ]


def test_the_registry_and_the_expected_map_agree() -> None:
    expected = expected_map()
    assert len(ROWS.strip().splitlines()) == TABLE_WITNESSES
    assert {category for shown in expected.values() for pair in shown for category in pair} >= set(CATEGORIES)
    assert differences(declared_map(GUARDS), expected) == []


@pytest.mark.parametrize("change", ["category", "variant", "witness", "guard", "extra", "codes"])
def test_a_planted_difference_is_reported(change: str) -> None:
    registry = dict(GUARDS)
    first = registry["tuple_validated"][0]
    if change == "category":
        registry["tuple_validated"] = (first._replace(category="J6"), *registry["tuple_validated"][1:])
    elif change == "variant":
        node = first.node.replace("final_below", "final_above")
        registry["tuple_validated"] = (first._replace(node=node), *registry["tuple_validated"][1:])
    elif change == "witness":
        registry["tuple_validated"] = registry["tuple_validated"][1:]
    elif change == "guard":
        del registry["stop_terminal"]
    elif change == "extra":
        registry["no_such_guard"] = registry["first_tuple_final"]
    else:
        registry["owner_check"] = (registry["owner_check"][0]._replace(codes=("stopped",)),)
    assert len(differences(declared_map(registry), expected_map())) == 1


# ---- every id the page and the code name -------------------------------------------------------------


def documented_ids(text: str) -> set[str]:
    """The bracketed ids of the page's section on P."""
    section = re.search(r"^## The protocol P\n(.*?)(?=^## )", text, re.MULTILINE | re.DOTALL)
    assert section, "the page has no section on P"
    return set(re.findall(r"\[`([a-z0-9_]+)`\]", section[1]))


def asked_ids(source: str, name: str = "<source>") -> set[str]:
    """The ids `source` asks the seam about. An id that cannot be read off the call is an error."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source, filename=name)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if getattr(func, "attr", getattr(func, "id", None)) != "enabled" or not node.args:
            continue
        argument = node.args[0]
        choices = [argument.body, argument.orelse] if isinstance(argument, ast.IfExp) else [argument]
        for one in choices:
            assert isinstance(one, ast.Constant) and isinstance(one.value, str), (
                f"{name}:{node.lineno}: the guard id is not written out"
            )
            found.add(one.value)
    return found


def seam_calls() -> set[str]:
    """Every id the package and its test support ask about (the fake engine holds one of P's)."""
    found: set[str] = set()
    for root in (SOURCE / "dist", SOURCE / "testing" / "distfake"):
        for path in sorted(root.rglob("*.py")):
            if path.name != "seam.py":
                found |= asked_ids(path.read_text(encoding="utf-8"), str(path))
    return found


def unlisted(named: set[str], *maps: dict) -> list[str]:
    """The ids `named` that a map lacks, and those a map holds that are not named."""
    return sorted({guard for one in maps for guard in named ^ set(one)})


def test_the_page_names_exactly_the_guards_of_both_maps() -> None:
    assert unlisted(documented_ids(DOC.read_text(encoding="utf-8")), GUARDS, expected_map()) == []


def test_the_code_asks_about_exactly_the_guards_of_both_maps() -> None:
    assert unlisted(seam_calls(), GUARDS, expected_map()) == []


def test_a_planted_id_on_the_page_is_reported() -> None:
    text = DOC.read_text(encoding="utf-8").replace("### The guards\n", "### The guards\n[`no_such_guard`]\n")
    assert unlisted(documented_ids(text), GUARDS, expected_map()) == ["no_such_guard"]


def test_a_guard_removed_from_the_page_is_reported() -> None:
    text = DOC.read_text(encoding="utf-8").replace("[`stop_terminal`]", "`stop_terminal`")
    assert unlisted(documented_ids(text), GUARDS, expected_map()) == ["stop_terminal"]


def test_a_planted_seam_call_is_reported_in_either_form() -> None:
    planted = 'seam.enabled("no_such_guard")\nenabled("first" if pending else "second")\n'
    assert asked_ids(planted) == {"no_such_guard", "first", "second"}
    assert unlisted(seam_calls() | asked_ids(planted), GUARDS) == ["first", "no_such_guard", "second"]
    with pytest.raises(AssertionError, match="not written out"):
        asked_ids("seam.enabled(chosen)\n")


# ---- each witness reaches its guard -------------------------------------------------------------------

# Imported as the tests are collected: a module imported inside a test would bind for good the names
# that test has patched.
MODULES = {
    module: importlib.import_module(f"tests.component.distributed.{module}")
    for module in sorted({one.node.partition(".py::")[0] for witnesses in GUARDS.values() for one in witnesses})
}


def fixtures_of(module) -> dict[str, tuple]:
    """A module's own and imported fixtures: name -> (function, autouse)."""
    found = {}
    for attribute, value in vars(module).items():
        marker = getattr(value, "_fixture_function_marker", None)
        if marker is not None:
            found[marker.name or attribute] = (inspect.unwrap(value), marker.autouse)
    return found


def parameters_of(function, variant: str | None) -> dict:
    """The arguments `function`'s parametrize marks give the case pytest calls `variant`."""
    cases: list[list[tuple[str, dict]]] = []
    for mark in getattr(function, "pytestmark", []):
        if mark.name != "parametrize":
            continue
        names, values = mark.args
        names = [name.strip() for name in names.split(",")] if isinstance(names, str) else list(names)
        ids = mark.kwargs.get("ids")
        one_mark = []
        for index, value in enumerate(values):
            if hasattr(value, "marks"):  # a pytest.param
                given, label = value.values, value.id
            else:
                given, label = (value,) if len(names) == 1 else value, None
            label = label or (ids[index] if ids else "-".join(str(part) for part in given))
            one_mark.append((label, dict(zip(names, given, strict=True))))
        cases.append(one_mark)
    if not cases:
        assert variant is None, f"{function.__name__} has no case {variant}"
        return {}
    for chosen in itertools.product(*cases):
        if "-".join(label for label, _ in chosen) == variant:
            return {name: value for _, arguments in chosen for name, value in arguments.items()}
    raise AssertionError(f"{function.__name__} has no case {variant}")


def run_witness(node: str, request: pytest.FixtureRequest) -> None:
    """Call a witness with the fixtures of its own module, and pytest's for the rest."""
    module_name, function_name, variant = split_node(node)
    module = MODULES[module_name]
    function = getattr(module, function_name)
    fixtures = fixtures_of(module)
    values = parameters_of(function, variant)
    endings = []

    with asyncio.Runner() as runner:

        def call(target):
            arguments = {name: value_of(name) for name in inspect.signature(target).parameters}
            return target(**arguments)

        def value_of(name: str):
            if name not in values:
                if name not in fixtures:
                    return request.getfixturevalue(name)
                made = call(fixtures[name][0])
                if inspect.isasyncgen(made):
                    values[name] = runner.run(anext(made))
                    endings.append(lambda: runner.run(anext(made, None)))
                elif inspect.isgenerator(made):
                    values[name] = next(made)
                    endings.append(lambda: next(made, None))
                elif inspect.iscoroutine(made):
                    values[name] = runner.run(made)
                else:
                    values[name] = made
            return values[name]

        try:
            for name, (_, autouse) in fixtures.items():
                if autouse:
                    value_of(name)
            made = call(function)
            if inspect.iscoroutine(made):
                runner.run(made)
        finally:
            for end in reversed(endings):
                end()


def cases() -> list:
    found, taken = [], set()
    for guard, witnesses in GUARDS.items():
        for one in witnesses:
            module, _, variant = split_node(one.node)
            label = f"{guard}-{variant}" if variant else guard
            if label in taken:
                label = f"{label}-{module.rpartition('_')[2]}"
            taken.add(label)
            found.append(pytest.param(guard, one.node, id=label))
    return found


@pytest.mark.parametrize("guard, node", cases())
def test_guard_inventory(guard: str, node: str, request: pytest.FixtureRequest) -> None:
    seam.reset_hits()
    run_witness(node, request)
    assert seam.hits().get(guard, 0) > 0, f"{node} never reached the decision of {guard}"
    assert not seam.disabled_ids()


def test_a_witness_that_never_reaches_a_guard_is_told_apart(request: pytest.FixtureRequest) -> None:
    seam.reset_hits()
    run_witness(GUARDS["worker_locked"][0].node, request)
    assert seam.hits().get("worker_locked", 0) > 0 and "stop_terminal" not in seam.hits()
