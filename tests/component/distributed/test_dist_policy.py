"""The policy table and the order of judgement (PRD B.1, B.2), over the real admin interface.

`B1` is B.1's table written apart from `ralphd.dist.controller.policy`. Each order case meets two
neighbouring refusals of B.2 at once and asserts that the earlier one answers.
"""

from __future__ import annotations

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist import admin
from ralphd.dist.controller import api, audit, policy
from ralphd.dist.controller.controller import NodeLink
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec
from ralphd.dist.protocol import line as wire
from tests.component.distributed.test_dist_admin import Served, refused, short  # noqa: F401 - fixtures

pytestmark = pytest.mark.component

B1 = {
    None: "healthz meta",
    "viewer": "runs jobs assignments events commands history logs nodes catalogue whoami",
    "operator": "submit resume abort steer budget answer rule amend note release",
    "admin": "token_create token_list token_revoke enrolment_token register node_revoke audit backup delete",
}
RANK = (None, "viewer", "operator", "admin")


@pytest.fixture
def served(short):
    return Served(short)


# ---- the table and the one decision ------------------------------------------------------------------


def test_the_table_is_b1_s_and_reserves_delete():
    assert dict(policy.ACTIONS) == {action: role for role, listed in B1.items() for action in listed.split()}
    assert policy.RESERVED == {"delete"}


@pytest.mark.parametrize("role", RANK[1:])
def test_a_role_has_its_own_actions_and_the_lower_roles(role):
    who = audit.Principal("t-1", "t", role)
    for action, needed in policy.ACTIONS.items():
        expected = action != "delete" and RANK.index(role) >= RANK.index(needed)
        assert policy.allowed(who, action) is expected, action
        assert policy.allowed(who, action, "run-1") is expected, action
    assert not policy.allowed(who, "no-such-action")


def differences(verbs, kinds, routes=None) -> list[str]:
    """What the live tables offer and the policy table does not, and the other way round."""
    routes = api.dispatched() if routes is None else routes
    live = {policy.VERB_ACTIONS.get(verb, verb) for verb in verbs if verb != "command"} | set(kinds)
    live |= set(routes.values())
    offered = set(policy.ACTIONS) - policy.RESERVED - policy.UNOFFERED
    return sorted(live ^ offered, key=str) + policy.unlisted(verbs, kinds, routes)


def test_the_live_tables_and_the_policy_table_agree_in_both_directions(served):
    verbs = served.admin._verbs
    assert set(verbs) == set(wire.VERB_ARGS) == set(policy.VERB_ACTIONS) | {"command"}
    assert policy.KINDS == ("note", "release")
    assert differences(verbs, policy.KINDS) == []
    assert policy.UNOFFERED < set(policy.ACTIONS)


@pytest.mark.parametrize(("verbs", "kinds", "found"), [
    (("purge",), (), "purge"),
    ((), ("shout",), "shout"),
    ((), ("abort",), "abort"),
    ((), ("delete",), "delete"),
], ids=["a-verb", "a-kind", "abort-as-a-kind", "the-reserved-action"])
def test_a_planted_entry_without_an_action_is_reported(served, verbs, kinds, found):
    assert found in differences((*served.admin._verbs, *verbs), (*policy.KINDS, *kinds))
    assert found in policy.unlisted(verbs, kinds)


@pytest.mark.parametrize("action", [None, "purge", "delete"], ids=["none", "unknown", "reserved"])
def test_a_planted_route_without_an_action_is_reported(served, action):
    routes = {**api.dispatched(), "GET /planted": action}
    assert "GET /planted" in differences(served.admin._verbs, policy.KINDS, routes)


def test_an_action_no_live_table_offers_is_reported(served):
    assert differences(served.admin._verbs, policy.KINDS, {}) == [
        "audit", "enrolment_token", "healthz", "meta", "node_revoke", "token_create", "token_list", "token_revoke",
        "whoami",
    ]
    verbs = [verb for verb in served.admin._verbs if verb != "backup"]
    assert differences(verbs, policy.KINDS) == ["backup"]
    offered = {route: action for route, action in api.dispatched().items() if action != "release"}
    assert differences(served.admin._verbs, ("note",), offered) == ["release"]


# ---- the command kinds -------------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "reason"), [
    ("abort", "bad_request"), ("", "bad_request"),
    ("steer", "unknown_command_kind"), ("budget", "unknown_command_kind"), ("answer", "unknown_command_kind"),
    ("rule", "unknown_command_kind"), ("amend", "unknown_command_kind"), ("shout", "unknown_command_kind"),
])
def test_a_kind_outside_the_list_is_refused_and_binds_nothing(served, kind, reason):
    served.register()
    served.assign()
    served.controller.links["node-a"] = NodeLink(1, True, attempt=1)
    bound = served.rows("SELECT COUNT(*) FROM request_bindings")

    assert served.ask("command", id="c-1", run="run-1", kind=kind, arguments={}) == refused(reason, 400)

    assert served.rows("SELECT COUNT(*) FROM command_bindings") == [(0,)]
    assert served.rows("SELECT COUNT(*) FROM request_bindings") == bound
    assert served.audited()[-1] == (None, "refused", reason)


# ---- the order of judgement --------------------------------------------------------------------------


def stop(served) -> None:
    served.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO stop (id, cause, evidence, generation) VALUES (1, 'unknown_binding', '{}', ?)",
        (view.next_generation,),
    )]))


def world(served, *state: str) -> None:
    """node-a, run-1 assigned on it, run-q queued, run-h known only from a hold, the id ``used`` bound
    to a submit; then each of `state`."""
    served.register()
    served.assign()
    assert served.ask("submit", id="used", run="run-q", payload={})["ok"]
    served.hold("run-h")
    if "held" in state:
        served.hold("run-1")
        served.hold("run-q")
    if "stopped" in state:
        stop(served)


def ask(served, line: dict, *, token: str | None = None) -> dict:
    """The reply to `line`, a flat request whose missing ``id`` of a write is made up and whose
    ``id: None`` is left out."""
    args = dict(line)
    verb = args.pop("verb")
    ident = args.pop("id", "fresh" if verb in wire.WRITE_VERBS else None)
    return served.raw(wire.encode_line(verb, args, token=token, request_id=ident))


SUBMIT = {"verb": "submit", "run": "run-1", "payload": {}}
RESUME = {"verb": "resume", "run": "run-1"}
ABORT = {"verb": "abort", "run": "run-1"}
NOTE = {"verb": "command", "run": "run-1", "kind": "note", "arguments": {}}
REGISTER = {"verb": "register", "node": "node-a", "identity": "inst-a"}
RUNS = {"verb": "runs"}
UNKNOWN = {"run": "run-9"}

# (class of B.2's table, the two neighbouring steps): (state, line, the earlier step's reason and status)
ORDER = {
    # run writes
    "run-1-2": ((), {**NOTE, "kind": "shout", "token": "t"}, "bad_credential_shape", 400),
    "run-2-3-shape": ((), {**NOTE, "kind": "shout", "run": "../x"}, "unknown_command_kind", 400),
    "run-2-3-no-id": ((), {**NOTE, "kind": "shout", "id": None}, "unknown_command_kind", 400),
    "run-3-5-command": ((), {**NOTE, "id": "used", "arguments": [1]}, "bad_request", 400),
    "run-3-5-resume": ((), {**RESUME, "id": "used", "run": "../x"}, "bad_run", 400),
    "run-3-5-submit": ((), {**SUBMIT, "id": "used", "payload": 1}, "bad_request", 400),
    "run-3-5-abort": ((), {**ABORT, "id": "used", "run": "../x"}, "bad_run", 400),
    "run-5-6-resume": ((), {**RESUME, **UNKNOWN, "id": "used"}, "command_id_reused", 409),
    "run-5-6-abort": ((), {**ABORT, **UNKNOWN, "id": "used"}, "command_id_reused", 409),
    "run-5-6-command": ((), {**NOTE, **UNKNOWN, "id": "used"}, "command_id_reused", 409),
    "run-5-7-submit": (("stopped",), {**SUBMIT, "id": "used", "run": "run-2"}, "command_id_reused", 409),
    "run-6-7-resume": (("stopped",), {**RESUME, **UNKNOWN}, "run_not_found", 404),
    "run-6-7-abort": (("stopped",), {**ABORT, **UNKNOWN}, "run_not_found", 404),
    "run-6-7-command": (("stopped",), {**NOTE, **UNKNOWN}, "run_not_found", 404),
    "run-7-stop-hold-submit": (("held", "stopped"), SUBMIT, "stopped", 503),
    "run-7-stop-hold-resume": (("held", "stopped"), RESUME, "stopped", 503),
    "run-7-stop-hold-abort": (("held", "stopped"), ABORT, "stopped", 503),
    "run-7-stop-hold-command": (("held", "stopped"), NOTE, "stopped", 503),
    "run-7-8-held-owned": (("held",), SUBMIT, "held", 409),
    "run-7-8-held-unsettled": (("held",), RESUME, "held", 409),
    "run-7-8-held-unaccepted": (("held",), {**ABORT, "run": "run-q"}, "held", 409),
    "run-7-8-held-unassigned": (("held",), {**NOTE, "run": "run-q"}, "held", 409),
    "run-7-8-stopped-owned": (("stopped",), SUBMIT, "stopped", 503),
    "run-7-8-stopped-unsettled": (("stopped",), RESUME, "stopped", 503),
    "run-7-8-stopped-unaccepted": (("stopped",), {**ABORT, "run": "run-q"}, "stopped", 503),
    "run-7-8-stopped-unassigned": (("stopped",), {**NOTE, "run": "run-q"}, "stopped", 503),
    # admin writes
    "admin-1-3": ((), {**REGISTER, "node": "", "token": "t"}, "bad_credential_shape", 400),
    "admin-3-5-register": ((), {**REGISTER, "id": "used", "node": ""}, "bad_request", 400),
    "admin-3-5-backup": ((), {"verb": "backup", "id": "used", "path": 1}, "bad_request", 400),
    "admin-5-7": (("stopped",), {**REGISTER, "id": "used", "node": "node-b"}, "command_id_reused", 409),
    "admin-5-8-register": ((), {**REGISTER, "id": "used"}, "command_id_reused", 409),
    "admin-5-8-backup": ((), {"verb": "backup", "id": "used", "path": "relative"}, "command_id_reused", 409),
    "admin-7-8": (("stopped",), REGISTER, "stopped", 503),
    # reads
    "read-1-2": ((), {"verb": "no-such-verb", "token": "t"}, "bad_credential_shape", 400),
    "read-1-3": ((), {**RUNS, "limit": "many", "token": "t"}, "bad_credential_shape", 400),
    "read-2-3": ((), {"verb": "no-such-verb", "limit": "many"}, "unknown_verb", 400),
    "read-3-8-limit": ((), {**RUNS, "run": "run-1", "limit": 0}, "bad_request", 400),
    "read-3-8-cursor": ((), {"verb": "jobs", "run": 1, "cursor": "x"}, "bad_request", 400),
    "read-3-8-run-required": ((), {"verb": "events", "node": "node-a"}, "bad_request", 400),
}

# the later refusal of each `read-3-8` pair, met alone
LISTING = {
    "bad_limit": {**RUNS, "limit": 0},
    "bad_cursor": {"verb": "jobs", "cursor": "x"},
    "run_required": {"verb": "events"},
}


@pytest.mark.parametrize("pair", ORDER)
def test_the_earlier_refusal_wins(served, pair):
    state, line, reason, status = ORDER[pair]
    world(served, *state)
    line = dict(line)
    token = line.pop("token", None)
    assert ask(served, line, token=token) == refused(reason, status)


@pytest.mark.parametrize("reason", LISTING)
def test_a_listing_s_own_rule_refuses_a_well_shaped_line(served, reason):
    assert ask(served, dict(LISTING[reason])) == refused(reason, 400)


@pytest.mark.parametrize("line", [REGISTER, SUBMIT, RUNS], ids=["admin-1-2", "run-1-2", "read-1-2"])
def test_the_credential_is_judged_before_the_policy(served, monkeypatch, line):
    monkeypatch.setitem(policy.VERB_ACTIONS, line["verb"], "delete")
    assert ask(served, dict(line), token="t") == refused("bad_credential_shape", 400)


@pytest.mark.parametrize(("line", "reason"), [
    (REGISTER | {"node": ""}, "not_allowed"),
    (SUBMIT | {"run": "../x"}, "not_allowed"),
    (RUNS | {"limit": "many"}, "not_allowed"),
], ids=["admin-2-3", "run-2-3", "read-2-3"])
def test_the_policy_is_judged_before_the_shape(served, monkeypatch, line, reason):
    """`local` has every role, so each verb is planted on the reserved action, which nobody has."""
    monkeypatch.setitem(policy.VERB_ACTIONS, line["verb"], "delete")
    generation = served.generation()
    assert ask(served, dict(line)) == refused(reason, 403)
    # a write's row of its own, under its verb, or a read's counted one, under its action
    action = line["verb"] if line["verb"] in wire.WRITE_VERBS else "delete"
    assert served.audited() == [(action, "refused", reason)]
    assert served.generation() == generation + 1


@pytest.mark.parametrize("line", [
    {**RESUME, "run": "run-1"}, {"verb": "nodes"}, RUNS, {"verb": "catalogue"},
    {"verb": "events", "run": "run-9"},
], ids=["a-replayed-write", "nodes", "runs", "catalogue", "events"])
def test_reads_and_replays_answer_under_the_stop_and_a_hold(served, line):
    world(served)
    if line["verb"] == "resume":
        line = {**SUBMIT, "id": "used", "run": "run-q"}
    served.hold("run-q")
    stop(served)
    assert ask(served, dict(line))["ok"] is True


# ---- a run that exists --------------------------------------------------------------------------------

ONE_RUN = {"resume": RESUME, "abort": ABORT, "note": NOTE, "release": {**NOTE, "kind": "release"}}


@pytest.mark.parametrize("action", ONE_RUN)
def test_an_action_on_a_run_nothing_names_is_run_not_found(served, action):
    served.register()
    served.controller.links["node-a"] = NodeLink(1, True, attempt=1)
    assert ask(served, {**ONE_RUN[action], **UNKNOWN}) == refused("run_not_found", 404)
    assert served.audited()[-1] == (action, "refused", "run_not_found")
    assert served.rows("SELECT COUNT(*) FROM command_bindings") == [(0,)]


@pytest.mark.parametrize("verb", ["jobs", "assignments", "events"])
def test_a_listing_filtered_by_a_run_nothing_names_is_an_empty_page(served, verb):
    assert ask(served, {"verb": verb, **UNKNOWN}) == {"ok": True, "items": [], "cursor": None}


@pytest.mark.parametrize(("action", "reason"), [
    ("resume", "not_settled"), ("abort", "abort_not_accepted"), ("note", "not_assigned"),
    ("release", "not_assigned"),
])
def test_a_run_known_only_from_jobs_exists_and_keeps_a1_s_refusal(served, action, reason):
    assert ask(served, {"verb": "submit", "id": "s", "run": "run-q", "payload": {}})["ok"]
    assert served.rows("SELECT COUNT(*) FROM runs") == [(0,)]
    assert ask(served, {**ONE_RUN[action], "run": "run-q"}) == refused(reason, admin.STATUS[reason])


@pytest.mark.parametrize("action", ONE_RUN)
def test_a_run_known_only_from_a_hold_exists(served, action):
    served.hold("run-h")
    assert served.rows("SELECT COUNT(*) FROM jobs") == [(0,)]
    assert ask(served, {**ONE_RUN[action], "run": "run-h"}) == refused("held", 409)


def test_the_common_request_is_what_the_transition_commits(served):
    """The binding and the row name the action, target and arguments' digest of the one request."""
    served.register()
    served.assign()
    served.controller.links["node-a"] = NodeLink(1, True, attempt=1)
    served.controller.request_timeout = 0
    served.ask("submit", id="s-1", run="run-2", payload={"n": 1}, node="node-a")

    assert served.rows("SELECT principal, action, target, digest FROM request_bindings WHERE request_id = 's-1'") == [
        ("local", "submit", "run-2", audit.digest(codec.canonical_dumps({"node": "node-a", "payload": {"n": 1}})))
    ]
    assert served.rows("SELECT action, target, request_id FROM audit_log WHERE request_id = 's-1'") == [
        ("submit", "run-2", "s-1")
    ]
