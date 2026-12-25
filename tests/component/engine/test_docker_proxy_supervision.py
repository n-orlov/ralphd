"""The engine supervises the docker proxy and writes what it reports (PRD A.3).

The engine is `amain()`, run in this process with scripted hats, and idles once its job is over, so
each test acts on a running engine from a coroutine of its own. The proxy is the real module, or a
stub command in a process of its own; the clock of the restarts is a fake one.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys

from ralphd import siblings
from ralphd.engine import docker_access
from ralphd.engine import main as main_mod
from ralphd.engine.state import RunDir
from tests.component.engine.test_docker_proxy_engine import Box, _connect, _state_of, _stub, box  # noqa: F401
from tests.docker_proxy_rig import BOUND_S, Stream
from tests.event_wait import scaled

#: A proxy that answers every request with its own pid. It records the descriptors it started with,
#: and writes the lines of ``say`` on the reporting pipe.
STUB = """
import json, os, socket, sys
held = {{}}
for name in os.listdir("/proc/self/fd"):
    try:
        held[name] = os.readlink("/proc/self/fd/" + name)
    except FileNotFoundError:
        pass  # the listing's own
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
with open({out!r} + "/held-%d.json" % os.getpid(), "w") as out:
    json.dump({{"held": held, "args": args}}, out)
for line in {say!r}:
    os.write(int(args["--report-fd"]), line.encode() + b"\\n")
listener = socket.socket(fileno=int(args["--listen-fd"]))
while True:
    client, _ = listener.accept()
    with client:
        request = b""
        while b"\\r\\n\\r\\n" not in request and (data := client.recv(4096)):
            request += data
        client.sendall(b"HTTP/1.1 400 Stub\\r\\nContent-Length: %d\\r\\n\\r\\n%d"
                       % (len(str(os.getpid())), os.getpid()))
"""


class Timer:
    def __init__(self, due, call, args):
        self.due, self.call, self.args, self.cancelled = due, call, args, False

    def cancel(self):
        self.cancelled = True


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.timers: list[Timer] = []
        self.armed = asyncio.Event()

    def time(self) -> float:
        return self.now

    def call_later(self, delay, call, *args) -> Timer:
        timer = Timer(self.now + delay, call, args)
        self.timers.append(timer)
        self.armed.set()
        return timer

    def advance(self, seconds: float) -> None:
        self.now += seconds
        for timer in [t for t in self.timers if t.due <= self.now]:
            self.timers.remove(timer)
            if not timer.cancelled:
                timer.call(*timer.args)


class Idle:
    """A running engine whose job is over, and what a test can wait for."""

    def __init__(self, box: Box):
        self.box = box
        job = box.cfg / "job.yaml"
        job.write_text(json.dumps({**json.loads(job.read_text()), "on_complete": "idle"}))
        self.written = asyncio.Event()
        real_emit = RunDir.emit
        idle = self

        def emit(run, type_, **data):
            event = real_emit(run, type_, **data)
            idle.written.set()
            return event

        box.monkeypatch.setattr(RunDir, "emit", emit)

    async def events(self, type_: str, count: int = 1) -> list[dict]:
        """The events of one type, once there are ``count``."""
        while len(found := self.box.events(type_)) < count:
            self.written.clear()
            await asyncio.wait_for(self.written.wait(), scaled(BOUND_S))
        return found

    def run(self, act) -> int:
        """Run the engine, call ``act`` once it idles, then end it as a stopped container does."""

        async def drive():
            idling = asyncio.Event()

            class Seen(logging.Handler):
                def emit(self, record):
                    if record.getMessage().startswith("idling"):
                        idling.set()

            seen, logger = Seen(), logging.getLogger("ralphd")
            level = logger.level
            logger.addHandler(seen)
            logger.setLevel(logging.INFO)
            engine = asyncio.create_task(main_mod.amain())
            waited = asyncio.create_task(idling.wait())
            try:
                await asyncio.wait({engine, waited}, timeout=scaled(60.0),
                                   return_when=asyncio.FIRST_COMPLETED)
                assert idling.is_set(), engine.done() and engine.result()
                await act()
                os.kill(os.getpid(), signal.SIGTERM)  # the engine's own handler
                return await asyncio.wait_for(engine, scaled(60.0))
            finally:
                logger.removeHandler(seen)
                logger.setLevel(level)
                waited.cancel()
                engine.cancel()

        return asyncio.run(drive())


def _served_by(path) -> int:
    """The pid of the stub that answers at ``path``."""
    with _connect(path) as client:
        stream = Stream(client)
        stream.send(b"OPTIONS * HTTP/1.1\r\nHost: docker\r\n\r\n")
        return int(stream.message()[1])


def _stub_proxy(box: Box, say: tuple = ()) -> FakeClock:
    _stub(box, STUB.format(out=str(box.home), say=list(say)))
    clock = FakeClock()
    box.monkeypatch.setattr(docker_access, "_clock", lambda: clock)
    return clock


def test_a_killed_proxy_is_replaced_on_the_same_socket(box):
    _stub_proxy(box)
    idle = Idle(box)

    async def act():
        first = await asyncio.to_thread(_served_by, box.socket)
        inode = box.socket.lstat().st_ino
        assert box.events("docker_proxy.restarted") == []

        os.kill(first, signal.SIGKILL)
        await idle.events("docker_proxy.restarted")

        second = await asyncio.to_thread(_served_by, box.socket)
        assert second != first and second == box.spawned[-1].pid
        assert box.socket.lstat().st_ino == inode
        assert len(box.spawned) == 2
        assert [e["exitStatus"] for e in box.events("docker_proxy.restarted")] == [-signal.SIGKILL]

    assert idle.run(act) == 0
    assert _state_of(box.socket) == "ECONNREFUSED"  # gone with the engine
    assert len(box.spawned) == 2 and len(box.events("docker_proxy.restarted")) == 1


def test_a_proxy_that_keeps_dying_is_replaced_ever_later(box):
    clock = _stub_proxy(box)
    idle = Idle(box)

    async def kill_and_wait_for_the_timer() -> float:
        clock.armed.clear()
        box.spawned[-1].kill()
        await asyncio.wait_for(clock.armed.wait(), scaled(BOUND_S))
        return clock.timers[-1].due - clock.now

    async def act():
        await asyncio.to_thread(_served_by, box.socket)
        box.spawned[-1].kill()
        await idle.events("docker_proxy.restarted")  # the first: at once
        delays = []
        for restarts in range(2, 9):
            delays.append(await kill_and_wait_for_the_timer())
            clock.advance(delays[-1] - 0.5)
            assert len(box.spawned) == restarts, "replaced before its time"
            clock.advance(0.5)
            assert len(box.spawned) == restarts + 1
        assert delays == [1, 2, 4, 8, 16, 30, 30]
        assert len(box.events("docker_proxy.restarted")) == 8

        clock.advance(docker_access.STEADY_S)  # this one lasted: its death is answered at once
        box.spawned[-1].kill()
        await idle.events("docker_proxy.restarted", 9)

        assert await kill_and_wait_for_the_timer() == 1  # and the engine stops with this one due

    assert idle.run(act) == 0
    assert [t.cancelled for t in clock.timers] == [True]
    clock.advance(1000.0)
    assert len(box.spawned) == 10 and _state_of(box.socket) == "ECONNREFUSED"


def test_a_replacement_that_cannot_be_run_is_tried_again(box):
    clock = _stub_proxy(box)
    idle = Idle(box)

    async def act():
        await asyncio.to_thread(_served_by, box.socket)
        spawn = subprocess.Popen

        def refuse(*args, **kwargs):
            raise OSError("no more processes")

        box.monkeypatch.setattr(subprocess, "Popen", refuse)
        box.spawned[-1].kill()
        await asyncio.wait_for(clock.armed.wait(), scaled(BOUND_S))
        assert box.events("docker_proxy.restarted") == []

        box.monkeypatch.setattr(subprocess, "Popen", spawn)
        clock.advance(1.0)

        assert len(box.events("docker_proxy.restarted")) == 1
        assert await asyncio.to_thread(_served_by, box.socket) == box.spawned[-1].pid

    assert idle.run(act) == 0


def test_the_proxy_holds_the_listening_socket_and_the_pipe_and_nothing_else(box):
    _stub_proxy(box)
    idle = Idle(box)
    real_listen, listeners = docker_access._listen, []

    def listen(path, group):
        listeners.append(real_listen(path, group))
        return listeners[-1]

    box.monkeypatch.setattr(docker_access, "_listen", listen)

    async def act():
        await asyncio.to_thread(_served_by, box.socket)
        box.spawned[-1].kill()
        await idle.events("docker_proxy.restarted")
        await asyncio.to_thread(_served_by, box.socket)
        listening = f"socket:[{os.fstat(listeners[0].fileno()).st_ino}]"
        for process in box.spawned:  # the first and its replacement
            found = json.loads((box.home / f"held-{process.pid}.json").read_text())
            held, args = found["held"], found["args"]
            pipe = held[args["--report-fd"]]
            assert pipe.startswith("pipe:["), held
            assert held == {"0": "/dev/null", "1": "/dev/null", "2": pipe,
                            args["--report-fd"]: pipe, args["--listen-fd"]: listening}

    with open(box.cfg / "prd.md") as other:
        os.set_inheritable(other.fileno(), True)  # a descriptor that a careless spawn hands on
        assert idle.run(act) == 0
    assert len(listeners) == 1


def test_a_report_becomes_an_event_with_the_route_and_nothing_of_the_body(box):
    idle = Idle(box)
    body_text, label_value = "body-7f3a91c2", "label-5d0be844"
    create = json.dumps({
        "Image": "x", "Cmd": [body_text], "Labels": {"mine": label_value},
        "HostConfig": {"Binds": ["/var/run/docker.sock:/var/run/docker.sock"]}}).encode()

    def post(path: str) -> bytes:
        with _connect(box.socket) as client:
            stream = Stream(client)
            stream.send(f"POST {path} HTTP/1.1\r\nHost: docker\r\n"
                        f"Content-Length: {len(create)}\r\n\r\n".encode() + create)
            return stream.message()[0].split(b"\r\n")[0]

    async def act():
        for path in ("/v1.44/containers/create", "/v1.44/services/create"):
            assert await asyncio.to_thread(post, path) == b"HTTP/1.1 200 OK"

        events = await idle.events("docker_proxy.unlabelled", 2)

        assert [{k: v for k, v in e.items() if k not in ("id", "ts", "type")} for e in events] == [
            {"route": "/containers/create", "reason": "socket_mount"}, {"route": "/services/create"}]

    assert idle.run(act) == 0

    written = (box.run_dir / "events.jsonl").read_text()
    assert "/services/create" in written
    assert body_text not in written and label_value not in written
    sent = b"".join(box.daemon.requests)  # the daemon got both: the test sent what it claims
    assert body_text.encode() in sent and label_value.encode() in sent


def test_the_engine_takes_only_the_reports_it_knows_from_the_pipe(box, caplog):
    _stub_proxy(box, say=(
        json.dumps({"event": "state", "data": {"state": "succeeded", "from": "the-pipe"}}),
        "Traceback: the proxy's own output",
        json.dumps({"event": "docker_proxy.unlabelled", "data": ["not a mapping"]}),
        json.dumps({"event": "docker_proxy.unlabelled",
                    "data": {"route": "/libpod/" + "a" * 2000, "body": "from-the-pipe"}}),
    ))
    idle = Idle(box)

    async def act():
        events = await idle.events("docker_proxy.unlabelled")
        assert set(events[0]) == {"id", "ts", "type", "route"}
        assert events[0]["route"] == ("/libpod/" + "a" * 2000)[:512]

    assert idle.run(act) == 0

    written = (box.run_dir / "events.jsonl").read_text()
    assert "from-the-pipe" not in written and "the-pipe" not in written
    assert len(box.events("docker_proxy.unlabelled")) == 1
    assert "Traceback: the proxy's own output" in caplog.text


def test_the_proxy_answers_through_the_reap_the_completion_command_and_idling(box):
    found: dict[str, str] = {}
    box.monkeypatch.setenv("RALPHD_HOST_RUN_DIR", "/srv/runs/r-proxy")

    def docker(argv):
        found["reap"] = _state_of(box.socket)
        return subprocess.CompletedProcess(argv, 0, "", "")

    box.monkeypatch.setattr(siblings, "docker_runner", lambda: docker)
    probe = box.home / "probe.py"
    probe.write_text(
        "import socket\n"
        "client = socket.socket(socket.AF_UNIX)\n"
        f"client.connect({str(box.socket)!r})\n"
        "client.sendall(b'OPTIONS * HTTP/1.1\\r\\nHost: docker\\r\\n\\r\\n')\n"
        "open('answered', 'wb').write(client.recv(12))\n")
    idle = Idle(box)
    job = box.cfg / "job.yaml"
    job.write_text(json.dumps({**json.loads(job.read_text()),
                               "on_complete_cmd": f"cd {box.home} && {sys.executable} {probe}"}))

    async def act():
        found["command"] = (box.home / "answered").read_text()
        found["idle"] = await asyncio.to_thread(_state_of, box.socket)

    assert idle.run(act) == 0

    assert found == {"reap": "answers", "command": "HTTP/1.1 400", "idle": "answers"}
    assert [e["state"] for e in box.events("siblings.reaped")] == ["succeeded"]
    assert _state_of(box.socket) == "ECONNREFUSED"
    assert [p.poll() is not None for p in box.spawned] == [True]
