"""The observation log: JSON lines appended to ``$MOCKAGENT_OBSERVE`` or, unset,
``$RALPHD_RUN_DIR/.mockagent-observed.jsonl`` (cwd when neither is set).

Three kinds of line, joined by the ``invocation`` id:

- ``invocation`` (one per run of mockagent, written first): ``argv``, ``env_names`` (names
  only: no value is recorded except ``MOCKAGENT_*``), ``cwd``, ``uid`` and ``stdin_sha256``
  (the digest of the prompt the agent read, i.e. stdin for pi and codex and the first user
  message for claude), plus ``frontend``, ``hat``, ``visit``, ``task_id``, ``scenario``,
  ``pid`` and ``program`` (the real path of the mockagent package that answered).
- ``exec`` (one per program started under the invocation, written as it starts): measured,
  not declared. A ``spawn`` line comes from an audit hook in the mockagent process and covers
  every subprocess it starts directly. A ``python-startup`` line comes from the start-up hook
  in ``exechook/`` that mockagent puts on its children's ``PYTHONPATH``, and covers every
  Python program started below it, however deep, that keeps the environment (``env -i`` and
  ``python -I`` opt out). Fields: ``program`` (real path of the executable), ``argv``,
  ``files`` (real paths of the argv entries that are files, so a script run by an
  interpreter is named), ``pid``, ``ppid``.
- ``answer`` (one per final reply mockagent's own emitter wrote): ``pid``, ``program`` and
  ``kind`` (``claim``, ``final`` or ``fail``).

``read`` returns the invocations, each carrying its ``execs`` and ``answers``."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
import uuid

OBSERVE_ENV = "MOCKAGENT_OBSERVE"
INVOCATION_ENV = "MOCKAGENT_INVOCATION"
HOOK_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "exechook")
PACKAGE = os.path.dirname(os.path.realpath(__file__))
_SPAWN_EVENTS = ("subprocess.Popen", "os.exec", "os.posix_spawn", "os.spawn", "os.system")

_state: dict = {}


def log_path(run_dir: str) -> str:
    return os.path.abspath(os.environ.get(OBSERVE_ENV)
                           or os.path.join(run_dir, ".mockagent-observed.jsonl"))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _append(path: str, rec: dict) -> None:
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def record(ctx, scenario_path: str | None) -> dict:
    """Write the invocation line, then start observing every program started below it."""
    inv = uuid.uuid4().hex
    rec = {
        "kind": "invocation",
        "invocation": inv,
        "ts": time.time(),
        "frontend": ctx.frontend,
        "argv": list(ctx.argv),
        "env_names": sorted(os.environ),
        "env": {k: v for k, v in os.environ.items() if k.startswith("MOCKAGENT_")},
        "cwd": os.getcwd(),
        "uid": os.getuid(),
        "stdin_sha256": digest(ctx.prompt),
        "stdin_bytes": len(ctx.prompt.encode()),
        "hat": ctx.hat,
        "visit": ctx.visit,
        "task_id": ctx.task_id,
        "scenario": scenario_path,
        "pid": os.getpid(),
        "program": PACKAGE,
    }
    path = log_path(ctx.run_dir)
    _append(path, rec)
    _observe_children(path, inv)
    return rec


def _observe_children(path: str, inv: str) -> None:
    _state.update(path=path, invocation=inv)
    os.environ[OBSERVE_ENV] = path
    os.environ[INVOCATION_ENV] = inv
    pp = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = HOOK_DIR + (os.pathsep + pp if pp else "")
    if not _state.get("hooked"):
        sys.addaudithook(_audit)
        _state["hooked"] = True


def _resolve(exe, cwd, env) -> str:
    exe = os.fsdecode(exe)
    if os.sep not in exe:
        found = shutil.which(exe, path=(env or os.environ).get("PATH", os.defpath))
        exe = found or exe
    return os.path.realpath(os.path.join(os.fsdecode(cwd or os.getcwd()), exe))


def _files(argv, cwd) -> list[str]:
    out = []
    for a in argv:
        try:
            p = os.path.join(os.fsdecode(cwd or os.getcwd()), os.fsdecode(a))
            if os.path.isfile(p):
                out.append(os.path.realpath(p))
        except (TypeError, ValueError):
            continue
    return out


def _audit(event: str, args) -> None:
    if event not in _SPAWN_EVENTS or _state.get("busy"):
        return
    _state["busy"] = True
    try:
        cwd, env = None, None
        if event == "subprocess.Popen":
            exe, argv, cwd, env = args
            argv = [argv] if isinstance(argv, (str, bytes)) else list(argv)
            exe = exe or argv[0]
        elif event == "os.system":
            exe, argv = "/bin/sh", ["/bin/sh", "-c", os.fsdecode(args[0])]
        elif event == "os.spawn":
            _, exe, argv, env = args
        else:                                   # os.exec, os.posix_spawn
            exe, argv, env = args[0], list(args[1]), args[2]
        argv = [os.fsdecode(a) if isinstance(a, (str, bytes)) else str(a) for a in argv]
        _append(_state["path"], {
            "kind": "exec", "via": "spawn", "event": event,
            "invocation": _state["invocation"], "ts": time.time(),
            "program": _resolve(exe, cwd, env), "argv": argv, "files": _files(argv, cwd),
            "pid": None, "ppid": os.getpid()})
    except Exception:  # noqa: S110  (an audit hook must never break the caller)
        pass
    finally:
        _state["busy"] = False


def answered(ctx, kind: str) -> None:
    """Record that mockagent's own emitter, in this process, wrote a final reply."""
    _append(_state.get("path") or log_path(ctx.run_dir), {
        "kind": "answer", "invocation": _state.get("invocation"), "ts": time.time(),
        "answered_by": "mockagent", "answer": kind, "pid": os.getpid(), "program": PACKAGE,
        "hat": ctx.hat})


def events(path: str) -> list[dict]:
    try:
        with open(path) as fh:
            lines = [line for line in fh if line.strip()]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def read(path: str) -> list[dict]:
    """The invocations in the log, in order, each with its ``execs`` and ``answers``."""
    evs = events(path)
    invs = [dict(e, execs=[], answers=[]) for e in evs if e.get("kind") == "invocation"]
    by_id = {i["invocation"]: i for i in invs}
    for e in evs:
        inv = by_id.get(e.get("invocation"))
        if inv is not None and e.get("kind") == "exec":
            inv["execs"].append(e)
        elif inv is not None and e.get("kind") == "answer":
            inv["answers"].append(e)
    return invs


def orphans(path: str) -> list[dict]:
    """``exec``/``answer`` lines whose invocation id names no invocation in the log."""
    evs = events(path)
    ids = {e.get("invocation") for e in evs if e.get("kind") == "invocation"}
    return [e for e in evs if e.get("kind") != "invocation" and e.get("invocation") not in ids]
