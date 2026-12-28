"""The command line of ``python -m ralphd.dist.client``."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any, NoReturn

from ralphd.dist.client import connection, contexts, selection, session
from ralphd.dist.client.failure import DONE, REFUSED, USAGE, Failed

PROG = "python -m ralphd.dist.client"
# where argparse's messages repeat what was given: all of it up to the choices there are
_QUOTED = re.compile(r"(unrecognized arguments|invalid choice|ignored explicit argument)\b.*?(?=$| \(choose from)", re.DOTALL)


class _Parser(argparse.ArgumentParser):
    """No option is taken by a part of its name, and what is not understood is not said again: it may be
    a token that was given as an argument."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs, allow_abbrev=False)

    def error(self, message: str) -> NoReturn:
        super().error(_QUOTED.sub(r"\1", message))


def parser() -> argparse.ArgumentParser:
    top = _Parser(prog=PROG)
    top.add_argument("--controller", help="a URL or a context's name")
    top.add_argument("--token-file", help="the file that holds the token")
    verbs = top.add_subparsers(dest="verb", required=True)

    context = verbs.add_parser("context", help="the controllers this user knows")
    does = context.add_subparsers(dest="does", required=True)
    add = does.add_parser("add")
    add.add_argument("name")
    add.add_argument("--url", required=True)
    add.add_argument("--ca-file")
    add.add_argument("--token-file", dest="context_token_file")
    for word in ("use", "rm"):
        does.add_parser(word).add_argument("name")
    does.add_parser("ls").add_argument("--json", action="store_true")

    verbs.add_parser("whoami", help="who the credential is").add_argument("--json", action="store_true")
    return top


def main(argv: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        args = parser().parse_args(list(argv))
    except SystemExit as ended:  # argparse has said why, or printed its help
        return ended.code if isinstance(ended.code, int) else USAGE
    try:
        if args.verb == "context":
            _context(env, args)
        else:
            _whoami(env, args)
    except Failed as failed:
        print(f"ralphd client: {failed}", file=sys.stderr)
        return failed.code
    except OSError as error:
        print(f"ralphd client: {error}", file=sys.stderr)
        return USAGE
    return DONE


def _whoami(env: Mapping[str, str], args: argparse.Namespace) -> None:
    target = selection.select(env, args.controller, args.token_file)
    asking = session.Session(env, target)
    try:
        who = asking.get("/api/v1/whoami")
    finally:
        asking.close()
    if args.json:
        print(json.dumps(who))
    else:
        print(f"{who.get('name')} ({who.get('role')}), {who.get('id')}")


def _context(env: Mapping[str, str], args: argparse.Namespace) -> None:
    if args.controller is not None or args.token_file is not None:
        raise Failed(USAGE, "`context` takes no --controller and no --token-file before it")
    if args.does == "ls":
        _listed(contexts.load(env), args.json)
        return
    name = contexts.check_name(args.name)
    with contexts.editing(env) as store:
        if args.does == "add":
            if name in store.contexts:
                raise Failed(REFUSED, f"there is a context {name}: `context rm` it first")
            to = connection.address(args.url)
            if args.ca_file is not None and to.scheme != "https":
                raise Failed(USAGE, f"a CA file for {to}, which uses no TLS")
            ca_file, token_file = (
                None if path is None else os.path.abspath(path) for path in (args.ca_file, args.context_token_file)
            )
            store.contexts[name] = contexts.Context(args.url, ca_file, token_file)
            return
        if name not in store.contexts:
            raise Failed(USAGE, f"there is no context {name}")
        if args.does == "use":
            store.current = name
        else:
            del store.contexts[name]
            store.current = None if store.current == name else store.current


def _listed(store: contexts.Store, as_json: bool) -> None:
    if as_json:
        held = [{"name": name, **asdict(one)} for name, one in sorted(store.contexts.items())]
        print(json.dumps({"current": store.current, "contexts": held}))
        return
    for name, one in sorted(store.contexts.items()):
        more = "".join(
            f"  {key}={value}" for key, value in asdict(one).items() if key != "url" and value is not None
        )
        print(f"{'*' if name == store.current else ' '} {name}  {one.url}{more}")
