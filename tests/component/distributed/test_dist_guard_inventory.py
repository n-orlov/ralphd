"""F.2's guard inventory: `ralphd.dist.controller.guards.GUARDS` against a map written apart from it,
against every id the page and the code name, and against each witness's own run.

The expected map below is written from F.2 and the witness modules, never derived from the registry,
and names each witness in full: two scenarios of one guard may share a variant and a category (row 72's
event and command frames), so nothing less tells one from the other. `test_guard_inventory`
calls each witness as pytest would, with its module's fixtures, and asks the seam whether the guard's
decision was reached.

The guards of the authenticated controller are held by one comparison more (G.3): their registry, their
map here, the ids the page's section on P names, the guards' tables of that page and the ids the code
asks about are one set. The guards of the journal and of fencing are a third inventory, `FENCING_GUARDS`,
with witnesses in the same form.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import importlib
import inspect
import itertools
import re
from pathlib import Path

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.guards import (
    CATEGORIES,
    FENCING_GUARDS,
    GUARDS,
    P_GUARDS,
    REFUSAL,
    WAVE_GUARDS,
    Witness,
)
from ralphd.dist.protocol import seam

pytestmark = pytest.mark.component

REPO = Path(__file__).resolve().parents[3]
DOC = REPO / "docs" / "distributed.md"
SOURCE = REPO / "src" / "ralphd"

# ---- the expected map -------------------------------------------------------------------------------

# F.2's table without its two oracle controls: guard (two where the row names two), variant, category,
# the test_dist_guards_* module its scenario is in, and the test when it is not test_guard_<first guard>
ROWS = """
final_mark_equals_source death_before_mark J5 completion
mark_required empty_source_no_mark drain completion
ingest_within_mark ingest_before_mark_fsync J2 events
source_before_identity live_before_source J5 events
seq_gap_is_contradiction gap_beyond_settled_final J5 completion
seq_gap_is_contradiction gap J5 events
nothing_above_final event_after_settlement J2 completion
worker_refuses_live_predecessor first_grant J5 resume
worker_refuses_live_predecessor resend_after_cut J5 resume
worker_refuses_live_predecessor resend_to_restarted_worker J5 resume
answer_from_evidence premature_ok_at_forward J3 commands
command_admission never_spawned J3 commands
command_admission matched_still_pending J3 commands
durable_negative_answer lost_superseded J3 commands
command_state_at_send authority_ends_before_send drain commands
id_bound_once second_binding J3 commands
finished_record_answer abort_after_finish J3 abort
signal_proves_abort signalled_without_exit_record J3 abort
retry_keeps_command_id retry_drops_id J3 abort
entry_agrees_with_launcher wrong_outcome J5 completion
entry_agrees_with_launcher never_started_flipped J5 completion
frame_agrees_with_launcher finished_frame J5 completion
tuple_validated final_below_committed_valid_evidence J5 completion
first_tuple_final second_tuple J5 completion
tuple_validated+entry_agrees_with_launcher null_evidence_wrong_outcome J5 completion
every_entry_cause wrong_outcome_and_intruder J5 evidence
unlisted_pair_holds own_engine_lock J5 evidence
never_started_tuple invalid_payload_refusal drain completion
hold_admission abort_result_under_hold J7 abort
causes_before_apply+entry_agrees_with_launcher lost_acceptance_then_null_evidence J7 completion
causes_before_apply result_conflict J7 commands
stop_records_every_cause two_stop_causes J5 manifest
held_evidence_still_judged history_conflict_under_hold J5 resume
no_start_without_frame pending_under_hold J7 assignment
no_start_without_frame restart_starts_pending J1 assignment test_guard_no_start_without_frame_restart
log_every_foreign_lock pending_lock_lost_hello drain worker
observation_beside_any_record intruder_after_finished J5 evidence
evidence_logged_before_send worker_death_before_hello_holder_releases drain worker
missing_record_holds running drain evidence
missing_record_after_tuple completion_pending J5 evidence
settled_orphan_record_missing identical_orphan J5 evidence
orphan_command_entries orphan_entry J5 evidence
manifest_self_consistent pending_beside_finished_tuple J5 manifest
manifest_self_consistent two_final_tuples J7 manifest
manifest_self_consistent two_results J7 manifest
hello_newer_only older_link J5 events
payload_digest_check changed_payload J5 manifest
impostor_refused impostor_hello J5 assignment
withdraw_on_failed_scan empty_manifest_misread J5 worker
failed_scan_counts_attempt watermark J5 manifest
header_before_withdrawal header_precedes J5 manifest
first_binding_needs_empty_manifest unbound_with_entries J5 manifest
welcome_names_own_only own_runs_only J5 evidence
ack_range_check ack_above J5 events
ack_refusal_reported ack_above_holds J5 events
ack_refusal_reported welcome_position_above J5 events
abort_request_retried abort_lost drain abort
abort_reissued_at_start parked_abort drain abort
reissue_every_start lost_across_second_crash drain abort
reissue_every_start launcher_then_crash drain abort test_guard_reissue_every_start_after_a_launcher_restart
probe_before_never_started holder_before_cancel_probe J5 abort
abort_bars_launch controller_restart J8 abort
unmatched_exit_ambiguous exit_before_identity J5 launcher
starting_before_spawn no_wal_double_spawn J1 launcher
live_vs_completion_pending live_record J5 evidence
lock_read_by_holder later_epoch_holder J5 resume
scan_until_stable launcher_lock_race J5 worker
live_vs_never_started live_then_cancelled J6 evidence
readopt_pending_live pending_with_live_engine J5 worker
ledger_atomic dispatch_race J4 assignment
dispose_refused_frames held_frame drain commands
end_link_on_dead_frame invalid_frame drain events
end_link_on_dead_frame invalid_frame drain commands
owned_by_reporter crossed_result J5 evidence
owned_by_reporter foreign_assignment_entry J5 evidence
owned_by_reporter foreign_completion J5 evidence
missing_check_own_only cross_counted J5 evidence
"""

# F.2's text on the guards outside the table: guard, category (or the refusal codes the page's refusal
# matrix names, for a guard whose kill shows as a refusal), and the test_dist_guards_* module and variant
# of its test_guard_<guard> witness
OUTSIDE = """
event_ack_recovery drain refusals lost_acks
resend_only_if_assignable J1 once held_run_reported_pending
send_revalidates J1 once held_before_the_send
link_order J2 once unequal_repeat
prefix_verified_before_send J2 once broken_chain
unfinished_is_final J3 once applied_before_a_restart
abort_effect_per_id J3 once second_abort
epoch_check J3 once older_epoch
welcome_binding J3 once command_before_the_binding
resume_needs_verdict J4 once running_run
lock_held_across_decision J5 causes holder_during_the_decision
record_equality J5 causes assignment
record_equality J5 causes binding
record_equality J5 causes target
record_equality J5 causes event
record_equality J5 causes tuple
manifest_digest_check J5 causes wrong_digest
other_root_is_copy J5 causes lock_under_another_root
final_not_below_buffered J5 causes tuple_below_the_buffer
launcher_scoped J5 causes another_launcher_beside_it
launcher_probe_serialized J5 causes query_during_a_decision
failed_scan_header_only J5 causes unstable_reading
launcher_start_reconcile J6 verdicts engine_succeeded_across_a_restart
pidfd_signal J6 verdicts pid_reused
completion_built_from_evidence J6 verdicts engine_running
holds_never_lift J7 verdicts two_frames_of_a_held_run
stop_admission J7 verdicts frame_under_the_stop
stop_terminal J7 verdicts frame_under_the_stop
abort_needs_live_link abort_unavailable_offline,abort_not_accepted,already_finished refusals three_refusals
codec_before_compare codec refusals repeated_key
command_refused_offline node_unreachable refusals no_link
owner_check run_owned refusals second_job
run_root_binding launcher_mismatch refusals another_marker
welcome_catalogue_check catalogue_mismatch refusals other_catalogue
worker_locked worker_locked refusals second_worker
"""
TABLE_WITNESSES = 77  # 76 rows, row 72 with a command variant beside its event one
OUTSIDE_GUARDS = 31

# the guards of the authenticated controller, an inventory of their own beside F.2's, in OUTSIDE's columns
WAVE = """
key_current_at_admission node_key_not_current opening a_key_changed_after_proceed
mismatch_reaches_the_stop J7 opening another_catalogue
promote_only_proven key opening a_welcome_without_a_key
token_withheld_on_mismatch catalogue_mismatch enrolment another_than_the_token_s
token_withheld_on_mismatch catalogue_mismatch enrolment another_than_the_bound_one
dead_candidate_replaced drain enrolment a_candidate_revoked_since
one_open_token enrolment_token_revoked enrolment a_second_token
key_change_closes_tokens enrolment_token_revoked enrolment a_first_key_by_register
key_change_closes_tokens enrolment_token_revoked enrolment a_revocation
enrol_atomic enrolment_token_used enrolment two_enrols_with_one_token
dead_key_stays_dead key_not_acceptable enrolment a_replaced_key_offered_again
key_change_ends_link stale enrolment a_replacement_by_enrol
key_change_ends_link stale enrolment a_revocation
offloopback_needs_node_key worker_listener_needs_keys listener wildcard_and_proxy
no_plaintext_off_loopback plaintext_off_loopback dial every_way_off_loopback
no_plaintext_off_loopback plaintext_off_loopback client a_client_s_request
token_stays_with_context leak client another_url_than_the_context_s
opening_always_fits opening_too_long opening one_byte_past_the_bound
private_directories directory_not_private closed controller_catalogue
private_directories directory_not_private closed controller_admin_socket
private_directories directory_not_private closed worker_state
private_directories directory_not_private closed worker_run_root
private_directories directory_not_private closed worker_launcher_socket
private_directories directory_not_private closed launcher_socket
private_directories directory_not_private closed launcher_run_root
node_names_are_bounded bad_request closed a_byte_too_long
oversize_notice_is_fixed_size manifest_too_large limit a_header_over_the_limit
oversize_evidence_kept J7 limit a_position_left_out
audit_with_write audit writes a_row_that_cannot_be_written
request_bound_once command_id_reused writes another_run
retry_same_principal command_id_reused writes another_principal
upgrade_needs_drain upgrade_needs_drain writes queued_run
no_wider_delegation not_allowed writes a_narrowed_creator
authorized_is_performed audit writes a_verb_of_another_action
unlisted_route_refused unlisted_route writes a_verb_without_an_action
judged_in_one_step J7 writes a_stop_before_the_write
one_credential invalid writes an_invalid_token
authority_at_commit revoked writes a_revocation_before_the_write
socket_needs_principal credential_required writes a_line_without_a_token
refused_dials_are_bounded node_unknown writes a_name_again_and_one_name_too_many
service_changes_nothing service service under_a_hold_and_the_stop
service_passes_the_backlog service service two_grants_and_a_cancel
credit_conserved service credit a_frame_its_client_has_not_taken
credit_bounds_sender service credit a_frame_past_its_credit
credit_reserved_per_call service credit every_other_call_full
credit_freed_when_consumed service credit an_end_ahead_of_a_slow_client
unsent_open_is_bounded service calls a_writer_that_never_takes_the_open
cancel_is_bounded service calls a_cancel_never_answered
call_limit_covers_heartbeat service calls a_limit_under_the_deadline
abandoned_call_is_disposed service calls a_client_that_leaves_a_stream
call_ends_once service calls a_cancel_behind_a_queued_end
control_before_bulk service writer a1_frames_beside_a_waiting_call
bulk_not_starved service writer a_call_behind_a_long_row
endings_do_not_queue service writer a_cancel_behind_a_waiting_queue
hung_read_keeps_its_thread service reading four_hung_reads_cancelled
disk_read_is_bounded service reading a_hung_read
path_confined service history links_and_names_out_of_an_operation_s_files
last_byte_waits_for_end service history an_error_after_the_last_data_frame
log_end_is_proven service history files_that_look_whole_under_a_live_record
late_error_is_for_its_epoch service history not_recorded_behind_a_resume
history_unavailable_is_said service history a_read_of_a_run_whose_node_is_away
stream_resumes_exactly service history a_restart_from_the_first_piece_of_a_record
stall_is_blocked_output service history an_idle_and_an_offline_stream
no_token_per_restart mint writes a_restart_after_the_mark
"""

# the guards of the journal and of fencing, in OUTSIDE's columns
FENCING = """
authority_lock J1 permit a_permit_consumed_during_a_request
authority_completes_records J1 needs an_acceptance_whose_record_was_never_written
barred_acceptance_needs_file J1 needs a_damaged_fence_that_barred_a_resume
need_ends J1 needs a_damaged_fence_of_finished_records
needed_file_fails_scan J1 needs a_damaged_fence_of_a_pending_record
authority_outside_run J1 authority_dir a_run_that_empties_its_directory
classify_before_write catalogue_missing table a_torn_tail_beside_a_missing_catalogue
controller_time drain time a_wall_clock_set_back
crash_never_refuses mark_behind table a_kill_ahead_of_the_mark
current_connection_only J1 connection accepted_on_the_old_connection
current_connection_only service connection data_on_the_old_connection
current_connection_only J1 connection assignment_of_the_old_link
epoch_floor J1 authority_dir a_settled_epoch_after_a_later_one
format_value_read upgrade_needs_drain refusals b1s_mark_beside_an_unfinished_record
journal_first drain ledger a_kill_where_the_mark_is_replaced
journal_repeats_catalogue drain ledger counted_refusals_between_changes
journal_lock controller_locked closed a_second_controller_on_the_journal
listing_never_proves_absence J1 permit a_refusal_beside_a_replacement
mark_before_effect drain ledger two_changes_and_their_frames
no_credential_journalled leak ledger a_token_made_through_the_ledger
offline_same_table journal_rolled_back table a_rolled_back_journal
predecessor_fits catalogue_old table a_catalogue_the_last_entry_does_not_fit
refusal_one_write J1 refusal a_retirement_cut_at_its_first_durable_change
permit_consumed_once J1 launcher a_new_request_after_the_engine_was_started
request_bound J1 launcher an_old_commit_after_a_new_number
spawn_checks_refusals J1 launcher an_abort_stored_before_the_commit
request_number J1 permit a_restart_between_two_grants
second_change_fatal drain ledger a_second_decision_that_raises
stop_owed J1 refusal a_new_launcher_after_the_stop_was_sent
tried_before_journal drain ledger a_change_the_catalogue_refuses
unfinished_stop_goes_on J1 launcher a_launcher_that_died_before_the_signal
unread_authority_bars J1 permit a_damaged_refusal_at_a_grant
unread_permit_never_unconsumed J1 permit a_damaged_permit_at_a_new_grant
unreadable_mark_refuses mark_unreadable table init_beside_a_damaged_mark
"""


def table_rows() -> list[tuple[list[str], str, str]]:
    """F.2's table in its own order: each row's guards, its category and its witness's node."""
    found = []
    for line in ROWS.strip().splitlines():
        guards, variant, category, module, *other = line.split()
        ids = guards.split("+")
        function = other[0] if other else f"test_guard_{ids[0]}"
        found.append((ids, category, f"test_dist_guards_{module}.py::{function}[{variant}]"))
    return found


def outside_rows(listed: str = OUTSIDE) -> list[tuple[str, str, tuple[str, ...], str]]:
    """The witnesses of the guards outside the table (or of another list in its columns): guard,
    category, refusal codes and node."""
    found = []
    for line in listed.strip().splitlines():
        guard, shown, module, variant = line.split()
        category, codes = (shown, ()) if shown in CATEGORIES else (REFUSAL, tuple(shown.split(",")))
        found.append((guard, category, codes, f"test_dist_guards_{module}.py::test_guard_{guard}[{variant}]"))
    return found


def wave_rows() -> list[tuple[str, str, tuple[str, ...], str]]:
    return outside_rows(WAVE)


def fencing_rows() -> list[tuple[str, str, tuple[str, ...], str]]:
    return outside_rows(FENCING)


def expected_map() -> dict[str, list[tuple]]:
    """Guard id -> what the registry must say of each of its witnesses: (node, category, codes)."""
    found: dict[str, list[tuple]] = {}
    for ids, category, node in table_rows():
        for guard in ids:
            found.setdefault(guard, []).append((node, category, ()))
    for listed in (outside_rows(), wave_rows(), fencing_rows()):
        assert found.keys().isdisjoint(guard for guard, *_ in listed), "a guard is listed again"
        for guard, category, codes, node in listed:
            found.setdefault(guard, []).append((node, category, codes))
    return found


def split_node(node: str) -> tuple[str, str, str | None]:
    """A witness node as (module, function, variant)."""
    found = re.fullmatch(r"(test_\w+)\.py::(test_\w+)(?:\[(.+)\])?", node)
    assert found, f"not a witness node: {node}"
    return found[1], found[2], found[3]


def declared_map(registry: dict[str, tuple[Witness, ...]]) -> dict[str, list[tuple]]:
    """The registry in the expected map's terms: every field of every witness, the node included."""
    return {guard: [(one.node, one.category, one.codes) for one in shown] for guard, shown in registry.items()}


def differences(declared: dict[str, list[tuple]], expected: dict[str, list[tuple]]) -> list[str]:
    return [
        f"{guard}: the registry says {sorted(declared.get(guard, []))}, expected {sorted(expected.get(guard, []))}"
        for guard in sorted(set(declared) | set(expected))
        if sorted(declared.get(guard, [])) != sorted(expected.get(guard, []))
    ]


def test_the_registry_and_the_expected_map_agree() -> None:
    expected = expected_map()
    assert len(ROWS.strip().splitlines()) == TABLE_WITNESSES
    assert {category for shown in expected.values() for _, category, _ in shown} == set(CATEGORIES)
    assert [guard for guard, shown in expected.items() if len(set(shown)) != len(shown)] == []
    assert differences(declared_map(GUARDS), expected) == []


def test_this_wave_s_guards_are_an_inventory_beside_f2_s() -> None:
    table = {guard for ids, _, _ in table_rows() for guard in ids}
    outside = {guard for guard, *_ in outside_rows()}
    wave = {guard for guard, *_ in wave_rows()}
    fencing = {guard for guard, *_ in fencing_rows()}

    assert (len(table_rows()), len(outside)) == (TABLE_WITNESSES, OUTSIDE_GUARDS)
    assert wave and wave.isdisjoint(table | outside)
    assert fencing and fencing.isdisjoint(table | outside | wave)
    assert set(GUARDS) == table | outside | wave | fencing
    assert (set(P_GUARDS), set(WAVE_GUARDS), set(FENCING_GUARDS)) == (table | outside, wave, fencing)


def altered(guard: str, index: int, **fields) -> tuple[Witness, ...]:
    shown = list(GUARDS[guard])
    shown[index] = shown[index]._replace(**fields)
    return tuple(shown)


def planted(change: str) -> tuple[str, tuple[Witness, ...] | None]:
    """The guard a change is planted at, and what the registry then says of it (None: nothing)."""
    if change == "category":
        return "tuple_validated", altered("tuple_validated", 0, category="J6")
    if change == "codes":
        return "owner_check", altered("owner_check", 0, codes=("stopped",))
    if change == "witness_missing":
        return "tuple_validated", GUARDS["tuple_validated"][1:]
    if change == "guard_missing":
        return "stop_terminal", None
    if change == "guard_added":
        return "no_such_guard", GUARDS["first_tuple_final"]
    # one scenario of row 72 given twice: the same variant and category, but not the other's stimulus
    module = {"row_72_events_twice": "events", "row_72_commands_twice": "commands"}[change]
    (one,) = [one for one in GUARDS["end_link_on_dead_frame"] if one.node.startswith(f"test_dist_guards_{module}.")]
    return "end_link_on_dead_frame", (one, one)


def changed_node(node: str, part: str) -> str:
    module, function, variant = split_node(node)
    named = {"module": module, "function": function, "variant": variant or ""}
    named[part] += "_other"
    return f"{named['module']}.py::{named['function']}" + (f"[{named['variant']}]" if named["variant"] else "")


@pytest.mark.parametrize(
    "change",
    [
        "category",
        "codes",
        "witness_missing",
        "guard_missing",
        "guard_added",
        "row_72_events_twice",
        "row_72_commands_twice",
    ],
)
def test_a_planted_difference_is_reported(change: str) -> None:
    guard, shown = planted(change)
    registry = {one: witnesses for one, witnesses in {**GUARDS, guard: shown}.items() if witnesses is not None}
    (reported,) = differences(declared_map(registry), expected_map())
    assert reported.startswith(f"{guard}: ")


@pytest.mark.parametrize("part", ["module", "function", "variant"])
def test_a_witness_exchanged_for_another_is_reported_for_every_guard(part: str) -> None:
    expected = expected_map()
    missed = []
    for guard, shown in GUARDS.items():
        for index, one in enumerate(shown):
            registry = {**GUARDS, guard: altered(guard, index, node=changed_node(one.node, part))}
            if len(differences(declared_map(registry), expected)) != 1:
                missed.append((guard, one.node))
    assert missed == []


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


@functools.cache
def seam_sources() -> dict[str, str]:
    """The source of every module that may ask the seam."""
    return {
        str(path): path.read_text(encoding="utf-8")
        for root in (SOURCE / "dist", SOURCE / "testing" / "distfake")
        for path in sorted(root.rglob("*.py"))
        if path.name != "seam.py"
    }


@functools.cache
def asked_in(source: str, name: str) -> frozenset[str]:
    return frozenset(asked_ids(source, name))


def seam_calls(changed: dict[str, str] | None = None) -> set[str]:
    """Every id the package and its test support ask about (the fake engine holds one of P's), with
    the modules in `changed` read as they are given there."""
    sources = {**seam_sources(), **(changed or {})}
    return set().union(*(asked_in(source, name) for name, source in sources.items()))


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


# ---- this wave's five lists of ids are one set --------------------------------------------------------

FIVE = ("registry", "map", "section", "table", "code")
# what heads a column of this wave's guards in the page's tables
WAVE_COLUMN = "of the authenticated controller"


def p_ids() -> set[str]:
    """The ids of P's guards as the expected map has them: every other id is this wave's."""
    return {guard for ids, _, _ in table_rows() for guard in ids} | {guard for guard, *_ in outside_rows()}


def guards_table_lines(page: str) -> list[tuple[str, bool]]:
    """The page's lines, each with whether it is a line of a guards' table."""
    found, inside = [], False
    for line in page.splitlines(keepends=True):
        if line.startswith("##"):
            inside = line.strip() == "### The guards"
        found.append((line, inside and line.startswith("|")))
    return found


def prose_ids(page: str) -> set[str]:
    """The ids the section on P names outside the guards' tables."""
    return documented_ids("".join(line for line, listed in guards_table_lines(page) if not listed))


def wave_table_ids(page: str) -> set[str]:
    """The ids in the guards' column of the tables that list this wave's guards."""
    found: set[str] = set()
    section = re.search(r"^### The guards\n(.*?)(?=^##)", page, re.MULTILINE | re.DOTALL)
    assert section, "the page has no section on the guards"
    for table in re.findall(r"(?:^\|.*\n)+", section[1], re.MULTILINE):
        head, _, *rows = ([cell.strip() for cell in line.strip("|").split("|")] for line in table.splitlines())
        for column in (index for index, cell in enumerate(head) if WAVE_COLUMN in cell):
            found |= {guard for row in rows for guard in re.findall(r"\[`([a-z0-9_]+)`\]", row[column])}
    return found


def five_lists(
    registry: dict | None = None, listed: str = WAVE, page: str | None = None, code: set[str] | None = None
) -> dict[str, set[str]]:
    """This wave's ids as each of the five has them; an argument stands in for the live one."""
    page = DOC.read_text(encoding="utf-8") if page is None else page
    others = p_ids() | {guard for guard, *_ in fencing_rows()}
    return dict(
        zip(
            FIVE,
            (
                set(WAVE_GUARDS if registry is None else registry),
                {guard for guard, *_ in outside_rows(listed)},
                prose_ids(page) - others,
                wave_table_ids(page),
                (seam_calls() if code is None else code) - others,
            ),
            strict=True,
        )
    )


def five_differences(lists: dict[str, set[str]]) -> list[str]:
    return [
        f"{guard}: missing from {', '.join(lacking)}"
        for guard in sorted(set().union(*lists.values()))
        if (lacking := [name for name, ids in lists.items() if guard not in ids])
    ]


def without_id(source: str, guard: str) -> dict[str, set[str]]:
    """The five lists with `guard` planted as missing from the one called `source` alone."""
    if source == "registry":
        return five_lists(registry={one: shown for one, shown in WAVE_GUARDS.items() if one != guard})
    if source == "map":
        return five_lists(listed="\n".join(line for line in WAVE.strip().splitlines() if line.split()[0] != guard))
    if source == "code":
        asks = {name: text for name, text in seam_sources().items() if f'"{guard}"' in text}
        return five_lists(code=seam_calls({n: text.replace(f'"{guard}"', '"no_such_guard"') for n, text in asks.items()}))
    return five_lists(
        page="".join(
            line.replace(f"[`{guard}`]", f"`{guard}`") if listed == (source == "table") else line
            for line, listed in guards_table_lines(DOC.read_text(encoding="utf-8"))
        )
    )


def test_this_wave_s_five_lists_of_ids_are_one_set() -> None:
    lists = five_lists()

    assert all(lists.values())
    assert five_differences(lists) == []


@pytest.mark.parametrize("source", FIVE)
def test_an_id_missing_from_one_of_this_wave_s_five_lists_is_reported(source: str) -> None:
    wrong = {}
    for guard in WAVE_GUARDS:
        expected = [f"{guard}: missing from {source}"]
        if source == "code":  # the ask is still there, under a name no other list has
            expected.append("no_such_guard: missing from registry, map, section, table")
        reported = five_differences(without_id(source, guard))
        if sorted(reported) != sorted(expected):
            wrong[guard] = reported
    assert wrong == {}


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


def run_witness(node: str, request: pytest.FixtureRequest, failed: list[AssertionError] | None = None) -> None:
    """Call a witness with the fixtures of its own module, and pytest's for the rest.

    With `failed`, an assertion the witness itself fails is put there instead of propagating, and what
    a teardown raises after it is dropped. Nothing else is caught: a crash, a failed setup or a
    `pytest.fail` propagates either way.
    """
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
            # made outside the `try`: an assertion a fixture fails as it is set up is not the witness's
            arguments = {name: value_of(name) for name in inspect.signature(function).parameters}
            try:
                made = function(**arguments)
                if inspect.iscoroutine(made):
                    runner.run(made)
            except AssertionError as error:
                if failed is None:
                    raise
                failed.append(error)
        finally:
            for end in reversed(endings):
                try:
                    end()
                except Exception:
                    if not failed:
                        raise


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
