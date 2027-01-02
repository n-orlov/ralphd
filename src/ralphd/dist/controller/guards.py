"""The guard inventory (PRD F.2): every guard of section P, its witnesses and the category each
fails in when the guard is disabled.

A guard is an enforcement decision switched through `ralphd.dist.protocol.seam`. `GUARDS` maps its
id to one `Witness` per deterministic scenario:

* a guard of F.2's table has one witness per row that names it, the test
  `test_guard_<guard>[<variant>]` (a row naming two guards is listed under both);
* any other guard has one such test of its own, `record_equality` one for each record kind its
  equality functions compare.

A `category` is what a kill of the guard shows: an invariant ``J1`` to ``J8``, ``drain`` for the
drain contract, ``audit`` for a write without its audit row or under one that names another
action, ``mint`` for a start that makes a credential it must not, ``key`` for a worker that takes a
key no controller has accepted, ``leak`` for a credential sent to a controller it was not meant for,
``service`` for a rule of the run service that does not hold (a frame of
it reaches the ledger or waits behind the worker's handler, a call's deadline, disposal or single ending
does not apply, or a link's credit account does not balance,
bound its sender or keep a frame for every call, the writer's order on the shared connection does
not hold, or a history operation serves a file that is not one of its own, or a stream's message has an id that does
not resume after it), or ``refusal``, whose `codes` are the refusals the guard gives (``codec`` is the
classification of a frame the codec refuses, ``stale`` that of a frame of a link that is no longer
the node's).

The guards of the authenticated controller (ids of the v1.0-b1 contract) are an inventory of their
own, `WAVE_GUARDS`, beside `P_GUARDS`: each has witnesses of the same form and the same categories. Those of
the journal and of the fencing of launches are a third, `FENCING_GUARDS`. `GUARDS` holds all three.

This module is data. Nothing in the package reads it, and it names tests without importing them.
"""

from __future__ import annotations

from typing import NamedTuple

REFUSAL = "refusal"
DRAIN = "drain"
AUDIT = "audit"  # a write took effect without its audit row, or under another action's (PRD B.1, B.7)
MINT = "mint"  # a start made a credential that it must not (PRD B.6)
KEY = "key"  # a worker took as current a key that the controller had not accepted (PRD C.1)
LEAK = "leak"  # a credential went where it must not: to another controller (PRD G.1), into the journal (P.2.5)
# a rule of the run service did not hold: a frame of it took a1's path (E.1), a link's credit account did
# not balance, a call's deadline, disposal or one ending did not apply (E.2), or the shared connection's
# writer let one kind of frame take another's place (E.3), or an operation served another file (E.4)
SERVICE = "service"
CATEGORIES: tuple[str, ...] = (
    "J1", "J2", "J3", "J4", "J5", "J6", "J7", "J8", DRAIN, REFUSAL, AUDIT, MINT, KEY, LEAK, SERVICE
)


class Witness(NamedTuple):
    node: str  # module::function[variant], the module being under tests/component/distributed/
    category: str  # one of CATEGORIES
    codes: tuple[str, ...] = ()  # of the refusal category alone


def _row(module: str, guard: str, variant: str, category: str, function: str = "") -> Witness:
    name = function or f"test_guard_{guard}"
    return Witness(f"test_dist_guards_{module}.py::{name}[{variant}]", category)


def _refusal(guard: str, variant: str, *codes: str) -> Witness:
    return _row("refusals", guard, variant, REFUSAL)._replace(codes=codes)


# rows 25 and 30 name two guards
_NULL_EVIDENCE = _row("completion", "tuple_validated", "null_evidence_wrong_outcome", "J5")
_LOST_ACCEPTANCE = _row("completion", "causes_before_apply", "lost_acceptance_then_null_evidence", "J7")

P_GUARDS: dict[str, tuple[Witness, ...]] = {
    # ---- F.2's table ---------------------------------------------------------------------------
    "abort_bars_launch": (_row("abort", "abort_bars_launch", "controller_restart", "J8"),),
    "abort_reissued_at_start": (_row("abort", "abort_reissued_at_start", "parked_abort", DRAIN),),
    "abort_request_retried": (_row("abort", "abort_request_retried", "abort_lost", DRAIN),),
    "ack_range_check": (_row("events", "ack_range_check", "ack_above", "J5"),),
    "ack_refusal_reported": (
        _row("events", "ack_refusal_reported", "ack_above_holds", "J5"),
        _row("events", "ack_refusal_reported", "welcome_position_above", "J5"),
    ),
    "answer_from_evidence": (_row("commands", "answer_from_evidence", "premature_ok_at_forward", "J3"),),
    "causes_before_apply": (
        _LOST_ACCEPTANCE,
        _row("commands", "causes_before_apply", "result_conflict", "J7"),
    ),
    "command_admission": (
        _row("commands", "command_admission", "never_spawned", "J3"),
        _row("commands", "command_admission", "matched_still_pending", "J3"),
    ),
    "command_state_at_send": (_row("commands", "command_state_at_send", "authority_ends_before_send", DRAIN),),
    "dispose_refused_frames": (_row("commands", "dispose_refused_frames", "held_frame", DRAIN),),
    "hello_newer_only": (_row("events", "hello_newer_only", "older_link", "J5"),),
    "durable_negative_answer": (_row("commands", "durable_negative_answer", "lost_superseded", "J3"),),
    "end_link_on_dead_frame": (
        _row("events", "end_link_on_dead_frame", "invalid_frame", DRAIN),
        _row("commands", "end_link_on_dead_frame", "invalid_frame", DRAIN),
    ),
    "entry_agrees_with_launcher": (
        _row("completion", "entry_agrees_with_launcher", "wrong_outcome", "J5"),
        _row("completion", "entry_agrees_with_launcher", "never_started_flipped", "J5"),
        _NULL_EVIDENCE,
        _LOST_ACCEPTANCE,
    ),
    "every_entry_cause": (_row("evidence", "every_entry_cause", "wrong_outcome_and_intruder", "J5"),),
    "evidence_logged_before_send": (
        _row("worker", "evidence_logged_before_send", "worker_death_before_hello_holder_releases", DRAIN),
    ),
    "failed_scan_counts_attempt": (_row("manifest", "failed_scan_counts_attempt", "watermark", "J5"),),
    "final_mark_equals_source": (_row("completion", "final_mark_equals_source", "death_before_mark", "J5"),),
    "finished_record_answer": (_row("abort", "finished_record_answer", "abort_after_finish", "J3"),),
    "first_binding_needs_empty_manifest": (
        _row("manifest", "first_binding_needs_empty_manifest", "unbound_with_entries", "J5"),
    ),
    "first_tuple_final": (_row("completion", "first_tuple_final", "second_tuple", "J5"),),
    "frame_agrees_with_launcher": (_row("completion", "frame_agrees_with_launcher", "finished_frame", "J5"),),
    "header_before_withdrawal": (_row("manifest", "header_before_withdrawal", "header_precedes", "J5"),),
    "held_evidence_still_judged": (
        _row("resume", "held_evidence_still_judged", "history_conflict_under_hold", "J5"),
    ),
    "hold_admission": (_row("abort", "hold_admission", "abort_result_under_hold", "J7"),),
    "id_bound_once": (_row("commands", "id_bound_once", "second_binding", "J3"),),
    "impostor_refused": (_row("assignment", "impostor_refused", "impostor_hello", "J5"),),
    "ingest_within_mark": (_row("events", "ingest_within_mark", "ingest_before_mark_fsync", "J2"),),
    "ledger_atomic": (_row("assignment", "ledger_atomic", "dispatch_race", "J4"),),
    "live_vs_completion_pending": (_row("evidence", "live_vs_completion_pending", "live_record", "J5"),),
    "live_vs_never_started": (_row("evidence", "live_vs_never_started", "live_then_cancelled", "J6"),),
    "lock_read_by_holder": (_row("resume", "lock_read_by_holder", "later_epoch_holder", "J5"),),
    "log_every_foreign_lock": (_row("worker", "log_every_foreign_lock", "pending_lock_lost_hello", DRAIN),),
    "manifest_self_consistent": (
        _row("manifest", "manifest_self_consistent", "pending_beside_finished_tuple", "J5"),
        _row("manifest", "manifest_self_consistent", "two_final_tuples", "J7"),
        _row("manifest", "manifest_self_consistent", "two_results", "J7"),
    ),
    "mark_required": (_row("completion", "mark_required", "empty_source_no_mark", DRAIN),),
    "missing_check_own_only": (_row("evidence", "missing_check_own_only", "cross_counted", "J5"),),
    "missing_record_after_tuple": (
        _row("evidence", "missing_record_after_tuple", "completion_pending", "J5"),
    ),
    "missing_record_holds": (_row("evidence", "missing_record_holds", "running", DRAIN),),
    "never_started_tuple": (_row("completion", "never_started_tuple", "invalid_payload_refusal", DRAIN),),
    "no_start_without_frame": (
        _row("assignment", "no_start_without_frame", "pending_under_hold", "J7"),
        _row(
            "assignment", "no_start_without_frame", "restart_starts_pending", "J1",
            function="test_guard_no_start_without_frame_restart",
        ),
    ),
    "nothing_above_final": (_row("completion", "nothing_above_final", "event_after_settlement", "J2"),),
    "observation_beside_any_record": (
        _row("evidence", "observation_beside_any_record", "intruder_after_finished", "J5"),
    ),
    "orphan_command_entries": (_row("evidence", "orphan_command_entries", "orphan_entry", "J5"),),
    "owned_by_reporter": (
        _row("evidence", "owned_by_reporter", "crossed_result", "J5"),
        _row("evidence", "owned_by_reporter", "foreign_assignment_entry", "J5"),
        _row("evidence", "owned_by_reporter", "foreign_completion", "J5"),
    ),
    "payload_digest_check": (_row("manifest", "payload_digest_check", "changed_payload", "J5"),),
    "probe_before_never_started": (
        _row("abort", "probe_before_never_started", "holder_before_cancel_probe", "J5"),
    ),
    "readopt_pending_live": (_row("worker", "readopt_pending_live", "pending_with_live_engine", "J5"),),
    "reissue_every_start": (
        _row("abort", "reissue_every_start", "lost_across_second_crash", DRAIN),
        _row(
            "abort", "reissue_every_start", "launcher_then_crash", DRAIN,
            function="test_guard_reissue_every_start_after_a_launcher_restart",
        ),
    ),
    "retry_keeps_command_id": (_row("abort", "retry_keeps_command_id", "retry_drops_id", "J3"),),
    "scan_until_stable": (_row("worker", "scan_until_stable", "launcher_lock_race", "J5"),),
    "seq_gap_is_contradiction": (
        _row("completion", "seq_gap_is_contradiction", "gap_beyond_settled_final", "J5"),
        _row("events", "seq_gap_is_contradiction", "gap", "J5"),
    ),
    "settled_orphan_record_missing": (
        _row("evidence", "settled_orphan_record_missing", "identical_orphan", "J5"),
    ),
    "signal_proves_abort": (_row("abort", "signal_proves_abort", "signalled_without_exit_record", "J3"),),
    "source_before_identity": (_row("events", "source_before_identity", "live_before_source", "J5"),),
    "starting_before_spawn": (_row("launcher", "starting_before_spawn", "no_wal_double_spawn", "J1"),),
    "stop_records_every_cause": (_row("manifest", "stop_records_every_cause", "two_stop_causes", "J5"),),
    "tuple_validated": (
        _row("completion", "tuple_validated", "final_below_committed_valid_evidence", "J5"),
        _NULL_EVIDENCE,
    ),
    "unlisted_pair_holds": (_row("evidence", "unlisted_pair_holds", "own_engine_lock", "J5"),),
    "unmatched_exit_ambiguous": (_row("launcher", "unmatched_exit_ambiguous", "exit_before_identity", "J5"),),
    "welcome_names_own_only": (_row("evidence", "welcome_names_own_only", "own_runs_only", "J5"),),
    "withdraw_on_failed_scan": (_row("worker", "withdraw_on_failed_scan", "empty_manifest_misread", "J5"),),
    "worker_refuses_live_predecessor": (
        _row("resume", "worker_refuses_live_predecessor", "first_grant", "J5"),
        _row("resume", "worker_refuses_live_predecessor", "resend_after_cut", "J5"),
        _row("resume", "worker_refuses_live_predecessor", "resend_to_restarted_worker", "J5"),
    ),
    # ---- the guards outside the table ----------------------------------------------------------
    "event_ack_recovery": (_row("refusals", "event_ack_recovery", "lost_acks", DRAIN),),
    "resend_only_if_assignable": (
        _row("once", "resend_only_if_assignable", "held_run_reported_pending", "J1"),
    ),
    "send_revalidates": (_row("once", "send_revalidates", "held_before_the_send", "J1"),),
    "link_order": (_row("once", "link_order", "unequal_repeat", "J2"),),
    "prefix_verified_before_send": (_row("once", "prefix_verified_before_send", "broken_chain", "J2"),),
    "unfinished_is_final": (_row("once", "unfinished_is_final", "applied_before_a_restart", "J3"),),
    "abort_effect_per_id": (_row("once", "abort_effect_per_id", "second_abort", "J3"),),
    "epoch_check": (_row("once", "epoch_check", "older_epoch", "J3"),),
    "welcome_binding": (_row("once", "welcome_binding", "command_before_the_binding", "J3"),),
    "resume_needs_verdict": (_row("once", "resume_needs_verdict", "running_run", "J4"),),
    "lock_held_across_decision": (_row("causes", "lock_held_across_decision", "holder_during_the_decision", "J5"),),
    "record_equality": tuple(
        _row("causes", "record_equality", kind, "J5")
        for kind in ("assignment", "binding", "target", "event", "tuple")
    ),
    "manifest_digest_check": (_row("causes", "manifest_digest_check", "wrong_digest", "J5"),),
    "other_root_is_copy": (_row("causes", "other_root_is_copy", "lock_under_another_root", "J5"),),
    "final_not_below_buffered": (_row("causes", "final_not_below_buffered", "tuple_below_the_buffer", "J5"),),
    "launcher_scoped": (_row("causes", "launcher_scoped", "another_launcher_beside_it", "J5"),),
    "launcher_probe_serialized": (
        _row("causes", "launcher_probe_serialized", "query_during_a_decision", "J5"),
    ),
    "failed_scan_header_only": (_row("causes", "failed_scan_header_only", "unstable_reading", "J5"),),
    "launcher_start_reconcile": (
        _row("verdicts", "launcher_start_reconcile", "engine_succeeded_across_a_restart", "J6"),
    ),
    "pidfd_signal": (_row("verdicts", "pidfd_signal", "pid_reused", "J6"),),
    "completion_built_from_evidence": (
        _row("verdicts", "completion_built_from_evidence", "engine_running", "J6"),
    ),
    "holds_never_lift": (_row("verdicts", "holds_never_lift", "two_frames_of_a_held_run", "J7"),),
    "stop_admission": (_row("verdicts", "stop_admission", "frame_under_the_stop", "J7"),),
    "stop_terminal": (_row("verdicts", "stop_terminal", "frame_under_the_stop", "J7"),),
    "abort_needs_live_link": (
        _refusal("abort_needs_live_link", "three_refusals", "abort_unavailable_offline", "abort_not_accepted", "already_finished"),
    ),
    "codec_before_compare": (_refusal("codec_before_compare", "repeated_key", "codec"),),
    "command_refused_offline": (_refusal("command_refused_offline", "no_link", "node_unreachable"),),
    "owner_check": (_refusal("owner_check", "second_job", "run_owned"),),
    "run_root_binding": (_refusal("run_root_binding", "another_marker", "launcher_mismatch"),),
    "welcome_catalogue_check": (
        _refusal("welcome_catalogue_check", "other_catalogue", "catalogue_mismatch"),
    ),
    "worker_locked": (_refusal("worker_locked", "second_worker", "worker_locked"),),
}

# ---- the authenticated controller's guards, an inventory of their own ------------------------------

WAVE_GUARDS: dict[str, tuple[Witness, ...]] = {
    "key_current_at_admission": (
        _row("opening", "key_current_at_admission", "a_key_changed_after_proceed", REFUSAL)._replace(
            codes=("node_key_not_current",)
        ),
    ),
    "mismatch_reaches_the_stop": (_row("opening", "mismatch_reaches_the_stop", "another_catalogue", "J7"),),
    "promote_only_proven": (_row("opening", "promote_only_proven", "a_welcome_without_a_key", KEY),),
    "token_withheld_on_mismatch": tuple(
        _row("enrolment", "token_withheld_on_mismatch", variant, REFUSAL)._replace(codes=("catalogue_mismatch",))
        for variant in ("another_than_the_token_s", "another_than_the_bound_one")
    ),
    "dead_candidate_replaced": (
        _row("enrolment", "dead_candidate_replaced", "a_candidate_revoked_since", DRAIN),
    ),
    "one_open_token": (
        _row("enrolment", "one_open_token", "a_second_token", REFUSAL)._replace(codes=("enrolment_token_revoked",)),
    ),
    "key_change_closes_tokens": tuple(
        _row("enrolment", "key_change_closes_tokens", path, REFUSAL)._replace(codes=("enrolment_token_revoked",))
        for path in ("a_first_key_by_register", "a_revocation")
    ),
    "enrol_atomic": (
        _row("enrolment", "enrol_atomic", "two_enrols_with_one_token", REFUSAL)._replace(
            codes=("enrolment_token_used",)
        ),
    ),
    "dead_key_stays_dead": (
        _row("enrolment", "dead_key_stays_dead", "a_replaced_key_offered_again", REFUSAL)._replace(
            codes=("key_not_acceptable",)
        ),
    ),
    "key_change_ends_link": tuple(
        _row("enrolment", "key_change_ends_link", change, REFUSAL)._replace(codes=("stale",))
        for change in ("a_replacement_by_enrol", "a_revocation")
    ),
    "offloopback_needs_node_key": (
        _row(
            "listener", "offloopback_needs_node_key", "wildcard_and_proxy", REFUSAL
        )._replace(codes=("worker_listener_needs_keys",)),
    ),
    "service_changes_nothing": (
        _row("service", "service_changes_nothing", "under_a_hold_and_the_stop", SERVICE),
    ),
    "service_passes_the_backlog": (
        _row("service", "service_passes_the_backlog", "two_grants_and_a_cancel", SERVICE),
    ),
    "credit_conserved": (
        _row("credit", "credit_conserved", "a_frame_its_client_has_not_taken", SERVICE),
    ),
    "credit_bounds_sender": (
        _row("credit", "credit_bounds_sender", "a_frame_past_its_credit", SERVICE),
    ),
    "credit_reserved_per_call": (
        _row("credit", "credit_reserved_per_call", "every_other_call_full", SERVICE),
    ),
    "credit_freed_when_consumed": (
        _row("credit", "credit_freed_when_consumed", "an_end_ahead_of_a_slow_client", SERVICE),
    ),
    "unsent_open_is_bounded": (
        _row("calls", "unsent_open_is_bounded", "a_writer_that_never_takes_the_open", SERVICE),
    ),
    "cancel_is_bounded": (
        _row("calls", "cancel_is_bounded", "a_cancel_never_answered", SERVICE),
    ),
    "call_limit_covers_heartbeat": (
        _row("calls", "call_limit_covers_heartbeat", "a_limit_under_the_deadline", SERVICE),
    ),
    "abandoned_call_is_disposed": (
        _row("calls", "abandoned_call_is_disposed", "a_client_that_leaves_a_stream", SERVICE),
    ),
    "call_ends_once": (
        _row("calls", "call_ends_once", "a_cancel_behind_a_queued_end", SERVICE),
    ),
    "control_before_bulk": (
        _row("writer", "control_before_bulk", "a1_frames_beside_a_waiting_call", SERVICE),
    ),
    "bulk_not_starved": (
        _row("writer", "bulk_not_starved", "a_call_behind_a_long_row", SERVICE),
    ),
    "endings_do_not_queue": (
        _row("writer", "endings_do_not_queue", "a_cancel_behind_a_waiting_queue", SERVICE),
    ),
    "hung_read_keeps_its_thread": (
        _row("reading", "hung_read_keeps_its_thread", "four_hung_reads_cancelled", SERVICE),
    ),
    "disk_read_is_bounded": (
        _row("reading", "disk_read_is_bounded", "a_hung_read", SERVICE),
    ),
    "path_confined": (
        _row("history", "path_confined", "links_and_names_out_of_an_operation_s_files", SERVICE),
    ),
    "last_byte_waits_for_end": (
        _row("history", "last_byte_waits_for_end", "an_error_after_the_last_data_frame", SERVICE),
    ),
    "history_unavailable_is_said": (
        _row("history", "history_unavailable_is_said", "a_read_of_a_run_whose_node_is_away", SERVICE),
    ),
    "log_end_is_proven": (
        _row("history", "log_end_is_proven", "files_that_look_whole_under_a_live_record", SERVICE),
    ),
    "late_error_is_for_its_epoch": (
        _row("history", "late_error_is_for_its_epoch", "not_recorded_behind_a_resume", SERVICE),
    ),
    "stream_resumes_exactly": (
        _row("history", "stream_resumes_exactly", "a_restart_from_the_first_piece_of_a_record", SERVICE),
    ),
    "stall_is_blocked_output": (
        _row("history", "stall_is_blocked_output", "an_idle_and_an_offline_stream", SERVICE),
    ),
    "no_plaintext_off_loopback": (
        _row(
            "dial", "no_plaintext_off_loopback", "every_way_off_loopback", REFUSAL
        )._replace(codes=("plaintext_off_loopback",)),
        _row("client", "no_plaintext_off_loopback", "a_client_s_request", REFUSAL)._replace(
            codes=("plaintext_off_loopback",)
        ),
    ),
    "token_stays_with_context": (
        _row("client", "token_stays_with_context", "another_url_than_the_context_s", LEAK),
    ),
    "opening_always_fits": (
        _row("opening", "opening_always_fits", "one_byte_past_the_bound", REFUSAL)._replace(codes=("opening_too_long",)),
    ),
    "private_directories": tuple(
        _row("closed", "private_directories", variant, REFUSAL)._replace(codes=("directory_not_private",))
        for variant in (
            "controller_catalogue", "controller_admin_socket", "worker_state", "worker_run_root",
            "worker_launcher_socket", "launcher_socket", "launcher_run_root",
        )
    ),
    "oversize_notice_is_fixed_size": (
        _row("limit", "oversize_notice_is_fixed_size", "a_header_over_the_limit", REFUSAL)._replace(
            codes=("manifest_too_large",)
        ),
    ),
    "oversize_evidence_kept": (_row("limit", "oversize_evidence_kept", "a_position_left_out", "J7"),),
    "node_names_are_bounded": (
        _row("closed", "node_names_are_bounded", "a_byte_too_long", REFUSAL)._replace(codes=("bad_request",)),
    ),
    "audit_with_write": (_row("writes", "audit_with_write", "a_row_that_cannot_be_written", AUDIT),),
    "request_bound_once": (
        _row("writes", "request_bound_once", "another_run", REFUSAL)._replace(codes=("command_id_reused",)),
    ),
    "retry_same_principal": (
        _row("writes", "retry_same_principal", "another_principal", REFUSAL)._replace(codes=("command_id_reused",)),
    ),
    "no_wider_delegation": (
        _row("writes", "no_wider_delegation", "a_narrowed_creator", REFUSAL)._replace(codes=("not_allowed",)),
    ),
    "upgrade_needs_drain": (
        _row("writes", "upgrade_needs_drain", "queued_run", REFUSAL)._replace(codes=("upgrade_needs_drain",)),
    ),
    "authorized_is_performed": (_row("writes", "authorized_is_performed", "a_verb_of_another_action", AUDIT),),
    "unlisted_route_refused": (
        _row("writes", "unlisted_route_refused", "a_verb_without_an_action", REFUSAL)._replace(
            codes=("unlisted_route",)
        ),
    ),
    "no_token_per_restart": (_row("writes", "no_token_per_restart", "a_restart_after_the_mark", MINT),),
    "judged_in_one_step": (_row("writes", "judged_in_one_step", "a_stop_before_the_write", "J7"),),
    "one_credential": (
        _row("writes", "one_credential", "an_invalid_token", REFUSAL)._replace(codes=("invalid",)),
    ),
    "socket_needs_principal": (
        _row("writes", "socket_needs_principal", "a_line_without_a_token", REFUSAL)._replace(
            codes=("credential_required",)
        ),
    ),
    "authority_at_commit": (
        _row("writes", "authority_at_commit", "a_revocation_before_the_write", REFUSAL)._replace(codes=("revoked",)),
    ),
    "refused_dials_are_bounded": (
        _row("writes", "refused_dials_are_bounded", "a_name_again_and_one_name_too_many", REFUSAL)._replace(
            codes=("node_unknown",)
        ),
    ),
}

FENCING_GUARDS: dict[str, tuple[Witness, ...]] = {
    "authority_completes_records": (
        _row("needs", "authority_completes_records", "an_acceptance_whose_record_was_never_written", "J1"),
    ),
    "authority_lock": (_row("permit", "authority_lock", "a_permit_consumed_during_a_request", "J1"),),
    "authority_outside_run": (
        _row("authority_dir", "authority_outside_run", "a_run_that_empties_its_directory", "J1"),
    ),
    "barred_acceptance_needs_file": (
        _row("needs", "barred_acceptance_needs_file", "a_damaged_fence_that_barred_a_resume", "J1"),
    ),
    "classify_before_write": (
        _row("table", "classify_before_write", "a_torn_tail_beside_a_missing_catalogue", REFUSAL)._replace(
            codes=("catalogue_missing",)
        ),
    ),
    "current_connection_only": (
        _row("connection", "current_connection_only", "accepted_on_the_old_connection", "J1"),
        _row("connection", "current_connection_only", "data_on_the_old_connection", SERVICE),
        _row("connection", "current_connection_only", "assignment_of_the_old_link", "J1"),
    ),
    "crash_never_refuses": (
        _row("table", "crash_never_refuses", "a_kill_ahead_of_the_mark", REFUSAL)._replace(codes=("mark_behind",)),
    ),
    "controller_time": (_row("time", "controller_time", "a_wall_clock_set_back", DRAIN),),
    "epoch_floor": (_row("authority_dir", "epoch_floor", "a_settled_epoch_after_a_later_one", "J1"),),
    "format_value_read": (
        _row("refusals", "format_value_read", "b1s_mark_beside_an_unfinished_record", REFUSAL)._replace(
            codes=("upgrade_needs_drain",)
        ),
    ),
    "journal_first": (_row("ledger", "journal_first", "a_kill_where_the_mark_is_replaced", DRAIN),),
    "listing_never_proves_absence": (
        _row("permit", "listing_never_proves_absence", "a_refusal_beside_a_replacement", "J1"),
    ),
    "journal_repeats_catalogue": (
        _row("ledger", "journal_repeats_catalogue", "counted_refusals_between_changes", DRAIN),
    ),
    "journal_lock": (
        _row("closed", "journal_lock", "a_second_controller_on_the_journal", REFUSAL)._replace(
            codes=("controller_locked",)
        ),
    ),
    "mark_before_effect": (_row("ledger", "mark_before_effect", "two_changes_and_their_frames", DRAIN),),
    "no_credential_journalled": (_row("ledger", "no_credential_journalled", "a_token_made_through_the_ledger", LEAK),),
    "offline_same_table": (
        _row("table", "offline_same_table", "a_rolled_back_journal", REFUSAL)._replace(
            codes=("journal_rolled_back",)
        ),
    ),
    "predecessor_fits": (
        _row("table", "predecessor_fits", "a_catalogue_the_last_entry_does_not_fit", REFUSAL)._replace(
            codes=("catalogue_old",)
        ),
    ),
    "need_ends": (_row("needs", "need_ends", "a_damaged_fence_of_finished_records", "J1"),),
    "needed_file_fails_scan": (
        _row("needs", "needed_file_fails_scan", "a_damaged_fence_of_a_pending_record", "J1"),
    ),
    "second_change_fatal": (_row("ledger", "second_change_fatal", "a_second_decision_that_raises", DRAIN),),
    "stop_owed": (_row("refusal", "stop_owed", "a_new_launcher_after_the_stop_was_sent", "J1"),),
    "tried_before_journal": (_row("ledger", "tried_before_journal", "a_change_the_catalogue_refuses", DRAIN),),
    "unreadable_mark_refuses": (
        _row("table", "unreadable_mark_refuses", "init_beside_a_damaged_mark", REFUSAL)._replace(
            codes=("mark_unreadable",)
        ),
    ),
    "refusal_one_write": (
        _row("refusal", "refusal_one_write", "a_retirement_cut_at_its_first_durable_change", "J1"),
    ),
    "permit_consumed_once": (
        _row("launcher", "permit_consumed_once", "a_new_request_after_the_engine_was_started", "J1"),
    ),
    "request_bound": (_row("launcher", "request_bound", "an_old_commit_after_a_new_number", "J1"),),
    "request_number": (_row("permit", "request_number", "a_restart_between_two_grants", "J1"),),
    "spawn_checks_refusals": (
        _row("launcher", "spawn_checks_refusals", "an_abort_stored_before_the_commit", "J1"),
    ),
    "unfinished_stop_goes_on": (
        _row("launcher", "unfinished_stop_goes_on", "a_launcher_that_died_before_the_signal", "J1"),
    ),
    "unread_authority_bars": (_row("permit", "unread_authority_bars", "a_damaged_refusal_at_a_grant", "J1"),),
    "unread_permit_never_unconsumed": (_row("permit", "unread_permit_never_unconsumed", "a_damaged_permit_at_a_new_grant", "J1"),),
}

GUARDS: dict[str, tuple[Witness, ...]] = {**P_GUARDS, **WAVE_GUARDS, **FENCING_GUARDS}
