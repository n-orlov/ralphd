"""The oracles J1-J4 and J6-J8 (PRD F): each returns the violations it finds, none for a clean run.
J5, the causes each delivery calls for, is ``ralphd.testing.distfake.causes``.

They read the durable records (`ralphd.testing.distfake.observer.Durable`) and the observation tap
(`ralphd.testing.distfake.tap.Tap.records`), never a worker's buffer or anything in memory. A tap
record marked ``injected`` is a test's own frame and no evidence of what the product sent or
answered.

* `j1_one_launch`: one launch per assignment and one engine per run on its lock; no start request
  without authority received since the worker started; no new authority under a hold or the stop.
  An engine spawned for an injected copy of an assignment is counted apart.
* `j2_one_stream` (`Streams`, look by look): the committed history is a prefix of the engine's durable
  events, each position within a mark that verified it as it was committed, and all of them at a
  verdict, over a source that ends at its mark: nothing settles over an uncertain tail.
* `j3_commands_once`: one binding, one answer and one effect per command id, admitted and applied only
  where it may be, and each answer the one P.12 gives for what the records show. An application is its
  binding's only in the binding's run, at its epoch, by its assignment's engine, under a run root of
  that assignment's installation; only that engine's start and end speak for the assignment.

Look after every transition: what was wrong for a moment may read as right later.
* `j4_epochs` (`Epochs`, look by look): epochs in order, each after a resumable verdict, and what
  was once issued or bound never changes.
* `j6_verdicts` (`Verdicts`, look by look): each verdict is what the engine truly did, none stands
  while its engine lives, and a committed one never changes.
* `j7_stop_and_holds` (`Standing`, look by look): neither is lifted, a held or stopped run gains
  nothing, and a worker with no authority since its last start asks for no start of it.
* `j8_abort_gate`: no launch authority for an assignment is sent once an abort is bound to it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ralphd.dist.protocol import codec, engine_records
from ralphd.testing.distfake.observer import Catalogue, Durable

Records = Sequence[Mapping[str, Any]]

AUTHORITY = ("assignment", "resend")  # the frames that give launch authority
RESUMABLE = ("failed", "aborted")
ABORT = "abort"
# P.12: what an abort may be answered with, and what a note or another command may
ABORT_ANSWERS = ("cancelled", "stopped", "already_exited", "superseded", "indeterminate")
COMMAND_ANSWERS = ("ok", "refused", "engine_gone", "indeterminate", "superseded")
# the answers that say the command was never applied
NEGATIVE = ("superseded", "engine_gone", "already_exited", "refused")
# those of an abort that say its own id ended the assignment
ENDED_IT = ("cancelled", "stopped")
# the effects of an id that acted, or may have: an assignment has one such id
ACTING = ("begin", "cancelled", "signalled", "uncertain")
UNCERTAIN = ("begin", "uncertain")  # a `begin` alone is read as uncertain
ENDED = ("exited", "cancelled", "refused")  # the launcher states that settle an assignment


def _own(tap: Records) -> Iterable[Mapping[str, Any]]:
    return (one for one in tap if not one.get("injected"))


# ---- J1 one launch ----------------------------------------------------------------------------------


def j1_one_launch(durable: Durable, tap: Records) -> list[str]:
    found: list[str] = []
    spawns = [one for one in tap if one["event"] == "spawn"]
    spawned = Counter(one["assignment"] for one in spawns if not one.get("injected"))
    copies = Counter(one["assignment"] for one in spawns if one.get("injected"))
    started = Counter(
        one["assignment"] for records in durable.engines.values() for one in records if one["record"] == "start"
    )
    for assignment in sorted(spawned.keys() | started.keys()):
        if max(spawned[assignment], started[assignment] - copies[assignment]) > 1:
            found.append(f"J1: assignment {assignment} was spawned twice")
    for (_, run), records in sorted(durable.engines.items()):
        found += _on_the_lock(run, records)
    copied = {one["run"] for one in spawns if one.get("injected")}
    roots = Counter(run for (_, run), records in durable.engines.items() if any(r["record"] == "lock" for r in records))
    found += [
        f"J1: run {run} has engines under {count} run roots"
        for run, count in sorted(roots.items())
        if count > 1 and run not in copied
    ]
    received: defaultdict[str, set[str]] = defaultdict(set)  # worker -> authority since its last start
    for one in tap:
        event, actor = one["event"], one["actor"]
        if event == "process_start":
            received.pop(actor, None)
        elif event == "delivery" and one["type"] in AUTHORITY:  # an injected one was received too
            received[actor].add(one["frame"]["assignment"])
        elif event == "start_request" and one["assignment"] not in received[actor]:
            found.append(f"J1: {actor} asked to start {one['assignment']} with no authority received since its start")
        elif event == "send" and one["type"] in AUTHORITY and not one.get("injected"):
            run = one["frame"]["run"]
            stop, held = one["admission"]["stop"], one["admission"]["holds"].get(run)
            if stop or held:
                found.append(
                    f"J1: a new {one['type']} of run {run} was sent under {'the stop' if stop else 'a hold'}"
                    f" (record {one['n']})"
                )
    return found


def rejected_no_launch_after_contradiction(tap: Records) -> list[str]:
    """A form of J1's last clause that F.2 row 77 rejects: no engine starts for a run once a
    contradiction about it is committed. Authority already delivered is not recalled, so a correct run
    breaks it; J1 bars only a new authority."""
    return [
        f"J1, rejected form: {one['assignment']} of run {one['run']} was spawned after a contradiction"
        f" (record {one['n']})"
        for one in tap
        if one["event"] == "spawn" and (one["admission"]["stop"] or one["admission"]["holds"].get(one["run"]))
    ]


def _on_the_lock(run: str, records: Sequence[Mapping[str, Any]]) -> list[str]:
    """No two engines of a run on its lock at once, by their lock, exit and kill records."""
    found = []
    holder: str | None = None
    for one in records:
        if one["record"] == "lock":
            if holder is not None:
                found.append(f"J1: run {run}: {one['assignment']} took the lock while {holder} held it")
            holder = one["assignment"]
        elif one["record"] in ("exit", "kill", "source_exists") and one["assignment"] == holder:
            holder = None
    return found


# ---- J2 one stream ------------------------------------------------------------------------------------


def _foreign(durable: Durable, root: str, assignment: str) -> bool:
    """Whether the run root is not one of the installation `assignment` was issued to, a root with no
    durable installation included: what an engine there did is not the assignment's."""
    assigned = durable.catalogue.assignments.get(assignment)
    return assigned is not None and durable.installations.get(root) != assigned["installation"]


def _own_engines(durable: Durable) -> Iterable[Mapping[str, Any]]:
    """Every record of an engine under the run root of its assignment's own installation."""
    for (root, _), records in durable.engines.items():
        for one in records:
            if not _foreign(durable, root, one["assignment"]):
                yield one


def _engine_of(durable: Durable, assignment: str) -> Iterable[Mapping[str, Any]]:
    """The records of the assignment's own engine: under a run root of its installation, in its run, at
    its epoch."""
    assigned = durable.catalogue.assignments.get(assignment)
    if assigned is None:
        return
    for (root, run), records in durable.engines.items():
        if run == assigned["run"] and not _foreign(durable, root, assignment):
            for one in records:
                if (one["assignment"], one["epoch"]) == (assignment, assigned["epoch"]):
                    yield one


def _produced(durable: Durable) -> dict[tuple[str, int], dict[int, str]]:
    """Each (run, epoch)'s events as its engine wrote them, by seq."""
    runs = {assignment: row["run"] for assignment, row in durable.catalogue.assignments.items()}
    found: defaultdict[tuple[str, int], dict[int, str]] = defaultdict(dict)
    for one in _own_engines(durable):
        if one["record"] == "event" and one["assignment"] in runs:
            found[runs[one["assignment"]], one["epoch"]][one["seq"]] = codec.canonical_dumps(one["content"]).decode()
    return found


def _verified(durable: Durable, key: tuple[str, int], engine: Mapping[int, str]) -> tuple[int, str]:
    """How many of the engine's events the mark verifies as it stands, and what a mark that verifies
    none is.

    The mark's length and chain must be those of the engine's first ``count`` events. They are computed
    from what the engine wrote, so a source cut short afterwards says nothing against it.
    """
    source, mark = durable.sources.get(key), durable.marks.get(key)
    if mark is None:
        return 0, ", there is none"
    if source is not None and (mark["device"], mark["inode"]) != (source["device"], source["inode"]):
        return 0, ", it is the mark of another source"
    length, chain = 0, engine_records.EMPTY_CHAIN
    for seq in range(1, mark["count"] + 1):
        if seq not in engine:
            return 0, f", it counts {mark['count']} events and the engine wrote no {seq}"
        line = engine[seq].encode() + b"\n"
        length, chain = length + len(line), engine_records.chain_hash(chain, line)
    wrong = [name for name, value in (("length", length), ("chain", chain)) if mark[name] != value]
    if wrong:
        return 0, f", by its {' and '.join(wrong)} it is not one of the engine's first {mark['count']} events"
    return mark["count"], ""


def _tail(durable: Durable, key: tuple[str, int], assignment: str, unverified: str) -> str | None:
    """Why the end of a settled epoch's source is uncertain, ``None`` when its mark covers it all.
    `unverified` is what `_verified` said of the mark.

    A source shorter than its mark lost what was committed before, and says nothing of a tail.
    """
    if not any(one["record"] == "lock" and one["assignment"] == assignment for one in _own_engines(durable)):
        return None  # no engine ran, so there is no source to end
    source, mark = durable.sources.get(key), durable.marks.get(key)
    if source is None:
        return "has no source"
    if mark is None:
        return "has a source with no mark"
    if unverified:
        return f"has a mark that verifies nothing{unverified}"
    if source["length"] > mark["length"]:
        return f"has an uncertain tail: {source['length']} bytes of source, {mark['length']} of them marked"
    return None


class Streams:
    """J2 over successive looks: a position is judged by the mark of the look it is first committed in,
    and the tail of a source by the look its verdict is first seen in. A mark or a source changed later
    is a later fault, and says nothing against what was committed before it."""

    def __init__(self) -> None:
        self.marked: dict[tuple[str, int], int] = {}  # the committed positions a mark verified
        self.tails: dict[tuple[str, int], str | None] = {}

    def observe(self, durable: Durable) -> list[str]:
        """The violations of one look."""
        found: list[str] = []
        catalogue, produced = durable.catalogue, _produced(durable)
        keys = catalogue.events.keys() | catalogue.cursors.keys() | catalogue.verdicts.keys()
        for key in sorted(keys):
            name = f"J2: run {key[0]} epoch {key[1]}:"
            history = catalogue.events.get(key, ())
            engine = produced.get(key, {})
            count = len(history)
            if [seq for seq, _ in history] != list(range(1, count + 1)):
                found.append(f"{name} the history is not positions 1 to {count}")
            for seq, content in history:
                if engine.get(seq) != content:
                    found.append(f"{name} position {seq} is not what the engine wrote there")
            verified, unverified = _verified(durable, key, engine)
            marked = self.marked[key] = max(self.marked.get(key, 0), min(count, verified))
            if count > marked:
                found.append(f"{name} {count} events are committed past the mark {marked}{unverified}")
            if catalogue.cursors.get(key, 0) != count:
                found.append(f"{name} the cursor is {catalogue.cursors.get(key, 0)}, the history holds {count}")
            verdict = catalogue.verdicts.get(key)
            if verdict is None:
                continue
            if key not in self.tails:
                self.tails[key] = _tail(durable, key, verdict["assignment"], unverified)
            if self.tails[key] is not None:
                found.append(f"{name} a verdict stands and the epoch {self.tails[key]}")
            if not count == verdict["final"] == len(engine):
                found.append(
                    f"{name} a verdict of final {verdict['final']} stands with {count} committed of"
                    f" {len(engine)} the engine wrote"
                )
        return found


def j2_one_stream(durable: Durable) -> list[str]:
    """J2 of a single look, by the marks and sources as they are now."""
    return Streams().observe(durable)


# ---- J3 commands once ---------------------------------------------------------------------------------


def _meaning(answer: str, result: Any) -> str:
    return codec.canonical_dumps({"answer": answer, "result": result}).decode()


def _answers(durable: Durable, tap: Records) -> dict[str, set[str]]:
    """Every answer each command id was given: committed, sent in a `result`, or logged as refused
    admission."""
    found: defaultdict[str, set[str]] = defaultdict(set)
    words: defaultdict[str, set[str]] = defaultdict(set)  # of a refused admission, which has no result
    for command, binding in durable.catalogue.bindings.items():
        if binding["answer"] is not None:
            record = codec.decode(binding["answer"])
            found[command].add(_meaning(record["answer"], record["result"]))
    for one in _own(tap):
        if one["event"] in ("send", "delivery") and one["type"] == "result":
            found[one["frame"]["command"]].add(_meaning(one["frame"]["answer"], one["frame"]["result"]))
        elif one["event"] == "admission" and not one["admitted"]:
            words[one["command"]].add(one["answer"])
    for command, refused in words.items():
        said = {codec.decode(one)["answer"] for one in found[command]}
        found[command] |= {_meaning(word, None) for word in refused - said}
    return found


def _off_binding(
    durable: Durable, root: str, run: str, applied: Mapping[str, Any], binding: Mapping[str, Any]
) -> list[str]:
    """Each coordinate of its `binding` at which the application `applied`, recorded under the run root
    `root` in the run dir of `run`, is another's."""
    name, assignment = f"J3: {applied['command']} was applied", binding["assignment"]
    found = []
    if run != binding["run"]:
        found.append(f"{name} in run {run}, not run {binding['run']} of its binding")
    if applied["epoch"] != binding["epoch"]:
        found.append(f"{name} in run {run} at epoch {applied['epoch']}, not epoch {binding['epoch']} of its binding")
    if applied["assignment"] != assignment:
        found.append(f"{name} by another assignment's engine, {applied['assignment']}'s and not {assignment}'s")
    # an assignment the catalogue does not hold was issued to no installation
    if assignment not in durable.catalogue.assignments or _foreign(durable, root, assignment):
        found.append(_by_installation(durable, root, run, applied["command"]))
    return found


def _by_installation(durable: Durable, root: str, run: str, command: str) -> str:
    return (
        f"J3: {command} was applied in run {run} by installation {durable.installations.get(root)},"
        " not the one its assignment was issued to"
    )


def j3_commands_once(durable: Durable, tap: Records) -> list[str]:
    found: list[str] = []
    bindings = durable.catalogue.bindings
    settled = {one["assignment"] for one in durable.catalogue.verdicts.values()}
    applied: Counter[str] = Counter()  # the applications of each command id, wherever they were made
    by_its_own: set[str] = set()  # the ids applied at their own binding
    for (root, run), records in sorted(durable.engines.items()):
        ended: set[tuple[str, int]] = set()  # (assignment, epoch)
        for one in records:
            if one["record"] in ("exit", "kill"):
                ended.add((one["assignment"], one["epoch"]))
            elif one["record"] == "command":
                applied[one["command"]] += 1
                binding = bindings.get(one["command"])
                if binding is not None:
                    elsewhere = _off_binding(durable, root, run, one, binding)
                    found += elsewhere
                    if not elsewhere:
                        by_its_own.add(one["command"])
                elif _foreign(durable, root, one["assignment"]):
                    found.append(_by_installation(durable, root, run, one["command"]))
                if (one["assignment"], one["epoch"]) in ended:
                    found.append(f"J3: {one['command']} was applied in run {run} after the engine ended")
        for one in records:
            if one["record"] == "command" and one["assignment"] in settled:
                if (one["assignment"], one["epoch"]) not in ended:
                    found.append(f"J3: {one['command']} was applied in run {run}, settled with its engine not ended")
    for command, times in sorted(applied.items()):
        if command not in bindings:
            found.append(f"J3: {command} was applied and is bound to nothing")
        elif times > 1:
            found.append(f"J3: {command} was applied {times} times")
    found += _meanings(tap, bindings) + _admissions(tap, bindings) + _effects(durable, tap)
    answers = _answers(durable, tap)
    for command, given in sorted(answers.items()):
        if len(given) > 1:
            found.append(f"J3: {command} has {len(given)} answers: {', '.join(sorted(given))}")
    stopping: defaultdict[str, set[str]] = defaultdict(set)  # assignment -> the aborts that say they ended it
    for command, given in sorted(answers.items()):
        binding = bindings.get(command)
        if binding is None:  # an injected or unbound id is J5's stop evidence
            continue
        for word in sorted({codec.decode(one)["answer"] for one in given}):
            name = f"J3: {command} is answered {word}"
            if binding["kind"] == ABORT:
                problem = _abort_answer(durable, tap, command, binding["assignment"], word)
            else:
                problem = _command_answer(
                    durable, tap, command, binding, word, command in applied, command in by_its_own
                )
            if problem is not None:
                found.append(f"{name}{problem}")
            if binding["kind"] == ABORT and word in ENDED_IT:
                stopping[binding["assignment"]].add(command)
    for assignment, commands in sorted(stopping.items()):
        if len(commands) > 1:
            found.append(f"J3: assignment {assignment} was ended by {len(commands)} aborts: {sorted(commands)}")
    return found


def _meanings(tap: Records, bindings: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """One id is put on a link with one binding, the committed one."""
    fields = ("run", "epoch", "assignment", "kind", "arguments")
    meant: defaultdict[str, set[tuple[Any, ...]]] = defaultdict(set)
    for one in _own(tap):
        if one["event"] == "send" and one["type"] in ("command", "lookup"):
            meant[one["frame"]["command"]].add(tuple(one["frame"][name] for name in fields))
    for command, binding in bindings.items():
        if command in meant:
            meant[command].add(tuple(binding[name] for name in fields))
    return [f"J3: {command} has {len(given)} meanings" for command, given in sorted(meant.items()) if len(given) > 1]


def _refusal(frame: str, abort: bool, state: str | None) -> str:
    """P.12's answer of a command that is not executed, by its frame and its assignment's record."""
    if frame == "command" and abort and state in ("finished", "never_started"):
        return "already_exited"
    if frame == "command" and state == "finished":
        return "engine_gone"
    return "superseded"


def _admissions(tap: Records, bindings: Mapping[str, Mapping[str, Any]]) -> list[str]:
    found = []
    brought: dict[tuple[str, str], str] = {}  # (worker, command) -> the type of the frame that last brought it
    begun: Counter[str] = Counter()  # the times each id began, less those whose write failed
    for one in tap:
        if one["event"] == "delivery" and one["type"] in ("command", "lookup"):  # an injected one too
            brought[one["actor"], one["frame"]["command"]] = one["type"]
        if one["event"] != "admission":
            continue
        command, state, abort = one["command"], one["state"], one["kind"] == ABORT
        frame = brought.get((one["actor"], command))
        may_run = state in (("pending", "live") if abort else ("live",)) and not one["superseded"]
        if one["bound"] is None:
            found.append(f"J3: {command} was judged by a worker bound to no catalogue")
        if not one["admitted"]:
            if frame == "command" and may_run:
                found.append(f"J3: {command} was refused {one['answer']} with its assignment {state}")
            elif frame is not None and one["answer"] != _refusal(frame, abort, state):
                record = "no record" if state is None else f"a {state} record"
                found.append(f"J3: {command} was refused {one['answer']} for a {frame} frame at {record}")
            continue
        if one["failed"]:
            begun[command] -= 1
            continue
        begun[command] += 1
        if not may_run:
            later = " and superseded" if one["superseded"] else ""
            found.append(f"J3: {command} was admitted with its assignment {state}{later}")
        if frame == "lookup":
            found.append(f"J3: {command} was admitted for a lookup frame")
        binding = bindings.get(command)
        if binding is not None and binding["assignment"] != one["assignment"]:
            found.append(f"J3: {command} was admitted for another assignment than the one it is bound to")
    return found + [f"J3: {command} began {times} times" for command, times in sorted(begun.items()) if times > 1]


def _effects(durable: Durable, tap: Records) -> list[str]:
    """One effect per abort id, whatever retried it, and one acting id per assignment (P.5)."""
    given: defaultdict[tuple[str, str], set[str]] = defaultdict(set)
    acting: defaultdict[str, set[str]] = defaultdict(set)
    for (assignment, command), record in durable.effects.items():
        if record["effect"] != "begin":
            given[assignment, command].add(record["effect"])
        if record["effect"] in ACTING:
            acting[assignment].add(command)
    for one in tap:
        if one["event"] == "launcher_disposition" and one["effect"] is not None:
            given[one["assignment"], one["command"]].add(one["effect"])
    found = [
        f"J3: the launcher gave {command} the effects {', '.join(sorted(effects))}"
        for (_, command), effects in sorted(given.items())
        if len(effects) > 1
    ]
    return found + [
        f"J3: {len(commands)} aborts of assignment {assignment} acted: {', '.join(sorted(commands))}"
        for assignment, commands in sorted(acting.items())
        if len(commands) > 1
    ]


def _command_answer(
    durable: Durable, tap: Records, command: str, binding: Mapping[str, Any], word: str, applied: bool,
    by_its_own: bool,
) -> str | None:
    """What is wrong with one answer of a bound id that is no abort. Any application speaks against a
    negative answer, and only one at the id's own binding (`by_its_own`) for ``ok``."""
    assignment = binding["assignment"]
    if word not in COMMAND_ANSWERS:
        return f", which is no answer of a {binding['kind']}"
    if word == "ok" and not by_its_own:
        return " and was never applied by its assignment's engine"
    if word in NEGATIVE and applied:
        return " and was applied"
    if word in ("engine_gone", "refused") and not _spawned(durable, tap, assignment):
        return f" and no engine of {assignment} was spawned"
    if word == "engine_gone" and (state := _launched(durable, assignment)["state"]) != "exited":
        return f" and the launcher has its engine as {state}"
    if word == "indeterminate" and not _may_be_indeterminate(durable, tap, command, assignment, False):
        return " with nothing that leaves it uncertain"
    return None


def _abort_answer(durable: Durable, tap: Records, command: str, assignment: str, word: str) -> str | None:
    """What is wrong with one answer of a bound abort: P.12's abort results, from its own effect
    record and what became of the assignment."""
    if word not in ABORT_ANSWERS:
        return ", which is no answer of an abort"
    if word == "indeterminate":
        if _may_be_indeterminate(durable, tap, command, assignment, True):
            return None
        return " with nothing that leaves it uncertain"
    own = durable.effects.get((assignment, command), {})
    effect, launched = own.get("effect"), _launched(durable, assignment)
    state, outcome = launched["state"], launched.get("outcome")
    if word == "superseded":
        return None if effect is None else f" and its own effect record says {effect}"
    if word == "cancelled":
        if effect != "cancelled":
            return f" and its own effect record says {effect}"
        return None if state == "cancelled" else f" and the launcher has the assignment as {state}"
    exits = [one["outcome"] for one in _engine_of(durable, assignment) if one["record"] == "exit"]
    if word == "stopped":
        if effect != "signalled":
            return f" and its own effect record says {effect}"
        if (state, outcome) != ("exited", "aborted"):
            return f" and the launcher has the assignment as {state} {outcome}"
        return None if set(exits) <= {"aborted"} else f" and its engine exited {exits[-1]}"
    # already_exited
    if state not in ENDED:
        return f" and the launcher has the assignment as {state}"
    if effect is None:
        refused = any(
            one["event"] == "admission" and one["command"] == command and one["answer"] == word for one in tap
        )
        return None if refused or _began(tap, command) is None else " and it began and has no effect record"
    if effect in ("cancelled", *UNCERTAIN):
        return f" and its own effect record says {effect}"
    if effect == "none" and durable.effects.get((assignment, own["acting"]), {}).get("effect") in UNCERTAIN:
        return f" and the effect of the acting id {own['acting']} is uncertain"
    unrecorded = not exits and launched.get("mark") is None
    if effect == "signalled" and (outcome == "aborted" or unrecorded):
        # with no exit record the engine died of the signal, whatever outcome the launcher gave it
        return f" and its signal ended the engine (the launcher has {state} {outcome})"
    return None


def _launched(durable: Durable, assignment: str) -> Mapping[str, Any]:
    return durable.launched.get(assignment, {"state": "none"})


def _began(tap: Records, command: str) -> Mapping[str, Any] | None:
    """The admission `command` began at, ``None`` when it never did or the write of one failed."""
    began = None
    for one in tap:
        if one["event"] == "admission" and one["admitted"] and one["command"] == command:
            if one["failed"]:
                return None
            began = began or one
    return began


def _spawned(durable: Durable, tap: Records, assignment: str) -> bool:
    """An engine spawned for an injected copy of the assignment is not its engine, nor is one of another
    run or epoch."""
    assigned = durable.catalogue.assignments.get(assignment, {})
    at = (assignment, assigned.get("run"), assigned.get("epoch"))
    if any(one["event"] == "spawn" and (one["assignment"], one["run"], one["epoch"]) == at for one in _own(tap)):
        return True
    return any(one["record"] == "start" for one in _engine_of(durable, assignment))


def _may_be_indeterminate(durable: Durable, tap: Records, command: str, assignment: str, abort: bool) -> bool:
    """P.12: only of an id that began, and only when the worker restarted over it or its ``begin``
    failed, the launcher cannot tell what became of the engine, an abort's own effect or its acting
    id's is uncertain, or the engine of another command ended."""
    began: Mapping[str, Any] | None = None
    ambiguous = durable.launched.get(assignment, {}).get("state") == "ambiguous"
    for one in tap:
        if one["event"] == "admission" and one["admitted"] and one["command"] == command:
            if one["failed"]:
                return True
            began = began or one
        elif began is not None and one["event"] == "process_start" and one["actor"] == began["actor"]:
            return True
        elif one["event"] == "launcher_disposition" and one["assignment"] == assignment:
            ambiguous = ambiguous or one["state"] == "ambiguous"
    if began is None:
        return False
    if ambiguous:
        return True
    if abort:
        own = durable.effects.get((assignment, command), {})
        ends = own if own.get("effect") != "none" else durable.effects.get((assignment, own["acting"]), {})
        return ends.get("effect") in UNCERTAIN
    return any(one["record"] in ("exit", "kill") for one in _engine_of(durable, assignment))


# ---- J4 epochs ----------------------------------------------------------------------------------------


class Epochs:
    """J4 over successive looks at the catalogue: it keeps each assignment and binding as first seen."""

    def __init__(self) -> None:
        self.assignments: dict[str, dict[str, Any]] = {}
        self.bindings: dict[str, dict[str, Any]] = {}

    def observe(self, catalogue: Catalogue, tap: Records = ()) -> list[str]:
        """The violations of one look, and of the frames in `tap` against what was first committed."""
        found = []
        epochs: defaultdict[str, list[int]] = defaultdict(list)
        for row in catalogue.assignments.values():
            epochs[row["run"]].append(row["epoch"])
        for run, numbers in sorted(epochs.items()):
            if sorted(numbers) != list(range(1, len(numbers) + 1)):
                found.append(f"J4: run {run} has the epochs {sorted(numbers)}")
            for epoch in sorted(numbers):
                verdict = catalogue.verdicts.get((run, epoch - 1))
                if epoch > 1 and (verdict is None or verdict["outcome"] not in RESUMABLE):
                    had = "no verdict" if verdict is None else f"the verdict {verdict['outcome']}"
                    found.append(f"J4: run {run} has epoch {epoch} with {had} of epoch {epoch - 1}")
        issued = {
            assignment: {**row, "owner": catalogue.owners.get(row["run"])}
            for assignment, row in catalogue.assignments.items()
        }
        bound = {
            command: {name: value for name, value in row.items() if name != "answer"}
            for command, row in catalogue.bindings.items()
        }
        found += _unchanged("assignment", self.assignments, issued)
        found += _unchanged("binding", self.bindings, bound)
        found += self._frames(tap)
        return found

    def _frames(self, tap: Records) -> list[str]:
        """What was put on a link of an issued assignment or binding is what was first committed."""
        found = []
        for one in _own(tap):
            if one["event"] != "send" or one["type"] not in (*AUTHORITY, "command", "lookup"):
                continue
            frame = one["frame"]
            if one["type"] in AUTHORITY:
                first = self.assignments.get(frame["assignment"])
                fields = ("run", "epoch", "job", "node", "installation", "catalogue", "payload", "sha256")
                what = f"assignment {frame['assignment']}"
            else:
                first = self.bindings.get(frame["command"])
                fields = ("run", "epoch", "assignment", "kind", "arguments")
                what = f"binding {frame['command']}"
            if first is None:
                found.append(f"J4: a {one['type']} frame names {what}, which was never committed")
                continue
            for name in fields:
                sent, kept = frame[name], first[name]
                if isinstance(kept, bytes):
                    kept = kept.decode()
                if sent != kept:
                    found.append(f"J4: a {one['type']} frame of {what} has another {name} than was committed")
        return found


def _unchanged(what: str, first: dict[str, dict[str, Any]], now: Mapping[str, dict[str, Any]]) -> list[str]:
    found = []
    for key, row in first.items():
        if key not in now:
            found.append(f"J4: {what} {key} is gone")
        elif now[key] != row:
            changed = sorted(name for name in row if now[key].get(name) != row[name])
            found.append(f"J4: {what} {key} changed its {', '.join(changed)}")
    for key, row in now.items():
        first.setdefault(key, row)
    return found


def j4_epochs(observed: Sequence[Catalogue], tap: Records = ()) -> list[str]:
    """J4 over every look taken, oldest first, then the frames in `tap`."""
    looks = Epochs()
    found = [problem for catalogue in observed for problem in looks.observe(catalogue)]
    return found + looks._frames(tap)


# ---- J6 verdicts --------------------------------------------------------------------------------------


class Verdicts:
    """J6 over successive looks: a verdict's truth is judged when it is first seen, and whether its
    engine lives and whether it changed at every look."""

    def __init__(self) -> None:
        self.first: dict[tuple[str, int], Mapping[str, Any]] = {}

    def observe(self, durable: Durable, tap: Records = ()) -> list[str]:
        """The violations of one look: `tap` is every record so far."""
        found: list[str] = []
        catalogue = durable.catalogue
        signalled = {
            one["assignment"] for one in tap
            if one["event"] == "launcher_disposition" and one["effect"] == "signalled"
        }
        signalled |= {by for (by, _), one in durable.effects.items() if one["effect"] == "signalled"}
        for key, first in self.first.items():
            if catalogue.verdicts.get(key) != first:
                was = "is gone" if key not in catalogue.verdicts else "changed"
                found.append(f"J6: the verdict of run {key[0]} epoch {key[1]} {was}")
        for key, verdict in sorted(catalogue.verdicts.items()):
            name = f"J6: run {key[0]} epoch {key[1]}:"
            assignment = verdict["assignment"]
            records = [one for one in _own_engines(durable) if one["assignment"] == assignment]
            kinds = {one["record"] for one in records}
            if "lock" in kinds and not kinds & {"exit", "kill", "source_exists"}:
                found.append(f"{name} a verdict stands while the engine of {assignment} lives")
            if key in self.first:
                continue
            self.first[key] = verdict
            row = catalogue.assignments.get(assignment)
            if row is None or (row["run"], row["epoch"]) != key:
                found.append(f"{name} the verdict is of {assignment}, which was not issued at that epoch")
            problem = _untrue(durable, assignment, verdict, records, assignment in signalled)
            if problem is not None:
                found.append(f"{name} a verdict {verdict['outcome']} {problem}")
        return found


def _untrue(
    durable: Durable, assignment: str, verdict: Mapping[str, Any], records: Sequence[Mapping[str, Any]],
    signalled: bool,
) -> str | None:
    """What a verdict says that the engine did not do. An exited one needs an engine that ran and the
    outcome it recorded, or with none the outcome of a killed one, and all the events it wrote; a
    never-started one needs the launcher's never-started disposition."""
    evidence = (verdict.get("tuple") or {}).get("evidence")
    outcome, launched = verdict["outcome"], _launched(durable, assignment)
    ran = any(one["record"] == "lock" for one in records)
    if evidence in ("child", "record"):
        if not ran:
            return f"of an exit and no engine of {assignment} ran"
        if launched["state"] != "exited":
            return f"of an exit and the launcher has {assignment} as {launched['state']}"
        exits = [one["outcome"] for one in records if one["record"] == "exit"]
        died = "aborted" if signalled else "failed"
        if exits and outcome != exits[-1]:
            return f"and the engine exited {exits[-1]}"
        if not exits and outcome != died:
            return f"and the engine was killed, which is {died}"
        wrote = sum(one["record"] == "event" for one in records)
        if verdict["final"] != wrote:
            return f"after {verdict['final']} events and the engine ended after {wrote}"
        return None
    if evidence in ("cancelled", "refused"):
        if ran:
            return f"of a launch that was {evidence} and an engine of {assignment} ran"
        if launched["state"] != evidence:
            return f"of a launch that was {evidence} and the launcher has {assignment} as {launched['state']}"
        expected = {"cancelled": "aborted", "refused": "failed"}[evidence]
        return None if outcome == expected else f"of a launch that was {evidence}, which is {expected}"
    return f"whose tuple has the evidence {evidence!r}, which shows nothing"


def j6_verdicts(looks: Sequence[Durable], tap: Records = ()) -> list[str]:
    """J6 over every look taken, oldest first."""
    verdicts = Verdicts()
    return [problem for one in looks for problem in verdicts.observe(one, tap)]


# ---- J7 stop and holds --------------------------------------------------------------------------------


def _projection(catalogue: Catalogue, run: str) -> dict[str, Any]:
    """All a run has that a hold or the stop forbids it to gain."""
    mine = {one for one, row in catalogue.assignments.items() if row["run"] == run}
    bindings = {one: row for one, row in catalogue.bindings.items() if row["run"] == run}
    return {
        "row": catalogue.runs.get(run),
        "assignments": mine,
        "tuples": {one: tup for one, tup in catalogue.pending.items() if one in mine},
        "verdicts": {key: row for key, row in catalogue.verdicts.items() if key[0] == run},
        "position": {key: at for key, at in catalogue.cursors.items() if key[0] == run},
        "events": {key: found for key, found in catalogue.events.items() if key[0] == run},
        "commands": set(bindings),
        "bindings": {one: (row["assignment"], row["kind"], row["arguments"]) for one, row in bindings.items()},
        "answers": {one: row["answer"] for one, row in bindings.items() if row["answer"] is not None},
        "delivery states": {one: state for one, state in catalogue.delivery.items() if one in mine},
    }


class Standing:
    """J7 over successive looks, one after every transition."""

    def __init__(self) -> None:
        self.before: Catalogue | None = None
        self.read = 0
        self.received: defaultdict[str, set[str]] = defaultdict(set)  # worker -> authority since its start

    def observe(self, durable: Durable, tap: Records = ()) -> list[str]:
        """The violations of one look: `tap` is every record so far."""
        catalogue, before = durable.catalogue, self.before
        found = self._requests(tap[self.read:])
        self.read, self.before = len(tap), catalogue
        found += _ordinary_commits(catalogue)
        if before is None:
            return found
        found += [f"J7: the stop's {cause} was lifted" for cause in sorted(set(before.stop) - set(catalogue.stop))]
        for run, causes in sorted(before.holds.items()):
            lifted = sorted(set(causes) - set(catalogue.holds.get(run, ())))
            found += [f"J7: the hold {cause} of run {run} was lifted" for cause in lifted]
        runs = set(catalogue.runs) | set(before.runs) if catalogue.stop else set(catalogue.holds)
        for run in sorted(runs):
            was, now = _projection(before, run), _projection(catalogue, run)
            # a hold of a run never seen names it, with no owner and no node
            if was["row"] is None and now["row"] == {"owner": None, "node": None, "installation": None}:
                was["row"] = now["row"]
            under = "the stop" if catalogue.stop else "a hold"
            found += [f"J7: run {run} changed its {part} under {under}" for part in was if was[part] != now[part]]
        return found

    def _requests(self, tap: Records) -> list[str]:
        found = []
        for one in tap:
            event, actor = one["event"], one["actor"]
            if event == "process_start":
                self.received.pop(actor, None)
            elif event == "delivery" and one["type"] in AUTHORITY:
                self.received[actor].add(one["frame"]["assignment"])
            elif event == "start_request" and one["assignment"] not in self.received[actor]:
                stop, held = one["admission"]["stop"], one["admission"]["holds"].get(one["run"])
                if stop or held:
                    found.append(
                        f"J7: {actor} asked to start {one['assignment']} under {'the stop' if stop else 'a hold'}"
                        " with no authority received since its start"
                    )
        return found


def _ordinary_commits(catalogue: Catalogue) -> list[str]:
    """What was committed, by its own generation, at or after the run's first hold or the stop."""
    committed = [
        (run, f"the verdict of epoch {epoch}", row.get("generation"))
        for (run, epoch), row in catalogue.verdicts.items()
    ]
    committed += [
        (row["run"], f"the assignment {one}", catalogue.issued.get(one)) for one, row in catalogue.assignments.items()
    ]
    committed += [
        (row["run"], f"the command {one}", row.get("generation")) for one, row in catalogue.bindings.items()
    ]
    found = []
    for run, what, generation in committed:
        since = [at for at in (catalogue.held_since.get(run), catalogue.stopped_since) if at is not None]
        if since and generation is not None and generation >= min(since):
            found.append(f"J7: run {run} gained {what} at generation {generation}, held or stopped since {min(since)}")
    return sorted(found)


def j7_stop_and_holds(looks: Sequence[Durable], tap: Records = ()) -> list[str]:
    """J7 over every look taken, oldest first, and the start requests in `tap`."""
    standing = Standing()
    return [problem for one in looks for problem in standing.observe(one, tap)]


# ---- J8 the abort gate --------------------------------------------------------------------------------


def j8_abort_gate(tap: Records) -> list[str]:
    """Each send and retransmission of launch authority, against the aborts bound as it was queued."""
    return [
        f"J8: a {one['type']} of {one['frame']['assignment']} was sent after an abort bound it (record {one['n']})"
        for one in _own(tap)
        if one["event"] in ("send", "retransmission") and one["type"] in AUTHORITY
        and one["frame"]["assignment"] in one["admission"].get("aborts", ())
    ]
