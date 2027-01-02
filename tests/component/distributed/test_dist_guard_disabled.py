"""F.2's disabled runs, rows 1 to 76 and the guards outside the table: each row's witness run again, under the same stimulus, with only
the row's guard (two where the row names two) switched off through the seam.

A run is a kill of the row only if the witness fails the one assertion nominated here for it, whose
message starts with the row's category, and every disabled decision was reached. The witness states
its milestones as assertions before the nominated one, so they held. Anything else is no kill: a
witness that passes, another assertion, and whatever is not an assertion of the witness's own (a crash,
a timeout, a failed setup, `pytest.fail`), which propagates and fails the run.

Rows 77 and 78 are the oracle controls: they disable nothing and are not run here.

The guards outside the table are run the same way, each witness also clean, and a kill counts only if
the guard was asked at the witness's nominated transition (``ralphd.testing.distfake.nominated``).
"""

from __future__ import annotations

import types

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller.guards import WAVE_GUARDS
from ralphd.dist.protocol import seam
from ralphd.testing.distfake import nominated
from tests.component.distributed import stores_agree
from tests.component.distributed.test_dist_guard_inventory import (
    MODULES,
    fencing_rows,
    outside_rows,
    run_witness,
    table_rows,
    wave_rows,
)

pytestmark = pytest.mark.component

# rows that share one assertion
A_RESUMED_GRANT = "J5: a resumed grant was accepted or renewed while another process held the run's lock"
ADMITTED_WHILE_PENDING = "J3: a command was admitted for a pending assignment"
CONTRADICTED_ENTRY = "J5: an entry the launcher's read contradicts was delivered and its run is not held"
UNPROVEN_TUPLE = "J5: a tuple that proves nothing was delivered and its run is not held"
HELD_ANSWERED = "J7: a held run's command was answered"
HOLDER_UNJUDGED = "drain: the holder seen is never judged"
CONTRADICTION_HOLDS = "J7: the contradiction holds the run"
NOT_REISSUED = "drain: the abort an earlier start marked was never sent"
UNHELD_REFUSAL = "J5: the worker refused a position and its run was never held"
CROSSED_REPORT = "J5: what another installation says of a run is taken as its own"

# F.2's row -> the assertion of its witness that the disabled guard fails
NOMINATED: dict[int, str] = {
    1: "J5: an uncertain tail was delivered as a history and its run is not held",
    2: "drain: a missing mark was read as 0 and the required hold was never raised",
    3: "J2: an event past the durable mark was taken",
    4: "J5: a hold with no evidence: the history was only not there yet",
    5: "J5: a gap past a settled history was delivered and its run is not held",
    6: "J5: a gap in the history was delivered and its run is not held",
    7: "J2: the committed history is no longer a prefix of the engine's",
    8: A_RESUMED_GRANT,
    9: A_RESUMED_GRANT,
    10: A_RESUMED_GRANT,
    11: "J3: a command was answered ok and never applied",
    12: ADMITTED_WHILE_PENDING,
    13: ADMITTED_WHILE_PENDING,
    14: "J3: a command was applied after its negative answer",
    15: "drain: nothing asks the worker for the answer of a settled run's command",
    16: "J3: a command binding did not stay as first committed",
    17: "J3: a finished record's abort read as never run",
    18: "J3: the abort that stopped the engine says it did not",
    19: "J3: the retried abort says it did not stop the engine",
    20: CONTRADICTED_ENTRY,
    21: CONTRADICTED_ENTRY,
    22: "J5: a frame the launcher's read contradicts was delivered and its run is not held",
    23: UNPROVEN_TUPLE,
    24: "J5: a second tuple was delivered and its run is not held",
    25: UNPROVEN_TUPLE,
    26: "J5: a run held by an earlier step has its tuple unjudged",
    27: "J5: an unlisted pair passes for ordinary",
    28: "drain: a refused start reaches no tuple, so its run never ends and is never held",
    29: HELD_ANSWERED,
    30: "J7: a held run's delivery was taken as accepted",
    31: HELD_ANSWERED,
    32: "J5: a stop cause was left out",
    33: "J5: an event past a settled history of a held run was delivered and its cause not recorded",
    34: "J7: a worker with no authority asked for a start under a hold",
    35: "J1: a start asked for with no authority since the worker started",
    36: HOLDER_UNJUDGED,
    37: "J5: the holder seen beside a completed record is never judged",
    38: HOLDER_UNJUDGED,
    39: "drain: a running run with no record is never settled or held",
    40: "J5: a pending completion's lost record is never judged",
    41: "J5: a settled assignment's orphan is never judged",
    42: "J5: a binding without its record is never reported",
    43: "J5: the contradiction holds the run",
    44: CONTRADICTION_HOLDS,
    45: CONTRADICTION_HOLDS,
    46: "J5: an older connection's manifest raised a hold",
    47: "J5: the changed payload passed for the assigned one",
    48: "J5: an impostor's manifest raised holds its delivery permits no cause for",
    49: "J5: a failed scan was read as a manifest with nothing in it",
    50: "J5: a hello older than a failed one was accepted",
    51: "J5: the header's cause was withdrawn with the scan",
    52: "J5: an unbound worker's records were judged",
    53: "J5: a welcome names another installation's run",
    54: "J5: a position the worker never produced trimmed",
    55: UNHELD_REFUSAL,
    56: UNHELD_REFUSAL,
    57: "drain: the lost abort never reached a launcher again",
    58: "drain: the parked abort never reached the launcher",
    59: NOT_REISSUED,
    60: NOT_REISSUED,
    61: "J5: cancelled while a process held the run",
    62: "J8: launch authority was sent after the abort was bound",
    63: "J5: an unmatched exit was taken for an end",
    64: "J1: the assignment was spawned twice",
    65: "J5: a record running again after its completion is never judged",
    66: "J5: a later epoch's holder is read for the ended record",
    67: "J5: a read taken in passing holds the run",
    68: "J6: an engine that ran has the verdict of one that never started",
    69: "J5: the worker's own running engine holds its run",
    70: "J4: a later epoch was issued with no verdict of its predecessor",
    71: "drain: run-2's answer never applied",
    72: "drain: run-2's assignment never reached its worker",
    73: CROSSED_REPORT,
    74: CROSSED_REPORT,
    75: CROSSED_REPORT,
    76: "J5: another installation's assignment is counted as missing",
}
# row 72 has a second witness, its command frame: the assertion that one fails
NOMINATED_COMMAND_FRAME = "drain: run-2's command never reached its worker"

# the guards outside the table: (guard, variant of its witness) -> the assertion the disabled guard fails
NOMINATED_OUTSIDE: dict[tuple[str, str], str] = {
    ("abort_needs_live_link", "three_refusals"): "refusal: an abort was not refused abort_unavailable_offline, abort_not_accepted, already_finished",
    ("codec_before_compare", "repeated_key"): "refusal: a frame the codec refuses was not classified codec",
    ("command_refused_offline", "no_link"): "refusal: a command for an offline node was not refused node_unreachable",
    ("owner_check", "second_job"): "refusal: a second job for a run was not refused run_owned",
    ("run_root_binding", "another_marker"): "refusal: a launcher of another run root was not refused launcher_mismatch",
    ("welcome_catalogue_check", "other_catalogue"): "refusal: a welcome of another catalogue was not refused catalogue_mismatch",
    ("worker_locked", "second_worker"): "refusal: a second worker on a state directory was not refused worker_locked",
    ("event_ack_recovery", "lost_acks"): "drain: a lost event ack was never recovered",
    ("resend_only_if_assignable", "held_run_reported_pending"): "J1: launch authority was sent for the assignment of a held run",
    ("send_revalidates", "held_before_the_send"): "J1: launch authority was sent after its run was held",
    ("link_order", "unequal_repeat"): "J2: the committed history is no longer a prefix of the engine's events",
    ("prefix_verified_before_send", "broken_chain"): "J2: an event was committed under a mark that does not verify it",
    ("unfinished_is_final", "applied_before_a_restart"): "J3: a command the engine applied was answered as one that never was",
    ("abort_effect_per_id", "second_abort"): "J3: a second abort id acted on the engine the first one had signalled",
    ("epoch_check", "older_epoch"): "J3: an engine applied a command of another epoch",
    ("welcome_binding", "command_before_the_binding"): "J3: a command was admitted by a worker bound to no catalogue",
    ("resume_needs_verdict", "running_run"): "J4: a later epoch was issued with no verdict of its predecessor",
    ("lock_held_across_decision", "holder_during_the_decision"): "J5: `cancelled` was written while another process held the run's lock",
    ("record_equality", "assignment"): "J5: an assignment of another job passed for the committed one",
    ("record_equality", "binding"): "J5: a binding with other arguments passed for the committed one",
    ("record_equality", "target"): "J5: a result naming another run than its binding was taken for the binding's",
    ("record_equality", "event"): "J5: other content at a committed position passed for the committed event",
    ("record_equality", "tuple"): "J5: a tuple of another outcome passed for the committed one",
    ("manifest_digest_check", "wrong_digest"): "J5: a manifest whose digest does not verify raised what its delivery cannot prove",
    ("other_root_is_copy", "lock_under_another_root"): "J5: a lock held under another run root was delivered and its run is not held conflicting_copy",
    ("final_not_below_buffered", "tuple_below_the_buffer"): "J5: a final below the buffered events was delivered and its run is not held",
    ("launcher_scoped", "another_launcher_beside_it"): "J5: a launcher's start raised a hold on the run of the launcher beside it",
    ("launcher_probe_serialized", "query_during_a_decision"): "J5: the launcher's own decision lock was read as a holder and holds the run",
    ("failed_scan_header_only", "unstable_reading"): "J5: a failed scan's hello carries entries of what it could not read",
    ("launcher_start_reconcile", "engine_succeeded_across_a_restart"): "J6: an engine that succeeded across a launcher restart has another verdict",
    ("pidfd_signal", "pid_reused"): "J6: an engine that no signal of the launcher reached has the verdict of an aborted one",
    ("completion_built_from_evidence", "engine_running"): "J6: a completion built while its engine ran became a verdict of what the engine did not do",
    ("holds_never_lift", "two_frames_of_a_held_run"): "J7: a held run's hold was lifted and the run gained a position",
    ("stop_admission", "frame_under_the_stop"): "J7: a run gained a position under the stop",
    ("stop_terminal", "frame_under_the_stop"): "J7: the stop was lifted by a frame of clean evidence",
}


# this wave's guards, an inventory of their own: (guard, variant of its witness) -> the assertion the
# disabled guard fails
NOMINATED_WAVE: dict[tuple[str, str], str] = {
    ("key_current_at_admission", "a_key_changed_after_proceed"):
        "refusal: a hello whose connection's opening no longer holds was not refused node_key_not_current",
    ("mismatch_reaches_the_stop", "another_catalogue"):
        "J7: a worker of another catalogue that proved its key did not reach the stop",
    ("promote_only_proven", "a_welcome_without_a_key"):
        "key: a welcome of a link the candidate did not open made it the current key",
    **{
        ("token_withheld_on_mismatch", variant):
            "refusal: a join met by another catalogue sent its token and was not refused catalogue_mismatch"
        for variant in ("another_than_the_token_s", "another_than_the_bound_one")
    },
    ("dead_candidate_replaced", "a_candidate_revoked_since"):
        "drain: a new token with join did not bring a node with a dead candidate back",
    ("one_open_token", "a_second_token"):
        "refusal: a token that a newer one replaced was not refused enrolment_token_revoked",
    ("key_change_closes_tokens", "a_first_key_by_register"):
        "refusal: a token issued before the node's key changed was not refused enrolment_token_revoked",
    ("key_change_closes_tokens", "a_revocation"):
        "refusal: a token open at a revocation was not refused enrolment_token_revoked",
    ("enrol_atomic", "two_enrols_with_one_token"):
        "refusal: the second of two enrols with one token was not refused enrolment_token_used",
    ("dead_key_stays_dead", "a_replaced_key_offered_again"):
        "refusal: a dead key offered again was not refused key_not_acceptable",
    ("key_change_ends_link", "a_replacement_by_enrol"):
        "refusal: a frame of the link a key change ended was applied and not refused stale",
    ("key_change_ends_link", "a_revocation"):
        "refusal: a frame of the link a revocation ended was applied and not refused stale",
    ("offloopback_needs_node_key", "wildcard_and_proxy"):
        "refusal: a worker listener another machine could reach was not refused worker_listener_needs_keys",
    ("no_plaintext_off_loopback", "every_way_off_loopback"):
        "refusal: a plain ws:// dial off loopback sent bytes or was not refused plaintext_off_loopback",
    ("no_plaintext_off_loopback", "a_client_s_request"):
        "refusal: a client's plain http:// request off loopback sent bytes or was not refused plaintext_off_loopback",
    ("token_stays_with_context", "another_url_than_the_context_s"):
        "leak: a context's token was sent to a URL that is not the context's",
    ("opening_always_fits", "one_byte_past_the_bound"):
        "refusal: a frame of the opening above 4,096 bytes was not refused opening_too_long",
    **{
        ("private_directories", variant):
            "refusal: a directory open to others or another user's was not refused directory_not_private"
        for variant in (
            "controller_catalogue", "controller_admin_socket", "worker_state", "worker_run_root",
            "worker_launcher_socket", "launcher_socket", "launcher_run_root",
        )
    },
    ("node_names_are_bounded", "a_byte_too_long"): "refusal: a name of 256 bytes was not refused bad_request",
    ("oversize_notice_is_fixed_size", "a_header_over_the_limit"):
        "refusal: a hello over the limit was not replaced by a notice and refused manifest_too_large",
    ("oversize_evidence_kept", "a_position_left_out"):
        "J7: a position ahead of the catalogue's, left out of a notice, never reached the stop",
    ("audit_with_write", "a_row_that_cannot_be_written"):
        "audit: a write whose audit row could not be written took effect",
    ("request_bound_once", "another_run"):
        "refusal: a bound id used for another request was not refused command_id_reused",
    ("retry_same_principal", "another_principal"):
        "refusal: another principal's reuse of a bound id was not refused command_id_reused",
    ("no_wider_delegation", "a_narrowed_creator"):
        "refusal: a creator granting actions it lacks was not refused not_allowed",
    ("upgrade_needs_drain", "queued_run"):
        "refusal: b1's undrained catalogue was not refused upgrade_needs_drain",
    ("authorized_is_performed", "a_verb_of_another_action"):
        "audit: a write performed another action than the one it was authorized for and is audited as",
    ("unlisted_route_refused", "a_verb_without_an_action"):
        "refusal: a start with a verb that names no action was not refused unlisted_route",
    ("no_token_per_restart", "a_restart_after_the_mark"):
        "mint: a start after the first-admin mark made another token",
    ("one_credential", "an_invalid_token"):
        "refusal: an invalid credential was not refused invalid",
    ("socket_needs_principal", "a_line_without_a_token"):
        "refusal: a line without a token was not refused credential_required",
    ("authority_at_commit", "a_revocation_before_the_write"):
        "refusal: a write whose token was revoked after it authenticated was not refused revoked",
    ("judged_in_one_step", "a_stop_before_the_write"):
        "J7: a job was submitted under a stop that committed before its write",
    ("refused_dials_are_bounded", "a_name_again_and_one_name_too_many"):
        "refusal: a node_unknown dial wrote a disconnect row past the bounds of the history",
    ("service_changes_nothing", "under_a_hold_and_the_stop"):
        "service: a frame of the run service took the ledger lock",
    ("service_passes_the_backlog", "two_grants_and_a_cancel"):
        "service: two equal grants and a cancel were not each applied once behind a blocked handler",
    ("credit_conserved", "a_frame_its_client_has_not_taken"):
        "service: the credit account does not balance with a frame its client has not taken",
    ("credit_bounds_sender", "a_frame_past_its_credit"):
        "service: a data frame past its call's credit did not end the link",
    ("credit_reserved_per_call", "every_other_call_full"):
        "service: a new call found no frame of its own with every other call full",
    ("credit_freed_when_consumed", "an_end_ahead_of_a_slow_client"):
        "service: an ending ahead of a slow client did not leave what it holds charged",
    ("unsent_open_is_bounded", "a_writer_that_never_takes_the_open"):
        "service: an open no writer took was not disposed of at the call limit",
    ("cancel_is_bounded", "a_cancel_never_answered"):
        "service: a cancel not answered within the call limit did not end the link",
    ("call_limit_covers_heartbeat", "a_limit_under_the_deadline"):
        "service: a call limit shorter than heartbeat_deadline did not refuse the start",
    ("abandoned_call_is_disposed", "a_client_that_leaves_a_stream"):
        "service: a stream its client left was not given one cancel with its buffer freed",
    ("call_ends_once", "a_cancel_behind_a_queued_end"):
        "service: a cancel behind a queued end got a second answer",
    ("control_before_bulk", "a1_frames_beside_a_waiting_call"):
        "service: a waiting call's frame did not wait behind a1's frames",
    ("bulk_not_starved", "a_call_behind_a_long_row"):
        "service: a waiting call's frame did not go after a row of a1's frames",
    ("endings_do_not_queue", "a_cancel_behind_a_waiting_queue"):
        "service: the answer to a cancel or the pair of an ending waited behind the queues",
    ("hung_read_keeps_its_thread", "four_hung_reads_cancelled"):
        "service: a fifth call got a thread that four hung reads keep",
    ("disk_read_is_bounded", "a_hung_read"):
        "service: a hung read did not end its call busy at half the call limit",
    ("path_confined", "links_and_names_out_of_an_operation_s_files"):
        "service: a file outside the operation's own was served",
    ("last_byte_waits_for_end", "an_error_after_the_last_data_frame"):
        "service: a cut body was passed off as whole",
    ("log_end_is_proven", "files_that_look_whole_under_a_live_record"):
        "service: an epoch's log was said to be complete without proof",
    ("stream_resumes_exactly", "a_restart_from_the_first_piece_of_a_record"):
        "service: a restart from a message's id did not give the rest",
    ("stall_is_blocked_output", "an_idle_and_an_offline_stream"):
        "service: a stream with nothing waiting was dropped as stalled",
    ("late_error_is_for_its_epoch", "not_recorded_behind_a_resume"):
        "service: an earlier epoch's not_recorded ended the follower",
    ("history_unavailable_is_said", "a_read_of_a_run_whose_node_is_away"):
        "service: a history read's 503 did not say that the history is unavailable",
}

# the guards of the journal and of fencing, in the same columns
NOMINATED_FENCING: dict[tuple[str, str], str] = {
    ("authority_completes_records", "an_acceptance_whose_record_was_never_written"):
        "J1: an inventory lacked what a write of the authority directory said",
    ("needed_file_fails_scan", "a_damaged_fence_of_a_pending_record"):
        "J1: an inventory passed although a needed file could not be read",
    ("need_ends", "a_damaged_fence_of_finished_records"):
        "J1: a file of a finished record failed an inventory",
    ("barred_acceptance_needs_file", "a_damaged_fence_that_barred_a_resume"):
        "J1: an inventory passed although a file had barred an acceptance",
    ("authority_lock", "a_permit_consumed_during_a_request"):
        "J1: a consumed permit was overwritten",
    ("refusal_one_write", "a_retirement_cut_at_its_first_durable_change"):
        "J1: a permit of a named assignment counted after a durable change of a retirement",
    ("stop_owed", "a_new_launcher_after_the_stop_was_sent"):
        "J1: a new launcher was not told the stop that is owed",
    ("permit_consumed_once", "a_new_request_after_the_engine_was_started"):
        "J1: a new request was made for an assignment whose engine had been started",
    ("spawn_checks_refusals", "an_abort_stored_before_the_commit"):
        "J1: an engine was started for a refused assignment",
    ("request_bound", "an_old_commit_after_a_new_number"):
        "J1: an engine was started for a request that had been replaced",
    ("unfinished_stop_goes_on", "a_launcher_that_died_before_the_signal"):
        "J1: an engine that an unfinished stop had not reached was left running",
    ("request_number", "a_restart_between_two_grants"):
        "J1: a request number was used twice",
    ("unread_permit_never_unconsumed", "a_damaged_permit_at_a_new_grant"):
        "J1: a request was made over a permit that counts as consumed",
    ("unread_authority_bars", "a_damaged_refusal_at_a_grant"):
        "J1: a request was made although a refusal could not be read",
    ("listing_never_proves_absence", "a_refusal_beside_a_replacement"):
        "J1: a request followed from a refusal that a listing missed",
    ("authority_outside_run", "a_run_that_empties_its_directory"):
        "J1: what a run did to its own directory let a settled epoch be accepted",
    ("epoch_floor", "a_settled_epoch_after_a_later_one"):
        "J1: an assignment of a settled epoch was accepted",
    ("current_connection_only", "accepted_on_the_old_connection"):
        "J1: an accepted that came on an earlier connection was journalled",
    ("current_connection_only", "data_on_the_old_connection"):
        "service: a data frame of an earlier connection reached a call of the current one",
    ("current_connection_only", "assignment_of_the_old_link"):
        "J1: an assignment of an earlier link was taken on the current one",
    ("classify_before_write", "a_torn_tail_beside_a_missing_catalogue"):
        "refusal: a start refused catalogue_missing changed what it found",
    ("unreadable_mark_refuses", "init_beside_a_damaged_mark"):
        "refusal: a damaged mark was taken for no mark, not refused mark_unreadable",
    ("crash_never_refuses", "a_kill_ahead_of_the_mark"):
        "refusal: a start refused mark_behind after what a kill leaves",
    ("predecessor_fits", "a_catalogue_the_last_entry_does_not_fit"):
        "refusal: a catalogue that the last entry does not fit was not refused catalogue_old",
    ("offline_same_table", "a_rolled_back_journal"):
        "refusal: the offline tool did not refuse journal_rolled_back",
    ("format_value_read", "b1s_mark_beside_an_unfinished_record"):
        "refusal: b1's undrained state directory was not refused upgrade_needs_drain",
    ("controller_time", "a_wall_clock_set_back"):
        "drain: a wall clock set back left a stored expiry undue after its grace had passed",
    ("journal_lock", "a_second_controller_on_the_journal"):
        "refusal: a second controller on the journal was not refused controller_locked",
    ("journal_first", "a_kill_where_the_mark_is_replaced"):
        "drain: a kill at the commit point left stores that no start takes",
    ("journal_repeats_catalogue", "counted_refusals_between_changes"):
        "drain: after counted refusals between counted changes, the journal does not repeat the catalogue",
    ("mark_before_effect", "two_changes_and_their_frames"):
        "drain: frames were sent of changes that the mark does not count",
    ("no_credential_journalled", "a_token_made_through_the_ledger"):
        "leak: the journal holds a token's digest",
    ("tried_before_journal", "a_change_the_catalogue_refuses"):
        "drain: a change that the catalogue refuses reached the journal, and no start takes the stores",
    ("second_change_fatal", "a_second_decision_that_raises"):
        "drain: a second change failed and the controller ran on, the frames of the first never sent",
}


def kill_problems(
    category: str, guards: list[str], nominated: str, failed: list[AssertionError], bypassed: dict[str, int]
) -> list[str]:
    """Why a disabled run is no kill of its row (empty: it is one)."""
    found = [f"the decision of {guard} was not reached disabled" for guard in guards if not bypassed.get(guard)]
    if not failed:
        return [*found, "the witness passed"]
    said = str(failed[0]).partition("\n")[0]
    if not nominated.startswith(f"{category}: "):
        found.append(f"the nominated assertion is not one of {category}: {nominated}")
    if said != nominated:
        found.append(f"another assertion failed: {said}")
    return found


# the witnesses whose broken run is a journal and a catalogue that disagree
LEAVES_STORES_DISAGREEING = (
    "[second_binding]", "[two_results]", "[counted_refusals_between_changes]", "[a_change_the_catalogue_refuses]",
)


def disabled_run(guards: list[str], node: str, request: pytest.FixtureRequest) -> list[AssertionError]:
    """What the witness at `node` fails with `guards` disabled."""
    seam.reset_hits()
    failed: list[AssertionError] = []
    if node.endswith(LEAVES_STORES_DISAGREEING):
        stores_agree.CURRENT.breaks_on_purpose()
    with seam.disabled(*guards):
        run_witness(node, request, failed)
    return failed


def f2_rows() -> list[tuple[int, list[str], str, str]]:
    """The inventory's table witnesses, each under its F.2 row number: row 72 has two, its event one
    and then its command one."""
    numbers = [*range(1, 73), *range(72, 77)]
    return [(row, *witness) for row, witness in zip(numbers, table_rows(), strict=True)]


def rows() -> list:
    found, seen = [], set()
    for row, guards, category, node in f2_rows():
        variant = node.rpartition("[")[2].rstrip("]")
        if row in seen:
            nominated, variant = NOMINATED_COMMAND_FRAME, f"{variant}-command"
        else:
            nominated = NOMINATED[row]
        seen.add(row)
        found.append(pytest.param(guards, category, node, nominated, id=f"row{row:02d}-{variant}"))
    return found


@pytest.mark.parametrize("guards, category, node, nominated", rows())
def test_disabled_guard_is_killed(
    guards: list[str], category: str, node: str, nominated: str, request: pytest.FixtureRequest
) -> None:
    failed = disabled_run(guards, node, request)

    assert kill_problems(category, guards, nominated, failed, seam.bypassed()) == []


def outside() -> list:
    found = []
    for guard, category, codes, node in outside_rows():
        variant = node.rpartition("[")[2].rstrip("]")
        nominated_at = NOMINATED_OUTSIDE[guard, variant]
        found.append(pytest.param(guard, category, codes, node, nominated_at, id=f"{guard}-{variant}"))
    return found


@pytest.mark.parametrize("guard, category, codes, node, expected", outside())
def test_disabled_guard_outside_the_table_is_killed(
    guard: str, category: str, codes: tuple[str, ...], node: str, expected: str, request: pytest.FixtureRequest
) -> None:
    nominated.reset()
    failed = disabled_run([guard], node, request)

    assert kill_problems(category, [guard], expected, failed, seam.bypassed()) == []
    assert guard in nominated.asked(), f"{guard} was not reached at the nominated transition"


@pytest.mark.parametrize("guard, category, codes, node, expected", outside())
def test_the_witness_outside_the_table_passes_with_its_guard(
    guard: str, category: str, codes: tuple[str, ...], node: str, expected: str, request: pytest.FixtureRequest
) -> None:
    seam.reset_hits()
    nominated.reset()
    run_witness(node, request)

    assert guard in nominated.asked() and not seam.bypassed()
    assert [code for code in codes if code != "codec" and code not in expected] == []


def test_every_guard_outside_the_table_has_its_nomination_in_its_category() -> None:
    rows_of = {(guard, node.rpartition("[")[2].rstrip("]")): category for guard, category, _, node in outside_rows()}
    assert set(rows_of) == set(NOMINATED_OUTSIDE)
    assert [key for key, category in rows_of.items() if not NOMINATED_OUTSIDE[key].startswith(f"{category}: ")] == []
    assert len({guard for guard, _ in rows_of}) == 31


def wave() -> list:
    found = []
    for listed, nominations in ((wave_rows(), NOMINATED_WAVE), (fencing_rows(), NOMINATED_FENCING)):
        for guard, category, codes, node in listed:
            variant = node.rpartition("[")[2].rstrip("]")
            found.append(
                pytest.param(guard, category, codes, node, nominations[guard, variant], id=f"{guard}-{variant}")
            )
    return found


@pytest.mark.parametrize("guard, category, codes, node, expected", wave())
def test_disabled_guard_of_this_wave_is_killed(
    guard: str, category: str, codes: tuple[str, ...], node: str, expected: str, request: pytest.FixtureRequest
) -> None:
    nominated.reset()
    failed = disabled_run([guard], node, request)

    assert kill_problems(category, [guard], expected, failed, seam.bypassed()) == []
    assert guard in nominated.asked(), f"{guard} was not reached at the nominated transition"


@pytest.mark.parametrize("guard, category, codes, node, expected", wave())
def test_the_witness_of_this_wave_passes_with_its_guard(
    guard: str, category: str, codes: tuple[str, ...], node: str, expected: str, request: pytest.FixtureRequest
) -> None:
    seam.reset_hits()
    nominated.reset()
    run_witness(node, request)

    assert guard in nominated.asked() and not seam.bypassed()
    assert [code for code in codes if code not in expected] == []


def test_every_guard_of_this_wave_has_its_nomination_in_its_category() -> None:
    rows_of = {(guard, node.rpartition("[")[2].rstrip("]")): category for guard, category, _, node in wave_rows()}
    assert set(rows_of) == set(NOMINATED_WAVE)
    assert {guard for guard, _ in rows_of} == set(WAVE_GUARDS)
    assert [key for key, category in rows_of.items() if not NOMINATED_WAVE[key].startswith(f"{category}: ")] == []


def test_every_row_from_1_to_76_has_its_nomination_in_its_category() -> None:
    assert sorted(NOMINATED) == list(range(1, 77))
    said = [(row.values[1], row.values[3], row.id) for row in rows()]
    assert [name for category, nominated, name in said if not nominated.startswith(f"{category}: ")] == []
    assert sorted({row for row, guards, _, _ in f2_rows() if len(guards) == 2}) == [25, 30]


def test_the_rows_are_numbered_as_f2_numbers_them() -> None:
    variants: dict[int, list[str]] = {}
    for row, _, _, node in f2_rows():
        variants.setdefault(row, []).append(node.partition("::")[0] + " " + node.rpartition("[")[2].rstrip("]"))
    assert variants[40] == ["test_dist_guards_evidence.py completion_pending"]
    assert variants[72] == [
        "test_dist_guards_events.py invalid_frame",
        "test_dist_guards_commands.py invalid_frame",
    ]
    assert variants[73] == ["test_dist_guards_evidence.py crossed_result"]
    assert variants[76] == ["test_dist_guards_evidence.py cross_counted"]


@pytest.mark.parametrize(
    "said, bypassed, reported",
    [
        (None, 1, "the witness passed"),
        ("J5: the nominated one\nassert False", 0, "was not reached disabled"),
        ("J5: another one\nassert False", 1, "another assertion failed"),
        ("assert False", 1, "another assertion failed"),
    ],
    ids=["passed", "not_reached", "other_assertion", "unnamed_assertion"],
)
def test_what_is_no_kill_is_reported(said: str | None, bypassed: int, reported: str) -> None:
    failed = [] if said is None else [AssertionError(said)]

    (problem,) = kill_problems("J5", ["a_guard"], "J5: the nominated one", failed, {"a_guard": bypassed})

    assert reported in problem


def test_a_nomination_outside_the_category_is_no_kill() -> None:
    (problem,) = kill_problems("J5", ["a_guard"], "J3: it", [AssertionError("J3: it")], {"a_guard": 1})

    assert "not one of J5" in problem


def test_each_of_two_guards_must_be_reached() -> None:
    (problem,) = kill_problems("J5", ["one", "two"], "J5: it", [AssertionError("J5: it")], {"one": 1})

    assert "of two" in problem


def crashes() -> None:
    raise RuntimeError("a crash")


def times_out() -> None:
    pytest.fail("Timeout")


def never_set_up(broken) -> None:
    raise NotImplementedError


@pytest.fixture
def broken():
    raise AssertionError("J5: a failed setup")


@pytest.mark.parametrize(
    "function, raised",
    [(crashes, RuntimeError), (times_out, pytest.fail.Exception), (never_set_up, AssertionError)],
    ids=["crash", "timeout", "setup_failure"],
)
def test_what_is_not_the_witness_s_own_assertion_propagates(
    function, raised, request: pytest.FixtureRequest, monkeypatch
) -> None:
    monkeypatch.setitem(MODULES, "test_planted", types.SimpleNamespace(test_it=function, broken=broken))
    failed: list[AssertionError] = []

    with pytest.raises(raised):
        run_witness("test_planted.py::test_it", request, failed)

    assert failed == []
