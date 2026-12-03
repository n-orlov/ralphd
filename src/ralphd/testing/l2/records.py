"""What the harness writes down: JSON lines, one per event, with every string passed through the
placement's redaction (hosts and published addresses become placement keys). The same line goes
to the ``ralphd.l2`` logger, so a log grep and a record grep see the same text."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable

log = logging.getLogger("ralphd.l2")


def scrub(value, redact: Callable[[str], str]):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {redact(str(k)): scrub(v, redact) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [scrub(v, redact) for v in value]
    return value


class Records:
    def __init__(self, redact: Callable[[str], str] | None = None, path: str | None = None):
        self._redact = redact or (lambda s: s)
        self.path = path if path is not None else os.environ.get("RALPHD_L2_RECORDS") or None
        self.events: list[dict] = []
        self._lock = threading.Lock()

    def emit(self, event: str, **fields) -> dict:
        rec = scrub({"t": round(time.time(), 3), "event": event, **fields}, self._redact)
        line = json.dumps(rec, sort_keys=True)
        with self._lock:
            self.events.append(rec)
            if self.path:
                with open(self.path, "a") as fh:
                    fh.write(line + "\n")
        log.info("%s", line)
        return rec

    def text(self) -> str:
        return "\n".join(json.dumps(e, sort_keys=True) for e in self.events)
