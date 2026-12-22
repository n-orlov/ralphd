"""The oracles J1-J4 (PRD F): each returns the violations it finds, none for a clean run.

They read the durable records (`ralphd.testing.distfake.observer.Durable`) and the observation tap
(`ralphd.testing.distfake.tap.Tap.records`), never a worker's buffer or anything in memory. A tap
record marked ``injected`` is a test's own frame and no evidence of what the product sent or
answered.

* `j1_one_launch`: one launch per assignment and one engine per run on its lock; no start request
  without authority received since the worker started; no new authority under a hold or the stop.
  An engine spawned for an injected copy of an assignment is counted apart.
* `j2_one_stream`: the committed history is a prefix of the engine's durable events, within its
  mark, and all of them at a verdict.
* `j3_commands_once`: one answer per command id, admitted and applied only where it may be.
* `j4_epochs` (`Epochs`, look by look): epochs in order, each after a resumable verdict, and what
  was once issued or bound never changes.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ralphd.dist.protocol import codec
from ralphd.testing.distfake.observer import Catalogue, Durable

Records = Sequence[Mapping[str, Any]]

AUTHORITY = ("assignment", "resend")  # the frames that give launch authority
RESUMABLE = ("failed", "aborted")
ABORT = "abort"
# P.12: what an abort may be answered with, and what a note or another command may
ABORT_ANSWERS = ("cancelled", "stopped", "already_exited", "superseded", "indeterminate")
COMMAND_ANSWERS = ("ok", "refused", "engine_gone", "indeterminate", "superseded", "already_exited")
# the answers that say the command was never applied
NEGATIVE = ("superseded", "engine_gone", "already_exited")
# the effect an abort's own record must show for its answer
EFFECT_OF = {"cancelled": "cancelled", "stopped": "signalled"}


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


def _produced(durable: Durable) -> dict[tuple[str, int], dict[int, str]]:
    """Each (run, epoch)'s events as its engine wrote them, by seq."""
    found: defaultdict[tuple[str, int], dict[int, str]] = defaultdict(dict)
    for (_, run), records in durable.engines.items():
        for one in records:
            if one["record"] == "event":
                found[run, one["epoch"]][one["seq"]] = codec.canonical_dumps(one["content"]).decode()
    return found


def j2_one_stream(durable: Durable) -> list[str]:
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
        if count > durable.marks.get(key, 0):
            found.append(f"{name} {count} events are committed past the mark {durable.marks.get(key, 0)}")
        if catalogue.cursors.get(key, 0) != count:
            found.append(f"{name} the cursor is {catalogue.cursors.get(key, 0)}, the history holds {count}")
        verdict = catalogue.verdicts.get(key)
        if verdict is not None and not count == verdict["final"] == len(engine):
            found.append(
                f"{name} a verdict of final {verdict['final']} stands with {count} committed of"
                f" {len(engine)} the engine wrote"
            )
    return found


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


def j3_commands_once(durable: Durable, tap: Records) -> list[str]:
    found: list[str] = []
    bindings = durable.catalogue.bindings
    applied: defaultdict[str, list[str]] = defaultdict(list)  # command -> the assignments that applied it
    for (_, run), records in sorted(durable.engines.items()):
        ended: set[str] = set()
        for one in records:
            if one["record"] in ("exit", "kill"):
                ended.add(one["assignment"])
            elif one["record"] == "command":
                applied[one["command"]].append(one["assignment"])
                if one["assignment"] in ended:
                    found.append(f"J3: {one['command']} was applied in run {run} after the engine ended")
    for command, by in sorted(applied.items()):
        binding = bindings.get(command)
        if binding is None:
            found.append(f"J3: {command} was applied and is bound to nothing")
            continue
        if len(by) > 1:
            found.append(f"J3: {command} was applied {len(by)} times")
        if any(one != binding["assignment"] for one in by):
            found.append(f"J3: {command} was applied by another assignment's engine")
    found += _admissions(tap, bindings)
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
            found += _answer(durable, tap, command, binding, word, command in applied)
            if word in EFFECT_OF:
                stopping[binding["assignment"]].add(command)
    for assignment, commands in sorted(stopping.items()):
        if len(commands) > 1:
            found.append(f"J3: assignment {assignment} was ended by {len(commands)} aborts: {sorted(commands)}")
    return found


def _admissions(tap: Records, bindings: Mapping[str, Mapping[str, Any]]) -> list[str]:
    found = []
    brought: dict[tuple[str, str], str] = {}  # (worker, command) -> the type of the frame that last brought it
    for one in _own(tap):
        if one["event"] == "delivery" and one["type"] in ("command", "lookup"):
            brought[one["actor"], one["frame"]["command"]] = one["type"]
        if one["event"] != "admission":
            continue
        command = one["command"]
        if not one["admitted"]:
            frame = brought.get((one["actor"], command))
            if one["answer"] == "superseded" and one["state"] == "finished" and frame == "command":
                found.append(f"J3: {command} was refused superseded for a command frame at a finished record")
            continue
        running = ("pending", "live") if one["kind"] == ABORT else ("live",)
        if one["state"] not in running or one["superseded"]:
            later = " and superseded" if one["superseded"] else ""
            found.append(f"J3: {command} was admitted with its assignment {one['state']}{later}")
        binding = bindings.get(command)
        if binding is not None and binding["assignment"] != one["assignment"]:
            found.append(f"J3: {command} was admitted for another assignment than the one it is bound to")
    return found


def _answer(
    durable: Durable, tap: Records, command: str, binding: Mapping[str, Any], word: str, applied: bool
) -> list[str]:
    """Whether one answer of a bound id is one its evidence gives."""
    assignment, abort = binding["assignment"], binding["kind"] == ABORT
    name = f"J3: {command} is answered {word}"
    if word not in (ABORT_ANSWERS if abort else COMMAND_ANSWERS):
        return [f"{name}, which is no answer of a {binding['kind']}"]
    if word == "ok" and not applied:
        return [f"{name} and was never applied"]
    if word in NEGATIVE and applied:
        return [f"{name} and was applied"]
    if word == "engine_gone" and not _spawned(durable, tap, assignment):
        return [f"{name} and no engine of {assignment} was spawned"]
    if word in EFFECT_OF:
        effect = durable.effects.get((assignment, command), {}).get("effect")
        if effect != EFFECT_OF[word]:
            return [f"{name} and its own effect record says {effect}"]
    if word == "indeterminate" and not _may_be_indeterminate(durable, tap, command, assignment, abort):
        return [f"{name} with nothing that leaves it uncertain"]
    return []


def _spawned(durable: Durable, tap: Records, assignment: str) -> bool:
    if any(one["event"] == "spawn" and one["assignment"] == assignment for one in tap):
        return True
    return any(
        one["record"] == "start" and one["assignment"] == assignment
        for records in durable.engines.values()
        for one in records
    )


def _may_be_indeterminate(durable: Durable, tap: Records, command: str, assignment: str, abort: bool) -> bool:
    """P.12: only of an id that began, and only when the worker restarted over it or its ``begin``
    failed, the launcher cannot tell what became of the engine, an abort's effect is uncertain, or
    the engine of another command ended."""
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
        return any(
            one["effect"] == "uncertain" for (of, _), one in durable.effects.items() if of == assignment
        )
    return any(
        one["record"] in ("exit", "kill") and one["assignment"] == assignment
        for records in durable.engines.values()
        for one in records
    )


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
