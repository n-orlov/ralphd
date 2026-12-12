"""Task 004 (requirement G.8): the `smoke` and `fast` tiers have declared
budgets, and a tier that outgrows its budget fails here.

Two halves, because the two facts have very different costs to check:

* **Counts (live).** The tier membership is derived at collection time
  (tests/conftest.py stamps `smoke`/`fast` onto every collected item), so this
  module can ask pytest itself, in a `--collect-only` child, how many tests and
  how many modules each tier currently holds -- about a second and a half per
  tier -- and compare that against the ratcheting ceiling `TIER_CEILINGS`
  declares, in this module, as a code constant (v0.21 task 062, requirement
  N.4: "the ratcheting ceilings ... are code, they cannot go stale silently").
  Add enough tests to push a tier past its ceiling and this goes red, which is
  the ratchet requirement G.8 asks for.
* **Wall clock (recorded).** Measuring a tier's wall clock means *running* the
  tier, which no per-task records test can afford (the fast tier is minutes).
  So the wall clock is a recorded measurement in `docs/testing.md`'s budget
  table, and what is checked here is that every recorded number sits inside the
  budget declared beside it, and that a number which misses the PRD's target is
  disclosed as missed *with* that measured number rather than quietly rounded
  into compliance.

The wall-clock half still reads the doc, since that half checks a *recorded*
measurement against a *recorded* budget -- both numbers already live nowhere
else. The live count/module ratchet no longer does: its ceiling is a code
constant below, not a doc cell, so it cannot drift when `docs/testing.md`'s
count rows are edited or deleted (v0.21 task 063).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests import tier_layers


REPO_ROOT = Path(__file__).resolve().parents[3]
TESTING_DOC = REPO_ROOT / "docs" / "testing.md"
PYPROJECT = REPO_ROOT / "pyproject.toml"
GUARD_SCRIPT = REPO_ROOT / "scripts" / "final_sha_guards.sh"
VERIFY_PROMPT = REPO_ROOT / "src" / "ralphd" / "prompts" / "task-verify.md"

# The PRD's own G.8 targets (docs/prds/v0.19-a-note-is-not-a-rejection.md,
# requirement G.8): the contract this suite is measured against. Wall-clock
# targets are per lane and live in the table's own "PRD target" column; the
# tier-wide test/module counts used to be checked here too, by
# `test_the_tier_wide_count_targets_are_met_or_disclosed`, which v0.21 task
# 043 retired -- see that retirement's note below.

TIER_MARKERS = ("smoke", "fast")
# The new layers (PRD A.7): marker applied from the directory at collection.
LAYER_MARKERS = ("unit", "component", "e2e")

# The ratcheting ceilings for the live collected-tier check below: a code
# constant, so it cannot go stale silently. Each value sits on the count
# `.venv/bin/python -m pytest -q -m <tier> --collect-only` measured when it
# last moved. Move a value only with that measurement named in the commit
# message that moves it -- never as history in this comment. A value may be
# lowered to the measured count freely; raising it needs the tests that
# earned the room named in the same message.
TIER_CEILINGS: dict[str, dict[str, int]] = {
    # Task 008: +18 tests / +1 module (tests/test_hub_parked_panel.py),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # 6232/428, `-m smoke` -> 4553/308.
    # Task 010: +4 tests / +3 modules (tests/test_hub_steer_roundtrip.py,
    # tests/test_hub_rule_roundtrip.py, tests/test_hub_steer_textarea_and_
    # rule_rows.py), measured the same way -> fast 6236/431, smoke 4555/309.
    # Task 010 retry: +1 test (test_hub_steer_textarea_and_rule_rows.py::
    # test_steer_apply_now_is_labelled_with_its_cost) -> fast 6237, smoke 4556.
    # Task 009: +18 tests / +1 module (tests/test_hub_parked_actions.py),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # 6255/432, `-m smoke` -> 4574/310.
    # Task 009 retry: +7 tests in tests/test_hub_parked_actions.py (byte-
    # for-byte submit body, blank-line-preserving waive compose, Enter in
    # #rule-text), measured the same way -> fast 6262, smoke 4581.
    # Task 012: +5 tests / +1 module (tests/test_render_index.py) plus the
    # ingestion-lint suite's own automatic +1 parametrization for the new
    # src/ralphd/render_index.py source file, measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6268/433, `-m smoke` -> smoke 4587/311.
    # Task 013 retry: +2 tests in tests/test_hub_real_render_cap_whole_call.py
    # (lagging live index, streamed text/tool calls at every index lag) ->
    # fast 6270, smoke 4589.
    # Task 014: -1 test (tests/test_hub_real_render_cap_whole_call.py::
    # test_absent_index_residual_costs_measured_through_the_whole_client_
    # facing_call retired outright -- its own premise, a cheap-but-wrong
    # absent-index render, is cured; the rewritten tests/test_log_merge_
    # bounded_reads.py::test_silent_prelude_case_renders_the_full_
    # renderers_last_two_lines_on_both_real_paths covers the cure without
    # adding a node) -> fast 6269, smoke 4588.
    # Task 014 retry: +6 tests (tests/test_log_merge_bounded_reads.py::
    # test_cold_no_index_legacy_shapes_render_the_exact_full_tail_on_both_
    # hub_surfaces, 3 shapes x 2 hidden-setter variants), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast 6275,
    # `-m smoke` -> smoke 4594.
    # Task 015: +3 tests / +1 module (tests/test_hub_render_index_cache.py:
    # run-dir-untouched control, the absent-index cache's own C.4 bound at
    # both silent-prelude depths, and the cache-key-changes-on-append
    # control), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> fast 6278/434, `-m smoke` -> smoke 4597/312.
    # cure-01-01-2: +10 tests / +1 module (the new dev-layout supplemental-
    # run test module: the default no-argument invocation's primary +
    # supplemental pass, its explicit-tier/targeted/collect-only opt-outs,
    # either-run-nonzero, the SUPPLEMENTAL_TIER_MARKER/header pins, and the
    # fast+docker+browser+leftover collection partition), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6288/435, `-m smoke` -> smoke 4597/312 (unchanged: every new test
    # shells out to a subprocess, so none is `smoke`).
    # cure-01-02: +3 tests, no new module (tests/test_escalation_digest.py:
    # last_approach/incurable digests are evidence-free, repeated-signature
    # digest names the ruling command too), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6292/435, `-m smoke` ->
    # smoke 4600/312 (every new node runs in-process, so all three count
    # in both tiers).
    # cure-01-02 retry: +7 tests, no new module (tests/test_escalation_
    # digest.py: posted digests' A.7 preview numbers agree with their
    # event, and the incurable digest is bounded), measured `-m fast
    # --collect-only` -> fast 6299/435, `-m smoke` -> smoke 4607/312.
    # cure-01-02 second retry: +3 tests, no new module (tests/test_
    # escalation_digest.py: the last-approach/incurable full escalation
    # text names each finding's cured_when), measured `-m fast
    # --collect-only` -> fast 6302/435, `-m smoke` -> smoke 4610/312.
    # cure-01-03: +6 tests, no new module (tests/test_hub_real_render_cap_
    # whole_call.py: same-size leading-checkpoint rewrite, missing/wrong-
    # typed checkpoint state x4, one append-only-lagging regression guard),
    # measured `-m fast --collect-only` -> fast 6308/435, `-m smoke` ->
    # smoke 4616/312.
    # cure-01-03 retry: +8 tests, no new module (same module: malformed
    # NESTED state in a later checkpoint x7, a passed-in index whose state
    # cannot hydrate), measured `-m fast --collect-only` -> fast 6316/435,
    # `-m smoke` -> smoke 4624/312.
    # cure-01-03 second retry: +13 tests, no new module (same module: a
    # same-size rewrite of a later covered line x4, missing/wrong-typed/
    # inconsistent checkpoint fields x7, a checksum-free version-1 index,
    # the bounded verification window on a large prefix), measured `-m fast
    # --collect-only` -> fast 6329/435, `-m smoke` -> smoke 4637/312.
    # cure-01-04 second retry: +1 test, no new module (tests/test_hub_real_
    # render_cap_whole_call.py: SPEC.md §11.4 and docs/cli.md describe the
    # indexed bounded tail read), measured `-m fast --collect-only` -> fast
    # 6333/435, `-m smoke` -> smoke 4641/312.
    # cure-01-05: +8 tests, no new module (tests/test_hub_parked_actions.py:
    # the panel's own name-field-preservation/no-request-toggle tests replace
    # the retired opposite pin plus 4 more; tests/test_hub_steer_textarea_
    # and_rule_rows.py: the apply-now plan-review-revision disclosure),
    # measured `-m fast --collect-only` -> fast 6341/435, `-m smoke` ->
    # smoke 4649/312.
    # cure-01-05 retry: +1 test, no new module (tests/test_hub_parked_
    # actions.py: the named multi-line parked submission), measured
    # `-m fast --collect-only` -> fast 6342/435, `-m smoke` -> smoke 4650/312.
    # cure-01-01 (VG-01): +5 tests / +1 module (tests/test_confirmation_
    # scope_granted_pass.py: the confirmation section/listed ids/diff
    # range surviving a REFUTED-remedy insertion, the reopen-stays-
    # blocking control, the fresh-supervisor disk reload, two successive
    # remedy insertions, and B.4's no-progress refusal after a remedy),
    # measured `-m fast --collect-only` -> fast 6518/455, `-m smoke
    # --collect-only` -> smoke 4826/332 (every new node runs in-process
    # apart from its own `git` subprocess helpers, which still count in
    # both tiers).
    # Task cure-01-01-4 (petition remedy for cure-01-03 criterion (1)):
    # +6 tests in tests/test_hub_real_render_cap_whole_call.py (out-of-
    # window same-size rewrite/replacement, complete and lagging coverage,
    # preservation across a later append, safe append/index publication),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # 6348/435, `-m smoke` -> 4656/312.
    # Task cure-01-01-4 retry: +5 tests, no new module (tests/test_hub_real_
    # render_cap_whole_call.py: a non-leading out-of-window rewrite refused
    # across 20 later appends through both writer protocols, a refused
    # hub-cached index, and the two read-snapshot consistency cases),
    # measured -> fast 6353/435, smoke 4661/312.
    # cure-01-01-5: +5 tests, no new module (tests/test_hub_parked_actions.py:
    # the single-trailing-newline waive round trip across 3 prose shapes plus
    # an editable-prose-after-the-fix control; tests/test_hub_parked_panel.py:
    # findings live in the left column, the answer box and actions in the
    # right column), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> fast 6358/435, `-m smoke --collect-only` -> smoke
    # 4666/312.
    # cure-01-02-2: +1 test, no new module (tests/test_hub_real_render_cap_
    # whole_call.py: a 200-line tail spanning two absent-index silent-
    # prelude iterations at depths 1,000/1,700 stays bounded on the
    # SECOND call), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> fast 6359/435, `-m smoke --collect-only` -> smoke
    # 4667/312.
    # cure-01-03-2: +4 tests, no new module (tests/test_hub_real_render_cap_
    # whole_call.py: a same-size out-of-window rewrite that restores its
    # original mtime via os.utime, for full and lagging coverage, a hub-
    # cached index and a later legitimate append), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6363/435, `-m smoke --collect-only` -> smoke 4671/312.
    # cure-01-04-2: +1 test, no new module (tests/test_hub_real_render_cap_
    # whole_call.py: test_a_cold_positive_tail_fallback_can_render_the_
    # entire_backlog_exactly, a cold-run growth-loop fallback that reaches
    # `_TAIL_FULL_ASK_BOUND` and reads the entire backlog for a small
    # positive tail on both surfaces), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6364/435, `-m smoke
    # --collect-only` -> smoke 4672/312.
    # Cure task cure-01-05-2 (PRD requirement A.1/D.1, DoD 1): +8 tests /
    # +1 module (tests/test_other_escalations_digest.py), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 6372/436,
    # `-m smoke` -> 4680/313.
    # cure-01-01-6 (B.3-B.4, D.1, DoD 2): +2 tests, no new module (tests/
    # test_hub_parked_actions.py: unchecking removes only the composed
    # line, never a matching substring in an unrelated operator sentence;
    # a second waiver checked after a hand edit between two toggles is
    # separate and removable), measured `.venv/bin/python -m pytest -q -m
    # fast --collect-only` -> 6374/436, `-m smoke` -> 4682/313.
    # cure-01-02-3 (C.4, D.1, DoD 3): +1 test, no new module (tests/
    # test_hub_real_render_cap_whole_call.py: test_unchanged_cached_
    # iteration_is_not_rescanned_after_another_changes, a two-cold-
    # iteration tail across the append/rewrite x disk/api matrix,
    # asserting the unchanged earlier iteration's own cache is reused
    # untouched), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> 6375/436, `-m smoke --collect-only` -> 4683/313.
    # cure-01-02-3 retry: +1 test, no new module (same module: test_spec_
    # and_cli_docs_key_cache_reuse_on_transcript_identity_not_size, the
    # docs name identity, not size, as the cache-reuse key), measured the
    # same way -> fast 6376/436, smoke 4684/313.
    # cure-01-01-7 (B.3-B.4, D.1, DoD 2): +3 tests, no new module (tests/
    # test_hub_parked_actions.py: unchecking the EARLIER of two composed
    # waivers keeps the later one's own separator intact, and removing
    # every composed waiver in either order restores the exact original
    # bytes), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> 6379/436, `-m smoke --collect-only` -> 4687/313.
    # cure-01-01-8 (A.1/D.1, DoD 1): +4 tests / +1 module (tests/
    # test_commit_scan_escalation_digest.py: the task-boundary commit-
    # secret-scan pause's digest carries the run id/pauseReason/approach/
    # spend/hub/answer fields, plus the pre-existing retry/marker
    # coverage copied over unchanged), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> 6383/437, `-m smoke
    # --collect-only` -> 4691/314.
    # cure-01-01-8 retry: +1 test (the same module: a real synthetic-
    # secret hit through _scan_task_boundary_commits never reaches the
    # POSTed digest, and the pause keeps its worker resume routing),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> 6384/437, `-m smoke --collect-only` -> 4692/314.
    # cure-01-01-8 second retry: +1 test (the same module: every answer
    # command the commit-scan digest advertises is run through the real
    # CLI handler and engine route and must release the pause), measured
    # `-m fast --collect-only` -> 6385/437, `-m smoke --collect-only`
    # -> 4693/314.
    # cure-01-01-9 (A.1/A.6, D.1, DoD 1/4): +12 tests / +1 module -- 11 in
    # the new tests/test_pause_ruling_release_sequence.py (every advertised
    # rule/unpause command driven through the real CLI parser + engine
    # route over the ACTUAL pause it answers, for all five ruling-facing
    # reasons) plus 1 in tests/test_commit_scan_escalation_digest.py (the
    # commit-scan hold inherits an earlier rejection signature and becomes
    # rule-releasable too) -- measured `.venv/bin/python -m pytest -q -m
    # fast --collect-only` -> 6397/438, `-m smoke --collect-only` ->
    # 4705/315.
    # cure-01-01-9 retry: +1 test in tests/test_commit_scan_escalation_
    # digest.py (test_user_docs_state_the_conditional_commit_scan_ruling_
    # release: no user doc calls the commit-scan hold universally
    # ruling-proof) -> fast 6398/438, smoke 4706/315.
    # cure-01-01-9 second retry: +13 tests in tests/test_pause_ruling_
    # release_sequence.py (the FULL operator_escalation.escalation text of
    # rejected_last_approach/rejected_incurable/stagnation, both variants,
    # names the unpause-alone alternative and the rule-then-unpause
    # sequence, each advertised route executed; repeated-signature control)
    # -> fast 6411/438, smoke 4719/315.
    # cure-01-01-10 (D.1, DoD 4): +1 test / +1 module -- tests/
    # test_render_index_live_write_cost.py (a real PiRunner probe pinning
    # LiveRenderIndex.flush's own total write cost across an iteration as
    # quadratic in the transcript's line count, not the non-quadratic
    # shape the old architecture doc claimed), measured `.venv/bin/python
    # -m pytest -q -m fast --collect-only` -> 6414/439, `-m smoke
    # --collect-only` -> 4722/316.
    # Render index pending-tool fix: +1 test, no new module (tests/test_
    # render_index.py::TestPendingToolCallAcrossFlushes: a live index stays
    # valid across flushes while a tool call is pending, and the hub's
    # 2-line tail stays bounded), measured `.venv/bin/python -m pytest -q
    # -m fast --collect-only` -> 6415/439, `-m smoke --collect-only` ->
    # 4723/316.
    # Task 001 (A.1, #274): +6 tests / +1 module (tests/
    # test_review_finding_rule_prompt.py: review.md files the broken rule
    # via cured_when, probes as evidence examples, one finding per rule;
    # findings.py's FINDING_SCHEMA field set unchanged), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 6421/440,
    # `-m smoke --collect-only` -> 4729/317.
    # Task 002 (A.2, #274): +4 tests / +1 module (tests/
    # test_cure_worker_prompt.py: `_worker_assignment_extra`'s "Fixing a
    # review finding" section, present for a review-cure-origin task,
    # absent for a planner-origin task and for no task selected at all),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # 6425/441, `-m smoke --collect-only` -> 4733/318.
    # Task 003 (A.3, #274): +4 tests / +1 module (tests/
    # test_cure_verify_prompt.py: `_verify_task_extra`'s "Checking the
    # rule, not just the listed cases" section, present for a
    # review-cure-origin task, absent for a planner-origin task and for a
    # steering-origin task), measured `.venv/bin/python -m pytest -q -m
    # fast --collect-only` -> 6429/442, `-m smoke --collect-only` ->
    # 4737/319.
    # Task 004 (B.5 foundation, #274): +6 tests / +1 module (tests/
    # test_cure_lineage.py: the per-cure-pass findings/pre_cure_head
    # lineage record and a reopen's ancestor field), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 6435/443,
    # `-m smoke --collect-only` -> 4743/320.
    # Task 005 (B.1/B.2/B.3 prompt side, #274): +5 tests / +1 module
    # (tests/test_confirmation_review_section.py: the `## Confirmation
    # review` section built from `cure-lineage.json`), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 6440/444,
    # `-m smoke --collect-only` -> 4748/321.
    # Task 006 (B.3 enforcement, #274): +7 tests / +1 module (tests/
    # test_confirmation_downgrade.py: the confirmation-review downgrade
    # of an unlinked blocking finding to residual, the `review.
    # finding_downgraded` event, and the `reopens`/`regression`/exempt
    # findings staying blocking), measured `.venv/bin/python -m pytest
    # -q -m fast --collect-only` -> 6447/445, `-m smoke --collect-only`
    # -> 4755/322. Task 006 retry: +5 tests (the same module: the
    # contract-ladder path a `verified` claim takes over a downgraded
    # finding, its two controls, mid-run exclusion, once-per-pass event),
    # measured `-m fast --collect-only` -> 6452/445, `-m smoke
    # --collect-only` -> 4760/322.
    # Task 007 (B.4, #274): +3 tests / +1 module (tests/test_cure_
    # progress_identity.py: the identity-based no-progress comparison on
    # a confirmation review), measured `.venv/bin/python -m pytest -q
    # --collect-only -m fast` -> 6455/446, `-m smoke` -> 4763/323.
    # Task 008 (v0.27 requirement C.1, this run): +2 tests / +1 module
    # (tests/test_gate_pause_before_archive.py: the gate's own pause-
    # before-archive edge parks instead of archiving with the run-wide
    # cure ceiling spent, and still takes the cure edge with a pass
    # left), measured `.venv/bin/python -m pytest -q -m fast --collect-
    # only` -> fast 6457/447, `-m smoke` -> smoke 4765/324.
    # Task 009 (v0.27 requirement C.2, #274): +4 tests / +1 module
    # (tests/test_unpause_one_shot_proceed.py: review's and the gate's
    # own pause each unpaused with no ruling, then the same rejection
    # archives-and-replans once while a different rejection still parks),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # fast 6461/448, `-m smoke` -> smoke 4769/325.
    # Task 010 (v0.27 requirement C.3): +11 tests / +1 module (tests/test_
    # budget_cure_passes.py), measured `-m fast --collect-only` -> fast
    # 6472/449, `-m smoke` -> smoke 4780/326.
    # Task 011 (v0.27 requirement C.4, #275): +4 tests / +1 module (tests/
    # test_escalation_preview_real_edge.py: review's and the gate's own
    # A.7 preview zeroed and naming `--cure-passes` with the ceiling
    # spent, unchanged with a pass left), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6476/450, `-m smoke` ->
    # smoke 4784/327.
    # Task 012 (D.2, #275): -1 test / -1 module (retired tests/test_render_
    # index_live_write_cost.py, whose whole point -- pinning the old
    # quadratic write-cost shape -- is now the defect this task fixes) / +1
    # test / +1 module (tests/test_render_index_linear_writer.py, the
    # covering replacement, pinning the corrected linear shape) -- net
    # unchanged, measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> fast 6476/450, `-m smoke --collect-only` -> smoke
    # 4784/327.
    # Task 013 (D.1, #275): +2 tests / +1 module (tests/test_tail_whole_
    # call_read_bound.py: PRD Q's canonical fixture bounded on every
    # surface, and the two silent-prelude depths' disclosed residual
    # measured and pinned exactly), measured `.venv/bin/python -m pytest
    # -q -m fast --collect-only` -> fast 6478/451, `-m smoke
    # --collect-only` -> smoke 4786/328.
    # Task 014 (E.2): +3 tests / +1 module (tests/test_writing_a_prd_
    # skill.py: the never-converging open-domain skill entry is present
    # under its heading and the presence check discriminates against the
    # entry's absence), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> fast 6498/452, `-m smoke --collect-only` ->
    # smoke 4806/329.
    # cure-01-01-4 (D.1/D.2 together, DoD 4): +4 tests / +1 module (tests/
    # test_d1_real_pirunner_active_iteration_reads_within_cap.py: the real
    # `PiRunner.run` pump, mid-iteration before EOF, reads within the
    # whole-call cap on both the disk and live surfaces at both named
    # silent-prelude depths -- no process-boundary helper named, so this
    # new module's nodes count in `smoke` too), measured `.venv/bin/python
    # -m pytest -q -m fast --collect-only` -> fast 6502/453, `-m smoke
    # --collect-only` -> smoke 4810/330.
    # cure-01-02-2 (PRD B.3/B.5, DoD 2): +3 tests, no new module (tests/
    # test_confirmation_downgrade.py: a caller that omits listed_cure_
    # task_ids resolves nothing, an unrelated/unresolved reopens id must
    # not bypass the confirmation scope, and _confirmation_review_listed_
    # cure_task_ids reads the lineage), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6505/453, `-m smoke
    # --collect-only` -> smoke 4813/330.
    # cure-01-03 (PRD B.3, DoD 2): +2 tests, no new module (tests/
    # test_confirmation_downgrade.py: exception classification reads the
    # explicit `always_blocking_exception` field, not incidental "secret"
    # /"absent" text; a unit control on `findings.confirmation_review_
    # exempt` proves both directions), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6507/453, `-m smoke
    # --collect-only` -> smoke 4815/330.
    # cure-01-04 (PRD B.4-B.5, DoD 2): +2 tests / +1 module (tests/
    # test_gate_confirmation_progress_identity.py: a gate-origin cure
    # pass's sole target reopened, worded differently, on a confirmation
    # review is refused as no-progress; a fresh/unrelated finding after
    # the same gate pass is still granted), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6509/454, `-m smoke
    # --collect-only` -> smoke 4817/331.
    # cure-01-05 (PRD v0.27 requirement C.4, DoD 3): +4 tests, no new
    # module (tests/test_escalation_preview_real_edge.py: a confirmation
    # review's no-progress refusal zeroes the preview with the ceiling
    # unspent and spent; the gate's own last-approach pause names
    # `"finishing"`, never `"archive_and_replan"`; tests/test_hub_
    # parked_actions.py: the panel labels the new `"finishing"`
    # `nextStepIfUnanswered` value with its own outcome text), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6513/454, `-m smoke --collect-only` -> smoke 4821/331.
    # Task 002 (this wave): +6 tests, no new module (tests/test_gate_
    # pause_before_archive.py: the ceiling-spent park widened to the
    # mixed/all-incurable/all-curable fixtures, the last-approach mixed
    # case, and the pause-disabled 32352c15-parity case; tests/test_
    # unpause_one_shot_proceed.py: a parked mixed rejection's bare
    # unpause takes its own immediate terminal tail on the next repeat),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # fast 6524/455, `-m smoke --collect-only` -> smoke 4832/332.
    # Task 002 retry: +4 doc-guard tests, no new module (tests/test_gate_
    # pause_before_archive.py: SPEC.md's operator_escalation/pauseReason
    # rows and docs/api.md's pauseReason row state the gate pause covers
    # all-curable, mixed and all-incurable sets; no doc keeps the
    # all-curable-only scope), measured the same way -> fast 6528/455,
    # smoke 4836/332.
    # Task 003: +5 tests, no new module (tests/test_escalation_preview_
    # real_edge.py: `test_review_rejection_preview_matches_cure_
    # availability` parametrized over the four fixtures the task names,
    # `test_gate_escalation_mixed_with_ceiling_spent_previews_zero`),
    # measured the same way -> fast 6533/455, smoke 4841/332.
    # Task 004: +2 tests, no new module (tests/test_render_index_linear_
    # writer.py rewritten from one text_delta-only case to three sequence
    # classes -- text_delta_control, matched_tool_pairs, unended_tool_
    # starts), measured the same way -> fast 6535/455, smoke 4843/332.
    # Task 004 retry: +2 tests, no new module (tests/test_render_index_
    # linear_writer.py's TestTailKeepsItsOwnCadenceOnPublishDueCalls),
    # measured the same way -> fast 6537/455, smoke 4845/332.
    # Task 005: +60 tests / +1 module (tests/test_live_logs_prefix_read_
    # bound.py: PRD Q's canonical fixture and both silent-prelude depths,
    # each truncated one line short and to 35/60/83/97% of its own raw
    # line count, both index kinds, both surfaces -- an in-process module,
    # so every new node counts in both tiers), measured `.venv/bin/python
    # -m pytest -q -m fast --collect-only` -> fast 6597/456, `-m smoke
    # --collect-only` -> smoke 4905/333.
    # Task 005 retry: +82 tests, no new module (tests/test_live_logs_prefix_
    # read_bound.py: every case again with the finished iteration's stale
    # collapse_index.json left on disk, the malformed/future_version
    # siblings on the live surface, the render-index flag agreement and
    # /logs handler answer checks), measured the same way -> fast
    # 6679/456, smoke 4987/333.
    # Task 006: +1 test / +1 module (tests/test_docs_no_release_narrative.py:
    # the release/task-chronology regex guard over SPEC.md and docs/cli.md,
    # docs/api.md, docs/architecture.md), measured `.venv/bin/python -m
    # pytest -q -m fast --collect-only` -> fast 6680/457, `-m smoke
    # --collect-only` -> smoke 4988/334.
    # VG-01: +5 tests / +1 module (tests/test_one_shot_proceed_cure_edge.py:
    # the one-shot unpause proceed is spent by the next matching rejection
    # on the cure edge too -- an in-process module, so every node counts in
    # both tiers) -> fast 6685/458, smoke 4993/335.
    # VG-02: +9 tests / +1 module (tests/test_escalation_cure_advice_
    # matches_edge.py: the gate's mixed/incurable notifier probe, event
    # text vs delivered digest agreement over three gate shapes, the
    # all-curable and last-approach gate advice, and the review-side
    # mixed and last-approach siblings -- in-process, so every node counts
    # in both tiers), measured the same way -> fast 6689/458, smoke
    # 4997/335.
    # VG-03: +27 tests / +1 module (tests/test_render_index_malformed_
    # state_patch.py: malformed MAIN and TAIL state patches on both
    # surfaces, malformed first full states, the writer's own round trip --
    # an in-process module, so every new node counts in both tiers),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # fast 6707/458, `-m smoke --collect-only` -> smoke 5015/335.
    # VG-01 + VG-02 + VG-03 merged: +41 tests / +3 modules, measured on the
    # merged tree the same way -> fast 6721/460, smoke 5029/337.
    # Task 001 (#277): +3 tests / +1 module (tests/test_hub_steer_now_
    # interrupt.py: now-absent/now-false never touch /interrupt, now:true
    # interrupts a real running iteration and its steer is consumed --
    # spawns a real engine, so it counts in fast only, not smoke),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # fast 6724/461, `-m smoke --collect-only` -> smoke unchanged 5029/337.
    # Task 001 retry: +2 tests (the same module's now:true engine-rejection
    # passthrough, 409 and 400), measured the same way -> fast 6726/461,
    # smoke unchanged 5029/337.
    # Task 002 (#278 B.1/B.4/B.7): +9 tests / +1 module (tests/
    # test_router_task_selection.py -- all in-process LoopSupervisor flows,
    # no real subprocess, so it counts in smoke too), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6735/462, `-m smoke --collect-only` -> smoke 5038/338.
    # Task 002 retry: +2 tests (the same module: plan_review's real edges
    # through _route_with_router, chosen and fallback), measured the same
    # way -> fast 6737/462, smoke 5040/338.
    # Task 003 (#278 B.5/B.6): +9 tests / +2 modules (tests/
    # test_router_model_rung_order.py: the four-rung model_for("router")
    # resolution order; tests/test_cli_route_task_selection.py: the
    # default-on/--no-route-tasks/resume CLI behaviour -- both in-process,
    # no real subprocess, so both count in smoke too), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6746/464, `-m smoke --collect-only` -> smoke 5049/340.
    # Task 004 (#278 B.2/B.3): +2 tests, no new module (tests/test_router.py:
    # the task-selection prompt carries every B.2 candidate field, the
    # deterministic pick, the last worker iteration's outcome and B.3's
    # ordering rule -- in-process, no real subprocess, counts in smoke
    # too), measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> fast 6748/464, `-m smoke --collect-only` -> smoke 5051/340.
    # Task 005 (#276, PRD v0.28 section C): +8 tests, no new module (the
    # REFUTED-remedy marker fold/ladder refusal: tests/test_petitions.py,
    # tests/test_prompt_sentinel_audit.py and tests/test_petitions_
    # review.py all gained nodes, in-process, no real subprocess, so
    # all count in smoke too), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 6756/464, `-m smoke --collect-only` -> smoke 5059/340.
    # Task 005 retry: +4 tests, no new module (review.md's adjudication-
    # only block + its render helper and the mid-run prompt in tests/
    # test_petitions_review.py; the selfdev-v027 shape on the inserted
    # remedy task in tests/test_midrun_refuted_continues.py), measured the
    # same way -> fast 6760/464, smoke 5063/340.
    # Task 005 second retry: +1 test, no new module (the overrun post-
    # marker remedy refused on review's own contract ladder, tests/
    # test_petitions.py), measured the same way -> fast 6761/464, smoke
    # 5064/340.
    # Cure task cure-01-01 (PRD B.8/B.3/DoD 5): +5 tests, no new module
    # (tests/test_router.py's task-selection prompt now carries a real
    # ordering-phrase check plus 5 parametrized mutation cases, replacing
    # a tautological assertion), measured the same way -> fast 6766/464,
    # smoke 5069/340.
    # Cure task cure-01-01, second attempt: +37 tests, no new module
    # (the B.8 check is now a whole-line allowlist of vetted scaffolding,
    # proven by 35 sentence-x-position mutations, one more rule-constant
    # mutation and a last-worker-iteration variant of the positive case),
    # measured the same way -> fast 6803/464, smoke 5106/340.
    # Task 001 (#279, PRD v0.29 A.1-A.4): +5 tests / +1 module (tests/
    # test_repoll_backoff.py; the module spawns no real subprocess, an
    # in-process `LoopSupervisor._step_worker()` with a scripted runner
    # like `tests/test_progress_claim_corroboration.py`'s own, so it
    # counts in smoke too), measured the same way -> fast 6808/465,
    # smoke 5111/341.
    # Task 003 (#280, PRD v0.29 B.1-B.3): +8 tests / +1 module (tests/
    # test_cure_sweep_reopen.py; direct `state.insert_cure_tasks`/
    # `plan_ingestion.validate_proposal_shape` calls against an in-memory
    # `RunDir`, no real subprocess, so it counts in smoke too), measured
    # the same way -> fast 6816/466, smoke 5119/342.
    # Task 003 retry: +1 test (the literal-name event-type node in tests/
    # test_cure_sweep_reopen.py), measured the same way -> fast 6817/466,
    # smoke 5120/342.
    # Task 002 (#279, PRD v0.29 A.5): +4 tests / +1 module (tests/
    # test_wait_task_prompt.py; the module builds the worker prompt via
    # `LoopSupervisor.build_prompt("worker")`, no real subprocess, so it
    # counts in smoke too), measured the same way -> fast 6821/467,
    # smoke 5124/343.
    # Task 006: +4 tests / +1 module (tests/test_sweep_shape_rules.py),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # 6828/469, `-m smoke` -> 5131/345.
    # Task 005 (#281, PRD v0.29 C): +6 tests / +1 module (tests/
    # test_worker_verdict_recovery.py; direct `LoopSupervisor._step_worker()`
    # calls against a hand-built `RunDir`, no real subprocess, so it counts
    # in smoke too), measured the same way -> fast 6834/470, smoke 5137/346.
    # Task 007 (PRD v0.29 G): +11 tests, no new module (tests/
    # test_writing_a_prd_skill.py: one presence test per G.1 item plus one
    # for G.3 and one for G.4, plus a discriminator sanity test; pure text
    # assertions, no subprocess, so counted in smoke too), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 6845/470,
    # `-m smoke` -> 5148/346.
    # Task 008 (PRD v0.29 F.2-F.3): +1 test, no new module (tests/
    # test_packaging_metadata.py::test_the_declared_version_is_at_least_0_29_0;
    # the module already spawns a real subprocess elsewhere, so it stays out
    # of smoke), measured `.venv/bin/python -m pytest -q -m fast
    # --collect-only` -> 6846/470, `-m smoke` -> 5148/346.
    # Cure-01-01 (PRD v0.29 B.2/B.5, DoD 2, #280): +4 tests, no new module
    # (tests/test_cure_invalidates.py: a sweep stays pending through a
    # test-only cure with empty invalidates, through invalidates naming its
    # own path, through a cure that lands no commit at all, and the direct
    # `records_pending_reconciliation` exclusion unit -- pure in-process,
    # no subprocess, so counted in smoke too), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 6850/470,
    # `-m smoke` -> 5152/346.
    # Cure-01-02 (PRD v0.29 C.1-C.3/F.1): +3 tests, no new module (tests/
    # test_worker_verdict_recovery.py: a schema-invalid verdict beside a
    # valid fenced payload skips shape 1's recovery and falls to the
    # generic schema ladder, ladder exhaustion never emits `worker.
    # verdict_absent`, and a valid-JSON-but-non-dict last line still takes
    # shape 3 -- pure in-process, no subprocess, so counted in smoke too),
    # measured `.venv/bin/python -m pytest -q -m fast --collect-only` ->
    # 6853/470, `-m smoke` -> 5155/346.
    # Cure-01-02 retry: +6 tests, no new module (the same file: a present
    # `verdict` key of ANY value -- null, int, empty string, list -- beside
    # a valid fence skips shape 1, plus a present null with no fence that
    # exhausts or is repaired by the generic schema ladder), measured the
    # same way -> fast 6859/470, smoke 5161/346.
    # G1 (this run): +32 tests / +3 modules (widespread in fast and smoke
    # both), measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> fast 6894/473, `-m smoke` -> smoke 5195/349.
    # G2 (this run): +62 tests / +3 modules (widespread in fast and smoke
    # both), measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> fast 6956/477, `-m smoke` -> smoke 5257/353.
    # G3 (this run): +80 tests / +5 modules (smoke), +80 tests / +5 modules
    # (fast), measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> fast 7036/482, `-m smoke` -> smoke 5336/358.
    # T09 (this run): +104 tests / +1 module in fast and +93 tests / +1
    # module in smoke (tests/test_refused_fault.py, plus refusal cases in
    # test_fault_classifier.py and test_cli_fault_explanation.py), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> fast
    # 7157/484, `-m smoke` -> smoke 5446/360.
    # v0.31 polish: +28 tests / +1 module in fast and +23 tests / +1 module
    # in smoke, measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> fast 7244/488, `-m smoke` -> smoke 5528/364.
    # v0.31 final-review fix (pi-model_not_found case, one more test per
    # tier), measured `.venv/bin/python -m pytest -q -m fast --collect-only`
    # -> fast 7247/488, `-m smoke` -> smoke 5530/364.
    # v0.31.1 (#288): +5 tests / +1 module (tests/test_hub_current_iteration.py),
    # measured by the gate's fast tier -> fast 7252/489, smoke 5535/365.
    # #289 router panel: +5 tests in tests/test_router_task_selection.py (an
    # existing module) -> fast 7257/489, smoke 5540/365.
    # #290 iteration thinking/effort: +11 tests in existing modules
    # (test_tier_dispatch, test_hub_iteration_dialog, test_cli_iteration_detail)
    # -> fast 7268/489, smoke 5543/365.
    # #291 run start and pause events: +5 tests in the new
    # tests/test_run_pause_events.py, +3 in test_episode_scoped_ending.py
    # -> fast 7276/490, smoke 5551/366.
    # #291 shared run-timing helper, hub header rows, `ralphctl status` lines:
    # +10 tests in the new tests/test_run_timing.py -> fast 7286/491,
    # smoke 5561/367.
    # #292 undefer route and loop release: +15 tests in the new
    # tests/test_undefer.py, +2 route-inventory cases -> fast 7301/492,
    # smoke 5576/368.
    # #292 `ralphctl undefer`, hub proxy route and button text: +13 tests in
    # the new tests/test_undefer_surfaces.py -> fast 7314/493, smoke 5589/369.
    # #293 router-call link: +5 tests in the new tests/test_router_call_link.py
    # -> fast 7319/494, smoke 5594/370.
    # #294 paged artifact listing, capped view, download route: +38 tests in
    # the new tests/test_artifact_paging.py -> fast 7357/495, smoke 5632/371.
    # #294 artifacts browse modal + bounded summary: +6 tests in
    # tests/test_artifact_paging.py and +8 in the new
    # tests/test_artifact_browser_js.py -> fast 7371/496, smoke 5646/372.
    # #295 hub provisioning table: +7 tests / +1 module
    # (tests/test_provisioning_table.py) -> fast 7378/497, smoke 5653/373.
    # #296 run-list COST column: +9 tests / +1 module
    # (tests/test_run_cost_column.py) -> fast 7387/498, smoke 5662/374.
    # #291 firstStartedAt resume cure: +3 tests / +0 modules
    # (tests/test_episode_scoped_ending.py) -> fast 7390/498, smoke 5665/374.
    # #291 original-start cure, second pass: +5 tests / +0 modules
    # (tests/test_episode_scoped_ending.py) -> fast 7395/498, smoke 5670/374.
    # #298 cost grouped by payer: +60 tests / +1 module
    # (tests/test_payer_billing.py) and +3 in tests/test_llm_profile_examples.py
    # (the claude-sub example) -> fast 7458/499, smoke 5733/375.
    # #298 review cures: +10 tests / +0 modules (tests/test_payer_billing.py:
    # stamped zero-quote, mixed-payer headline, control-character labels)
    # -> fast 7468/499, smoke 5743/375.
    # #297 docker access replayed on resume: +22 tests / +1 module
    # (tests/test_cli_docker_access_replay.py), +1 in
    # tests/test_cli_docker_integration.py (real daemon, skipped without one)
    # -> fast 7491/500, smoke 5766/376.
    # #297 review cures: +3 tests / +0 modules
    # (tests/test_cli_docker_access_replay.py: a damaged record refuses a bare
    # resume and auto-resume, and reads as unreadable) -> fast 7494/500,
    # smoke 5769/376.
    # #300 A: output_truncated fault class: +21 tests / +1 module
    # (tests/test_output_truncated_fault_class.py) -> fast 7515/501,
    # smoke 5790/377.
    # #300 B (judge retry): +32 tests / +1 module (tests/test_judge_retry.py)
    # -> fast 7547/502, smoke 5822/378.
    # #300 B (no-verdict park): +8 tests / +1 module
    # (tests/test_judge_no_verdict_park.py) -> fast 7555/503, smoke 5830/379.
    # #300 B (review retry/park): +12 tests / +1 module
    # (tests/test_review_truncation_retry.py) -> fast 7567/504, smoke 5842/380.
    # #300 C (undefer missing route): +20 tests / +1 module
    # (tests/test_hub_undefer_route_missing.py) -> fast 7587/505,
    # smoke 5862/381.
    # Version floor (0.32.3): +1 test in tests/test_packaging_metadata.py ->
    # fast 7600/506, smoke 5874/382.
    # #300 B.1 (review empty_reply retry): +7 tests in
    # tests/test_review_truncation_retry.py -> fast 7607/506, smoke 5881/382.
    # cure-01-01-2: +3 docs tests in tests/test_docs_semantics.py -> fast 7617.
    # v0.33 task 001 (codex registration): +15 tests / +1 module
    # (tests/test_codex_harness_registration.py), measured `-m fast
    # --collect-only` -> fast 7632, `-m smoke --collect-only` -> smoke 5900.
    # v0.33 task 002 (codex effort table, metered billing): +38 tests in
    # tests/test_codex_harness_registration.py and +1 ingestion-lint test for
    # src/ralphd/harness/codex.py, measured `-m fast --collect-only` -> fast
    # 7671/508, `-m smoke --collect-only` -> smoke 5939/384.
    # v0.33 task 003 (fake codex CLI): +18 tests / +1 module
    # (tests/test_stub_codex.py), measured `-m fast --collect-only` -> fast
    # 7689/509, `-m smoke --collect-only` -> smoke 5957/385.
    # v0.33 task 004 (codex normaliser): +15 tests / +1 module
    # (tests/test_codex_normaliser.py) and +1 ingestion-lint test for
    # src/ralphd/harness/codex_normalise.py, measured `-m fast --collect-only`
    # -> fast 7705, `-m smoke --collect-only` -> smoke 5973.
    # v0.33 task 005 (codex usage/failure/tolerance + parity): +15 tests in
    # tests/test_codex_normaliser.py and +33 tests / +1 module
    # (tests/test_codex_transcript_parity.py), measured `-m fast
    # --collect-only` -> fast 7753, `-m smoke --collect-only` -> smoke 6021.
    # v0.33 task 006 (codex wrapper and CodexRunner config/argv): +26 tests /
    # +1 module (tests/test_codex_runner.py) and +1 ingestion-lint test for
    # src/ralphd/harness/skills_index.py, measured `-m fast --collect-only`
    # -> fast 7780, `-m smoke --collect-only` -> smoke 6048.
    # v0.33 task 007 (codex env scrub, gateway fault, token masking): +5 tests
    # in tests/test_codex_runner.py, +3 in tests/test_fault_classifier.py, +6
    # in tests/test_llm_profile_examples.py, no new module, measured `-m fast
    # --collect-only` -> fast 7794, `-m smoke --collect-only` -> smoke 6061.
    # Task 008: +23 tests (tests/test_codex_runner.py, +2 in
    # tests/test_fault_classifier.py) and no new module, measured `-m fast
    # --collect-only` -> fast 7817/512, `-m smoke --collect-only` -> smoke
    # 6082/388. Task 008 retry: +2 tests (both harness gates share
    # compare_versions), measured `-m fast --collect-only` -> fast 7819/512,
    # `-m smoke --collect-only` -> smoke 6084/388.
    # Task 009 (codex B.4): +13 tests / +0 modules (tests/test_codex_runner.py,
    # tests/test_codex_normaliser.py), measured `-m fast --collect-only` ->
    # fast 7832/512, `-m smoke --collect-only` -> smoke 6097/388.
    # Task 009 retry: +4 tests / +0 modules (cap-kill claim discard, live
    # codex pricing wiring, stub claim knob), measured `-m fast
    # --collect-only` -> fast 7836/512, `-m smoke --collect-only` -> smoke
    # 6101/388.
    # Task 010 (codex hat-tool MCP relay): +16 tests / +1 module
    # (tests/test_codex_hat_tools.py, 15, plus the ingestion lint for
    # src/ralphd/harness/codex_mcp.py), measured `-m fast --collect-only` ->
    # fast 7852/513, `-m smoke --collect-only` -> smoke 6117/389.
    # Task 011 (codex pin in the image): +10 tests / +1 module
    # (tests/test_image_codex_pin.py), measured `-m fast --collect-only` ->
    # fast 7862/514, `-m smoke --collect-only` -> smoke 6127/390.
    # Task 012 (codex_runtime doctor check, llm test --harness): +31 tests /
    # +1 module (tests/test_doctor_codex_runtime.py, 31), measured `-m fast
    # --collect-only` -> fast 7893/515, `-m smoke --collect-only` -> smoke
    # 6158/391.
    # Task 013 (version 0.33.0): +2 tests in tests/test_packaging_metadata.py,
    # measured `-m fast --collect-only` -> fast 7895/515, `-m smoke
    # --collect-only` -> smoke 6158/391.
    # cure-01-01 (stderr.log through scrub_text): +4 tests in
    # tests/test_codex_runner.py, measured `-m fast --collect-only` -> fast
    # 7899/515, `-m smoke --collect-only` -> smoke 6162/391.
    # cure-01-01 retry (the wrapper never writes stderr.log): the seeded-log
    # test is replaced by 3 tests in tests/test_codex_runner.py (+2), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 7901/515,
    # `-m smoke --collect-only` -> 6164/391.
    # cure-01-02 (llm ping stderr tail reads the codex wrapper log): +5 tests
    # in tests/test_llm_test_v031.py, measured `-m fast --collect-only` ->
    # 7906/515, `-m smoke --collect-only` -> 6169/391.
    # cure-01-01-2 (codex profile headers travel in the environment, never in
    # config.toml or wrapper.json): +5 tests in tests/test_codex_runner.py,
    # measured `-m fast --collect-only` -> 7911/515, `-m smoke
    # --collect-only` -> 6174/391.
    # cure-01-01-2 retry (a referenced credential header, end to end): +4
    # tests in tests/test_codex_runner.py, measured `-m fast --collect-only`
    # -> 7915/515, `-m smoke --collect-only` -> 6178/391.
    # cure-01-01-3 (JSON-escaped spellings of a secret are masked): +18 tests
    # in tests/test_codex_runner.py, measured `-m fast --collect-only` ->
    # 7933/515, `-m smoke --collect-only` -> 6196/391.
    # cure-01-01-3 retry (a secret is masked at any JSON nesting depth and in
    # escapes json.dumps never writes): +41 tests in tests/test_codex_runner.py,
    # measured `-m fast --collect-only` -> 7974/515, `-m smoke --collect-only`
    # -> 6237/391.
    # cure-01-01-3 second retry (a bare escaped string body, and final_text
    # with a map-only secret, are masked): +8 tests in
    # tests/test_codex_runner.py, measured `-m fast --collect-only` ->
    # 7982/515, `-m smoke --collect-only` -> 6245/391.
    # v0.34 task 001 (runner scaler commands): +22 tests / +1 module
    # (tests/test_runner_scaler_commands.py), measured `-m fast
    # --collect-only` -> 8004/516, `-m smoke --collect-only` -> 6267/392.
    # v0.34 task 002 (queue selection, idempotence, cap): +6 tests / +1 module
    # (tests/test_runner_scaler_queue.py), measured `-m fast --collect-only`
    # -> 8010/517, `-m smoke --collect-only` -> 6273/393.
    # v0.34 task 003 (JIT runner request): +6 tests / +1 module
    # (tests/test_runner_scaler_jit.py), measured `-m fast --collect-only`
    # -> 8016/518, `-m smoke --collect-only` -> 6279/394.
    # v0.34 task 004 (start deadline and reaping): +8 tests / +1 module
    # (tests/test_runner_scaler_reaping.py), measured `-m fast --collect-only`
    # -> 8024/519, `-m smoke --collect-only` -> 6287/395.
    # v0.34 task 005 (API resilience and the trust predicate): +32 tests / +2
    # modules (tests/test_runner_scaler_resilience.py, tests/test_runner_scaler_
    # trust.py), measured `-m fast --collect-only` -> 8056/521, `-m smoke
    # --collect-only` -> 6319/397.
    # v0.34 runner image task: +12 tests / +1 module (tests/test_runner_image.py),
    # measured the same way -> fast 8068/522, smoke 6331/398.
    # v0.34 task 007 (secret delivery and limits): +10 tests / +1 module
    # (tests/test_runner_scaler_secrets_limits.py), measured the same way ->
    # fast 8078/523, smoke 6341/399.
    # v0.34 task 008 (shared caches, build-once image refresh): +10 tests / +1
    # module (tests/test_runner_scaler_caches_refresh.py), measured the same way
    # -> fast 8088/524, smoke 6351/400.
    # v0.34 task 009 (image retention): +12 tests / +1 module
    # (tests/test_runner_scaler_prune.py), measured the same way ->
    # fast 8100/525, smoke 6363/401.
    # v0.34 task 010 (unit, sample config, runbook): +16 tests / +1 module
    # (tests/test_runner_scaler_unit_runbook.py), measured the same way ->
    # fast 8116/526, smoke 6379/402.
    # v0.34 cure 01-07 (hard deadline without job reads): +8 tests, no new
    # module (tests/test_runner_scaler_reaping.py), measured the same way ->
    # fast 8124/526, smoke 6387/402.
    # v0.34 cure 01-07 retry (unconditional exit cleanup): +17 tests, no new
    # module (tests/test_runner_scaler_reaping.py), measured the same way ->
    # fast 8141/526, smoke 6404/402.
    # v0.34 cure 01-01 (JIT file on a tmpfs-style mount, B.2): +9 tests, no new
    # module (tests/test_runner_scaler_secrets_limits.py), measured the same way
    # -> fast 8150/526, smoke 6413/402.
    # v0.34 cure 01-02 (host-wide admission lock and cap recheck): +9 tests, +1
    # module (tests/test_runner_scaler_admission.py), measured the same way ->
    # fast 8159/527, smoke 6413/402.
    # v0.34 cure 01-03 (a failed API call ends the pass): +43 tests, +1 module
    # (tests/test_runner_scaler_pass_failures.py), measured the same way ->
    # fast 8202/528, smoke 6455/403.
    # v0.34 cure 01-03 retry (every failed API call, a 4xx too, ends the pass):
    # +29 tests, no new module (4xx cases in tests/test_runner_scaler_pass_
    # failures.py, _resilience.py, _jit.py), measured the same way -> fast
    # 8231/528, smoke 6484/403.
    # v0.34 cure 01-04 (Retry-After and reset on a 5xx, backoff cap for any
    # streak): +21 tests, no new module (tests/test_runner_scaler_resilience.py),
    # measured the same way -> fast 8252/528, smoke 6505/403.
    # v0.34 retake of tests/test_runner_scaler_resilience.py: +6 tests, no new
    # module, measured the same way -> fast 8258/528, smoke 6511/403.
    # v0.34 cure 01-05 (exit cleanup lifecycle): +4 tests, no new module
    # (tests/test_runner_scaler_reaping.py), measured the same way -> fast
    # 8262/528, smoke 6515/403.
    # v0.34 retake of tests/test_runner_scaler_secrets_limits.py: +1 test (the
    # exact-boundary load check), no new module, measured the same way -> fast
    # 8263/528, smoke 6516/403.
    # v0.34 cure 01-06 (job-image prune by reference age): +13 tests, no new
    # module (tests/test_runner_scaler_prune.py), measured the same way -> fast
    # 8276/528, smoke 6529/403.
    # v0.34 cure 01-06 retries (event-log coverage, then tag-to-image identity
    # across invocations): +10 and +9 tests, no new module, measured the same
    # way -> fast 8295/528, smoke 6548/403.
    # v0.34 re-take of tests/test_runner_image.py: +5 tests, no new module,
    # measured the same way -> fast 8300/528, smoke 6553/403.
    # v0.34 re-take of tests/test_runner_scaler_queue.py: +5 tests, no new
    # module, measured the same way -> fast 8305/528, smoke 6558/403.
    # v0.34 re-take of tests/test_runner_scaler_prune.py: +4 tests, no new
    # module, measured the same way -> fast 8309/528, smoke 6562/403.
    # v0.34 cure 01-01-2 (server-directed waits are never shortened): +76
    # tests, no new module, measured the same way -> fast 8385/528, smoke
    # 6638/403.
    # v0.34 re-take of tests/test_runner_scaler_resilience.py: +7 tests, no new
    # module, measured the same way -> fast 8392/528, smoke 6645/403.
    # v0.35 ci.yml (tests/test_ci_workflow_guard.py, new module; the gate
    # worker-count guard gains two nodes): +19 tests / +1 module, measured the
    # same way -> fast 8411/529, smoke 6664/404.
    # v0.35 docker and browser jobs plus browser-image.yml (guard nodes in
    # tests/test_ci_workflow_guard.py, one more run_bounded workflow
    # parametrization): +8 tests, no new module, measured the same way ->
    # fast 8419/529, smoke 6672/404.
    # v0.35 `required` verdict job (guard nodes in
    # tests/test_ci_workflow_guard.py): +8 tests, no new module -> fast
    # 8427/529, smoke 6680/404.
    # v0.35 run_bounded guard over ci.yml (exempt jobs, inherited bounds,
    # tests/test_run_bounded_timeout_marker.py): +9 tests, no new module -> fast
    # 8436/529, smoke 6689/404.
    # v0.35 flaky_infra marker (tests/test_flaky_infra_marker.py): +6 tests, +1
    # module, measured `-m fast --collect-only` -> fast 8442/530, `-m smoke`
    # -> smoke 6695/405.
    # v0.35 nightly image pull + non-cancelling group (3 guard nodes) -> fast 8452/531.
    # v0.35 scripts/allure_report.sh (tests/test_allure_report_script.py): +1 fast
    # node (the wrong-checksum one; the report node is docker) -> fast 8453/532,
    # smoke 6698/406.
    # v0.35 history carry-forward + scripts/allure_summary.py: 4 history nodes in
    # tests/test_allure_report_script.py, 2 in tests/test_allure_summary.py (new
    # module) -> fast 8459/533, smoke 6704/407.
    # v0.35 runner scaler job-root nodes (tests/test_runner_scaler_caches_
    # refresh.py, +4 tests), measured `--collect-only` -> fast 8463/533, smoke
    # 6708/407.
    # v0.35 runner scaler removal diagnostics (tests/test_runner_scaler_caches_
    # refresh.py, +5 tests, no new module), measured `--collect-only` -> fast
    # 8468/533, smoke 6713/407.
    # v0.35 runner scaler busy-runner reap guard (tests/test_runner_scaler_
    # caches_refresh.py, +3 tests, no new module) -> fast 8471/533, smoke
    # 6716/407.
    # v0.35 scripts/allure_env.sh: 4 nodes in tests/test_allure_env_script.py
    # (new module) and 2 guard nodes in tests/test_ci_workflow_guard.py ->
    # fast 8477/534, smoke 6722/408.
    # v0.35 nightly result capture: 6 nodes in tests/test_ci_dev_layout_matrix_
    # guard.py and 2 in tests/test_host_like_dev_layout_supplemental_run.py
    # (no new module), plus 1 curl-install node -> fast 8486/534, smoke 6722/408.
    # v0.35 report and publish: 3 nodes in tests/test_ci_workflow_guard.py and the
    # publish parameter of an exempt-job node in tests/test_run_bounded_timeout_
    # marker.py -> fast 8490/534.
    # v0.35 flaky_infra policy enforcement: 11 conflicting-marker nodes in
    # tests/test_flaky_infra_marker.py (no new module), measured `--collect-only`
    # -> fast 8500/534, smoke 6724/408.
    # v0.35 flaky in Allure: 3 fast nodes in the new tests/test_flaky_allure_
    # pipeline.py (its report-generator node is `docker`), measured
    # `--collect-only` -> fast 8503/535, smoke 6727/409.
    # v0.35 runner image in the Allure environment: 3 nodes in tests/test_ci_
    # workflow_guard.py (no new module), measured `--collect-only` -> fast
    # 8506/535, smoke 6730/409.
    # v0.36 requirement G (`exhausted` replaces `timed_out`): the new
    # tests/test_exhausted_hold.py, measured `--collect-only` -> fast 8526/536,
    # smoke 6748/410.
    # v0.36 `awaiting_input` with a persisted `inputQuestion`: the new
    # tests/test_awaiting_input_question.py, measured `--collect-only` -> fast
    # 8535/537, smoke 6757/410 (incl. 2 nodes in the hub parked-panel/payload
    # modules).
    # v0.36 clause-bound waiver store: the new tests/test_waiver_store_prompts.py,
    # measured `--collect-only` -> fast 8543/538, smoke 6765/411.
    # v0.36 per-approach cure rounds: the new tests/test_cure_rounds_per_
    # approach.py (+7), measured `--collect-only` -> fast 8550/539, smoke
    # 6772/412.
    # v0.36 one rejection ladder: the new tests/test_rejection_ladder.py (+25)
    # and the rewritten ladder tests of the retired discretionary-gate,
    # repeated-signature and ruling-re-park modules, measured `--collect-only`
    # -> fast 8555/540, smoke 6777/413.
    # v0.36 ladder retry: verified verdicts climb the ladder too (+7 nodes in
    # tests/test_rejection_ladder.py), measured -> fast 8562/540, smoke
    # 6784/413.
    # v0.36 `ralphctl answer`/`POST /answer`/hub answer panel over one writer:
    # the new tests/test_answer_outcomes.py (+40, one module) and the rewritten
    # retired-proceed, ruling-release and hub-panel nodes, measured
    # `--collect-only` -> fast 8601/541, smoke 6823/414.
    # v0.36 input timeout: the new tests/test_input_timeout.py (+32, one
    # module), measured `--collect-only` -> fast 8633/542, smoke 6855/415.
    # v0.36 input-park notifications: the new tests/test_input_timeout_
    # notifications.py (+15, one module), measured `--collect-only` -> fast
    # 8648/543, smoke 6870/416.
    # v0.36 self-healing stagnation and graph faults: the new tests/test_self_
    # heal_stagnation_graph.py (+12, one module) against the retired pause
    # nodes it replaces (the 0.35 escalation-text/digest/ruling-release nodes
    # for stagnation, the cycle and the edge), measured `--collect-only` ->
    # fast 8645/544, smoke 6867/417.
    # Task 010 (v0.36 F.3-F.6): +13 tests / +1 module
    # (tests/test_stop_routing_faults.py), measured the same way -> fast
    # 8658/545, smoke 6880/418.
    # Task 010 retry 2: the review contract faults take the judge retries
    # first (+4 nodes in tests/test_stop_routing_faults.py), measured
    # `--collect-only` -> fast 8662/545, smoke 6884/418.
    # Task 012 (v0.36 A): +tests/test_paused_is_operator_only.py and
    # tests/test_hub_unpause_button.py, -tests/test_other_escalations_digest.py
    # (it pinned the retired review-contract pause methods; covering nodes:
    # tests/test_stop_routing_faults.py), measured `--collect-only` -> fast
    # 8696/546, smoke 6918/419.
    # Task 011 (v0.36 H.1): +17 tests / +1 module (tests/test_compat_035_run_
    # dirs.py), measured `--collect-only` -> fast 8713/547, smoke 6935/420.
    # Task 013 (v0.36 I): +41 tests / +1 module (tests/test_spec_stop_states.py),
    # measured `--collect-only` -> fast 8754/548, smoke 6976/421.
    # Task 013 retry: +15 tests in the same module (per-occurrence roles, the
    # 0.35.0 release text), measured `--collect-only` -> fast 8769/548, smoke
    # 6991/421.
    # Task 013 second retry: -1 test in the same module (literal confinement:
    # the per-role pass cases fold into the flag list), measured
    # `--collect-only` -> fast 8769/548, smoke 6990/421.
    # v0.37 task 001: +22 tests / +1 module (tests/test_plan_phases_proposal.py),
    # in both tiers -> fast 8791/549, smoke 7012/422 (ceilings, i.e. the prior
    # ceiling plus the added tests).
    # v0.37 task 002: +19 tests / +2 modules (tests/test_plan_phases_insertion.py,
    # tests/test_plan_phases_planning_prompt.py), in both tiers -> fast
    # 8810/551, smoke 7031/424 (the prior ceiling plus the added tests).
    # v0.37 task 003: +25 tests / +1 module (tests/test_plan_phases_scheduler.py),
    # in both tiers -> fast 8835/552, smoke 7056/425 (the prior ceiling plus
    # the added tests).
    # v0.37 task 004: +5 tests / +2 modules (tests/test_phase_review_dispatch.py,
    # tests/test_phase_review_prompt.py), in both tiers -> fast 8840/554,
    # smoke 7061/427 (the prior ceiling plus the added tests).
    # v0.37 task 005: +12 tests / +1 module (tests/test_phase_gate_worker_edges.py),
    # in both tiers -> fast 8852/555, smoke 7073/428 (the prior ceiling plus
    # the added tests).
    # v0.37 task 006: +8 tests / +1 module (tests/test_phase_gate_peer_and_resume.py),
    # in both tiers -> fast 8860/556, smoke 7081/429 (the prior ceiling plus
    # the added tests).
    # v0.37 task 007: +7 tests / +1 module (tests/test_phase_gate_cure.py),
    # in both tiers -> fast 8867/557, smoke 7088/430 (the prior ceiling plus
    # the added tests).
    # v0.37 task 008: +12 tests / +1 module (tests/test_phase_gate_ladder.py),
    # in both tiers -> fast 8879/558, smoke 7100/431 (the prior ceiling plus
    # the added tests).
    # v0.37 task 009: +11 tests / +1 module (tests/test_phase_gate_final_and_record.py),
    # in both tiers -> fast 8890/559, smoke 7111/432 (the prior ceiling plus
    # the added tests).
    # v0.37 task 010: +10 tests / +1 module (tests/test_phase_gate_surfaces.py),
    # in both tiers -> fast 8900/560, smoke 7121/433 (the prior ceiling plus
    # the added tests).
    # v0.37 task 012: +9 tests / +2 modules (tests/test_plan_phases_no_phase_guard.py,
    # tests/test_plan_phases_036_compat.py), in both tiers -> fast 8909/562,
    # smoke 7130/435 (the prior ceiling plus the added tests).
    # v0.37 cure C.5: +9 tests / +0 modules (tests/test_phase_gate_peer_and_
    # resume.py), in both tiers -> fast 8918/562, smoke 7139/435 (the prior
    # ceiling plus the added tests).
    # v0.37 cure D.5: +7 tests / +0 modules (tests/test_phase_gate_ladder.py),
    # in both tiers -> fast 8925/562, smoke 7146/435 (the prior ceiling plus
    # the added tests).
    # v0.37 cure D.5 retake: +15 tests / +0 modules (tests/test_phase_gate_
    # ladder.py, the real-runner cut-short block), in both tiers -> fast
    # 8940/562, smoke 7161/435 (the prior ceiling plus the added tests).
    # v0.37 cure F.2: +6 tests / +1 module (tests/test_plan_phase_status_
    # publish.py), in both tiers -> fast 8946/563, smoke 7167/436 (the prior
    # ceiling plus the added tests).
    # v0.37 cure C.4: +14 tests / +0 modules (tests/test_phase_gate_peer_
    # and_resume.py), in both tiers -> fast 8960/563, smoke 7181/436 (the
    # prior ceiling plus the added tests).
    # v0.38 task 001: +42 tests / +1 module (tests/test_petitioned_settled.py),
    # in both tiers -> fast 9002/564, smoke 7223/437 (the prior ceiling plus
    # the added tests).
    # v0.38 task 006: +18 tests / +1 module in fast (tests/test_cli_version_
    # probe_outcomes.py, 16, and the two `cli-probe` INFRA_SIGNATURES rows'
    # parametrized nodes in tests/test_cli_fault_explanation.py), +16 tests /
    # +1 module in smoke -> fast 9020/565, smoke 7239/438 (the prior ceiling
    # plus the added tests).
    # v0.38 CI cure (fast lane red at ca76ee9b0): +2 tests in
    # tests/test_stub_env_marker_atomic.py, in both tiers -> fast 9022,
    # smoke 7241.
    # v0.38 task 006 retry: +18 tests in tests/test_cli_version_probe_
    # outcomes.py (empty probe output, stderr-only output, a non-executable
    # CLI on PATH, the live wrappers end to end), in both tiers -> fast
    # 9040, smoke 7259.
    # v0.38 task 007: +20 tests / +1 module (tests/test_terminal_sibling_
    # reap.py), in both tiers -> fast 9060/566, smoke 7279/439 (the prior
    # ceiling plus the added tests).
    # v0.38 task 008: +9 tests / +1 module (tests/test_creds_vars.py), in both
    # tiers -> fast 9069/567, smoke 7288/440.
    # v0.38 task 008 retry: +3 tests in tests/test_creds_vars.py (template
    # default `creds/` without job.yaml) -> fast 9072, smoke 7291.
    # v0.38 task 009: +8 tests / +1 module (tests/test_creds_vars_api_cli.py),
    # in both tiers -> fast 9080/568, smoke 7299/441.
    # v0.38 cure-01-01 (REFUTED form remedy fails the task): +4 tests (2 in
    # tests/test_refuted_remedy_form_vs_substance.py, 2 in tests/test_midrun_
    # refuted_continues.py), in both tiers -> fast 9084, smoke 7303.
    # v0.38 cure-01-01 retry: +2 tests in tests/test_midrun_refuted_continues.py
    # (mid-run form remedy; CONFIRMED and REFUTED in one reply), in both
    # tiers -> fast 9086, smoke 7305.
    # v0.38 task 002: +6 tests / +1 module (tests/test_petition_hold_prompt_
    # adjudication.py), in both tiers -> fast 9092/569, smoke 7311/442.
    # v0.38 task 002 retry: +1 test in tests/test_petition_hold_prompt_
    # adjudication.py (a REFUTED outcome fails the task and does not park),
    # in both tiers -> fast 9093, smoke 7312.
    # v0.38 task 003: +7 tests / +1 module (tests/test_review_state_key.py),
    # in both tiers -> fast 9100/570, smoke 7319/443.
    # v0.38 task 003 retry: +2 tests in tests/test_review_state_key.py (the
    # deferral stores the dispatch key; an equal key with nothing holding
    # the VERIFIED reuses it), in both tiers -> fast 9102, smoke 7321.
    # v0.38 task 003 second retry: +4 tests in tests/test_review_state_key.py
    # (a retried review binds its VERIFIED to the retry's HEAD; the first
    # attempt's unjudged HEAD is a changed key, two reply shapes each), in
    # both tiers -> fast 9106, smoke 7325.
    # v0.38 task 004: +11 tests / +1 module (tests/test_review_state_key_
    # edges.py: 8 tests; 3 control nodes added to tests/test_review_state_
    # key.py), in both tiers -> fast 9117/571, smoke 7336/444.
    # v0.38 task 004 retry: +1 test in tests/test_review_state_key.py (a
    # cure-round top-up since the gate's verdict dispatches the gate again),
    # in both tiers -> fast 9118, smoke 7337.
    # v0.38 task 005: +24 tests / +1 module (tests/test_amend_status_at_
    # the_door.py), in both tiers -> fast 9142/572, smoke 7361/445.
    # v0.38 task 005 retry: +4 tests in tests/test_amend_status_at_the_door.py
    # (a later ruling ends the status warning for good, by ruling order, and
    # a later cure-reopen ruling counts), in both tiers -> fast 9146, smoke
    # 7365.
    # v0.38 task 005 second retry: +4 tests in tests/test_amend_status_at_
    # the_door.py (an unreadable record never lets the mirror refuse, x2
    # ways each for a legal and an illegal ruling; one fallback node became
    # a degrade-layout node), in both tiers -> fast 9150, smoke 7369.
    # v0.38 task cure-01-01-2: net +7 tests in tests/test_amend_status_at_
    # the_door.py (an unreadable record asks the live engine; no engine
    # answer records nothing; the engine's status-ruling route; the four
    # unchecked-recording nodes were rewritten), in both tiers -> fast 9157,
    # smoke 7376.
    # v0.38 task cure-01-01-2 retry: +15 tests in tests/test_amend_status_
    # at_the_door.py (an engine that cannot read its own record current --
    # unparseable, wrong shape, no task list, EACCES, with or without a
    # last-good cache -- supplies no decision; an answer not marked
    # authoritative records nothing; the route's 503), in both tiers ->
    # fast 9172, smoke 7391.
    # v0.38 task cure-01-01-2 second retry: +31 tests in tests/test_amend_
    # status_at_the_door.py (a null or non-string status is a task the door
    # and the applier refuse, never an unknown id; an id only the mirror
    # names needs --force; the route's 503 on a non-UTF-8 record and its
    # cache-free read), in both tiers -> fast 9203, smoke 7422.
    # v0.38 task 010: +10 tests / +2 modules (tests/test_no_petition_run_
    # unchanged.py, tests/test_compat_037_run_dirs.py), in both tiers ->
    # fast 9213/574, smoke 7432/447.
    # v0.38 task cure-01-01-3: +62 tests / +1 module (tests/test_non_
    # findings_park_contracts.py: the petition_hold and verified_unchanged
    # answer, event and notification contracts), in both tiers -> fast
    # 9275/575, smoke 7494/448.
    # v0.38 task cure-01-01-3 retry: +10 tests in that same module (the
    # configured-notifier POST counts and the doc overclaim guards), in both
    # tiers -> fast 9285/575, smoke 7504/448.
    # v0.38 task cure-01-01-4: +7 tests / +1 module (tests/test_petition_
    # hold_chain_and_unfiled.py: chain holds, a hold beside a doomed task, an
    # unfiled petition), in both tiers -> fast 9292/576, smoke 7511/449.
    # v0.38 task cure-01-01-4 retry: +6 tests in that same module (every
    # root on every branch: two-root fan-in, deep two-branch joins, a join of
    # a petitioned and a dead branch, a cycle, the SPEC guard), in both
    # tiers -> fast 9298/576, smoke 7517/449.
    # v0.38 task cure-01-01-4 second retry: +8 tests / +1 module (tests/
    # test_petition_hold_phase_gate.py: a hold behind a closed phase gate),
    # in both tiers -> fast 9306/577, smoke 7525/450.
    # v0.38 task cure-01-02: +15 tests / +1 module (tests/test_waiver_survives_
    # status_ruling.py: a status-only ruling does not revoke a waiver), in
    # both tiers -> fast 9321/578, smoke 7540/451.
    # v0.38 task cure-01-03: net +2 tests, no module (tests/test_review_state_
    # key.py: the reuse-on-equal-key node became three parking nodes), in both
    # tiers -> fast 9323/578, smoke 7542/451.
    # v0.38 task cure-01-03 retry: +3 tests, no module (tests/test_review_
    # state_key.py: an origin marker cleared x2, a withdrawn steering file),
    # in both tiers -> fast 9326/578, smoke 7545/451.
    # v0.38 task cure-01-04: +12 tests / +1 module (tests/test_verified_
    # unchanged_blockers.py), in both tiers -> fast 9338/579, smoke 7557/452.
    # v0.38 task cure-01-05: +7 tests net, no module (tests/test_review_state_
    # key.py: the gate's cure_top_up case dropped, 8 nodes on the key-alone
    # rule added), in both tiers -> fast 9345/579, smoke 7564/452.
    # v0.38 task cure-01-05 retry: +6 tests, no module (tests/test_review_
    # state_key.py: the key is compared before the budget -- an equal key
    # parks with the iteration budget spent x2 or the deadline passed, an
    # approved key after the deadline; a changed key takes the budget tail;
    # an abort still ends the run), in both tiers -> fast 9351, smoke 7570.
    # v0.38 task cure-01-05 red-test cure: +1 test net, no module (tests/
    # test_budget_cure_passes.py: the top-up-then-unpause node rewritten to
    # park verified_unchanged, plus the answer path taking the cure pass), in
    # both tiers -> fast 9352, smoke 7571.
    # v0.38 task cure-01-05 second retry: +7 tests, no module (tests/test_
    # review_state_key.py: the gate park holds through the paused step with
    # no budget left x2, an abort over it still ends the run, other parks
    # still take the budget tail x2, a raised iteration/approach budget does
    # not reopen the key x2), in both tiers -> fast 9359, smoke 7578.
    # v0.38 task cure-01-06: +12 tests, no module (tests/test_cli_version_
    # probe_outcomes.py: a version on stderr alone at/below the minimum, on
    # stderr after unparseable stdout, stdout winning over stderr, both
    # streams below, a bare number on stderr not a version; x2 harnesses), in
    # both tiers -> fast 9371, smoke 7590.
    # v0.39 task 001: +51 tests / +1 module (tests/test_cli_version_pins.py:
    # the SDK and codex pin guards, the bundled-CLI minimum and the 2.1.330
    # routing scrub for both harnesses), in both tiers -> fast 9422/580,
    # smoke 7641/453.
    # v0.39 task 004: +9 tests / +1 module (tests/test_spend_counters.py), in
    # both tiers -> fast 9431/581, smoke 7650/454.
    # v0.39 task 003: +27 tests / +1 module (tests/test_cli_spend_caps.py), in
    # both tiers -> fast 9458/582, smoke 7677/455.
    # v0.39 task 005: +13 tests / +1 module (tests/test_spend_enforcement.py),
    # in both tiers -> fast 9471/583, smoke 7690/456.
    # v0.39 task 006: +17 tests / +1 module (tests/test_spend_interrupt.py),
    # in both tiers -> fast 9488/584, smoke 7707/457.
    # v0.39 task 007: +40 tests / +1 module (tests/test_budget_spend.py), in
    # both tiers -> fast 9528/585, smoke 7747/458.
    # v0.39 task 008: +12 tests / +1 module (tests/test_spend_display.py), in
    # both tiers -> fast 9540/586, smoke 7759/459.
    # v0.39 task 009: +11 tests / +1 module (tests/test_spend_warning.py), in
    # both tiers -> fast 9551/587, smoke 7770/460.
    # v0.39 task 010: +5 tests / +1 module (tests/test_hub_spend_bars.py), in
    # both tiers -> fast 9556/588, smoke 7775/461.
    # v0.39 task 011: +15 tests / +3 modules (tests/test_compat_038_run_dirs.py,
    # tests/test_no_spend_caps_run_unchanged.py, tests/test_release_version.py),
    # in both tiers -> fast 9571/591, smoke 7790/464.
    # v0.39 task cure-01-01: +15 tests / +1 module (tests/test_spend_every_
    # dispatch.py) -> fast 9586/592, smoke 7805/465; its second retry: +4
    # tests in tests/test_spend_enforcement.py (B.2 replans from every
    # hat-bearing step) -> fast 9590/592, smoke 7809/465.
    # v0.39 task cure-01-02: +31 tests / +1 module (tests/test_spend_replan_
    # matrix.py) -> fast 9621/593, smoke 7840/466.
    # v0.39 task cure-01-03: +12 tests / +1 module (tests/test_spend_
    # reflection.py) -> fast 9633/594, smoke 7852/467; its retry: +3 tests
    # in the same module (live-interrupted reflection records) -> fast
    # 9636/594, smoke 7855/467; its second retry: +8 tests, no new module
    # (6 in tests/test_spend_reflection.py, 2 in tests/test_spend_interrupt.py:
    # a spend cut reported in dollars with no tokens) -> fast 9644/594,
    # smoke 7863/467.
    # v0.40 task 001: +34 tests / +1 module (tests/test_spend_provider_keys.py),
    # in both tiers -> fast 9678/595, smoke 7897/468.
    # v0.40 task 002: +9 tests / +1 module (tests/test_spend_provider_counters.py),
    # in both tiers -> fast 9687/596, smoke 7906/469.
    # v0.40 task 003: +14 tests / +1 module (tests/test_spend_provider_enforcement.py),
    # in both tiers -> fast 9701/597, smoke 7920/470.
    # v0.40 task 004: +9 tests net (tests/test_spend_provider_keys.py, +8;
    # tests/test_cli_spend_caps.py, +1), in both tiers -> fast 9710/597,
    # smoke 7929/470.
    # v0.40 task 005: +16 tests / +1 module (tests/test_spend_provider_interrupt.py),
    # in both tiers -> fast 9726/598, smoke 7945/471.
    # v0.40 task 006: +44 tests / +1 module (tests/test_budget_spend_provider.py),
    # in both tiers -> fast 9770/599, smoke 7989/472.
    # v0.40 task 007: +12 tests / +1 module (tests/test_spend_provider_display.py),
    # in both tiers -> fast 9782/600, smoke 8001/473.
    # v0.40 task 008: +2 tests (tests/test_hub_spend_bars.py), in both tiers
    # -> fast 9784/600, smoke 8003/473.
    # v0.40 task 009: +12 tests / +1 module (tests/test_spend_provider_compat_039.py;
    # the guard, release-version tests), in both tiers -> fast 9796/601, smoke 8015/474.
    # v0.40 task 009 retry: +10 tests (tests/test_no_spend_caps_run_unchanged.py:
    # the 0.39 goldens, the hat- and total-spelled provider checks), in both
    # tiers -> fast 9806/601, smoke 8025/474.
    # v0.40 task 009 second retry: +4 tests (tests/test_budget_spend_provider.py:
    # the engine's live unpriceable-provider refusal), in both tiers -> fast
    # 9810/601, smoke 8029/474.
    # v0.40 task steer-011-01: +3 tests, no new module (tests/test_spend_
    # provider_legacy_readers.py: CLI `cost --json` and the hub cost view keep
    # a hat-recorded approach on a provider row), in both tiers -> +3 each.
    # v0.40 task cure-01-02-2: +15 tests, no new module (tests/test_spend_
    # provider_legacy_readers.py: a hat-only run's offline readers keep 0.39's
    # persisted counters; a provider cap still rebuilds), in both tiers -> +15 each.
    # Task 005: +4 modules (the component modules named at the `component` row), the
    # fast tier collects 602 modules, measured `.venv/bin/python -m pytest -q
    # --collect-only -m fast` -> modules 602 (the tests stay under their ceiling).
    # Task 006: +2 modules (tests/component/engine/test_stub_shims.py and
    # tests/component/docs/test_stub_env_ratchet.py), measured the same way -> modules 604.
    # Task 006 retry: +1 module (tests/component/engine/test_docker_image_share.py), red at
    # aad28d7a9 (the commit added the module and not its room), measured `.venv/bin/python -m
    # pytest -q --collect-only -m fast` -> modules 605 and `-m smoke` -> modules 475.
    # Task 007: +3 modules (tests/component/docs/test_unit_boundary.py, test_covers_guard.py,
    # test_below_e2e_ratchets.py), measured the same way -> fast 608, smoke 478.
    # Task 008: +1 module (tests/component/docs/test_area_table.py, 5 nodes), measured
    # `.venv/bin/python -m pytest -q --collect-only -m fast` -> modules 609 and `-m smoke` ->
    # modules 479 (the move itself changes no tier's membership).
    # Task 009: +1 smoke module (tests/component/docs/test_test_layout_guard.py: the node that
    # asserts no flat module is exempt and tests/flows/ is gone, measured `.venv/bin/python -m
    # pytest -q --collect-only -m smoke` -> modules 480, tests 7972; `-m fast` stays 609 modules,
    # 9835 tests).
    # Task 011: the L2 harness. +35 component tests / +3 modules (tests/component/distributed/
    # test_l2_images.py, test_l2_stack.py, test_l2_placement_records.py) and +16 unit nodes (the
    # source-file parametrization over the 16 new src/ralphd/testing/l2 modules), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 9886/612, `-m smoke` -> 8023/483.
    # Task 012: the L2 scenarios and the scoped fault proxy. +25 component tests / +1 module
    # (tests/component/distributed/test_l2_scenario.py) and +2 unit nodes (the source-file
    # parametrization over the new src/ralphd/testing/l2/scenario.py and faultproxy.py), measured
    # `.venv/bin/python -m pytest -q -m fast --collect-only` -> 9913/613, `-m smoke` -> 8050/484.
    # Task 013: the dev-layout script's mechanics module leaves the nightly lane for `fast` (27
    # nodes, 3 removed with the cells, 1 module), +10 unit guard nodes / +1 module
    # (tests/unit/test_dev_layout_removal_guard.py), +2 component nodes, measured `-m fast
    # --collect-only` -> 9956/616, `-m smoke` -> 8060/485.
    # Task 015: the shard plan's component tests, +42 nodes / +1 module
    # (tests/component/docs/test_shard_plan.py), measured `-m fast --collect-only` -> 9998/617,
    # `-m smoke` -> 8102/486.
    # Task 015 retry: +2 zero-second explicit-count nodes in test_shard_plan.py, measured
    # `-m fast --collect-only` -> 10000/617, `-m smoke` -> 8104/486.
    # Task 020: the gate guard (tests/component/docs/test_jenkinsfile_gate_guard.py) and the merge
    # script's tests (test_merge_junit.py) join, the plan's new functions get nodes in
    # test_shard_plan.py, and the Jenkinsfile guard's parametrised nodes change shape, measured
    # `-m fast --collect-only` -> 10069/619, `-m smoke` -> 8164/488.
    # Task 016: the wheelhouse module (tests/component/docs/test_wheelhouse.py), the ImageSet
    # prepare and no-build nodes, and the Jenkinsfile guards' image and wheelhouse nodes, measured
    # `-m fast --collect-only` -> 10106/620, `-m smoke` -> 8200/489.
    # Task 016 retry: +5 gate-guard nodes for an image step built on two nodes, measured
    # `-m fast --collect-only` -> 10111/620, `-m smoke` -> 8205/489.
    # Task 017: the risky-path and verify-task modules (tests/component/docs/test_risky_paths.py,
    # test_verify_task.py) and two area-table guard nodes, measured `-m fast --collect-only`
    # -> 10189/622, `-m smoke` -> 8283/491.
    # Task 017 retry: +3 verify-task nodes for the on-disk selection (a new unit module, a moved plan
    # module, the real selection on disk), measured `-m fast --collect-only` -> 10192/622,
    # `-m smoke` -> 8286/491.
    # Task 018: +10 nodes / +1 module (tests/component/docs/test_product_unchanged.py), measured
    # `-m fast --collect-only` -> 10202/623, `-m smoke` -> 8296/492.
    # Task 018 retry: +2 product-unchanged nodes (a checkout without origin/main fails, a planted
    # origin/main ref), and test_engine_uid_boundary.py's cross-thread root-window node goes with
    # the privsep.py change it covered (reverted: outside F), measured `-m fast --collect-only`
    # -> 10203/623, `-m smoke` -> 8298/492.
    # Cure 01-03: +37 layout-guard nodes in test_test_layout_guard.py (a test module in a
    # first-party directory outside tests/, by path, including ones named like generated trees,
    # and virtualenvs, other checkouts and root-level outputs skipped by identity), measured
    # `-m fast --collect-only` -> 10240/623, `-m smoke` -> 8335/492.
    # Cure 01-03 retry: +13 layout-guard nodes (git decides what is first-party: a tracked
    # environment fixture never exempts a tracked test module), measured `-m fast --collect-only`
    # -> 10253/623, `-m smoke` -> 8348/492.
    # Cure 01-01: +15 arm64-worker guard nodes in tests/unit/test_jenkinsfile_guard.py, measured
    # `-m fast --collect-only` -> 10268/623.
    # Cure 01-01 retry: +43 arm64-worker guard and run-requirement nodes in
    # tests/unit/test_jenkinsfile_guard.py, measured `-m fast --collect-only` -> 10311/623.
    # Cure 01-01 second retry: +7 dispatch-shadow nodes in tests/unit/test_jenkinsfile_guard.py and
    # +7 arm64 tier-run nodes in tests/component/docs/test_jenkinsfile_gate_guard.py, measured
    # `-m fast --collect-only` -> 10325/623, `-m smoke` -> 8355/492.
    # Cure 01-02: +6 delivery nodes in tests/component/docs/test_wheelhouse.py and +12 per-architecture
    # wheelhouse guard nodes in tests/component/docs/test_jenkinsfile_gate_guard.py, measured
    # `-m fast --collect-only` -> 10343/623, `-m smoke` -> 8373/492.
    # Cure 01-02 retry: +10 arm64-worker wheelhouse nodes in tests/unit/test_jenkinsfile_guard.py,
    # +9 only-Prepare-builds nodes in tests/component/docs/test_jenkinsfile_gate_guard.py and +6
    # cold arm64 worker nodes in tests/component/docs/test_wheelhouse.py, measured
    # `-m fast --collect-only` -> 10368/623, `-m smoke` -> 8388/492.
    # Cure 01-03: +1 root-anchored packaging-ignore node in tests/component/docs/
    # test_test_layout_guard.py, measured `-m fast --collect-only` -> 10369/623, `-m smoke` -> 8389/492.
    # Cure 01-04: +9 lint-lane layout-guard nodes in tests/component/docs/test_jenkinsfile_gate_guard.py,
    # measured `-m fast --collect-only` -> 10378/623, `-m smoke` -> 8398/492.
    # Cure 01-07: the same +15 nodes / +1 module, `-m fast --collect-only` -> 10392/624.
    # Cure 01-08: +20 unit-boundary nodes in tests/component/docs/test_unit_boundary.py, `-m fast
    # --collect-only` -> 10412/624, `-m smoke` -> 8418/492.
    # Cure 01-08 retry: +18 unit-boundary nodes (directory entries, descriptors), `-m fast
    # --collect-only` -> 10430/624, `-m smoke` -> 8436/492.
    # Cure 01-08 second retry: +30 unit-boundary nodes (bound names, writes below the os module,
    # __index__ descriptors, real-time loop clocks), `-m fast --collect-only` -> 10460/624,
    # `-m smoke` -> 8466/492.
    # Cure 01-09: +10 sleep-ratchet nodes (`delay=` keyword spelling), `-m fast --collect-only`
    # -> 10470/624, `-m smoke` -> 8476/492.
    # Cure 01-09 retry: +55 sleep-ratchet nodes (starred, `**` mapping and partial spellings,
    # planted trees), `-m fast --collect-only` -> 10525/624, `-m smoke` -> 8531/492.
    # Cure 01-09 third attempt: +44 sleep-ratchet nodes (`dict(...)` of a mapping or pairs, later
    # keys replacing earlier ones, `|`, conditionals, partial-call keywords), `-m fast
    # --collect-only` -> 10610/624, `-m smoke` -> 8616/492.
    # Cure 01-10 retry: +67 ambient-guard nodes (spellings through the value analysis, a conftest,
    # the runtime backstop), `-m fast --collect-only` -> 10677/623, `-m smoke` -> 8683/492.
    # Cure 01-10 second retry: +12 ambient-guard nodes (the collection layer and the teardown
    # report hook), `-m fast --collect-only` -> 10689/623, `-m smoke` -> 8695/492.
    # Cure 01-11: +19 nodes in tests/component/engine/test_event_wait.py and the Jenkinsfile gate guard
    # (the configured wait scale under the real hermetic fixture, the per-agent-class scale),
    # `-m fast --collect-only` -> 10708/623, `-m smoke` -> 8714/492.
    # Cure 01-12: +3 nodes in tests/component/engine/test_engine_port_zero.py (engines and hubs
    # started at the same moment on port zero), `-m fast --collect-only` -> 10711/623.
    # Cure 01-13: +4 nodes in tests/component/distributed/test_l2_scenario.py (one packaged scenario
    # namespace for mockagent and the L2 adapter), `-m fast --collect-only` -> 10715/624, `-m smoke` -> 8718/492.
    # Cure 01-01 third attempt: +20 nodes in tests/component/docs/test_jenkinsfile_gate_guard.py (the arm64
    # wrapper run with recording shims, planted early exits), `-m fast --collect-only` -> 10735/624,
    # `-m smoke` -> 8738/492.
    # Cure 01-01 fourth attempt: +16 nodes in test_jenkinsfile_gate_guard.py (the wrapper run in the extended
    # and main-nightly stage environments, argv recorded one by one), `-m fast --collect-only` -> 10751/624,
    # `-m smoke` -> 8754/492.
    # Cure 01-01 fifth attempt: +15 nodes in test_jenkinsfile_gate_guard.py (the wrapper run with the values
    # a real Arm64 stage sees, bypasses gated on them), `-m fast --collect-only` -> 10766/624, `-m smoke` -> 8769/492.
    # Task 021: +8 nodes in test_jenkinsfile_gate_guard.py (the fallback-label check and its seven plants),
    # `-m fast --collect-only` -> 10774/624, `-m smoke` -> 8777/492.
    # Task 022: +12 nodes in test_jenkinsfile_gate_guard.py (the shard-sizing check, the small-node
    # resolution and ten plants), `-m fast --collect-only` -> 10786/624, `-m smoke` -> 8789/492.
    # Cure 01-08 (unit boundary, delegated timers and descriptor opens): +39 nodes in test_unit_boundary.py (11 for openers,
    # 11 for objects with __index__ and __fspath__), `-m fast --collect-only` -> 10825/624, `-m smoke` -> 8828/492.
    # Cure 01-09 (sleep ratchet, bool indexes): +42 nodes in test_below_e2e_ratchets.py, `-m fast --collect-only`
    # -> 10867/624, `-m smoke` -> 8870/492.
    # Cure 01-09 retry (sleep ratchet, `*` inside an indexed display): +63 nodes in test_below_e2e_ratchets.py,
    # `-m fast --collect-only` -> 10930/624, `-m smoke` -> 8933/492.
    # Cure 01-10 (ambient guard, final markers): +3 nodes in test_hermetic_environment.py, `-m fast --collect-only`
    # -> 10933/624, `-m smoke` -> 8936/492.
    # Task 025 (the sleep ratchet fails closed): the bool-index selection nodes go, the unprovable-delay table and the
    # form B and C nodes come in, `-m fast --collect-only` -> 11011/624, `-m smoke` -> 9014/492.
    # Task 025 retry (names looked up in the scope Python evaluates them in): +37 nodes in test_below_e2e_ratchets.py,
    # `-m fast --collect-only` -> 11048/624, `-m smoke` -> 9051/492.
    # Task 026 (fail-closed unit boundary): the table-driven sleep and write nodes and the accepted-form
    # nodes in test_unit_boundary.py, `-m fast --collect-only` -> 11088/624, `-m smoke` -> 9091/492.
    # Task 026 retry (identity type checks, symlink and link sources): +12 nodes in test_unit_boundary.py,
    # `-m fast --collect-only` -> 11100/624, `-m smoke` -> 9103/492.
    # Task 027: +7 nodes in tests/component/docs/test_wheelhouse.py (the 555/444 mode rule for build
    # and locate, the two chmod-removal controls, the unreadable-marker message), `-m fast
    # --collect-only` -> 11116/624, `-m smoke` -> 9119/492.
    # Cure 01-04 retry (the lint lane's collect-only layout check): +3 nodes in
    # test_jenkinsfile_gate_guard.py, `-m fast --collect-only` -> 11119/624, `-m smoke` -> 9122/492.
    # Cure 01-11 retry (a shard's retry takes its own try's wait scale): +10 planted nodes in
    # test_jenkinsfile_gate_guard.py, `-m fast --collect-only` -> 11133/624, `-m smoke` -> 9136/492.
    # Cure 01-11 second retry (a reload under the fixture keeps the process's scale): +6 nodes in
    # test_event_wait.py, `-m fast --collect-only` -> 11139/624, `-m smoke` -> 9142/492.
    # Cure 01-07 second retry (the lane's RALPHD_REQUIRE_CODEX survives the hermetic fixture): +14 nodes
    # in test_mockmodel_client_required.py, `-m fast --collect-only` -> 11153/624, `-m smoke` -> 9156/492.
    # Task 028: +11 nodes (test_report_step_containers.py), `-m fast --collect-only` -> 11164/624, `-m smoke` -> 9167/493.
    # Task 029: +94 nodes / +2 modules (tests/component/docs/test_host_dependencies.py and
    # test_host_scripts_on_a_bare_agent.py), measured `-m fast --collect-only` -> 11284/626,
    # `-m smoke` -> 9279/495.
    # Task 029 retry (coverage through the step wrapper, ad-hoc docker run is an offence): +9 nodes in
    # test_host_dependencies.py and test_report_step_containers.py, `-m fast --collect-only` -> 11293/626,
    # `-m smoke` -> 9288/495.
    # Task 023: +21 nodes / +1 module (tests/component/docs/test_py_image_index.py), `-m fast --collect-only`
    # -> 11314/627, `-m smoke` -> 9309/496.
    # Task 023 retry: +8 nodes (publish platforms in tests/component/distributed/test_l2_images.py and
    # tests/component/docs/test_host_scripts_on_a_bare_agent.py), `-m fast --collect-only` -> 11322/627,
    # `-m smoke` -> 9317/496.
    # Task 024: +17 nodes / +1 module (tests/component/docs/test_gate_concurrency.py, and the lock
    # nodes in test_jenkinsfile_gate_guard.py), `-m fast --collect-only` -> 11339/628, `-m smoke` -> 9334/497.
    # Task 030: +9 nodes (the arm64 wrapper guard's machine-name cases in test_jenkinsfile_gate_guard.py),
    # `-m fast --collect-only` -> 11348/628, `-m smoke` -> 9343/497.
    # Task 031: +7 nodes in test_unit_boundary.py (two delegated tick-clock sleep rows, two indexed
    # str-subclass write rows, three open/FileIO resolved-path nodes), measured `-m fast --collect-only`
    # -> 11355/628, `-m smoke` -> 9350/497.
    # Task 031 retry: +3 nodes in test_unit_boundary.py (two closefd=False open/FileIO resolved-path
    # cases, one path-first os.truncate text node), `-m fast --collect-only` -> 11358/628, `-m smoke` -> 9353/497.
    # v0.40.2 (the PRD brief): +3 modules (tests/unit/test_prd_brief.py,
    # tests/component/engine/test_prd_brief_prompts.py, tests/component/cli/
    # test_cli_prd_brief.py), the source-file nodes for engine/prd_brief.py and the
    # mockagent `brief` hat's nodes, measured `-m fast --collect-only` -> 10261/626,
    # `-m smoke` -> 8353/495. Its review fixes (the brief before the step gates,
    # a clean exit only, text-only in a scratch cwd, capped retries) add nodes to
    # those modules and the two runner suites, measured -> 10276/626, 8368/495.
    # Merge of origin/main (v0.40.2 PRD brief) into the cure branch: both sides' nodes, measured `-m fast --collect-only` -> 11431/631, `-m smoke` -> 9423/500, `-m unit` -> 1637/83, `-m component` -> 9818/547.
    # Cure for the EXTENDED sweep build (job image held below opentelemetry-api 1.46): +1 node in tests/component/install/test_packaging_metadata.py, measured `-m fast --collect-only` -> 11432/631, `-m component` -> 9819/547.
    # Cure for the EXTENDED sweep build (the arm64 worker's image step on a pool agent whose docker config is owner-only): +2 nodes in tests/component/docs/test_host_scripts_on_a_bare_agent.py, measured `-m fast --collect-only` -> 11434/631, `-m smoke` -> 9425/500, `-m component` -> 9821/547.
    # Extended shard plan (ci/extended_plan.py): +27 nodes in tests/component/docs/test_extended_plan.py (+1 module) -> fast +27, smoke +27, component +27 over the ceilings above.
    # The Docker Hub login's guard adds eight unit tests (fast and smoke +8): 11469 and 9460.
    # The docker tier's prebuilt job base (job-base role, tests/docker_image_share.py): +3 nodes in
    # tests/component/distributed/test_l2_images.py and +4 in tests/component/engine/test_docker_image_share.py -> fast, smoke +7.
    # The native-arch image split (one node at a time in Prepare and the images job, ralphd/ci never pushes): planted
    # guard cases in test_jenkinsfile_guard.py and test_jenkinsfile_gate_guard.py, measured `-m fast --collect-only`
    # -> 11494/632, `-m smoke` -> 9469/501; the five job-base pin, no-build pull and Check cases -> 11499 and 9474; the AGENT_LABEL resolution-order cases -> 11501 and 9476; the job-base fallback wiring cases -> 11507 and 9482; the collection-timeout guard cases (test_tier_shim_guard, outside smoke) -> 11516; the derived entry points and their two cases -> 11518.
    # The docker e2e run report (tests/docker_run_report.py): +5 nodes in tests/component/engine/test_docker_run_report.py -> fast 11523, smoke 9487.
    # The extended plan's placement classes: +6 nodes in tests/component/docs/test_extended_plan.py -> fast 11529, smoke 9493.
    # Concurrent builds: 4 wheelhouse-publish cases and test_reap_scope.py's 3 (one new module) -> fast 11536/634, smoke 9500/503.
    # Per-node IO exclusion: 10 Jenkinsfile guard cases and 4 extended-plan io cases -> fast 11550, smoke 9514;
    # the gate workers' label and gate IO guard cases (22) -> fast 11572, smoke 9536;
    # the scaled client-timeout helper case -> fast 11573, smoke 9537; +1 for the stage-scale-unlogged gate-guard case -> fast 11574, smoke 9538;
    # +16 for the scaled-timeouts guard module (15) and the worker-scale-only-for-gate-stages gate-guard case -> fast 11590, smoke 9554.
    # +2 for the --no-detach slow-API-bind follower cases (E.3) -> fast 11592, smoke 9556.
    # +2 for the docker-config tree-walk probe cases (E.3, E.6) -> fast 11594, smoke 9558.
    # +3 guard cases for the no-absolute-timeout-above-the-global rule and +1 for the scale-only effective-bound case (F.3 cure) -> fast 11598, smoke 9559.
    # +17 runtime timeout-backstop cases in test_scaled_timeouts.py (F.3 cure: an aliased or computed timeout mark) -> fast 11615, smoke 9576.
    # +9 cases: the timeout guard judges the armed timer (cure-01-01-8) -> fast 11624, smoke 9585.
    # +5 cases: a body timer beside or replacing the item's timer, and a re-armed interval timer (cure-01-01-8 retry) -> fast 11629, smoke 9590.
    # +10 cases: the session's authorized scale, and one timer through the whole phase (cure-01-01-8 second retry) -> fast 11639, smoke 9600.
    # +12 cases: in-phase cancellation and widening are observed as they happen (cure-01-01-9) -> fast 11651, smoke 9612.
    # +5 cases: the in-phase record is what the kernel enforces after the call, not its argument (cure-01-01-9)
    # -> fast 11656, smoke 9617.
    # +7 cases: the observers read the kernel, never the call's arguments, and SIGALRM masking counts
    # (cure-01-01-9 second retry) -> fast 11663, smoke 9624.
    # +12 cases / +1 module: tests/component/docs/test_jenkinsfile_cps_safe.py, the Jenkinsfile never
    # calls a closure method on a split() String[] (a NotSerializableException in the pipeline state)
    # -> fast 11675/636, smoke 9636/505.
    # +4 cases: l2client wait-workers keeps waiting through a controller reply that is not JSON yet
    # -> fast 11679, smoke 9640.
    # +1 case: a failed L2 bring-up carries the tail of the controller's own log -> fast 11680, smoke 9641.
    # +39 cases: every node block runs once more on another agent on any failure, a pass on the retry is
    # reported, and every node block removes its job workspace (the Jenkinsfile guards) -> fast 11718, smoke 9678.
    # both -> fast 11719, smoke 9679.
    # +10 cases: Gate declares every stage in one fixed order, each opened before it asks for a node, a
    # failed Prepare declares them skipped, and one build per branch at a time (the Jenkinsfile guards)
    # -> fast 11729, smoke 9680.
    # +3 cases: stage() is every Gate branch closure's first step (a step before it moves the order)
    # -> fast 11732.
    # +19 tests / +1 module (tests/component/docs/test_ci_deps_cache.py: the site dependency cache), measured
    # `-m fast --collect-only` -> 11739/636, `-m smoke` -> 9687/505.
    # +6 cases (test_ci_deps_cache.py: a redirect not followed, the images job taking Prepare's decision,
    # no provenance on a cached push, the stage lineage of the two Dockerfiles and the job base, the recipe
    # split at the checkout), measured the same way -> fast 11745, smoke 9693.
    # +7 cases (test_ci_deps_cache.py: the health request bounded in total time (2), every pip install of the
    # job image, the job base and its tail taking the index (3), the browser image installing nothing from pip,
    # the job tail's lineage), measured the same way -> fast 11752, smoke 9700.
    # +5 cases (test_writing_a_prd_skill.py: the cheap-checks-first section, its two rules, its example and the
    # pointer from Budget and shape), measured the same way -> fast 11757, smoke 9705.
    # +4 cases / +1 module (test_privsep_thread_race.py: the fake privilege layer and the two strict-xfail
    # interleavings of root_for_write), measured the same way -> fast 11761/637, smoke 9709/506.
    # H.2-H.3: +3 cases in test_privsep_thread_race.py (the strict xfails became plain passes, plus the eight-
    # thread stress, the three-deep nesting and the exception-in-a-nested-window cases), +4 cases / +1 module
    # (test_privsep_record_write.py), +3 cases / +1 module (test_record_write_fault.py), measured the same way
    # -> fast 11804/639, smoke 9752/508.
    # H.2 retry: +1 case in test_privsep_thread_race.py (the second writer waits under the real separation
    # check), measured the same way -> fast 11805/639, smoke 9753/508.
    # F: +1 case (test_cli_start_nodetach.py: the API and the persisted status both gone), measured the same
    # way -> fast 11806/639, smoke 9754/508.
    # D: +22 cases / +1 module (test_deferred_until_tasks.py), measured the same way -> fast 11828/640,
    # smoke 9776/509.
    # D retry: +4 cases in test_deferred_until_tasks.py (the stagnation count, the spent-budget
    # split gate x3; the cap's accounting case is rewritten in place), measured the same way ->
    # fast 11832/640, smoke 9780/509.
    # E.1 (008): +13 cases / +2 modules (test_deferred_until_condition.py, test_prompt_worker_deferral_
    # guidance.py), measured the same way -> fast 11845/642, smoke 9793/511.
    # E.2-E.6 (009): +17 cases / +1 module (test_deferred_until_poller.py) plus the new source file's
    # own automatic case, measured the same way -> fast 11863/643, smoke 9811/512.
    # 009 retry: +2 cases in test_deferred_until_poller.py (a poll returning past the deadline, a tail cut
    # inside a multibyte character), measured the same way -> fast 11865/643, smoke 9813/512.
    # 009 retry 2: +1 case (a combined deferral's bound passed before its
    # fix validated is a timeout), measured the same way -> fast 11866/643,
    # smoke 9814/512.
    # A (010): +23 cases / +2 modules (test_dead_end_detection.py,
    # test_cli_dead_end.py), +5 cases in test_spec_stop_states.py (the dead-end kind
    # vocabulary is not a retired name) plus the new source file's own automatic case,
    # measured the same way -> fast 11895/645, smoke 9843/514.
    # A (010) retry: +6 cases in test_dead_end_detection.py (the last-iteration
    # detections, the blocked task waiting on its verifier, the cycle beside a blocked
    # task), measured the same way -> fast 11901/645, smoke 9849/514.
    # A (010) retry, red-lane cure: +10 cases in test_cli_version_probe_outcomes.py (a
    # probe failure is cli-probe whatever the CLI path holds) -> fast 11911/645, smoke 9859/514.
    # B.1-B.2 (011) retry: +3 cases in test_resolver_hat.py (a review tier override
    # reaches the resolver in the host map and the live dispatch; an explicit entry
    # ignores it), measured the same way -> fast 11987/646, smoke 9935/515.
    # Task 011 retry 2: +7 resolver blank-field contract nodes in test_resolver_hat.py.
    # B.3-B.7 (012): +32 cases / +1 module (tests/component/engine/test_resolver_actions.py), measured the same way.
    # 012 retry: +4 cases in test_resolver_actions.py (steer-path audit parity x2, ids across a
    # digit boundary, a skipped dependent re-pointed), measured `-m fast --collect-only` -> 12030.
    # 012 retry 2: +2 cases in test_resolver_actions.py (an insert depending on a
    # later-listed insert, applied and run) -> 12032.
    # 017 (E.3 cure): +3 operator-undefer race cases in test_deferred_until_poller.py -> 12035.
    # 017 retry: +2 cases (an undefer drained at the worker boundary vs the deadline) -> 12037.
    # C (013): +16 cases / +1 module (tests/component/engine/test_dead_end_triggers.py), measured
    # `-m fast --collect-only`.
    # 013 retry: +2 cases in test_dead_end_triggers.py (an exhausting rejection ends the verify
    # batch; a no_selectable edit that selects nothing falls through), measured the same way -> 12055.
    # 014 (K/G pre-sweep): +12 cases / +2 modules (tests/component/engine/test_unchanged_run_guard.py,
    # test_rundir_compat_040.py; +8 cases in tests/unit/test_release_version.py), measured
    # `-m fast --collect-only` -> 12067.
    # cure-01-02 (first release wins): +30 cases in test_deferred_until_poller.py, measured
    # `-m fast --collect-only` -> 12097.
    # cure-01-02 retry: +11 cases in test_deferred_until_poller.py -> 12108.
    # cure-01-02 retry 2: +9 cases in test_deferred_until_poller.py -> 12117.
    # cure-01-01: +34 tests / +1 module (tests/component/engine/
    # test_deferred_tasks_time_bound.py), measured `-m fast --collect-only` -> 12151/651.
    # cure-01-01 retry: +8 cases in test_deferred_tasks_time_bound.py -> 12159.
    # cure-01-01 retry 2: +10 cases in test_deferred_tasks_time_bound.py -> 12169.
    # cure-01-03: +6 cases in test_deferred_until_poller.py -> 12175.
    # cure-01-03 retry: +4 cases in test_deferred_until_poller.py -> 12179.
    # cure-01-03 retry 2: +5 cases in test_deferred_until_poller.py -> 12184.
    # cure-01-04 (F.1): +23 cases in test_cli_start_nodetach.py (the exit rule, any final
    # verdict / no verdict) -> 12207.
    # cure-01-04 retry: +37 cases in test_cli_start_nodetach.py (an unreadable source reports
    # no verdict, never raises) -> 12244.
    # cure-01-04 retry 2: +7 cases in test_cli_start_nodetach.py (the two bounded-retry
    # follower nodes restored, plus five more cases of that bound) -> 12251.
    # cure-01-05: +14 cases in test_docs_semantics.py (unreachable plans are not routed to review in the docs) -> 12265.
    # cure-01-05 retry: +10 cases in test_docs_semantics.py (every review-route paragraph
    # excludes a plan with a blocked task) and +10 in test_review_state_key_edges.py (a
    # reviewable shape with a blocked task beside it is never reviewed) -> 12285.
    # cure-01-05 retry 2: +10 cases in test_docs_semantics.py (every judge re-entry names the
    # blocked-task check) and +13 in test_review_state_key_edges.py (a plan an operator ruling
    # left unreachable while parked is never reviewed or judged) -> 12308.
    # cure-01-01-2: +7 poller tests at 486af1c10, left unbumped there (the
    # ratchet red) -> fast 12315, smoke 10229, component 10640.
    # cure-01-01-2 retry: +11 poller tests, +3 docs tests -> fast 12329,
    # smoke 10240, component 10654.
    # cure-01-01-2 retry 2: +12 poller tests (one-replacement stamp: the
    # 0/1/2 PermissionError probe x2 orders, a failed retry after a landing
    # x2, the cut-at-every-step rule x3, the unreadable petition state),
    # measured `pytest -q -m fast --collect-only` -> 12341.
    # cure-01-01-4: +20 grid-slot poller tests -> 12361.
    # cure-01-01-4 retry: +20 sub-microsecond-cadence grid tests in
    # test_deferred_until_poller.py, measured collect -> fast 12381.
    # cure-01-01-4 retry 2: +18 half-microsecond-tie poller tests (the odd
    # origin probe, 16 tie sweeps, the round-down direction), measured
    # collect -> fast 12399.
    # cure-01-01-5: +5 nodes in test_docs_semantics.py (the orderingOnly row routes an
    # unreachable plan to dead-end handling, never review) -> fast 12404.
    # 018: +18 poller tests in test_deferred_until_poller.py (the stamp read at
    # the commit boundary: the bound crossed during the stamped temp write,
    # live and resumed, x2 orders; the bound crossed only during the view
    # refresh, the same; the undefer during that write; every rewrite taking
    # time; the pre-commit 1/2-error and post-commit retries) and +3 nodes in
    # test_docs_semantics.py (both record_write fault outcomes), measured
    # collect -> fast 12425.
    # 019: +6 test_deferred_until_poller.py nodes (the minute-form cadence
    # live and resumed, slots from a persisted exact cadence x3, a record
    # without a usable exact cadence) and +32
    # test_deferred_until_condition.py nodes (exact unit conversion x10, the
    # minute-form probe, non-durations x19, an infinite pollEvery refused,
    # the persisted exact cadence and deadline), measured collect -> fast
    # 12463.
    # cure-01-01-3: +7 test_deferred_until_poller.py nodes (a deadline
    # between slots with a dead deferral-added dependency: live x2, resumed,
    # beside a worker, a killed poll on an odd origin, a resumed slot before
    # the deadline, a missed slot polled late), measured collect -> fast
    # 12470.
    # cure-01-01-6: +4 test_deferred_until_poller.py nodes (an exhausted
    # protected-record write during a condition poll beside a worker: the
    # release, the bookkeeping, a later poll, resume), measured collect ->
    # fast 12474.
    # cure-01-01-6 retry: +5 test_deferred_until_poller.py nodes (a sibling
    # poll's fault never hides the record_write fault: before it, after it,
    # still running, at the selection boundary, queued at job end),
    # measured collect -> fast 12479.
    # cure-01-01-6 second retry: +6 test_deferred_until_poller.py nodes (the
    # record_write ending over an unreadable record dir: bookkeeping, release,
    # selection boundary, resume, the status write twice), measured collect -> fast 12485.
    # cure-01-01-7: +5 test_deferred_until_poller.py nodes (the legacy-to-mount
    # migration: repair first, seed only from a known-absent record), measured collect -> fast 12490.
    # cure-01-01-7 retry: +7 test_deferred_until_poller.py nodes (a present
    # legacy record that is no plan; a mount record that cannot be ruled out),
    # measured collect -> fast 12497.
    # cure-01-01-7 retry 2: +4 test_deferred_until_poller.py nodes (any failed
    # legacy repair leaves the mount unseeded), measured collect -> fast 12501.
    # Task 020: +3 test_deferred_until_poller.py nodes (a denied legacy repair
    # ends the real startup; verified-before-removal), measured collect -> fast 12504.
    # Task cure-01-01-8: +10 test_deferred_until_poller.py nodes (a queued
    # record_write fault at shutdown) -> fast 12514.
    # Task cure-01-02-2: +5 nodes in test_deferred_until_poller.py (a denied startup
    # re-assertion without a record mount) -> fast 12519.
    # cure-01-02-2 retry: +6 nodes in the same module (an uninspectable record
    # directory at startup, with and without a mount) -> fast 12525.
    # cure-01-02-2 retry 2: +11 nodes in the same module (a blocked start under a
    # fake uid boundary leaves the record's directory as it found it, with and without
    # a mount; only an empty mount is handed back; an uninspectable release) -> fast 12536.
    # cure-01-01-9: +7 nodes in the same module (a failed no-mount startup re-assertion
    # restores the directory's owner, group and mode; a refused restore; the helper) -> fast 12543.
    # cure-01-01-9 retry: +4 nodes (a transiently refused restore is retried) -> fast 12547.
    # cure-01-01-9 retry 2: +6 nodes (a refused privilege drop still restores) -> fast 12553.
    # cure-01-01-10: +10 nodes in test_deferred_until_poller.py (a denied mounted start restores the directory) -> fast 12563.
    # cure-01-01-10 retry: +10 nodes in test_deferred_until_poller.py (a refused drop closing a startup migration window) -> fast 12573.
    # cure-01-01-10 retry 2: +4 nodes in test_deferred_until_poller.py (a failed second mount re-assertion) -> fast 12577.
    # cure-01-01-11: +3 nodes in test_deferred_until_poller.py (a refused privilege raise after an earlier repair) -> fast 12580.
    # cure-01-01-11 retry: +5 doc pins in test_docs_semantics.py (the two-case startup guarantee) -> fast 12585.
    # cure-01-01-11 retry 2: +3 nodes in test_deferred_until_poller.py (a refusal outlasting the rollback) and +2 doc pins in test_docs_semantics.py -> fast 12590.
    # T2a 001: +6 nodes, +1 module in test_coverage_areas.py (per-area coverage) -> fast 12596/652.
    # T2a 002: +21 nodes, +1 module in test_coverage_floor.py (coverage floor) -> fast 12617/653.
    # T2a 002 retry: +2 nodes in test_coverage_floor.py (the gate step without data) -> fast 12619.
    # T2a 003: +10 nodes, +1 module in test_mutation_generate.py (mutant generator) -> fast 12629/654.
    # T2a 003 retry: +11 nodes in test_cli_watch_resumed_run.py (the end-of-stream decision, in-process) -> fast 12640.
    # T2a 003 retry 2: +7 nodes in test_mutation_generate.py (diff hunks, scoped visitor, reused out dir) -> fast 12647.
    # T2a 004: +12 nodes, +1 module in test_mutation_selection.py (mutant test map, exclude list) -> fast 12659/655.
    # T2a 005: +6 nodes, +1 module in test_mutation_plan.py (mutation shard planner) -> fast 12665/656.
    # T2a 006: +21 nodes, +1 module in test_mutation_runtime.py (shard runtime: children, bound, watchdog) -> fast 12686/657.
    # T2a 006 retry: -1 node in test_mutation_runtime.py (bound cases folded into one test) -> fast 12685.
    # T2a 007: +10 nodes, +1 module in test_mutation_merge.py (mutation merge) -> fast 12695/658.
    # T2a 008: +11 nodes, +1 module in test_mutation_compare.py (mutation compare) -> fast 12706/659.
    # T2a 009: +36 nodes, +1 module in test_mutation_pipeline.py (mutation pipeline) -> fast 12742/660.
    # T2a 009: +1 node in test_unit_boundary.py (coverage.py's own data file) -> fast 12743/660.
    # T2a 013: +13 nodes, +1 module in test_risky_computed.py (computed risky check) -> fast 12756/661.
    # T2a 013: +1 node in test_risky_computed.py (the split precedes any coverage command) -> fast 12757/661.
    # T2a 009: +1 node in test_mutation_pipeline.py (the lane puts the venv's bin on PATH) -> fast 12758.
    # T2a 009: +1 node in test_mutation_pipeline.py (the Prepare lane's wait scale) -> fast 12759.
    # T2a 014: +11 nodes in test_shard_plan.py (shard classes) -> fast 12770.
    # T2a 014 retry: +2 nodes in test_shard_plan.py (a peak a fraction above the
    # light budget is heavy through each planner's CLI) -> fast 12772.
    # T2a 016: +31 nodes / +1 module (test_node_health.py) -> fast 12801.
    # T2a 016 retry: +15 nodes in test_node_health.py (unrounded boundaries, cgroup v1
    # discovery, the plan class and the check before the reap) -> fast 12818.
    # T2a 016 retry 2: +1 node in test_node_health.py (a client that ignores
    # SIGTERM still fails within the bound) -> fast 12819.
    # T2a 017: +1 module (test_failure_class.py, 33 nodes) and +9 nodes in test_jenkinsfile_gate_guard.py
    # (the retry runs only for an infrastructure failure) -> fast 12861.
    # T2a 017: +1 node in test_host_scripts_on_a_bare_agent.py (a lane keeps its log and exit status) -> fast 12862.
    # T2a 017 retry: +10 nodes in test_failure_class.py (3 real-pytest crash/assertion fixtures, 7 crash-record
    # rules: xdist's own records, one test re-crashing is a test, the restart limit) -> fast 12872.
    # T2a 017 retry: +3 nodes in test_log_merge_bounded_reads.py (its 100-s test split into four, so none
    # nears the 120-s bound; gate build 42 timed it out on a loaded agent) -> fast 12875.
    # T2a 017 retry 2: +4 nodes in test_failure_class.py (the four-workers-at-once timeout fixture, its named
    # test over both worker-killing timeout fixtures, one more crash rule) -> fast 12879.
    # Task 036: +2 tests in tests/component/docs/test_mutation_runtime.py (the shard's progress lines) -> fast 12881.
    # Task 037: +2 modules (the evidence plugin's component and e2e tests, 8 + 3 nodes) and +1 node in
    # test_jenkinsfile_guard.py (a shard without the plugin is rejected) -> fast 12893.
    # Task 039: +1 node in test_mutation_runtime.py (a shard sizes its children by its own measured child) -> fast 12894.
    # Task 038: +8 nodes in test_failure_class.py (xdist evidence read from the junit, four-workers-killed fixture) -> fast 12902.
    # Task 038 retry: +10 nodes in test_failure_class.py (pytest runs that wrote no junit are no-junit) -> fast 12912.
    # Task 040: +10 nodes (5 in test_mutation_runtime.py: scratch bounded, the disk watch, a run out of room, the disk
    # filling under the shard, the clean pass's scratch; 1 in test_mutation_pipeline.py: the shard branch's node-health;
    # 3 failure_class fixtures: disk-budget-exceeded, no-space-left-on-device, assertion-that-names-no-space; 1 usage
    # case in test_node_health.py) -> fast 12922.
    # Task 040 retry: +3 nodes (1 in test_mutation_runtime.py: a clean pass that died of a full disk before its
    # junit; 2 failure_class fixtures: environment-error-in-the-clean-pass, assertion-that-names-an-io-error) -> fast 12925.
    # Task 040 retry 2: +1 node (failure_class fixture native-no-space-in-the-clean-pass) -> fast 12926.
    # cure-01-01: +3 nodes (the same three e2e nodes) -> fast 12929.
    # cure-01-01 retry: +5 nodes (4 e2e sessions with idle workers lost, 1 in test_failure_class.py) -> fast 12934.
    # cure-01-01 retry 2: +7 nodes (4 e2e sessions beside a warning quoting pytest-timeout or under its signal method,
    # 3 in test_failure_class.py) -> fast 12941.
    # cure-01-01-2 (task 040): +6 nodes in test_mutation_plan.py (the disk peak through merge, plan --from and the shard plan) -> fast 12947.
    # cure-01-01-2 retry: +4 nodes in test_mutation_plan.py (exact tenths at the float rounding boundary) -> fast 12951.
    # Task 041: +2 nodes (a mapped area's per-shard setup in test_mutation_plan.py, a planned shard's clean pass in
    # test_mutation_runtime.py) -> fast 12953.
    # Task 041 retry: +2 nodes (a split that holds where the most even one breaks the 3x rule, and a seeded
    # sweep against every contiguous split, both in test_mutation_plan.py) -> fast 12955.
    # Task 010: +1 module (test_mutation_finalize.py, 17 nodes) -> fast 12972/666.
    # Task 015: +1 module (test_shard_class_labels.py, 37 nodes) -> fast 13009/667.
    # Task 046: +8 nodes (the same eight) -> fast 13017.
    # Task 046 retry: +1 node (the same one) -> fast 13018.
    # Task 046 retry 2: +1 node (the same one) -> fast 13019.
    # Task 012: +8 nodes (the launch ids of the Jenkinsfile guards pinned again, the retried-stage
    # test parametrized again, the fourteen-field emit test kept) -> fast 13027.
    # Task 045: +1 module (test_workspace_reclaim.py, 9 nodes) -> fast 13036/668.
    # Task 047: +1 module (test_mutation_setup_estimate.py, 16 nodes) -> fast 13052/669.
    # Task 047 retry: +2 nodes (the live seed and the baseline mutant counts pinned) -> fast 13054.
    "fast": {"tests": 13054, "modules": 669},
    # 012 retry: +4 cases in test_resolver_actions.py -> 9978.
    # 012 retry 2: +2 cases in test_resolver_actions.py -> 9980.
    # 017 (E.3 cure): +3 cases in test_deferred_until_poller.py -> 9983.
    # 017 retry: +2 cases in test_deferred_until_poller.py -> 9985.
    # C (013): +16 cases / +1 module (tests/component/engine/test_dead_end_triggers.py), measured
    # `-m smoke --collect-only`.
    # 013 retry: +2 cases in test_dead_end_triggers.py (an exhausting rejection ends the verify
    # batch; a no_selectable edit that selects nothing falls through), measured the same way -> 10003.
    # 014: +12 cases / +2 modules, measured `-m smoke --collect-only` -> 10015.
    # cure-01-02: +30 cases in test_deferred_until_poller.py, measured `-m smoke --collect-only`
    # -> 10045.
    # cure-01-02 retry: +11 cases in test_deferred_until_poller.py -> 10056.
    # cure-01-02 retry 2: +9 cases in test_deferred_until_poller.py -> 10065.
    # cure-01-01: +34 tests / +1 module (tests/component/engine/
    # test_deferred_tasks_time_bound.py), measured `-m smoke --collect-only` -> 10099/520.
    # cure-01-01 retry: +8 cases in test_deferred_tasks_time_bound.py -> 10107.
    # cure-01-01 retry 2: +10 cases in test_deferred_tasks_time_bound.py -> 10117.
    # cure-01-03: +6 cases in test_deferred_until_poller.py -> 10123.
    # cure-01-03 retry: +4 cases in test_deferred_until_poller.py -> 10127.
    # cure-01-03 retry 2: +5 cases in test_deferred_until_poller.py -> 10132.
    # cure-01-04 (F.1): +23 cases in test_cli_start_nodetach.py (the exit rule, any final
    # verdict / no verdict) -> 10155.
    # cure-01-04 retry: +37 cases in test_cli_start_nodetach.py (an unreadable source reports
    # no verdict, never raises) -> 10192.
    # cure-01-04 retry 2: +7 cases in test_cli_start_nodetach.py (the two bounded-retry
    # follower nodes restored, plus five more cases of that bound) -> 10199.
    # cure-01-05: +14 cases in test_docs_semantics.py (unreachable plans are not routed to review in the docs) -> 10213.
    # cure-01-05 retry 2: +9 smoke cases in test_docs_semantics.py and
    # test_review_state_key_edges.py (a plan left unreachable while parked is never
    # reviewed) -> 10222.
    # cure-01-01-2 retry 2: the same +12 -> smoke 10252.
    # cure-01-01-4: the same +20 -> smoke 10272.
    # cure-01-01-4 retry: the same +20 -> smoke 10292.
    # cure-01-01-4 retry 2: the same +18 -> smoke 10310.
    # 018: the +18 poller tests (the docs nodes are not smoke) -> smoke 10328.
    # 019: the same +38 -> smoke 10366.
    # cure-01-01-3: the same +7 -> smoke 10373.
    # cure-01-01-6: the same +4 -> smoke 10377.
    # cure-01-01-6 retry: the same +5 -> smoke 10382.
    # cure-01-01-6 second retry: +6 test_deferred_until_poller.py nodes (the
    # record_write ending over an unreadable record dir: bookkeeping, release,
    # selection boundary, resume, the status write twice), measured collect -> smoke 10388.
    # cure-01-01-7: +5 test_deferred_until_poller.py nodes (the legacy-to-mount
    # migration: repair first, seed only from a known-absent record), measured collect -> smoke 10393.
    # cure-01-01-7 retry: +7 test_deferred_until_poller.py nodes (a present
    # legacy record that is no plan; a mount record that cannot be ruled out),
    # measured collect -> smoke 10400.
    # cure-01-01-7 retry 2: +4 test_deferred_until_poller.py nodes (any failed
    # legacy repair leaves the mount unseeded), measured collect -> smoke 10404.
    # Task 020: +3 test_deferred_until_poller.py nodes (a denied legacy repair
    # ends the real startup; verified-before-removal), measured collect -> smoke 10407.
    # Task cure-01-01-8: +10 nodes in the same module -> smoke 10417.
    # Task cure-01-02-2: +5 nodes in test_deferred_until_poller.py (a denied startup
    # re-assertion without a record mount) -> smoke 10422.
    # cure-01-02-2 retry: +6 nodes in the same module -> smoke 10428.
    # cure-01-02-2 retry 2: +11 nodes in the same module (a blocked start under a
    # fake uid boundary leaves the record's directory as it found it, with and without
    # a mount; only an empty mount is handed back; an uninspectable release) -> smoke 10439.
    # cure-01-01-9: +7 nodes in the same module -> smoke 10446.
    # cure-01-01-9 retry: +4 nodes in the same module -> smoke 10450.
    # cure-01-01-9 retry 2: +6 nodes in the same module -> smoke 10456.
    # cure-01-01-10: +10 nodes in the same module -> smoke 10466.
    # cure-01-01-10 retry: +10 nodes in the same module -> smoke 10476.
    # cure-01-01-10 retry 2: +4 nodes in the same module -> smoke 10480.
    # cure-01-01-11: +3 nodes in the same module -> smoke 10483.
    # cure-01-01-11 retry 2: +3 nodes in test_deferred_until_poller.py -> smoke 10486.
    # T2a 001: +6 nodes, +1 module in test_coverage_areas.py -> smoke 10492/521.
    # T2a 002: +21 nodes, +1 module in test_coverage_floor.py -> smoke 10513/522.
    # T2a 002 retry: +2 nodes in test_coverage_floor.py -> smoke 10515.
    # T2a 003: +10 nodes, +1 module in test_mutation_generate.py (mutant generator) -> smoke 10525/523.
    # T2a 003 retry 2: +7 nodes in test_mutation_generate.py -> smoke 10532.
    # T2a 004: +12 nodes, +1 module in test_mutation_selection.py -> smoke 10544/524.
    # T2a 005: +6 nodes, +1 module in test_mutation_plan.py (mutation shard planner) -> smoke 10550/525.
    # T2a 006: +21 nodes, +1 module in test_mutation_runtime.py (shard runtime: children, bound, watchdog) -> smoke 10571/526.
    # T2a 006 retry: -1 node in test_mutation_runtime.py -> smoke 10570.
    # T2a 007: +10 nodes, +1 module in test_mutation_merge.py (mutation merge) -> smoke 10580/527.
    # T2a 008: +11 nodes, +1 module in test_mutation_compare.py (mutation compare) -> smoke 10591/528.
    # T2a 009: +36 nodes, +1 module in test_mutation_pipeline.py (mutation pipeline) -> smoke 10627/529.
    # T2a 009: +1 node in test_unit_boundary.py (coverage.py's own data file) -> smoke 10628/529.
    # T2a 013: +13 nodes, +1 module in test_risky_computed.py (computed risky check) -> smoke 10641/530.
    # T2a 013: +1 node in test_risky_computed.py (the split precedes any coverage command) -> smoke 10642/530.
    # T2a 009: +1 node in test_mutation_pipeline.py (the lane puts the venv's bin on PATH) -> smoke 10643.
    # T2a 009: +1 node in test_mutation_pipeline.py (the Prepare lane's wait scale) -> smoke 10644.
    # T2a 014: +11 nodes in test_shard_plan.py (shard classes) -> smoke 10655.
    # T2a 014 retry: +2 nodes in test_shard_plan.py (a peak a fraction above the
    # light budget is heavy through each planner's CLI) -> smoke 10657.
    # T2a 016: +31 nodes / +1 module (test_node_health.py) -> smoke 10686.
    # T2a 016 retry: +15 nodes in test_node_health.py (unrounded boundaries, cgroup v1
    # discovery, the plan class and the check before the reap) -> smoke 10703.
    # T2a 016 retry 2: +1 node in test_node_health.py (a client that ignores
    # SIGTERM still fails within the bound) -> smoke 10704.
    # T2a 017: +1 module (test_failure_class.py, 33 nodes) and +9 nodes in test_jenkinsfile_gate_guard.py
    # (the retry runs only for an infrastructure failure) -> smoke 10746.
    # T2a 017: +1 node in test_host_scripts_on_a_bare_agent.py (a lane keeps its log and exit status) -> smoke 10747.
    # T2a 017 retry: +10 nodes in test_failure_class.py (3 real-pytest crash/assertion fixtures, 7 crash-record
    # rules: xdist's own records, one test re-crashing is a test, the restart limit) -> smoke 10757.
    # T2a 017 retry: +3 nodes in test_log_merge_bounded_reads.py (its 100-s test split into four, so none
    # nears the 120-s bound; gate build 42 timed it out on a loaded agent) -> smoke 10760.
    # T2a 017 retry 2: +4 nodes in test_failure_class.py (the four-workers-at-once timeout fixture, its named
    # test over both worker-killing timeout fixtures, one more crash rule) -> smoke 10764.
    # Task 036: +2 tests in tests/component/docs/test_mutation_runtime.py (the shard's progress lines) -> smoke 10766.
    # Task 037: +11 nodes / +2 modules (the component and the e2e module) and +1 unit node -> smoke 10778.
    # Task 039: +1 node in test_mutation_runtime.py -> smoke 10779.
    # Task 038: +7 nodes in test_failure_class.py (xdist evidence read from the junit, four-workers-killed fixture) -> smoke 10786.
    # Task 038 retry: +10 nodes in test_failure_class.py (pytest runs that wrote no junit are no-junit) -> smoke 10796.
    # Task 040: +10 nodes (the same ten) -> smoke 10806.
    # Task 040 retry: +3 nodes (the same three) -> smoke 10809.
    # Task 040 retry 2: +1 node (the same fixture) -> smoke 10810.
    # cure-01-01: +3 nodes (the same three) -> smoke 10813.
    # cure-01-01 retry: +5 nodes (the same five) -> smoke 10818.
    # cure-01-01 retry 2: +7 nodes (the same seven) -> smoke 10825.
    # cure-01-01-2 (task 040): +6 nodes (the same six) -> smoke 10831.
    # cure-01-01-2 retry: +4 nodes (the same four) -> smoke 10835.
    # Task 041: +2 nodes (the same two) -> smoke 10837.
    # Task 041 retry: +2 nodes (the same two) -> smoke 10839.
    # Task 010: +1 module (test_mutation_finalize.py, 17 nodes) -> smoke 10856/535.
    # Task 015: +1 module (test_shard_class_labels.py, 37 nodes) -> smoke 10893/536.
    # Task 046: +8 nodes (the same eight) -> smoke 10901.
    # Task 046 retry: +1 node (the same one) -> smoke 10902.
    # Task 046 retry 2: +1 node (the same one) -> smoke 10903.
    # Task 012: the same +8 nodes -> smoke 10911.
    # Task 045: the same module and nodes -> smoke 10920/537.
    # Task 047: the same module and nodes -> smoke 10936/538.
    # Task 047 retry: the same +2 nodes -> smoke 10938.
    "smoke": {"tests": 10938, "modules": 538},
    # The per-layer ceilings (PRD A.7) ratchet the collected count per new
    # layer, measured the same way from the directory-derived `unit`,
    # `component` and `e2e` markers. A module that moves in raises its layer's
    # ceiling in the commit that moves it, naming the measurement.
    # Task 008: the engine, judges and spend modules that pass the unit boundary move in, and
    # the ones that do not move to tests/component/<area>/, measured
    # `.venv/bin/python -m pytest -q --collect-only -m unit` -> 933/37 and `-m component` ->
    # 5187/348 (this task's own area-table guard is 5 of the component nodes).
    # Task 008 retry: +13 modules / +130 tests that the area table places in engine and judges
    # (plan ingestion, prompt conformance, verify provisioning, ...) pass the unit boundary,
    # measured `.venv/bin/python -m pytest -q --collect-only -m unit` -> 1063/50.
    # Task 008 second retry: +2 modules / +57 tests the area table places in engine by what
    # their nodes drive (harness version pins, SPEC state vocabulary), measured the same way
    # -> 1120/52.
    # Task 009: the remaining cli, hub, container, docs, install and flow modules that pass the unit
    # boundary move in (+29 modules / +355 tests), measured `.venv/bin/python -m pytest -q
    # --collect-only -m unit` -> 1475/81.
    # Task 011: +16 source-file nodes for the new l2 modules, measured `-m unit --collect-only`
    # -> 1491/81.
    # Task 012: +2 source-file nodes for l2/scenario.py and l2/faultproxy.py, measured `-m unit
    # --collect-only` -> 1493/81.
    # Task 013: +10 nodes / +1 module (tests/unit/test_dev_layout_removal_guard.py), measured `-m unit
    # --collect-only` -> 1503/82.
    # Task 020: the Jenkinsfile guard's nodes for the shard-stage shape, measured `-m unit
    # --collect-only` -> 1510/82.
    # Task 016: the Jenkinsfile guard's image-step nodes, measured `-m unit --collect-only` -> 1511/82.
    # Cure 01-01: +15 arm64-worker guard nodes, measured `-m unit --collect-only` -> 1526/82.
    # Cure 01-01 retry: +43 arm64-worker guard and run-requirement nodes, measured `-m unit
    # --collect-only` -> 1569/82.
    # Cure 01-01 second retry: +7 dispatch-shadow nodes, measured `-m unit --collect-only` -> 1576/82.
    # Cure 01-02 retry: +10 arm64-worker wheelhouse nodes, measured `-m unit --collect-only` -> 1586/82.
    # Cure 01-07: +4 planted client-proof arms in the Jenkinsfile guard, measured `-m unit --collect-only` -> 1590/82.
    # v0.40.2: +1 module (tests/unit/test_prd_brief.py) and the source-file nodes for
    # engine/prd_brief.py, measured `-m unit --collect-only` -> 1547/83; its review
    # fixes' retry tests, measured -> 1550/83.
    # The Docker Hub login's guard (eight tests in test_jenkinsfile_guard.py), measured -> 1645/83.
    # The native-arch image split's unit guards (Prepare one node at a time, no push from ralphd/ci), measured -> 1653/83.
    # The notify check's workspace-removed-before-the-message arm, measured -> 1654/83.
    # The fixed stage set's unit guards (every stage declared, skipped stages take no node, Prepare's
    # caught failure, disableConcurrentBuilds), measured -> 1663/83; stage() first in every Gate
    # branch closure, measured -> 1666/83.
    # E.1 (008): +2 cases / +1 module (test_prompt_worker_deferral_guidance.py), measured the same way -> 1673/84.
    # E.2-E.6 (009): +1 case (the ambient-home allowlist guard parametrizes over every source file, so the new
    # src/ralphd/engine/deferral_poll.py adds one), measured the same way -> 1674/84.
    # A (010): +1 case (the same guard, for the new src/ralphd/engine/dead_end.py), measured the same way -> 1675/84.
    # 014: +8 cases in tests/unit/test_release_version.py, measured `-m unit --collect-only` -> 1699.
    # Task 037: +1 node in test_jenkinsfile_guard.py -> unit 1700.
    "unit": {"tests": 1700, "modules": 84},
    # Task 001: the layer scaffolding's own two guard modules, measured
    # `.venv/bin/python -m pytest -q -m component --collect-only` -> 35/2.
    # Task 001 retry: +5 tests in the same two modules (the allowlist's launch
    # membership, a swapped-in and a recreated flat module, a reference node
    # marked `nightly`, one stripped of its tier after the shim), measured the
    # same way -> 40/2.
    # Task 001 second retry: +2 tests in tests/component/docs/
    # test_tier_shim_guard.py (a source `smoke` marker on a fast-only reference
    # node is dropped, a node given `smoke` after the shim is named), measured
    # the same way -> 42/2.
    # Task 002: +2 tests / +2 modules (tests/component/engine/
    # test_runner_cancel_before_setsid.py, test_engine_port_zero.py), measured
    # `.venv/bin/python -m pytest -q --collect-only -m component` -> 44/4.
    # Task 003: +23 tests / +3 modules (tests/component/engine/test_event_wait.py,
    # tests/component/container/test_dockerfile_arch_guard.py, tests/component/
    # docs/test_lane_flag_guard.py), measured `.venv/bin/python -m pytest -q
    # --collect-only -m component` -> 67/7.
    # Task 004: +52 tests / +2 modules (tests/component/engine/
    # test_mockagent_hats.py, test_mockagent_dsl.py), measured the same way
    # -> 119/9.
    # Task 004 retry: +1 test in tests/component/engine/test_mockagent_hats.py
    # (the no-stub check catches a stub program run below mockagent), measured
    # the same way -> 120/9.
    # Task 005: +22 tests / +4 modules (tests/component/engine/
    # test_mockmodel_shapes.py, test_mockmodel_faults.py, test_mockmodel_offline.py and
    # tests/component/install/test_wheel_ships_mocks.py), measured the same way -> 142/13.
    # Task 005 retry: +2 tests, no new module (tests/component/engine/
    # test_mockmodel_offline.py: run_shell children are refused a connect under the seccomp
    # launcher, and mockmodel refuses a host outside loopback), measured the same way -> 144/13.
    # Task 005 second retry: +4 tests, no new module (tests/component/engine/
    # test_mockmodel_offline.py: mockmodel serves on each loopback host its docs accept,
    # ::1 included), measured the same way -> 148/13.
    # Task 006: +22 tests / +2 modules (test_stub_shims.py: 10 nodes, test_stub_env_ratchet.py:
    # 12 nodes), measured `.venv/bin/python -m pytest -q -m component --collect-only` -> 170/15.
    # Task 006 retry: +6 tests / +1 module (test_docker_image_share.py), red at aad28d7a9:
    # the commit raised no ceiling, measured `.venv/bin/python -m pytest -q -m component
    # --collect-only` -> 176/16.
    # Task 007: +103 tests / +3 modules (test_unit_boundary.py: 18 nodes, test_covers_guard.py:
    # 24, test_below_e2e_ratchets.py: 61), measured the same way -> 279/19.
    # Task 008 retry: +15 engine modules / +212 tests that breach the unit boundary (run-dir
    # compat fixtures, control-plane auth, ...), measured the same way -> 5399/363.
    # Task 008 second retry: +10 modules / +279 tests whose nodes mostly drive engine/state.py's
    # shaping before their CLI or hub cases (fault explanation, cost breakdown, ...), measured
    # the same way -> 5678/373.
    # Task 009: the 156 remaining modules that breach the unit boundary move into
    # tests/component/<area>/ (the split-off remainders of the ten mixed modules included),
    # measured `.venv/bin/python -m pytest -q -m component --collect-only` -> 8391/529.
    # Task 011: +35 tests / +3 modules (the L2 harness's component tests), measured
    # `-m component --collect-only` -> 8426/532.
    # Task 012: +25 tests / +1 module (tests/component/distributed/test_l2_scenario.py), measured
    # `-m component --collect-only` -> 8451/533.
    # Task 013: the dev-layout script's mechanics module (23 nodes) joins `component` from the
    # nightly lane, +2 L2 nodes, measured `-m component --collect-only` -> 8457/534.
    # Task 014: the pty and signal modules (5 nodes) move to tests/e2e/, measured
    # `-m component --collect-only` -> 8452/532.
    # Task 015: +42 tests / +1 module (tests/component/docs/test_shard_plan.py), measured
    # `-m component --collect-only` -> 8494/533.
    # Task 015 retry: +2 tests in test_shard_plan.py, measured `-m component --collect-only`
    # -> 8496/533.
    # Task 020: +62 tests / +2 modules (tests/component/docs/test_jenkinsfile_gate_guard.py,
    # test_merge_junit.py) and the plan's new functions' nodes in test_shard_plan.py, measured
    # `-m component --collect-only` -> 8558/535.
    # Task 016: +36 nodes / +1 module (test_wheelhouse.py), measured `-m component --collect-only`
    # -> 8594/536.
    # Task 016 retry: +5 gate-guard nodes, measured `-m component --collect-only` -> 8599/536.
    # Task 017: +78 nodes / +2 modules (test_risky_paths.py, test_verify_task.py, plus the area-table
    # guard's two nodes), measured `-m component --collect-only` -> 8677/538.
    # Task 017 retry: +3 verify-task nodes, measured `-m component --collect-only` -> 8680/538.
    # Task 018: +10 nodes / +1 module (test_product_unchanged.py), measured
    # `-m component --collect-only` -> 8690/539.
    # Task 018 retry: +2 product-unchanged nodes, -1 test_engine_uid_boundary.py node (its
    # privsep.py change reverted), measured `-m component --collect-only` -> 8691/539.
    # Cure 01-03: +37 layout-guard nodes, measured `-m component --collect-only` -> 8728/539.
    # Cure 01-03 retry: +13 layout-guard nodes, measured `-m component --collect-only` -> 8741/539.
    # Cure 01-01 second retry: +7 arm64 tier-run nodes in test_jenkinsfile_gate_guard.py, measured
    # `-m component --collect-only` -> 8748/539.
    # Cure 01-02: +18 per-architecture wheelhouse nodes, measured `-m component --collect-only`
    # -> 8766/539.
    # Cure 01-02 retry: +9 only-Prepare-builds nodes and +6 cold arm64 worker nodes, measured
    # `-m component --collect-only` -> 8781/539.
    # Cure 01-03: +1 packaging-ignore node, measured `-m component --collect-only` -> 8782/539.
    # Cure 01-04: +9 lint-lane layout-guard nodes, measured `-m component --collect-only` -> 8791/539.
    # Cure 01-05: +11 shim-guard nodes for the nightly-only reference (test_tier_shim_guard.py), measured
    # `-m component --collect-only` -> 8802/539.
    # Cure 01-06: +9 overlapping-scenario nodes in test_l2_scenario.py, measured
    # `-m component --collect-only` -> 8811/539.
    # Cure 01-07: +15 nodes / +1 module (test_mockmodel_client_required.py), measured
    # `-m component --collect-only` -> 8826/540.
    # Cure 01-08: +20 unit-boundary nodes (test_unit_boundary.py), measured
    # `-m component --collect-only` -> 8846/540.
    # Cure 01-08 retry: +18 unit-boundary nodes (test_unit_boundary.py), measured
    # `-m component --collect-only` -> 8864/540.
    # Cure 01-08 second retry: +30 unit-boundary nodes (test_unit_boundary.py), measured
    # `-m component --collect-only` -> 8894/540.
    # Cure 01-09: +10 sleep-ratchet nodes, measured `-m component --collect-only` -> 8904/540.
    # Cure 01-09 retry: +55 sleep-ratchet nodes, measured `-m component --collect-only` -> 8959/540.
    # Cure 01-10: +41 ambient-guard nodes, `-m component --collect-only` -> 9044/540.
    # Cure 01-10 retry: +67 ambient-guard nodes, `-m component --collect-only` -> 9111/540.
    # Cure 01-10 second retry: +12 ambient-guard nodes, `-m component --collect-only` -> 9123/540.
    # Cure 01-11: +19 nodes (test_event_wait.py, test_jenkinsfile_gate_guard.py), `-m component --collect-only` -> 9142/540.
    # Cure 01-12: +3 nodes in test_engine_port_zero.py, `-m component --collect-only` -> 9145/540.
    # Cure 01-13: +4 nodes in test_l2_scenario.py, `-m component --collect-only` -> 9149/540.
    # Cure 01-01 fourth attempt: +16 nodes in test_jenkinsfile_gate_guard.py, `-m component --collect-only` -> 9185/540.
    # Cure 01-01 fifth attempt: +15 nodes in test_jenkinsfile_gate_guard.py, `-m component --collect-only` -> 9200/540.
    # Task 021: +8 nodes in test_jenkinsfile_gate_guard.py, `-m component --collect-only` -> 9208/540.
    # Task 022: +12 nodes in test_jenkinsfile_gate_guard.py, `-m component --collect-only` -> 9220/540.
    # Cure 01-08: +39 nodes in test_unit_boundary.py, `-m component --collect-only` -> 9259/540.
    # Cure 01-09: +42 nodes in test_below_e2e_ratchets.py, `-m component --collect-only` -> 9301/540.
    # Cure 01-09 retry: +63 nodes in test_below_e2e_ratchets.py, `-m component --collect-only` -> 9364/540.
    # Cure 01-10: +3 nodes in test_hermetic_environment.py, `-m component --collect-only` -> 9367/540.
    # Task 025: the same nodes in test_below_e2e_ratchets.py, `-m component --collect-only` -> 9445/540.
    # Task 025 retry: +37 nodes in test_below_e2e_ratchets.py, `-m component --collect-only` -> 9482/540.
    # Task 026: the same nodes in test_unit_boundary.py, `-m component --collect-only` -> 9522/540.
    # Task 026 retry: +12 nodes in test_unit_boundary.py, `-m component --collect-only` -> 9534/540.
    # Task 027: the same +7 nodes in test_wheelhouse.py, `-m component --collect-only` -> 9550/540.
    # Cure 01-04 retry: the same +3 nodes, `-m component --collect-only` -> 9553/540.
    # Cure 01-07 retry: +4 nodes in test_merge_junit.py (a skip a pass supersedes), `-m component --collect-only` -> 9557/540.
    # Cure 01-11 retry: the same +10 nodes, `-m component --collect-only` -> 9567/540.
    # Cure 01-11 second retry: the same +6 nodes, `-m component --collect-only` -> 9573/540.
    # Cure 01-07 second retry: the same +14 nodes, `-m component --collect-only` -> 9587/540.
    # Task 028: +11 nodes / +1 module (tests/component/docs/test_report_step_containers.py), measured
    # `-m component --collect-only` -> 9598/541 (fast 11164/624, smoke 9167/493).
    # Task 029: the same +94 nodes / +2 modules, measured `-m component --collect-only` -> 9710/543.
    # Task 029 retry: the same +9 nodes, measured `-m component --collect-only` -> 9719/543.
    # Task 023: the same +21 nodes / +1 module, `-m component --collect-only` -> 9740/544.
    # Task 023 retry: the same +8 nodes, `-m component --collect-only` -> 9748/544.
    # Task 024: the same +17 nodes / +1 module, `-m component --collect-only` -> 9765/545.
    # Task 030: the same +9 nodes, `-m component --collect-only` -> 9774/545.
    # Task 031: the same +7 nodes, `-m component --collect-only` -> 9781/545.
    # Task 031 retry: the same +3 nodes, `-m component --collect-only` -> 9784/545.
    # v0.40.2: +2 modules (tests/component/engine/test_prd_brief_prompts.py,
    # tests/component/cli/test_cli_prd_brief.py) and the mockagent `brief` hat's
    # nodes, measured `-m component --collect-only` -> 8713/541; its review fixes'
    # loop, fault and runner tests, measured -> 8725/541.
    # +27 nodes and +1 module for the extended plan, ci/extended_plan.py (see above).
    # +7 nodes for the docker tier's prebuilt job base (see above).
    # The native-arch image split's planted gate-guard cases, measured `-m component --collect-only` -> 9865/548; the five job-base pin, no-build pull and Check cases -> 9870; the AGENT_LABEL resolution-order cases -> 9872; the job-base fallback wiring cases -> 9878; the collection-timeout guard cases -> 9887; the derived entry points and their two cases -> 9889.
    # The docker e2e run report's five cases -> 9894; the extended plan's six placement cases -> 9900;
    # concurrent builds' wheelhouse-publish and reaper-scope cases -> 9907.
    # the per-node IO exclusion's guard and plan cases -> 9921; the gate workers' guard cases -> 9943; the scaled
    # client-timeout helper case -> 9944; +1 stage-scale-unlogged gate-guard case -> 9945;
    # +16 scaled-timeouts guard module (15) and worker-scale-only-for-gate-stages gate-guard case -> 9961.
    # +2 --no-detach slow-API-bind follower cases (E.3) -> 9963.
    # +2 docker-config tree-walk probe cases (E.3, E.6) -> 9965.
    # +3 guard cases and +1 scale-only effective-bound case (F.3 cure) -> 9969.
    # +17 runtime timeout-backstop cases (F.3 cure) -> 9986.
    # +9 armed-timer cases (cure-01-01-8) -> 9995.
    # +5 timer-liveness cases (cure-01-01-8 retry) -> 10000.
    # +10 authorized-scale and whole-phase timer cases (cure-01-01-8 second retry) -> 10010.
    # +12 in-phase timer interference cases (cure-01-01-9) -> 10022.
    # +5 kernel-read interference cases (cure-01-01-9) -> 10027.
    # +7 argument-blind and SIGALRM-mask interference cases (cure-01-01-9 second retry) -> 10034.
    # +12 cases / +1 module: the Jenkinsfile split()-array guard -> 10046/552.
    # +4 cases: the l2client wait-workers startup race -> 10050.
    # +1 case: a failed L2 bring-up carries the controller's log tail -> 10051.
    # +38 cases: one retry on another agent for every node block, the retried-stage report and the
    # workspace cleanup (test_jenkinsfile_gate_guard.py) -> 10088.
    # both -> 10089.
    # +1 case: a shard's stage opened inside its node (the fixed stage order's planted arm) -> 10090.
    # +19 tests / +1 module (test_ci_deps_cache.py), measured `-m component --collect-only` -> 10097/552.
    # +6 cases (test_ci_deps_cache.py: the redirect, the images job, provenance, the stage lineage, the
    # split), measured the same way -> 10103.
    # +7 cases (test_ci_deps_cache.py: the total-time bound, the pip index of the job image, its base and tail,
    # the browser image, the tail's lineage), measured the same way -> 10110.
    # +4 cases / +1 module (test_privsep_thread_race.py), measured the same way -> 10114/553.
    # +10 cases / +2 modules (H.2-H.3, as above), measured the same way -> 10157/555.
    # H.2 retry: +1 case (as above), measured the same way -> 10158/555.
    # F: +1 case (as above), measured the same way -> 10159/555.
    # D: +22 cases / +1 module (as above), measured the same way -> 10181/556.
    # D retry: +4 cases (as above), measured the same way -> 10185/556.
    # E.1 (008): +11 cases / +1 module (test_deferred_until_condition.py), measured the same way -> 10196/557.
    # E.2-E.6 (009): +17 cases / +1 module (test_deferred_until_poller.py), measured the same way -> 10213/558.
    # 009 retry: +2 cases (as above), measured the same way -> 10215/558.
    # 009 retry 2: +1 case (as above), measured the same way -> 10216/558.
    # A (010): +28 cases / +2 modules (as above), measured the same way -> 10244/560.
    # A (010) retry: +6 cases (as above), measured the same way -> 10250/560.
    # A (010) retry, red-lane cure: +10 cases (as above) -> 10260/560.
    # B.1-B.2 (011) retry: +3 cases (as above), measured the same way -> 10320/561.
    # Task 011 retry 2: +7 resolver blank-field contract nodes in test_resolver_hat.py.
    # B.3-B.7 (012): +32 cases / +1 module (test_resolver_actions.py), measured the same way -> 10359/562.
    # 012 retry: +4 cases in test_resolver_actions.py -> 10363.
    # 012 retry 2: +2 cases in test_resolver_actions.py -> 10365.
    # 017 (E.3 cure): +3 cases in test_deferred_until_poller.py -> 10368.
    # 017 retry: +2 cases in test_deferred_until_poller.py -> 10370.
    # C (013): +16 cases / +1 module (tests/component/engine/test_dead_end_triggers.py), measured
    # `-m component --collect-only`.
    # 013 retry: +2 cases in test_dead_end_triggers.py (an exhausting rejection ends the verify
    # batch; a no_selectable edit that selects nothing falls through), measured the same way -> 10388.
    # 014: +4 cases / +2 modules (test_unchanged_run_guard.py, test_rundir_compat_040.py), measured
    # `-m component --collect-only` -> 10392.
    # cure-01-02: +30 cases in test_deferred_until_poller.py, measured `-m component --collect-only`
    # -> 10422.
    # cure-01-02 retry: +11 cases in test_deferred_until_poller.py -> 10433.
    # cure-01-02 retry 2: +9 cases in test_deferred_until_poller.py -> 10442.
    # cure-01-01: +34 tests / +1 module (tests/component/engine/
    # test_deferred_tasks_time_bound.py), measured `-m component --collect-only` -> 10476/566.
    # cure-01-01 retry: +8 cases in test_deferred_tasks_time_bound.py -> 10484.
    # cure-01-01 retry 2: +10 cases in test_deferred_tasks_time_bound.py -> 10494.
    # cure-01-03: +6 cases in test_deferred_until_poller.py -> 10500.
    # cure-01-03 retry: +4 cases in test_deferred_until_poller.py -> 10504.
    # cure-01-03 retry 2: +5 cases in test_deferred_until_poller.py -> 10509.
    # cure-01-04 (F.1): +23 cases in test_cli_start_nodetach.py (the exit rule, any final
    # verdict / no verdict) -> 10532.
    # cure-01-04 retry: +37 cases in test_cli_start_nodetach.py (an unreadable source reports
    # no verdict, never raises) -> 10569.
    # cure-01-04 retry 2: +7 cases in test_cli_start_nodetach.py (the two bounded-retry
    # follower nodes restored, plus five more cases of that bound) -> 10576.
    # cure-01-05: +14 cases in test_docs_semantics.py (unreachable plans are not routed to review in the docs) -> 10590.
    # cure-01-05 retry: +10 cases in test_docs_semantics.py (every review-route paragraph
    # excludes a plan with a blocked task) and +10 in test_review_state_key_edges.py (a
    # reviewable shape with a blocked task beside it is never reviewed) -> 10610.
    # cure-01-05 retry 2: +10 cases in test_docs_semantics.py and +13 in
    # test_review_state_key_edges.py (a plan left unreachable while parked is never reviewed
    # or judged) -> 10633.
    # cure-01-01-2 retry 2: the same +12 -> component 10666.
    # cure-01-01-4: the same +20 -> component 10686.
    # cure-01-01-4 retry: the same +20 -> component 10706.
    # cure-01-01-4 retry 2: the same +18 -> component 10724.
    # cure-01-01-5: the same +5 -> component 10729.
    # 018: the same +18 and +3 -> component 10750.
    # 019: the same +38 -> component 10788.
    # cure-01-01-3: the same +7 -> component 10795.
    # cure-01-01-6: the same +4 -> component 10799.
    # cure-01-01-6 retry: the same +5 -> component 10804.
    # cure-01-01-6 second retry: +6 test_deferred_until_poller.py nodes (the
    # record_write ending over an unreadable record dir: bookkeeping, release,
    # selection boundary, resume, the status write twice), measured collect -> component 10810.
    # cure-01-01-7: +5 test_deferred_until_poller.py nodes (the legacy-to-mount
    # migration: repair first, seed only from a known-absent record), measured collect -> component 10815.
    # cure-01-01-7 retry: +7 test_deferred_until_poller.py nodes -> component 10822.
    # cure-01-01-7 retry 2: +4 test_deferred_until_poller.py nodes -> component 10826.
    # Task 020: +3 test_deferred_until_poller.py nodes -> component 10829.
    # Task cure-01-01-8: +10 nodes in the same module -> component 10839.
    # Task cure-01-02-2: +5 nodes in test_deferred_until_poller.py (a denied startup
    # re-assertion without a record mount) -> component 10844.
    # cure-01-02-2 retry: +6 nodes in the same module -> component 10850.
    # cure-01-02-2 retry 2: +11 nodes in the same module (a blocked start under a
    # fake uid boundary leaves the record's directory as it found it, with and without
    # a mount; only an empty mount is handed back; an uninspectable release) -> component 10861.
    # cure-01-01-9: +7 nodes in the same module -> component 10868.
    # cure-01-01-9 retry: +4 nodes in the same module -> component 10872.
    # cure-01-01-9 retry 2: +6 nodes in the same module -> component 10878.
    # cure-01-01-10: +10 nodes in the same module -> component 10888.
    # cure-01-01-10 retry: +10 nodes in the same module -> component 10898.
    # cure-01-01-10 retry 2: +4 nodes in the same module -> component 10902.
    # cure-01-01-11: +3 nodes in the same module -> component 10905.
    # cure-01-01-11 retry: +5 doc pins in test_docs_semantics.py -> component 10910.
    # cure-01-01-11 retry 2: +3 nodes in test_deferred_until_poller.py and +2 doc pins in test_docs_semantics.py -> component 10915.
    # T2a 001: +6 nodes, +1 module in test_coverage_areas.py -> component 10921/567.
    # T2a 002: +21 nodes, +1 module in test_coverage_floor.py -> component 10942/568.
    # T2a 002 retry: +2 nodes in test_coverage_floor.py -> component 10944.
    # T2a 003: +10 nodes, +1 module in test_mutation_generate.py (mutant generator) -> component 10954/569.
    # T2a 003 retry: +11 nodes in test_cli_watch_resumed_run.py -> component 10965.
    # T2a 003 retry 2: +7 nodes in test_mutation_generate.py -> component 10972.
    # T2a 004: +12 nodes, +1 module in test_mutation_selection.py -> component 10984/570.
    # T2a 005: +6 nodes, +1 module in test_mutation_plan.py (mutation shard planner) -> component 10990/571.
    # T2a 006: +21 nodes, +1 module in test_mutation_runtime.py (shard runtime: children, bound, watchdog) -> component 11011/572.
    # T2a 006 retry: -1 node in test_mutation_runtime.py -> component 11010.
    # T2a 007: +10 nodes, +1 module in test_mutation_merge.py (mutation merge) -> component 11020/573.
    # T2a 008: +11 nodes, +1 module in test_mutation_compare.py (mutation compare) -> component 11031/574.
    # T2a 009: +36 nodes, +1 module in test_mutation_pipeline.py (mutation pipeline) -> component 11067/575.
    # T2a 009: +1 node in test_unit_boundary.py (coverage.py's own data file) -> component 11068/575.
    # T2a 013: +13 nodes, +1 module in test_risky_computed.py (computed risky check) -> component 11081/576.
    # T2a 013: +1 node in test_risky_computed.py (the split precedes any coverage command) -> component 11082/576.
    # T2a 009: +1 node in test_mutation_pipeline.py (the lane puts the venv's bin on PATH) -> component 11083.
    # T2a 009: +1 node in test_mutation_pipeline.py (the Prepare lane's wait scale) -> component 11084.
    # T2a 014: +11 nodes in test_shard_plan.py (shard classes) -> component 11095.
    # T2a 014 retry: +2 nodes in test_shard_plan.py (a peak a fraction above the
    # light budget is heavy through each planner's CLI) -> component 11097.
    # T2a 016: +31 nodes / +1 module (test_node_health.py) -> component 11128 / 577.
    # T2a 016 retry: +15 nodes in test_node_health.py, +2 in test_jenkinsfile_gate_guard.py
    # (no health check; the reap before it) -> component 11145.
    # T2a 016 retry 2: +1 node in test_node_health.py (a client that ignores
    # SIGTERM still fails within the bound) -> component 11146.
    # T2a 017: +1 module (test_failure_class.py, 33 nodes) and +9 nodes in test_jenkinsfile_gate_guard.py
    # (the retry runs only for an infrastructure failure) -> component 11188.
    # T2a 017: +1 node in test_host_scripts_on_a_bare_agent.py (a lane keeps its log and exit status) -> component 11189.
    # T2a 017 retry: +10 nodes in test_failure_class.py (3 real-pytest crash/assertion fixtures, 7 crash-record
    # rules: xdist's own records, one test re-crashing is a test, the restart limit) -> component 11199.
    # T2a 017 retry: +3 nodes in test_log_merge_bounded_reads.py (its 100-s test split into four, so none
    # nears the 120-s bound; gate build 42 timed it out on a loaded agent) -> component 11202.
    # T2a 017 retry 2: +4 nodes in test_failure_class.py (the four-workers-at-once timeout fixture, its named
    # test over both worker-killing timeout fixtures, one more crash rule) -> component 11206.
    # Task 036: +2 tests in tests/component/docs/test_mutation_runtime.py (the shard's progress lines) -> component 11208.
    # Task 037: +1 module (test_xdist_evidence.py, 8 nodes) -> component 11216.
    # Task 039: +1 node in test_mutation_runtime.py -> component 11217.
    # Task 038: +8 nodes in test_failure_class.py (xdist evidence read from the junit, four-workers-killed fixture) -> component 11225.
    # Task 038 retry: +10 nodes in test_failure_class.py (pytest runs that wrote no junit are no-junit) -> component 11235.
    # Task 040: +10 nodes (the same ten) -> component 11245.
    # Task 040 retry: +3 nodes (the same three) -> component 11248.
    # Task 040 retry 2: +1 node (the same fixture) -> component 11249.
    # cure-01-01 retry: +1 node in test_failure_class.py (idle workers lost beside workers lost under tests) -> 11250.
    # cure-01-01 retry 2: +3 nodes in test_failure_class.py (the log is read for timeouts only without evidence) -> 11253.
    # cure-01-01-2 (task 040): +6 nodes (the same six) -> component 11259.
    # cure-01-01-2 retry: +4 nodes (the same four) -> component 11263.
    # Task 041: +2 nodes (the same two) -> component 11265.
    # Task 041 retry: +2 nodes (the same two) -> component 11267.
    # Task 010: +1 module (test_mutation_finalize.py, 17 nodes) -> component 11284/580.
    # Task 015: +1 module (test_shard_class_labels.py, 37 nodes) -> component 11321/581.
    # Task 018: the gate guard folds its retried-stage and exclusion plants into two loop tests -> component 11316/581.
    # Task 044: +2 nodes in test_mutation_plan.py (the test-map seconds per mutant, a plan entry's figure wins)
    # -> component 11318/581.
    # Task 011: +2 nodes (test_reap_scope.py: the reaper makes the tree owner-accessible; test_mutation_pipeline.py:
    # a try names its node before the checkout and a stale workspace is reclaimed) -> component 11320/581.
    # Task 011 (planner cure): +1 node (test_mutation_plan.py: a measured entry sizes an area whatever the map
    # measured) -> component 11321/581.
    # Task 046: +8 nodes (test_mutation_pipeline.py: one shard per node, the whole class, two narrowed labels, the
    # bounds and the slowest-node setting; test_mutation_plan.py: shards sized at the slowest node's rate, a mapped
    # area keeps its ids) -> component 11329/581.
    # Task 046 retry: +1 node (test_mutation_pipeline.py: every parallel step call passes only named closures and a
    # boolean failFast) -> component 11330/581.
    # Task 046 retry 2: +1 node (test_mutation_plan.py: the same tree and parameters plan the same shards whichever
    # node ran Prepare) -> component 11331/581.
    # Task 012: +8 nodes (the launch ids of the Jenkinsfile guards, as above) -> component 11339/581.
    # Task 045: +1 module (test_workspace_reclaim.py, 9 nodes: a workspace remnant is removable once the reclaim
    # command and the reaper's command have run) -> component 11348/582.
    # Task 047: +1 module (test_mutation_setup_estimate.py, 16 nodes: the setup estimate of a shard, the six T2a
    # areas planned at the default target) -> component 11364/583.
    # Task 047 retry: +2 nodes in test_mutation_setup_estimate.py (the live seed and the baseline mutant counts
    # pinned) -> component 11366.
    "component": {"tests": 11366, "modules": 583},
    # Task 009: the docker and browser reference nodes of the 35 e2e-bound modules (143 nodes:
    # 45 docker, 98 browser) move to tests/e2e/, measured `.venv/bin/python -m pytest -q -m e2e
    # --collect-only` -> 143/35.
    # Task 011: +4 docker nodes / +1 module (tests/e2e/test_l2_cleanup_docker.py), measured
    # `-m e2e --collect-only` -> 147/36.
    # Task 012: +8 docker nodes / +3 modules (tests/e2e/test_l2_scenarios_docker.py,
    # test_l2_install_variants_docker.py, test_l2_concurrency_docker.py), measured `-m e2e
    # --collect-only` -> 155/39.
    # Task 013: +4 docker nodes / +1 module (tests/e2e/test_l2_install_variants_matrix_docker.py),
    # measured `-m e2e --collect-only` -> 159/40.
    # Task 014: +5 nodes / +2 modules (tests/e2e/test_cli_logs_pty_termios.py and
    # test_cli_logs_signal.py, moved from component/cli), measured `-m e2e --collect-only` -> 164/42.
    # Cure 01-01: +2 nodes / +1 module (tests/e2e/test_l2_arm64_worker_docker.py), measured
    # `-m e2e --collect-only` -> 166/43.
    # Cure 01-06: +3 gate nodes in test_l2_scenarios_docker.py (scenarios at once on one stack),
    # measured `-m e2e --collect-only` -> 169/43.
    # Cure 01-02 retry: +8 unit nodes in test_jenkinsfile_guard.py (Arm64 bounds caught, image script
    # mutations) and +14 component nodes in test_jenkinsfile_gate_guard.py, test_wheelhouse.py and
    # test_l2_images.py (cache-only arm64 image check, image role subset), measured `--collect-only`
    # -> fast 11186, smoke 9181, unit 1598, component 9612.
    # Task 028 retry: +4 component nodes in test_report_step_containers.py (no bash on the agent,
    # reap and coverage under the agent PATH, the post block's sh steps), measured `--collect-only`
    # -> fast 11190, smoke 9185, component 9616.
    # The browser hub split (tests/e2e/test_browser_hub.py into three modules by theme, so the
    # extended browser shards run them side by side): +0 nodes / +2 modules -> 169/45.
    # Task 037: +1 module (test_xdist_evidence_session.py, 3 nodes) -> 172/46.
    # cure-01-01: +3 nodes in test_xdist_evidence_session.py (the real sessions are classed too: a kill within the limit,
    # one test that ends its worker on every run, two timeouts and a kill) -> 175/46.
    # cure-01-01 retry: +4 nodes (sessions that also lose workers holding no test) -> 179/46.
    # cure-01-01 retry 2: +4 nodes (sessions beside a warning quoting pytest-timeout, a signal-method timeout) -> 183/46.
    "e2e": {"tests": 183, "modules": 46},
}

# The budget table: one row per *lane* (a tier plus the recipe that runs it).
# No `tests`/`modules`/`budget tests`/`budget modules` columns -- those moved
# out of this doc entirely (v0.21 task 062/063, requirement N.4); this table
# now carries only the wall-clock half, which is a recorded measurement
# against a recorded budget, not a live collected count.
BUDGET_COLUMNS = ("lane", "marker", "recipe", "wall clock",
                  "budget wall clock", "PRD target", "target met?")

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
# A cell that deliberately states "no target of this kind for this lane".
_NO_TARGET = {"-", "--", "\u2014", "n/a", "none"}


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _is_separator(cells: list[str]) -> bool:
    return all(set(c) <= set("-: ") and c for c in cells)


def parse_budget_table(text: str) -> list[dict[str, str]]:
    """Every row of the budget table, as `column name -> raw cell text`.

    The table is found by its header, not by position, so prose may move
    around it freely.
    """
    rows: list[dict[str, str]] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            continue
        header = _cells(line)
        if [c.lower() for c in header] != [c.lower() for c in BUDGET_COLUMNS]:
            continue
        for following in lines[index + 1:]:
            if not following.lstrip().startswith("|"):
                break
            cells = _cells(following)
            if _is_separator(cells):
                continue
            if len(cells) != len(BUDGET_COLUMNS):
                pytest.fail(f"budget table row has {len(cells)} cells, "
                            f"expected {len(BUDGET_COLUMNS)}: {following!r}")
            rows.append(dict(zip(BUDGET_COLUMNS, cells)))
        break
    return rows


def _number(cell: str) -> float | None:
    match = _NUMBER_RE.search(cell.replace(",", ""))
    return float(match.group(0)) if match else None


def budget_violations(text: str) -> list[str]:
    """Every lane whose recorded measurement exceeds its declared budget.

    The whole discriminator of this module, kept as a plain function over the
    doc's text so a mutated table can be checked without touching the file.
    """
    problems: list[str] = []
    for row in parse_budget_table(text):
        lane = row["lane"]
        for measured_col, budget_col in (("wall clock", "budget wall clock"),):
            measured, budget = _number(row[measured_col]), _number(row[budget_col])
            if measured is None or budget is None:
                problems.append(f"{lane}: {measured_col}/{budget_col} carries no "
                                f"number ({row[measured_col]!r} / {row[budget_col]!r})")
                continue
            if measured > budget:
                problems.append(
                    f"{lane}: measured {measured_col} {row[measured_col]!r} exceeds "
                    f"the declared budget {row[budget_col]!r}")
    return problems


def _collect(marker: str) -> list[str]:
    """The node ids `-m <marker>` selects right now, from one real
    `--collect-only` child session shared by every marker (the nodes carrying
    the marker, which is exactly what `-m <marker>` selects)."""
    membership = tier_layers.collect_membership(REPO_ROOT)
    return sorted(node for node, markers in membership.items() if marker in markers)


_COLLECTED: dict[str, list[str]] = {}


def collected(marker: str) -> list[str]:
    if marker not in _COLLECTED:
        _COLLECTED[marker] = _collect(marker)
    return _COLLECTED[marker]


def _modules(node_ids: list[str]) -> set[str]:
    return {node.split("::", 1)[0] for node in node_ids}


# --------------------------------------------------------------------------
# the tiers exist and are wired where the requirement says
# --------------------------------------------------------------------------

def test_both_tier_markers_are_registered_in_pyproject() -> None:
    text = PYPROJECT.read_text()
    for marker in TIER_MARKERS:
        assert re.search(rf'^\s*"{marker}: ', text, re.MULTILINE), (
            f"pyproject.toml does not register the `{marker}` marker; an "
            "unregistered marker is a warning pytest can be configured to "
            "ignore, not a declared tier")


def test_the_recorded_tier_doc_exists_and_names_both_recipes() -> None:
    text = TESTING_DOC.read_text()
    for marker in TIER_MARKERS:
        assert f"-m {marker}" in text, (
            f"docs/testing.md never shows a recipe selecting `-m {marker}`")


def test_the_per_task_run_selects_the_smoke_tier() -> None:
    assert re.search(r"-m\s+'?smoke'?", GUARD_SCRIPT.read_text()), (
        "scripts/final_sha_guards.sh does not select the smoke tier")
    # The verify prompt is generic across projects, so it names no marker of
    # this repository's own: it selects the project's per-task tier from the
    # measured test commands the Standing rules block records.
    verify = " ".join(VERIFY_PROMPT.read_text().split())
    assert re.search(r"cheapest per-task tier -- the measured test commands "
                     r"the notes' `## Standing rules` block records", verify), (
        "the verify prompt does not select the project's per-task tier for "
        "its per-task run")


# --------------------------------------------------------------------------
# the budget guard
# --------------------------------------------------------------------------

def test_the_budget_table_covers_both_tiers() -> None:
    rows = parse_budget_table(TESTING_DOC.read_text())
    assert rows, ("docs/testing.md has no budget table with the columns "
                  f"{BUDGET_COLUMNS}")
    markers = {r["marker"].strip("`") for r in rows}
    assert set(TIER_MARKERS) <= markers, (
        f"the budget table covers {sorted(markers)}, not both tiers")


def test_no_lane_exceeds_its_declared_budget() -> None:
    problems = budget_violations(TESTING_DOC.read_text())
    assert not problems, (
        "docs/testing.md records a tier over its own declared budget:\n"
        + "\n".join(problems))


def test_the_budget_guard_discriminates() -> None:
    """The mutation this guard exists to catch: a measurement pushed past the
    budget beside it. Applied to a copy of the real table, so the check is
    proven on the real column layout rather than on a hand-built fixture."""
    text = TESTING_DOC.read_text()
    assert not budget_violations(text)
    rows = parse_budget_table(text)
    row = rows[0]
    blown = text.replace(
        f"| {row['recipe']} | {row['wall clock']} |",
        f"| {row['recipe']} | 99999 s |", 1)
    assert blown != text, "could not mutate the first budget row"
    problems = budget_violations(blown)
    assert any("wall clock" in p for p in problems), (
        f"a 99999 s wall clock inside a smaller budget went unreported: {problems}")


def test_a_missed_prd_target_is_disclosed_with_its_measured_number() -> None:
    """A target the suite does not meet is stated as missed, with the number.

    The PRD's rule for requirement G: "a missed target is disclosed with its
    number, not hidden".
    """
    text = TESTING_DOC.read_text()
    for row in parse_budget_table(text):
        target = _number(row["PRD target"])
        if target is None:
            assert row["PRD target"].lower() in _NO_TARGET, (
                f"{row['lane']}: PRD target cell {row['PRD target']!r} carries "
                "neither a number nor an explicit 'no target' marker")
            continue
        measured = _number(row["wall clock"])
        verdict = row["target met?"]
        if measured is not None and measured > target:
            assert "MISSED" in verdict.upper(), (
                f"{row['lane']}: measured {row['wall clock']} against a "
                f"{row['PRD target']} target, but the verdict cell says "
                f"{verdict!r}")
            assert _NUMBER_RE.search(verdict), (
                f"{row['lane']}: the miss is declared without its measured "
                f"number: {verdict!r}")
        else:
            assert "MISSED" not in verdict.upper(), (
                f"{row['lane']}: measured {row['wall clock']} is inside its "
                f"{row['PRD target']} target, but the verdict says {verdict!r}")


# --------------------------------------------------------------------------
# the live half: what the tiers actually collect
# --------------------------------------------------------------------------

@pytest.mark.parametrize("marker", TIER_MARKERS)
def test_the_collected_tier_is_inside_its_declared_budget(marker: str) -> None:
    node_ids = collected(marker)
    assert node_ids, f"-m {marker} selects nothing at all"
    ceiling = TIER_CEILINGS[marker]
    test_budget = ceiling["tests"]
    module_budget = ceiling["modules"]
    assert len(node_ids) <= test_budget, (
        f"the {marker} tier collects {len(node_ids)} tests, over the "
        f"{test_budget} ceiling in TIER_CEILINGS")
    modules = _modules(node_ids)
    assert len(modules) <= module_budget, (
        f"the {marker} tier collects {len(modules)} modules, over the "
        f"{module_budget} ceiling in TIER_CEILINGS")


@pytest.mark.parametrize("layer", LAYER_MARKERS)
def test_the_collected_layer_is_inside_its_declared_ceiling(layer: str) -> None:
    node_ids = collected(layer)
    ceiling = TIER_CEILINGS[layer]
    assert len(node_ids) <= ceiling["tests"], (
        f"the {layer} layer collects {len(node_ids)} tests, over the "
        f"{ceiling['tests']} ceiling in TIER_CEILINGS")
    modules = _modules(node_ids)
    assert len(modules) <= ceiling["modules"], (
        f"the {layer} layer collects {len(modules)} modules, over the "
        f"{ceiling['modules']} ceiling in TIER_CEILINGS")


def test_every_ceiling_names_a_tier_or_a_layer() -> None:
    assert set(TIER_CEILINGS) == set(TIER_MARKERS) | set(LAYER_MARKERS)


def test_the_smoke_tier_is_a_subset_of_the_fast_tier() -> None:
    """The tier table's own definition: fast is "smoke + ...", so a smoke test
    the fast tier does not run would make the final-sha lane weaker than the
    per-task one."""
    extra = sorted(set(collected("smoke")) - set(collected("fast")))
    assert not extra, (
        f"{len(extra)} smoke tests are outside the fast tier, e.g. {extra[:5]}")


def test_the_smoke_tier_leaves_out_the_process_boundary_modules() -> None:
    """What makes smoke cheaper than fast: no module that spawns a real
    engine or `ralphctl` process is in it (a real engine, real sleep or
    subprocess spawn attributes ~75 % of the serial wall clock)."""
    smoke_modules = _modules(collected("smoke"))
    assert smoke_modules, "the smoke tier collects no modules"
    offenders = []
    for module in sorted(smoke_modules):
        source = (REPO_ROOT / module).read_text(errors="replace")
        if re.search(r"\bLiveRun\b|\bengine_factory\b|\blive\(|\bRALPHCTL\b", source):
            offenders.append(module)
    assert not offenders, (
        f"smoke-tier modules spawn real engine/CLI processes: {offenders}")
