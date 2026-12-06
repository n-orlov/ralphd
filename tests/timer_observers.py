"""The in-phase observers of the process interval timer behind the runtime timeout guard (F.3).

`tests/conftest.py` judges each phase (setup, body, teardown) on what happened to pytest-timeout's signal
timer while the phase ran, not only at its ends. The entry points that can change the one SIGALRM slot --
`setitimer`, `alarm`, `signal` and `pthread_sigmask`, as `signal.<name>` and as the `_signal.<name>` they
wrap -- are replaced by observers that report each call's effect to the innermost phase in flight.

There is one set of observers per process, held here rather than in the conftest: a nested in-process
session (`pytester.runpytest_inprocess`) imports `tests.conftest` afresh and pytester drops that import
when the session ends, while this module, imported by the outer session's conftest first, stays. Each
phase frame carries the recorder of the conftest that pushed it, so a nested session's events land on its
own items and the outer session's on its own.

No observer reads its arguments: a selector or a number is whatever object the call passed (an `__index__`
object, an int subclass with its own `__eq__`), so each call's effect is read back from the kernel after
it -- the interval timer's remaining time (`getitimer`), the SIGALRM handler then installed, and whether
the main thread now blocks SIGALRM. A module that bound one of these names before the observers were
installed keeps the plain function, as does a ctypes call: those are not seen.
"""
from __future__ import annotations

import _signal
import signal
import threading


def _genuine(function):
    """The C function itself, should this module ever be imported twice: an observer is never wrapped."""
    return getattr(function, "_ralphd_genuine", function)


REAL_SETITIMER, REAL_ALARM = _genuine(_signal.setitimer), _genuine(_signal.alarm)
REAL_SIGNAL, REAL_PTHREAD_SIGMASK = _genuine(_signal.signal), _genuine(_signal.pthread_sigmask)
_GETSIGNAL, _GETITIMER = _signal.getsignal, _signal.getitimer
_GET_IDENT, _MAIN_IDENT = threading.get_ident, threading.main_thread().ident

# The (recorder, item, phase) frames in flight, innermost last; `recorder(item, phase, kind, remaining)`.
FRAMES: list = []
# >0 while pytest-timeout's own set_timer / cancel_timer hooks run: its arming and cancelling are not
# interference.
PLUGIN_CALLS = [0]


def sigalrm_masked() -> bool:
    """Whether SIGALRM is blocked on the main thread, which runs the timeout handler (read on it only)."""
    return _GET_IDENT() == _MAIN_IDENT and signal.SIGALRM in REAL_PTHREAD_SIGMASK(signal.SIG_BLOCK, ())


def _record(kind: str, remaining: float | None = None) -> None:
    if not FRAMES or PLUGIN_CALLS[0]:
        return
    recorder, item, when = FRAMES[-1]
    recorder(item, when, kind, remaining)


def _record_interval_timer() -> None:
    """The interval timer as it stands after a call that may have set it, from the kernel's reading alone:
    running is an `arm` at the time the kernel says is left, stopped is a cancellation, whatever the call
    asked for (a negative fraction rounds to zero and stops it, and a value that fires at once stops it too,
    while the timeout handler then fires as well)."""
    remaining = _GETITIMER(signal.ITIMER_REAL)[0]
    if remaining > 0:
        _record("arm", remaining)
    else:
        _record("cancelled")


def _same_handler(a, b) -> bool:
    return a is b or (isinstance(a, int) and isinstance(b, int) and a == b)


def observed_setitimer(which, seconds, interval=0.0, /):
    previous = REAL_SETITIMER(which, seconds, interval)
    _record_interval_timer()
    return previous


def observed_alarm(seconds, /):
    previous = REAL_ALARM(seconds)
    _record_interval_timer()
    return previous


def observed_signal(signalnum, handler, /):
    before = _GETSIGNAL(signal.SIGALRM)
    previous = REAL_SIGNAL(signalnum, handler)
    if not _same_handler(_GETSIGNAL(signal.SIGALRM), before):
        _record("displaced")
    return previous


def observed_pthread_sigmask(how, mask, /):
    previous = REAL_PTHREAD_SIGMASK(how, mask)
    if sigalrm_masked():
        _record("masked")
    return previous


for _observer, _real in ((observed_setitimer, REAL_SETITIMER), (observed_alarm, REAL_ALARM),
                         (observed_signal, REAL_SIGNAL), (observed_pthread_sigmask, REAL_PTHREAD_SIGMASK)):
    _observer._ralphd_genuine = _real


def install() -> None:
    """Install the observers once per process. The `signal.signal` and `signal.pthread_sigmask` wrappers
    call their `_signal` functions by name, so they reach the observers without being replaced;
    `setitimer` and `alarm` are the same C functions in both modules, so both names are replaced."""
    if _signal.setitimer is not observed_setitimer:
        _signal.setitimer = signal.setitimer = observed_setitimer
        _signal.alarm = signal.alarm = observed_alarm
        _signal.signal = observed_signal
        _signal.pthread_sigmask = observed_pthread_sigmask
