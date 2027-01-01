"""Frame classification and the stop and hold rows, on injected evidence (P.3, P.13).

Real frames go through `receive` on a real catalogue. What proves a stop or hold cause is injected:
the judges return whatever a test put in `Evidence`, and count that they were asked. Two runs exist,
so that what happens to one can be told from what happens to the other. An ordinary `events` frame
commits its events, which is how an applied frame is told from a disposed one.
"""

from __future__ import annotations

import sqlite3

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import classification, stop_holds
from ralphd.dist.controller.classification import CLASSES, Classified, Judges
from ralphd.dist.controller.ledger import Decision, Ledger, Write
from ralphd.dist.controller.stop_holds import HoldCause, StopCause
from ralphd.dist.protocol import codec, frames, seam
from ralphd.dist.store import catalogue as store
from ralphd.dist.store import consistency

pytestmark = pytest.mark.component

LINK, ATTEMPT = 7, 2
STALE = 6
PAYLOAD = b"{}"
SHA = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"


class Evidence:
    """The injected evidence, and how often each judge was asked."""

    def __init__(self) -> None:
        self.stops: list[StopCause] = []
        self.holds: list[HoldCause] = []
        self.is_duplicate = False
        self.asked: list[str] = []

    def clear(self) -> None:
        self.stops, self.holds, self.is_duplicate = [], [], False
        self.asked.clear()

    def judges(self) -> Judges:
        def stop_evidence(view, frame):
            self.asked.append("stop")
            return tuple(self.stops)

        def contradictions(view, frame):
            self.asked.append("hold")
            return tuple(self.holds)

        def duplicate(view, frame):
            self.asked.append("duplicate")
            return self.is_duplicate

        return Judges(stop_evidence, contradictions, duplicate)


def apply_events(view, frame):
    """The ordinary application this module injects: commit the frame's events."""
    writes = [
        Write(
            "INSERT INTO events (run_id, epoch, seq, content) VALUES (?, ?, ?, ?)",
            (frame["run"], frame["epoch"], event["seq"], codec.canonical_dumps(event["content"]).decode()),
        )
        for event in frame["events"]
    ]
    writes.append(
        Write(
            "INSERT INTO event_cursors (run_id, epoch, cursor) VALUES (?, ?, ?)"
            " ON CONFLICT (run_id, epoch) DO UPDATE SET cursor = excluded.cursor",
            (frame["run"], frame["epoch"], frame["events"][-1]["seq"]),
        )
    )
    return Decision(writes, ["applied"])


class Controller:
    def __init__(self, path) -> None:
        self.path = path
        self.conn = store.open_connection(path)
        self.ledger = Ledger(self.conn, die=pytest.fail)
        self.evidence = Evidence()
        self.recorded: list[Classified] = []

    def send(self, message) -> Classified:
        classified, effects = classification.receive(
            self.ledger,
            message,
            is_current=lambda view, link, attempt: (link, attempt) == (LINK, ATTEMPT),
            judges=self.evidence.judges(),
            ordinary=apply_events,
            record=self.recorded.append,
        )
        assert self.recorded[-1] is classified
        assert effects == (("applied",) if classified.kind == "ordinary" else ())
        return classified

    def events(self, run="run-1", link=LINK, attempt=ATTEMPT) -> str:
        """The next events frame of `run`: its seq follows the last one the run committed."""
        seq = len(self.committed(run)) + 1
        return frames.encode_frame(
            "events",
            link=link,
            attempt=attempt,
            number=seq,
            run=run,
            epoch=1,
            assignment=run.replace("run", "a"),
            events=[{"seq": seq, "content": {"n": seq}}],
        ).decode()

    def rows(self, sql):
        return self.ledger.read(lambda view: view.rows(sql))

    @property
    def stop(self):
        return self.rows("SELECT cause, evidence, generation FROM stop")

    @property
    def holds(self):
        return self.rows("SELECT run_id, cause, evidence FROM holds ORDER BY run_id, cause")

    def committed(self, run="run-1"):
        return [seq for (seq,) in self.rows(f"SELECT seq FROM events WHERE run_id = '{run}' ORDER BY seq")]

    def close(self):
        self.conn.close()


@pytest.fixture
def controller(tmp_path):
    path = tmp_path / "catalogue.db"
    path.touch()
    store.create_catalogue(path, "cat-0001").close()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("INSERT INTO nodes (name, installation, registered_generation) VALUES ('node-a', 'inst-a', 1)")
    for n in (1, 2):
        conn.execute("INSERT INTO jobs VALUES (?, ?, ?, 'node-a', ?, 1)", (f"job-{n}", PAYLOAD, SHA, f"run-{n}"))
        conn.execute("INSERT INTO runs (run_id, owner_job, node, installation, created_generation) VALUES (?, ?, 'node-a', 'inst-a', 1)", (f"run-{n}", f"job-{n}"))
        conn.execute(
            "INSERT INTO assignments VALUES (?, ?, ?, 1, 'node-a', 'inst-a', 'cat-0001', 1, ?, ?, 'accepted')",
            (f"a-{n}", f"run-{n}", f"job-{n}", PAYLOAD, SHA),
        )
    conn.execute("UPDATE catalogue_meta SET generation = 1")
    conn.close()
    one = Controller(path)
    yield one
    one.close()


def stop_cause(cause="gen_ahead", evidence=None) -> StopCause:
    return StopCause(cause, evidence if evidence is not None else {"seen": cause})


def hold_cause(cause="history_conflict", run="run-1", evidence=None) -> HoldCause:
    return HoldCause(run, cause, evidence if evidence is not None else {"seen": cause}, "inst-a")


def stopped(controller) -> None:
    controller.evidence.stops = [stop_cause()]
    assert controller.send(controller.events()).kind == "stop_evidence"
    controller.evidence.clear()


def held(controller, run="run-1") -> None:
    controller.evidence.holds = [hold_cause(run=run)]
    assert controller.send(controller.events(run)).kind == "contradiction"
    controller.evidence.clear()


# --- the order (P.3) -----------------------------------------------------------------------------------


def codec_broken(frame: str) -> str:
    """A frame the codec refuses, its envelope untouched."""
    broken = frame.replace('"epoch":1', '"epoch":1.0')
    assert broken != frame
    return broken


def both_framing_and_stale(c):
    return codec_broken(c.events(link=STALE)).encode()  # not a text frame, and of a superseded link


def both_stale_and_stop(c):
    stopped(c)
    return codec_broken(c.events(link=STALE))


def both_stop_and_codec(c):
    stopped(c)
    return codec_broken(c.events())


def both_codec_and_stop_evidence(c):
    c.evidence.stops = [stop_cause()]
    return codec_broken(c.events())


def both_stop_evidence_and_contradiction(c):
    c.evidence.stops = [stop_cause()]
    c.evidence.holds = [hold_cause()]
    return c.events()


def both_contradiction_and_duplicate(c):
    c.evidence.holds = [hold_cause()]
    c.evidence.is_duplicate = True
    return c.events()


def both_duplicate_and_held(c):
    held(c)
    c.evidence.is_duplicate = True
    return c.events()


def both_held_and_ordinary(c):
    held(c)
    return c.events()


def neither(c):
    return c.events()


ORDER = [
    ("framing", both_framing_and_stale),
    ("stale", both_stale_and_stop),
    ("stop", both_stop_and_codec),
    ("codec", both_codec_and_stop_evidence),
    ("stop_evidence", both_stop_evidence_and_contradiction),
    ("contradiction", both_contradiction_and_duplicate),
    ("duplicate", both_duplicate_and_held),
    ("held", both_held_and_ordinary),
    ("ordinary", neither),
]


def test_the_order_cases_cover_every_class_in_order():
    assert tuple(kind for kind, _ in ORDER) == CLASSES


@pytest.mark.parametrize(("kind", "stimulus"), ORDER, ids=[kind for kind, _ in ORDER])
def test_the_first_matching_class_decides_and_is_recorded(controller, kind, stimulus):
    message = stimulus(controller)
    before = controller.committed()
    classified = controller.send(message)
    assert classified.kind == kind == controller.recorded[-1].kind
    assert classified.ends_link == (kind in ("framing", "codec"))
    disposition = {"framing": None, "stale": None, "codec": None, "duplicate": "applied", "ordinary": "applied"}
    assert classified.disposition == disposition.get(kind, "refused")
    assert (controller.committed() != before) == (kind == "ordinary")


def test_the_stop_commits_alone_over_a_hold_delivered_with_it(controller):
    controller.send(both_stop_evidence_and_contradiction(controller))
    assert controller.holds == []
    assert "hold" not in controller.evidence.asked


@pytest.mark.parametrize(
    "message",
    ["", "[]", '{"attempt":2}', '{"link":7}', '{"link":"7","attempt":2}', '{"link":7,"link":7,"attempt":2}', '{"link":7,"attempt":2'],
)
def test_a_frame_with_no_decodable_link_id_and_attempt_is_a_framing_failure(controller, message):
    assert controller.send(message).kind == "framing"
    assert controller.evidence.asked == []


@pytest.mark.parametrize(
    "rest",
    [
        ',"type":"heartbeat","type":"heartbeat"',
        ',"type":"events","epoch":-1',
        ',"type":"log","x":NaN',
        ',"x":' + "[" * 100_000 + "1.5" + "]" * 100_000,
        r',"type":"events","run":"\q"',
        ',"type":"events","run":"a\nb"',
        r',"ty\qpe":"events"',
        ',"type":"events",',
        ',"type":"events"} x{',
    ],
)
def test_what_the_codec_refuses_beside_the_envelope_waits_for_its_class(controller, rest):
    assert controller.send(f'{{"link":{STALE},"attempt":2{rest}}}').kind == "stale"
    assert controller.send(f'{{"link":7,"attempt":2{rest}}}').kind == "codec"
    stopped(controller)
    assert controller.send(f'{{"link":7,"attempt":2{rest}}}').kind == "stop"
    assert controller.evidence.asked == []


def test_what_the_codec_refuses_waits_for_the_codec_class(controller):
    """A repeated key decodes only without the codec: the frame ends the link, nothing judged."""
    message = controller.events().replace('"run":"run-1"', '"run":"run-1","run":"run-1"')
    assert controller.send(message).kind == "codec"
    assert controller.evidence.asked == [] and controller.committed("run-1") == []


def test_a_type_only_the_controller_sends_is_a_codec_failure(controller):
    message = frames.encode_frame("event_ack", link=LINK, attempt=ATTEMPT, run="run-1", epoch=1, position=0, generation=1)
    assert controller.send(message.decode()).kind == "codec"


def test_a_stale_frame_is_judged_by_nothing(controller):
    controller.evidence.stops = [stop_cause()]
    assert controller.send(controller.events(link=STALE)).kind == "stale"
    assert controller.evidence.asked == [] and controller.stop == []


def test_a_frames_run_is_also_its_assignments(controller):
    held(controller, "run-2")
    frame = controller.events("run-1").replace('"assignment":"a-1"', '"assignment":"a-2"')
    assert controller.send(frame).kind == "held"


# --- the stop (P.13) -----------------------------------------------------------------------------------


def test_the_stop_is_one_row_of_every_cause_found(controller):
    controller.evidence.stops = [
        stop_cause("unknown_binding", {"id": "c-1"}),
        stop_cause("gen_ahead", {"generation": 99}),
        stop_cause("gen_ahead", {"generation": 100}),
    ]
    controller.send(controller.events())
    [(causes, evidence, generation)] = controller.stop
    assert causes == "gen_ahead,unknown_binding"
    assert codec.decode(evidence) == {"gen_ahead": {"generation": 99}, "unknown_binding": {"id": "c-1"}}

    controller.evidence.stops = [stop_cause("catalogue_mismatch"), stop_cause("gen_ahead", {"generation": 500})]
    assert controller.send(controller.events()).kind == "stop"
    [(causes, evidence, again)] = controller.stop
    assert causes == "gen_ahead,unknown_binding,catalogue_mismatch"
    assert codec.decode(evidence)["gen_ahead"] == {"generation": 99}
    assert again == generation


def test_under_the_stop_only_evidence_is_recorded(controller, agreeing_stores):
    stopped(controller)
    controller.evidence.holds = [hold_cause(run="run-2"), hold_cause("unknown_run", run="run-nowhere")]
    assert controller.send(controller.events()).kind == "stop"
    assert controller.send(controller.events("run-2")).kind == "stop"
    assert [(run, cause) for run, cause, _ in controller.holds] == [
        ("run-2", "history_conflict"),
        ("run-nowhere", "unknown_run"),
    ]
    assert controller.committed("run-1") == [] and controller.committed("run-2") == []
    controller.close()
    assert consistency.classify_with_consistency(controller.path).ok
    # the unknown run is evidence only through its hold
    agreeing_stores.damaged(controller.path)
    conn = sqlite3.connect(controller.path, isolation_level=None)
    conn.execute("DELETE FROM holds WHERE run_id = 'run-nowhere'")
    conn.close()
    assert "stopped_catalogue_frozen" in consistency.classify_with_consistency(controller.path).detail


def test_evidence_the_ledger_is_already_holding_commits_nothing(controller):
    controller.evidence.stops = [stop_cause()]
    controller.send(controller.events())
    generation = controller.ledger.read(lambda view: view.generation)
    assert controller.send(controller.events()).kind == "stop"
    assert controller.ledger.read(lambda view: view.generation) == generation


# --- holds (P.13) --------------------------------------------------------------------------------------


def test_a_hold_is_one_row_per_run_and_cause_and_leaves_other_runs_alone(controller):
    controller.evidence.holds = [hold_cause(evidence={"first": 1}), hold_cause(evidence={"second": 2})]
    controller.send(controller.events())
    controller.evidence.holds = [hold_cause(evidence={"third": 3}), hold_cause("command_conflict")]
    assert controller.send(controller.events()).kind == "contradiction"
    assert [(run, cause) for run, cause, _ in controller.holds] == [
        ("run-1", "command_conflict"),
        ("run-1", "history_conflict"),
    ]
    assert codec.decode(controller.holds[1][2]) == {"first": 1}
    controller.evidence.clear()
    assert controller.send(controller.events("run-2")).kind == "ordinary"
    assert controller.committed("run-2") != []
    controller.close()
    assert consistency.classify_with_consistency(controller.path).ok


def test_a_held_runs_frame_is_judged_then_disposed(controller):
    held(controller)
    assert controller.send(controller.events()).kind == "held"
    assert controller.evidence.asked == ["stop", "hold", "duplicate"]
    assert controller.committed() == []
    controller.evidence.stops = [stop_cause()]
    assert controller.send(controller.events()).kind == "stop_evidence"
    assert len(controller.stop) == 1


def test_a_cause_outside_the_registries_is_no_evidence():
    with pytest.raises(ValueError):
        StopCause("history_conflict", {})
    with pytest.raises(ValueError):
        HoldCause("run-1", "gen_ahead", {})


# --- each guard decides ----------------------------------------------------------------------------------


def lift_the_stop(c):
    """A later frame of clean evidence under the stop."""
    stopped(c)
    c.send(c.events())
    return stop_holds_kept(c)


def stop_holds_kept(c):
    return c.ledger.read(stop_holds.stop_causes) == ("gen_ahead",)


def apply_under_the_stop(c):
    stopped(c)
    c.send(c.events())
    return c.committed() == []


def lift_a_hold(c):
    held(c)
    c.send(c.events())
    c.send(c.events())
    return c.ledger.read(lambda view: stop_holds.held_causes(view, "run-1")) == ("history_conflict",) and c.committed() == []


def apply_under_a_hold(c):
    held(c)
    c.send(c.events())
    return c.committed() == []


def judge_under_a_hold(c):
    held(c)
    c.evidence.holds = [hold_cause("command_conflict")]
    c.send(c.events())
    return ("run-1", "command_conflict") in [(run, cause) for run, cause, _ in c.holds]


GUARDED = {
    "stop_terminal": lift_the_stop,
    "stop_admission": apply_under_the_stop,
    "holds_never_lift": lift_a_hold,
    "hold_admission": apply_under_a_hold,
    "held_evidence_still_judged": judge_under_a_hold,
}


@pytest.mark.parametrize("guard", GUARDED)
def test_the_scenario_holds_with_the_guard(controller, guard):
    seam.reset_hits()
    assert GUARDED[guard](controller)
    assert seam.hits()[guard] > 0


@pytest.mark.parametrize("guard", GUARDED)
def test_the_scenario_fails_without_the_guard(controller, guard):
    seam.reset_hits()
    with seam.disabled(guard):
        assert not GUARDED[guard](controller)
    assert seam.bypassed()[guard] > 0
