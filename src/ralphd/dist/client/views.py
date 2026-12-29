"""The reads of the command line (PRD G.1): each prints what the API answers, one line for one thing, or
with ``--json`` as a document. What is stale is said so in both, and a history that is not to be had is
said with what the controller knows of the node (E.5)."""

from __future__ import annotations

import base64
import json
import shutil
import tempfile
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlencode

from ralphd.dist.client import follow, pull
from ralphd.dist.client.failure import DONE, REFUSED, UNREACHABLE, USAGE, Failed, Refusal
from ralphd.dist.client.output import Out
from ralphd.dist.client.session import Session

# the first window that `--tail` reads; it grows until the lines are in it
TAIL_BYTES = 1 << 16


def _of(run_id: str) -> str:
    return f"/api/v1/runs/{quote(run_id, safe='')}"


def _listed(out: Out, items: list[Any], as_json: bool, line: Callable[[Out, dict], str]) -> None:
    if as_json:
        out.document({"items": items})
        return
    for item in items:
        out.line(line(out, item))


def _all(session: Session, path: str, query: Mapping[str, str] | None = None) -> list[Any]:
    return [item for page in session.pages(path, query) for item in page]


def _run_line(out: Out, row: dict[str, Any]) -> str:
    words = [out.field(row.get("run_id")), f"node={out.field(row.get('node') or '-')}",
             f"job={out.field(row.get('owner_job') or '-')}"]
    if row.get("stale"):
        words.append(f"stale (last contact {out.field(row.get('last_contact') or 'unknown')})")
    for member in ("held", "stopped"):
        if causes := row.get(member):
            words.append(f"{member}={out.field(','.join(map(str, causes)))}")
    if row.get("legacy"):
        words.append("legacy")
    if waiting := row.get("waiting_on"):
        words.append(f"waiting for {out.field(waiting.get('node'))}: {out.field(waiting.get('refused'))}")
    return "  ".join(words)


def runs(session: Session, out: Out, node: str | None, as_json: bool) -> None:
    query = {} if node is None else {"node": node}
    _listed(out, _all(session, "/api/v1/runs", query), as_json, _run_line)


def wait(session: Session, out: Out, run_id: str, as_json: bool) -> int:
    """The verdict of the run's latest epoch, once it has one, and the exit code it is. The event stream
    says it from the catalogue alone, so an offline worker does not keep it back, and it is asked for
    again after a restart of the controller."""
    stream = follow.Following(session, out, f"{_of(run_id)}/events/stream?tail=0", None)
    stream.run(sleep=session.connection.sleep)
    try:
        row = session.get(_of(run_id))  # as the run is now
    except Failed:  # the verdict is had all the same
        row = {"run_id": run_id}
    ended = stream.ending or {}
    verdict = ended.get("verdict")
    if as_json:
        out.document({"run": row, "epoch": ended.get("epoch"), "verdict": verdict})
    else:
        out.line(f"{_run_line(out, row)}  verdict={out.field(verdict)}")
    return DONE if verdict == "succeeded" else REFUSED


def status(session: Session, out: Out, run_id: str, as_json: bool) -> None:
    """The run's row, which says whether it is stale, and its ``status.json``."""
    row = session.get(_of(run_id))
    try:
        found = session.get(f"{_of(run_id)}/status")
    except Refusal as refused:
        if as_json:
            out.document({"run": row, "status": None, "refusal": refused.document})
        else:
            out.line(_run_line(out, row))
        raise Failed(refused.code, str(refused)) from None
    if as_json:
        out.document({"run": row, "status": found})
        return
    out.line(_run_line(out, row))
    out.text(json.dumps(found, ensure_ascii=False, indent=2))


def _task_line(out: Out, task: dict[str, Any]) -> str:
    return "  ".join(out.field(task.get(member, "-")) for member in ("id", "status", "title"))


def tasks(session: Session, out: Out, run_id: str, as_json: bool) -> None:
    found = session.get(f"{_of(run_id)}/tasks")
    listed = found.get("tasks")
    if as_json:
        out.document(found)
    elif isinstance(listed, list) and all(isinstance(task, dict) for task in listed):
        for task in listed:
            out.line(_task_line(out, task))
    else:
        out.text(json.dumps(found, ensure_ascii=False, indent=2))


def _window(session: Session, path: str, query: Mapping[str, str]) -> tuple[bytes, int, str, bool]:
    """The bytes of one window of the logs, where it starts, the cursor after it, and whether it reaches
    the end."""
    answer = session.open(f"{path}?{urlencode(query)}" if query else path)
    if answer.status != 200:
        raise session.refused(answer)
    said = answer.headers
    start, cursor, eof = said.get("X-Log-Start", ""), said.get("X-Log-Next"), said.get("X-Log-Eof")
    data = session.body(answer)
    if not start.isdigit() or cursor is None or eof not in ("0", "1"):
        raise Failed(UNREACHABLE, f"{session.target.address} answered what is no window of the logs")
    return data, int(start), cursor, eof == "1"


def _bytes_of(data: bytes) -> dict[str, str]:
    try:
        return {"text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(data).decode("ascii")}


def _shown(out: Out, data: bytes, cursor: str, eof: bool, as_json: bool) -> None:
    if as_json:
        out.document({"event": "window", "next": cursor, "eof": eof, **_bytes_of(data)})
    else:
        out.data(data)


def _windows(session: Session, out: Out, path: str, query: dict[str, str], as_json: bool) -> str:
    """Every byte from the start to the end there is now, and the cursor after the last one."""
    cursor = None
    while True:
        asked = query if cursor is None else {**query, "cursor": cursor}
        data, _, after, eof = _window(session, path, asked)
        _shown(out, data, after, eof, as_json)
        if eof:
            return after
        if after == cursor:
            raise Failed(UNREACHABLE, f"{session.target.address} answered windows that do not go on")
        cursor = after


def last_lines(data: bytes, lines: int) -> bytes | None:
    """The last `lines` lines of `data`, ``None`` when it may hold fewer."""
    if lines == 0:
        return b""
    at = len(data) - data.endswith(b"\n")
    for _ in range(lines):
        at = data.rfind(b"\n", 0, at)
        if at < 0:
            return None
    return data[at + 1:]


def _tail(session: Session, path: str, query: dict[str, str], lines: int) -> tuple[bytes, str]:
    """The last `lines` lines there are now, and the cursor after them."""
    size = 0 if lines == 0 else TAIL_BYTES
    while True:
        data, start, after, _ = _window(session, path, {**query, "tail": str(size)})
        if (found := last_lines(data, lines)) is not None:
            return found, after
        if start == 0:
            return data, after
        size *= 4


def logs(
    session: Session, out: Out, run_id: str, *,
    iteration: int | None, tail: int | None, following: bool, as_json: bool,
) -> int:
    path = f"{_of(run_id)}/logs"
    query = {} if iteration is None else {"iteration": str(iteration)}
    cursor = None
    seen = True
    if tail is not None:
        data, cursor = _tail(session, path, query, tail)
        _shown(out, data, cursor, True, as_json)
    elif not following or iteration is not None:
        cursor = _windows(session, out, path, query, as_json)
    else:
        seen = False
    ended = DONE
    if following:
        session.close()
        stream = follow.Following(
            session, out, f"{path}/stream", cursor, only=iteration, as_json=as_json, connected=seen
        )
        ended = stream.run()
    out.end()
    return ended


def iteration(session: Session, out: Out, run_id: str, number: int, *, no_log: bool, as_json: bool) -> None:
    """One iteration's record and, unless `no_log`, its log."""
    record = None
    for page in session.pages(f"{_of(run_id)}/iterations"):
        record = next((item for item in page if isinstance(item, dict) and item.get("number") == number), None)
        if record is not None:
            break
    if record is None:
        raise Failed(REFUSED, f"the run has no iteration {number}")
    path, query = f"{_of(run_id)}/logs", {"iteration": str(number)}
    if as_json:
        found: dict[str, Any] = {"iteration": record}
        if not no_log:
            parts, cursor, eof = [], None, False
            while not eof:
                data, _, after, eof = _window(session, path, query if cursor is None else {**query, "cursor": cursor})
                if not eof and after == cursor:
                    raise Failed(UNREACHABLE, f"{session.target.address} answered windows that do not go on")
                parts.append(data)
                cursor = after
            found["log"] = _bytes_of(b"".join(parts))
        out.document(found)
        return
    for name, value in record.items():
        out.line(f"{out.field(name)}: {out.field(value)}")
    if not no_log:
        out.line("")
        _windows(session, out, path, query, False)
        out.end()


def docs(session: Session, out: Out, run_id: str, name: str | None, as_json: bool) -> None:
    path = f"{_of(run_id)}/documents"
    if name is None:
        found = session.get(path)
        _listed(out, found.get("items", []), as_json, _file_line)
        return
    answer = session.open(f"{path}/{quote(name, safe='')}")
    if answer.status != 200:
        raise session.refused(answer)
    data = session.body(answer)
    if as_json:
        out.document({"name": name, **_bytes_of(data)})
    else:
        out.data(data)
        out.end()


def _file_line(out: Out, item: dict[str, Any]) -> str:
    return f"{out.field(item.get('size'))}  {out.field(item.get('name'))}"


def cost(session: Session, out: Out, run_id: str, as_json: bool) -> None:
    found = session.get(f"{_of(run_id)}/cost")
    if as_json:
        out.document(found)
        return
    for item in found.get("items", []):
        out.line(f"iteration {out.field(item.get('number'))}: {out.field(item.get('usage'))}")
    out.line(f"total: {out.field(found.get('total'))}")


def artifacts(session: Session, out: Out, run_id: str, action: str, name: str | None, as_json: bool) -> None:
    if action == "ls":
        if name is not None:
            raise Failed(USAGE, "`artifacts ls` takes no name")
        _listed(out, pull.names_of(session, run_id), as_json, _file_line)
    elif action == "show":
        if name is None:
            raise Failed(USAGE, "`artifacts show` takes an artifact's name")
        _show(session, out, run_id, name, as_json)
    else:
        destination = "./artifacts" if name is None else name
        written = pull.pull(session, run_id, destination)
        if as_json:
            out.document({"destination": destination, "files": written})
        else:
            out.line(f"{len(written)} artifacts pulled to {out.field(destination)}")


def _show(session: Session, out: Out, run_id: str, name: str, as_json: bool) -> None:
    """One artifact to standard output, which gets it only once it is whole and of one version."""
    pull.parts_of(name)
    with tempfile.TemporaryFile() as held:
        pull.download(session, pull.url_of(run_id, name), held)
        held.seek(0)
        if as_json:
            out.document({"name": name, **_bytes_of(held.read())})
        elif out.escapes:
            while part := held.read(1 << 16):
                out.data(part)
            out.end()
        else:
            out.stream.flush()
            shutil.copyfileobj(held, out.stream.buffer)
            out.stream.buffer.flush()


def events(session: Session, out: Out, run_id: str, as_json: bool) -> None:
    found = _all(session, "/api/v1/events", {"run": run_id})
    _listed(out, found, as_json, lambda out, item: "  ".join(
        out.field(item.get(member)) for member in ("epoch", "seq", "content")
    ))


def _node_line(out: Out, node: dict[str, Any]) -> str:
    words = [out.field(node.get("node")), "online" if node.get("eligible") else "offline"]
    if node.get("revoked"):
        words.append("revoked")
    if node.get("refused"):
        words.append(f"refused: {out.field(node.get('refused'))}")
    elif node.get("manifest_warning"):
        words.append("manifest near its limit")
    return "  ".join(words)


def nodes(session: Session, out: Out, as_json: bool) -> None:
    _listed(out, session.get("/api/v1/nodes").get("items", []), as_json, _node_line)


def _audit_line(out: Out, row: dict[str, Any]) -> str:
    return "  ".join(
        out.field("-" if row.get(member) is None else row.get(member))
        for member in ("number", "at", "name", "action", "target", "outcome", "reason")
    )


def audit(session: Session, out: Out, query: Mapping[str, str], as_json: bool) -> None:
    _listed(out, _all(session, "/api/v1/audit", query), as_json, _audit_line)
