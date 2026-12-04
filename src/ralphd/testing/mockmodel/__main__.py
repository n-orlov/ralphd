"""``python -m ralphd.testing.mockmodel``: serve the mock model endpoint.

    python -m ralphd.testing.mockmodel serve [--host 127.0.0.1] [--port 0]
        [--scenario NAME_OR_PATH] [--port-file FILE] [--fault KIND[:COUNT]]...

It prints ``mockmodel listening on http://HOST:PORT`` once the socket is bound (and writes the
port to ``--port-file``), then serves until it is signalled. ``--host`` must be a loopback
address or ``localhost``: any other is refused with exit status 2 before a socket is made.
``::1`` binds an IPv6 socket. A bind the host refuses (port in use, IPv6 off) exits 1.
``list`` prints the shared scenario names and ``path`` the shared scenario directory. It needs
no network beyond the loopback socket it binds and no credential. A scenario defaults to
``$MOCKMODEL_SCENARIO``.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys

from ..mockagent import dsl
from .server import FAULTS, MockModel, parse_fault


def main(argv: list[str]) -> int:
    if argv and argv[0] == "list":
        print("\n".join(dsl.list_scenarios()))
        return 0
    if argv and argv[0] == "path":
        print(dsl.SCENARIO_DIR)
        return 0
    ap = argparse.ArgumentParser(prog="python -m ralphd.testing.mockmodel")
    ap.add_argument("command", choices=["serve"])
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--scenario", default=os.environ.get("MOCKMODEL_SCENARIO"))
    ap.add_argument("--port-file")
    ap.add_argument("--fault", action="append", default=[],
                    help=f"queue a fault: one of {', '.join(FAULTS)}, optionally KIND:COUNT")
    args = ap.parse_args(argv)
    try:
        mm = MockModel(args.scenario, args.host, args.port)
        for spec in args.fault:
            kind, _, count = spec.partition(":")
            mm.add_fault(parse_fault({"fault": kind, **({"count": int(count)} if count else {})}))
    except (dsl.ScenarioError, ValueError) as exc:
        print(f"mockmodel: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:                    # e.g. ::1 on a host with IPv6 switched off
        print(f"mockmodel: cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        return 1
    if args.port_file:
        with open(args.port_file, "w") as fh:
            fh.write(str(mm.port))
    print(f"mockmodel listening on {mm.url}", flush=True)
    # Exit from the handler itself. Raising KeyboardInterrupt from it is lost when the signal lands
    # while a finalizer runs ("Exception ignored in ..."), and the server then never stops.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    try:
        mm.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
