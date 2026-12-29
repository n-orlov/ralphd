"""A seeded, frame-level fault proxy between the two ends of a link.

A `FrameProxy` carries whole frames between a worker end and a controller end. Each end is a `Sink`
(`frame`, `eof`, `closed`); `open` joins two of them in a `Link`, and whoever holds the link calls
`send(sender, data)` for each frame and `close(sender)` when an end drops its connection. The proxy
does no I/O and keeps frames opaque, so it serves in-process components and, through
`ralphd.testing.distfake.relay`, real websockets.

`set_mode` puts a fault on the links of one `name` (or all) in one direction (`sender`, or both):

  pass        restore: forget the faults in scope, deliver what a stall or a reorder kept (in
              order, respectively shuffled), end a cut, and cut the links a black hole swallowed from
  drop        lose the frame; the link stays up
  duplicate   deliver the frame twice
  reorder     keep `window` frames, then deliver them in another order
  delay       keep the frame for `seconds` of the clock (a `(low, high)` pair is drawn from the
              seed), or until `release` when `seconds` is None; `pass` leaves it where it is
  cut         end the links now, telling the ends in `notify`, and refuse `open` until `pass` or
              `seconds` of the clock; frames sent on a cut link are lost
  stall       keep the link up and hold everything, a peer's close and end of stream included
  blackhole   keep the link up and swallow everything, a peer's close included
  half-close  `sender` sends nothing more: its peer gets the end of the stream after what was sent,
              and the other direction stays open

`drop`, `duplicate`, `reorder` and `delay` are rules: `match` (a predicate over the frame, such as
`of_type("event_ack")`), `count` and `probability` narrow them, and the first rule that takes a frame
decides it. What a rule lets through still meets a stall or a black hole.

`pass` lifts the faults set for the same `sender` and `name` as its own, or all of them when it
names neither.

Every frame the proxy still has (delayed, stalled or awaiting a reorder) is listed by `held()`, and
`release` delivers one now, on the link it was sent on, whatever has happened to that link since: a
cut, or a newer link of the same name (`Link.superseded`). A timed delay that falls due does the
same. A cut that leaves an end out of `notify` leaves that end half-open, so a held frame released to
it arrives on the superseded link.

All chance (a probability, a shuffle, a drawn delay) comes from `seed`, which is logged, so the same
seed and the same calls give the same deliveries.
"""

from __future__ import annotations

import logging
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from ralphd.dist.protocol import codec, frames
from ralphd.dist.protocol.clock import Clock, Timer

LOG = logging.getLogger(__name__)

SENDERS: tuple[str, ...] = (frames.WORKER, frames.CONTROLLER)
MODES: tuple[str, ...] = ("pass", "drop", "duplicate", "reorder", "delay", "cut", "stall", "blackhole", "half-close")
_RULE_MODES = ("drop", "duplicate", "reorder", "delay")

Data = str | bytes
Match = Callable[[Data], bool]


class Sink(Protocol):
    """One end of a link, as the proxy delivers to it."""

    def frame(self, data: Data) -> None: ...

    def eof(self) -> None:
        """The peer sends nothing more; this end can still send."""

    def closed(self) -> None:
        """The link is gone."""


class LinkRefused(ConnectionError):
    """`open` while the link is cut."""


def of_type(*types: str) -> Match:
    """A `match` for the frames of these types; bytes that are no frame match nothing."""

    def match(data: Data) -> bool:
        try:
            value = codec.decode(data)
        except codec.CodecError:
            return False
        return isinstance(value, dict) and value.get("type") in types

    return match


# a frame of the opening, which comes before what a schedule or a rule for every frame acts on
of_opening = of_type(*frames.OPENING_TYPES)


def peer_of(sender: str) -> str:
    return frames.CONTROLLER if sender == frames.WORKER else frames.WORKER


@dataclass(eq=False)
class Held:
    """A frame the proxy still has. `why` is `delay`, `stall` or `reorder`."""

    link: Link
    sender: str
    data: Data
    why: str
    timer: Timer | None = None


@dataclass(frozen=True)
class Lost:
    """A frame that will never arrive. `why` is `drop`, `blackhole` or `down`."""

    link: Link
    sender: str
    data: Data
    why: str


@dataclass(eq=False)
class Rule:
    mode: str
    sender: str | None
    name: str | None
    match: Match | None
    remaining: int | None
    probability: float
    window: int
    seconds: float | tuple[float, float] | None
    applied: int = 0
    buffers: dict[tuple[Link, str], list[Held]] = field(default_factory=dict)


@dataclass(eq=False)
class _Outage:
    """A standing `stall`, `blackhole` or `cut`."""

    mode: str
    sender: str | None
    name: str | None
    timer: Timer | None = None


def _covers(sender: str | None, name: str | None, link: Link, direction: str) -> bool:
    return sender in (None, direction) and name in (None, link.name)


class Link:
    """One connection of the node `name`; `number` counts every link the proxy opened, from 1."""

    def __init__(self, proxy: FrameProxy, name: str, number: int, worker: Sink, controller: Sink) -> None:
        self.proxy = proxy
        self.name = name
        self.number = number
        self.sinks: dict[str, Sink] = {frames.WORKER: worker, frames.CONTROLLER: controller}
        self.down = False  # cut or closed: nothing more is sent on it
        self.ended: set[str] = set()  # senders that send nothing more (half-closed or gone)
        self.gone: set[str] = set()  # ends that dropped their connection themselves
        self._stalled: dict[str, deque[Held | str]] = {sender: deque() for sender in SENDERS}

    def __repr__(self) -> str:
        return f"<Link {self.number} {self.name}>"

    @property
    def superseded(self) -> bool:
        """A newer link of the same name has been opened."""
        return self.proxy.latest(self.name) is not self

    def send(self, sender: str, data: Data) -> None:
        self.proxy._send(self, sender, data)

    def close(self, sender: str) -> None:
        """The `sender` end dropped its connection (a close, or an error)."""
        self.proxy._close(self, sender)


class FrameProxy:
    def __init__(self, *, seed: int | None = None, clock: Clock | None = None) -> None:
        self.seed = random.SystemRandom().randrange(2**32) if seed is None else seed
        LOG.info("frame proxy seed %d", self.seed)
        self.clock = clock
        self.links: list[Link] = []
        self.lost: list[Lost] = []
        self._random = random.Random(self.seed)
        self._rules: list[Rule] = []
        self._outages: list[_Outage] = []
        self._held: list[Held] = []
        self._deliveries: deque[Callable[[], object]] = deque()
        self._delivering = False

    # ----- links -------------------------------------------------------------------------------

    def open(self, name: str, worker: Sink, controller: Sink) -> Link:
        if self.refuses(name):
            raise LinkRefused(f"the link of {name} is cut")
        link = Link(self, name, len(self.links) + 1, worker, controller)
        self.links.append(link)
        return link

    def refuses(self, name: str) -> bool:
        """Whether a cut stands for `name`."""
        return any(outage.mode == "cut" and outage.name in (None, name) for outage in self._outages)

    def latest(self, name: str) -> Link | None:
        return next((link for link in reversed(self.links) if link.name == name), None)

    def held(self) -> list[Held]:
        """The frames the proxy still has, oldest first."""
        return list(self._held)

    def release(self, held: Held) -> None:
        """Deliver one held frame now, on the link it was sent on."""
        if held not in self._held:
            raise ValueError("that frame is not held")
        self._forget(held)
        self._deliver(held.link, held.sender, held.data)
        self._run()

    # ----- modes -------------------------------------------------------------------------------

    def set_mode(
        self,
        mode: str,
        *,
        sender: str | None = None,
        name: str | None = None,
        match: Match | None = None,
        count: int | None = None,
        probability: float = 1.0,
        window: int | None = None,
        seconds: float | tuple[float, float] | None = None,
        notify: tuple[str, ...] | None = None,
    ) -> Rule | None:
        """Apply `mode` (see the module doc). Returns the rule for a frame-rule mode, else None."""
        if mode not in MODES:
            raise ValueError(f"unknown mode {mode!r}")
        if sender not in (None, *SENDERS):
            raise ValueError(f"unknown sender {sender!r}")
        given = {
            "match": match is not None,
            "count": count is not None,
            "probability": probability != 1.0,
            "window": window is not None,
            "seconds": seconds is not None,
            "notify": notify is not None,
        }
        takes = set()
        if mode in _RULE_MODES:
            takes = {"match", "count", "probability"}
        takes |= {"reorder": {"window"}, "delay": {"seconds"}, "cut": {"seconds", "notify"}}.get(mode, set())
        extra = sorted(option for option, present in given.items() if present and option not in takes)
        if extra:
            raise ValueError(f"mode {mode!r} takes no {', '.join(extra)}")
        if seconds is not None and self.clock is None:
            raise ValueError("a time needs a clock")

        if mode in _RULE_MODES:
            if window is not None and window < 2:
                raise ValueError("a reorder window holds at least 2 frames")
            rule = Rule(mode, sender, name, match, count, probability, window or 3, seconds)
            self._rules.append(rule)
            return rule
        if mode == "pass":
            self._restore(sender, name)
        elif mode == "cut":
            if sender is not None:
                raise ValueError("a cut ends both directions")
            self._cut(name, seconds, SENDERS if notify is None else notify)
        elif mode == "half-close":
            if sender is None:
                raise ValueError("half-close needs a sender")
            for link in self._live(name):
                if sender not in link.ended:
                    self._flush_buffers(link, sender)
                    link.ended.add(sender)
                    self._signal(link, sender, "eof")
        else:
            self._outages.append(_Outage(mode, sender, name))
        self._run()
        return None

    # ----- the path of a frame -----------------------------------------------------------------

    def _send(self, link: Link, sender: str, data: Data) -> None:
        if sender not in SENDERS:
            raise ValueError(f"unknown sender {sender!r}")
        if link.down or sender in link.ended or peer_of(sender) in link.gone:
            self.lost.append(Lost(link, sender, data, "down"))
            return
        rule = self._rule_for(link, sender, data)
        if rule is None:
            self._transmit(link, sender, data)
        elif rule.mode == "drop":
            self.lost.append(Lost(link, sender, data, "drop"))
        elif rule.mode == "duplicate":
            self._transmit(link, sender, data)
            self._transmit(link, sender, data)
        elif rule.mode == "delay":
            self._delay(link, sender, data, rule.seconds)
        else:
            buffer = rule.buffers.setdefault((link, sender), [])
            buffer.append(self._hold(link, sender, data, "reorder"))
            if len(buffer) >= rule.window:
                self._shuffle_out(rule, (link, sender))
        if rule is not None and rule.remaining == 0 and rule.mode == "reorder":
            for key in [key for key in rule.buffers if not key[0].down]:
                self._shuffle_out(rule, key)
        self._run()

    def _rule_for(self, link: Link, sender: str, data: Data) -> Rule | None:
        for rule in self._rules:
            if rule.remaining == 0 or not _covers(rule.sender, rule.name, link, sender):
                continue
            if rule.match is None and of_opening(data):
                continue  # a rule for every frame is for the link's: a match names one of the opening
            if rule.match is not None and not rule.match(data):
                continue
            if rule.probability < 1.0 and self._random.random() >= rule.probability:
                continue
            rule.applied += 1
            if rule.remaining is not None:
                rule.remaining -= 1
            return rule
        return None

    def _outage(self, link: Link, sender: str) -> str | None:
        modes = {o.mode for o in self._outages if o.mode != "cut" and _covers(o.sender, o.name, link, sender)}
        return "blackhole" if "blackhole" in modes else "stall" if modes else None

    def _transmit(self, link: Link, sender: str, data: Data) -> None:
        # the opening passes a stall and a black hole: what they take is the link's, from its `hello` on
        outage = None if of_opening(data) else self._outage(link, sender)
        if outage == "blackhole":
            self.lost.append(Lost(link, sender, data, "blackhole"))
        elif outage == "stall":
            link._stalled[sender].append(self._hold(link, sender, data, "stall"))
        else:
            self._deliver(link, sender, data)

    def _signal(self, link: Link, sender: str, signal: str) -> None:
        """Carry `sender`'s end of stream (`eof`) or lost connection (`closed`) to its peer."""
        if peer_of(sender) in link.gone:
            return
        outage = self._outage(link, sender)
        if outage == "stall":
            link._stalled[sender].append(signal)
        elif outage is None:
            self._deliveries.append(getattr(link.sinks[peer_of(sender)], signal))

    def _deliver(self, link: Link, sender: str, data: Data) -> None:
        sink = link.sinks[peer_of(sender)]
        self._deliveries.append(lambda: sink.frame(data))

    def _run(self) -> None:
        # a sink may send from inside a delivery: that frame waits its turn, so order holds
        if self._delivering:
            return
        self._delivering = True
        try:
            while self._deliveries:
                self._deliveries.popleft()()
        finally:
            self._delivering = False

    # ----- custody -----------------------------------------------------------------------------

    def _hold(self, link: Link, sender: str, data: Data, why: str) -> Held:
        held = Held(link, sender, data, why)
        self._held.append(held)
        return held

    def _forget(self, held: Held) -> None:
        self._held.remove(held)
        if held.timer is not None:
            held.timer.cancel()
        queue = held.link._stalled[held.sender]
        if held in queue:
            queue.remove(held)
        for rule in self._rules:
            buffer = rule.buffers.get((held.link, held.sender), [])
            if held in buffer:
                buffer.remove(held)

    def _delay(self, link: Link, sender: str, data: Data, seconds: float | tuple[float, float] | None) -> None:
        held = self._hold(link, sender, data, "delay")
        if seconds is None:
            return
        if isinstance(seconds, tuple):
            seconds = self._random.uniform(*seconds)

        def due() -> None:
            # on time it travels like any frame, so a stall or a black hole then in force takes it
            self._forget(held)
            self._transmit(link, sender, data)
            self._run()

        assert self.clock is not None
        held.timer = self.clock.call_later(seconds, due)

    def _shuffle_out(self, rule: Rule, key: tuple[Link, str]) -> None:
        kept = rule.buffers.pop(key, [])
        order = list(range(len(kept)))
        while len(order) > 1 and order == sorted(order):
            self._random.shuffle(order)
        for index in order:
            self._held.remove(kept[index])
            self._transmit(*key, kept[index].data)

    def _flush_buffers(self, link: Link, sender: str) -> None:
        for rule in self._rules:
            if (link, sender) in rule.buffers:
                self._shuffle_out(rule, (link, sender))

    # ----- ends and outages --------------------------------------------------------------------

    def _live(self, name: str | None) -> list[Link]:
        return [link for link in self.links if not link.down and name in (None, link.name)]

    def _close(self, link: Link, sender: str) -> None:
        if link.down or sender in link.gone:
            return
        link.gone.add(sender)
        link.ended.add(sender)
        if peer_of(sender) in link.gone:
            link.down = True
            return
        self._flush_buffers(link, sender)
        self._signal(link, sender, "closed")
        self._run()

    def _end(self, link: Link, notify: tuple[str, ...]) -> None:
        link.down = True
        for end in notify:
            if end not in link.gone:
                self._deliveries.append(link.sinks[end].closed)

    def _cut(self, name: str | None, seconds: float | None, notify: tuple[str, ...]) -> None:
        if any(end not in SENDERS for end in notify):
            raise ValueError(f"notify names ends of a link: {notify!r}")
        if isinstance(seconds, tuple):
            seconds = self._random.uniform(*seconds)
        outage = _Outage("cut", None, name)
        self._outages.append(outage)
        if seconds is not None:
            assert self.clock is not None
            outage.timer = self.clock.call_later(seconds, lambda: self._outages.remove(outage))
        for link in self._live(name):
            self._end(link, notify)

    def _restore(self, sender: str | None, name: str | None) -> None:
        def in_scope(one: Rule | _Outage) -> bool:
            return sender in (None, one.sender) and name in (None, one.name)

        lifted = [outage for outage in self._outages if in_scope(outage)]
        self._outages = [outage for outage in self._outages if outage not in lifted]
        for outage in lifted:
            if outage.timer is not None:
                outage.timer.cancel()
        # what a black hole swallowed is gone for good, so its links cannot resume mid-stream
        for link in self._live(None):
            if any(o.mode == "blackhole" and any(_covers(o.sender, o.name, link, s) for s in SENDERS) for o in lifted):
                self._end(link, SENDERS)
        for link in [link for link in self.links if not link.down]:
            for direction, queue in link._stalled.items():
                if self._outage(link, direction) is not None:
                    continue
                while queue:
                    item = queue.popleft()
                    if isinstance(item, Held):
                        self._held.remove(item)
                        if peer_of(direction) in link.gone:
                            self.lost.append(Lost(link, direction, item.data, "down"))
                        else:
                            self._deliver(link, direction, item.data)
                    elif peer_of(direction) not in link.gone:
                        self._deliveries.append(getattr(link.sinks[peer_of(direction)], item))
        dropped = [rule for rule in self._rules if in_scope(rule)]
        self._rules = [rule for rule in self._rules if rule not in dropped]
        for rule in dropped:
            for key in list(rule.buffers):
                if not key[0].down:
                    self._shuffle_out(rule, key)
