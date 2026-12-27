"""A run's launches and the one ending of each.

A launch is one job container of a run: `start` makes the first, each `resume`
another. While a run has a registration, its run file lists them in order:

    {"launches": [{"id", "offset", "container", "startedAt", "take"?,
                   "ending"?}, ...]}

`take` is the number of the take of the launch lock under which the launch was
added. A launch without it was inferred for a run that was there before
(`first_launch`), and its container is the one `namespace.json` records
(`launch_container`).

`offset` is the size of `events.jsonl` just before the launch's `docker run`,
so a launch covers the record from there to the next one's. `ending`
(`reason`, `time`) is written for an ending the record does not hold; the
reader (`callbacks_reader`) takes it over any line.

A launch has exactly one ending, the first of these to be seen: a `state` event
with an ending's value in what it covers; a `resume`, which ends the launch it
follows (`add_launch`); or docker, for the latest launch only (`DockerWatch`).
`status.json` is not consulted.

A look at docker begins only with the run's launch lock, taken shared without
waiting and kept until the docker command has been started, not while docker
answers. The look counts for nothing when a `start` or `resume` took the lock
meanwhile.

Every function that writes takes the registry lock's handle, so that a launch
is added, taken back or ended in one write.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import siblings
from ..engine.state import RunNamespace, read_run_namespace
from .callbacks_reader import (
    last_line_start,
    read_document,
    record_ending,
    record_size,
    run_directory,
    run_gone,
)
from .callbacks_store import Registry, Run, Store
from .operator_stop import read_operator_stop

DOCKER_LIMIT_S = 10.0
LOOK_GAP_S = 60.0  # between the two looks that show a death
_CONTAINER_ID = re.compile(r"[0-9a-fA-F]{12,64}")


def _now() -> datetime:
    return datetime.now(UTC)


def _format_time(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parsed_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def container_id(value: Any) -> str | None:
    """`value` if it can be a container's id, else None."""
    return value if isinstance(value, str) and _CONTAINER_ID.fullmatch(value) else None


def _new_launch(offset: int, container: str | None, started_at: str | None) -> dict:
    return {"id": secrets.token_hex(8), "offset": offset, "container": container,
            "startedAt": started_at}


def _namespace(run: Run) -> RunNamespace:
    return read_run_namespace(Path(run.state_dir) / "configs" / run.run_id,
                              siblings.DEFAULT_LABEL_PREFIX)


def launch_container(run: Run, launch: dict) -> str | None:
    """The id of the container of `launch`, None when it is not known. A launch
    that `start` or `resume` added holds its own. For an inferred one, which has
    no `take`, it is read from `namespace.json` each time: what an older version
    stored in the launch does not count."""
    if "take" in launch:
        return container_id(launch.get("container"))
    return container_id(_namespace(run).container_id)


def first_launch(run: Run) -> dict[str, Any]:
    """The one launch of an existing run that has no run file: its container
    from `namespace.json`, its beginning from `host.json`. Without a usable `recordOffset` the launch begins at the
    record's last `budget_seeded` line, or at 0."""
    directory = run_directory(run)
    host = read_document(directory, "host.json") or {}
    offset = host.get("recordOffset")
    if type(offset) is not int or not 0 <= offset <= record_size(directory):
        offset = last_line_start(run, "budget_seeded") or 0
    started_at = host.get("startedAt")
    if _parsed_time(started_at) is None:
        started_at = None
    return _new_launch(offset, container_id(_namespace(run).container_id), started_at)


def ensure_run_file(store: Store, reg: Registry, run: Run) -> dict[str, Any]:
    """The run file of `run`, written from `first_launch` if there is none."""
    record = store.run_file(run)
    if record is None:
        record = {"launches": [first_launch(run)]}
        reg.write_run(run, record)
    return record


def death_reason(run: Run, launch: dict) -> str:
    """Why a launch without an ending in the record is over: `stopped` when the
    host's record of an operator's stop names the launch's container, else
    `container_died`, also for a launch whose container is not known. Nothing in
    the run directory counts."""
    container = launch_container(run, launch)
    if container is None:
        return "container_died"
    stop = read_operator_stop(Path(run.state_dir) / "control" / run.run_id, run.run_id)
    if stop is None or stop.get("container") != container:
        return "container_died"
    return "stopped"


@dataclass(frozen=True)
class Added:
    """What `add_launch` wrote, for `set_container` and `take_back`."""

    launch: str
    ended: str | None  # the launch whose ending it wrote


def add_launch(store: Store, reg: Registry, run: Run, offset: int, *,
               now: datetime | None = None) -> Added:
    """Add the launch that is about to `docker run`, with `offset` the size of
    the record, and in the same write end the launch before it if nothing has.
    Call it with the run's launch lock held."""
    at = _format_time(now or _now())
    record = store.run_file(run)
    if record is None:
        # a run that was launched before has that launch in host.json
        host = read_document(run_directory(run), "host.json")
        record = {"launches": [] if host is None else [first_launch(run)]}
    launches = record["launches"]
    ended = None
    if launches:
        previous = launches[-1]
        if (not previous.get("ending")
                and record_ending(run, previous["offset"], offset) is None):
            previous["ending"] = {"reason": death_reason(run, previous), "time": at}
            ended = previous["id"]
    launch = {**_new_launch(offset, None, at), "take": store.launch_lock_takes(run)}
    launches.append(launch)
    reg.write_run(run, record)
    return Added(launch["id"], ended)


def set_container(store: Store, reg: Registry, run: Run, added: Added,
                  container: str) -> None:
    """Note the id of the added launch's container, once `docker run` gave it."""
    record = store.run_file(run)
    if record is None or container_id(container) is None:
        return
    for launch in record["launches"]:
        if launch["id"] == added.launch:
            launch["container"] = container
            reg.write_run(run, record)


def take_back(store: Store, reg: Registry, run: Run, added: Added) -> None:
    """Undo `add_launch` after a failed `docker run`: its launch, and the ending
    it wrote. An ending that was there before stays."""
    record = store.run_file(run)
    if record is None:
        return
    launches = [launch for launch in record["launches"] if launch["id"] != added.launch]
    for launch in launches:
        if launch["id"] == added.ended:
            launch.pop("ending", None)
    reg.write_run(run, {**record, "launches": launches})
    if not launches:
        reg.drop_run(run)


def _name_of(run: Run) -> str | None:
    """The job container's name under the prefix that the run's config dir
    records, or the default one for a run that records none. None when the
    record is lost or unusable. No setting of this process or of a
    registration counts."""
    namespace = _namespace(run)
    if namespace.prefix is None:
        return None
    return siblings.container_name(run.run_id, namespace.prefix)


def ask_docker(run: Run, launch: dict, env: Mapping[str, str], limit: float,
               started: Callable[[], None] | None = None) -> str:
    """The liveness of the launch's container, asked with a registration's
    docker settings. A launch whose container id is not known is asked about by
    the name under the run's own label prefix (`_name_of`); where that is not
    known docker is not asked. `started` is called once the docker command
    runs."""
    from . import main as cli  # which imports this module

    name = launch_container(run, launch) or _name_of(run)
    if name is None:
        return cli.CONTAINER_LIVENESS_UNKNOWN
    try:
        return cli._container_liveness(
            name, strict=True, docker=env.get("RALPHD_DOCKER") or "docker",
            env=dict(env), timeout=limit, started=started)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return cli.CONTAINER_LIVENESS_UNKNOWN


class DockerWatch:
    """The looks at docker that find the death of a run's latest launch.

    A death takes two looks, at least `gap` seconds apart, that both find the
    container exited or absent, with no byte added to the record between the two
    answers. A look that finds the record grown is the first one again. A look
    during which the launch lock was taken, or the latest launch changed, counts
    as neither.
    The first look is remembered here only, so a new watch starts over."""

    def __init__(self, store: Store, *, gap: float = LOOK_GAP_S,
                 limit: float = DOCKER_LIMIT_S,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = _now) -> None:
        self.store = store
        self.gap = gap
        self.limit = limit
        self._clock = clock
        self._now = now
        # by run key: the launch's id, when it was seen dead, the record's size then
        self._seen: dict[str, tuple[str, float, int]] = {}

    def look(self, run: Run, env: Mapping[str, str]) -> bool:
        """One look at the latest launch of `run`, with the settings `env` of a
        registration. True when it wrote the launch's death into the run file."""
        with self.store.try_share_launch_lock(run) or nullcontext() as hold:
            launch = None if hold is None else self._open_launch(run)
            if launch is None:
                self._seen.pop(run.key, None)
                return False
            takes = hold.takes()
            asked = self._clock()
            # Held until docker is started, so that no look begins during a
            # `resume`, and not while it answers, so that no `resume` waits for it.
            answer = ask_docker(run, launch, env, self.limit, hold.release)
        # A look is noted as of its answer, size and time alike: a line written while
        # docker was answering is growth for this look, and not again for the next.
        size = record_size(run_directory(run))
        with self.store.try_share_launch_lock(run) or nullcontext() as hold:
            latest = None
            if hold is not None and hold.takes() == takes:
                latest = self._open_launch(run)
            if latest is None or latest["id"] != launch["id"]:
                self._seen.pop(run.key, None)
                return False
            # still under the lock: no launch begins before the death is written
            return self._count(run, launch["id"], answer, asked, size)

    def _count(self, run: Run, launch_id: str, answer: str, asked: float,
               size: int) -> bool:
        """Note what a look found. True when it wrote the launch's death."""
        from . import main as cli

        if answer not in (cli.CONTAINER_EXITED, cli.CONTAINER_ABSENT):
            self._seen.pop(run.key, None)
            return False
        seen = self._seen.get(run.key)
        if seen is None or seen[0] != launch_id or seen[2] != size:
            self._seen[run.key] = (launch_id, self._clock(), size)
            return False
        if asked - seen[1] < self.gap:
            return False
        self._seen.pop(run.key, None)
        return self._write_death(run, launch_id)

    def _open_launch(self, run: Run) -> dict | None:
        """The latest launch if docker is to be asked about it: it has no ending
        yet. Call it with the run's launch lock held."""
        record = self.store.run_file(run)
        if record is None or not record["launches"]:
            return None
        launch = record["launches"][-1]
        if (launch.get("ending") or run_gone(run)
                or record_ending(run, launch["offset"]) is not None):
            return None
        return launch

    def _write_death(self, run: Run, launch_id: str) -> bool:
        with self.store.registry() as reg:
            record = self.store.run_file(run)
            if record is None or not record["launches"]:
                return False
            launch = record["launches"][-1]
            if (launch["id"] != launch_id or launch.get("ending")
                    or self.store.launch_lock_held(run)):
                return False
            launch["ending"] = {"reason": death_reason(run, launch),
                                "time": _format_time(self._now())}
            reg.write_run(run, record)
        return True
