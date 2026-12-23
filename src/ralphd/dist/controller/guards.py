"""The guard inventory (PRD F.2): every guard of section P, its witnesses and the category each
fails in when the guard is disabled.

A guard is an enforcement decision switched through `ralphd.dist.protocol.seam`. `GUARDS` maps its
id to one `Witness` per deterministic scenario:

* a guard of F.2's table has one witness per row that names it, the test
  `test_guard_<guard>[<variant>]` (a row naming two guards is listed under both);
* any other guard names the deterministic test that reaches it.

A `category` is what a kill of the guard shows: an invariant ``J1`` to ``J8``, ``drain`` for the
drain contract, or ``refusal``, whose `codes` are the refusals the guard gives (``codec`` is the
classification of a frame the codec refuses).

This module is data. Nothing in the package reads it, and it names tests without importing them.
"""

from __future__ import annotations

from typing import NamedTuple

REFUSAL = "refusal"
DRAIN = "drain"
CATEGORIES: tuple[str, ...] = ("J1", "J2", "J3", "J4", "J5", "J6", "J7", "J8", DRAIN, REFUSAL)


class Witness(NamedTuple):
    node: str  # module::function[variant], the module being under tests/component/distributed/
    category: str  # one of CATEGORIES
    codes: tuple[str, ...] = ()  # of the refusal category alone


def _row(module: str, guard: str, variant: str, category: str, function: str = "") -> Witness:
    name = function or f"test_guard_{guard}"
    return Witness(f"test_dist_guards_{module}.py::{name}[{variant}]", category)


def _one(module: str, function: str, category: str, *codes: str) -> tuple[Witness, ...]:
    return (Witness(f"test_{module}.py::{function}", category, codes),)


# rows 25 and 30 name two guards
_NULL_EVIDENCE = _row("completion", "tuple_validated", "null_evidence_wrong_outcome", "J5")
_LOST_ACCEPTANCE = _row("completion", "causes_before_apply", "lost_acceptance_then_null_evidence", "J7")

GUARDS: dict[str, tuple[Witness, ...]] = {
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
    "drop_superseded_hello": (_row("events", "drop_superseded_hello", "older_link", "J5"),),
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
    "abort_needs_live_link": _one(
        "dist_abort", "test_the_abort_refusals_are_the_live_link_decision[finished]", REFUSAL,
        "abort_unavailable_offline", "abort_not_accepted", "already_finished",
    ),
    "codec_before_compare": _one(
        "dist_classification", "test_what_the_codec_refuses_waits_for_the_codec_class", REFUSAL, "codec",
    ),
    "command_refused_offline": _one(
        "dist_commands_controller", "test_a_command_for_a_node_not_welcomed_is_refused_before_any_binding[no-link]",
        REFUSAL, "node_unreachable",
    ),
    "owner_check": _one("dist_admin", "test_a_second_job_for_a_run_is_refused", REFUSAL, "run_owned"),
    "run_root_binding": _one(
        "dist_worker_start", "test_the_worker_checks_the_launchers_answer_and_sends_nothing_more[marker]",
        REFUSAL, "launcher_mismatch",
    ),
    "welcome_catalogue_check": _one(
        "dist_binding", "test_without_the_catalogue_check_another_catalogues_work_is_taken",
        REFUSAL, "catalogue_mismatch",
    ),
    "worker_locked": _one(
        "dist_worker_records", "test_a_second_worker_on_a_state_directory_is_refused", REFUSAL, "worker_locked",
    ),
    "event_ack_recovery": _one("dist_links", "test_a_lost_event_ack_is_recovered_by_a_position_query", DRAIN),
    "resend_only_if_assignable": _one(
        "dist_dispatch",
        "test_authority_is_reissued_only_for_an_assignable_assignment[held-resend_only_if_assignable]", "J1",
    ),
    "send_revalidates": _one("dist_dispatch", "test_a_send_is_checked_again_as_it_is_queued[assignment]", "J1"),
    "link_order": _one(
        "dist_events_faults", "test_duplicated_reordered_and_delayed_frames_commit_each_event_once_in_order", "J2",
    ),
    "prefix_verified_before_send": _one(
        "distfake_tap",
        "test_an_event_committed_under_a_mark_that_does_not_verify_it_violates_j2_alone[chain-first_event-disabled]",
        "J2",
    ),
    "unfinished_is_final": _one(
        "dist_commands_worker", "test_a_begin_without_done_is_unfinished_for_good_after_a_restart[command]", "J3",
    ),
    "abort_effect_per_id": _one(
        "dist_commands_worker", "test_two_aborts_one_disposition_two_answers[with_a_retry]", "J3",
    ),
    "epoch_check": _one("dist_assignment", "test_the_engine_applies_a_command_of_its_own_epoch_alone", "J3"),
    "welcome_binding": _one("dist_binding", "test_without_the_binding_work_is_applied_unbound", "J3"),
    "resume_needs_verdict": _one("dist_resume_rules", "test_resume_not_settled", "J4"),
    "lock_held_across_decision": _one(
        "dist_launcher", "test_a_never_started_decision_holds_the_run_lock_until_it_is_durable[invalid]", "J5",
    ),
    "record_equality": _one(
        "dist_manifest_admission", "test_the_scenario_fails_without_the_guard[record_equality]", "J5",
    ),
    "manifest_digest_check": _one(
        "dist_manifest_admission", "test_the_scenario_fails_without_the_guard[manifest_digest_check]", "J5",
    ),
    "other_root_is_copy": _one("dist_refusal_matrix_holds", "test_second_root_engine_is_conflicting_copy", "J5"),
    "final_not_below_buffered": _one(
        "dist_completion", "test_a_final_below_the_buffered_events_conflicts_at_a_finished_frame", "J5",
    ),
    "launcher_scoped": _one("dist_launcher", "test_a_second_launcher_of_the_run_root_is_refused", "J5"),
    "launcher_probe_serialized": _one("dist_launcher", "test_without_a_marker_nothing_starts[None]", "J5"),
    "failed_scan_header_only": _one("dist_worker_scan", "test_a_failed_scan_is_retried_after_the_backoff", "J5"),
    "launcher_start_reconcile": _one(
        "dist_launcher_reconcile", "test_a_free_lock_with_no_exit_record_is_ambiguous[live]", "J6",
    ),
    "pidfd_signal": _one(
        "dist_launcher_effects", "test_begin_is_durable_before_the_signal_and_signalled_before_the_reply[cancel]",
        "J6",
    ),
    "completion_built_from_evidence": _one(
        "dist_ingest", "test_ingestion_buffers_each_verified_line_and_resumes_after_a_restart", "J6",
    ),
    "holds_never_lift": _one(
        "dist_classification", "test_the_scenario_fails_without_the_guard[holds_never_lift]", "J7",
    ),
    "stop_admission": _one(
        "dist_classification", "test_the_scenario_fails_without_the_guard[stop_admission]", "J7",
    ),
    "stop_terminal": _one(
        "dist_classification", "test_the_scenario_fails_without_the_guard[stop_terminal]", "J7",
    ),
}
