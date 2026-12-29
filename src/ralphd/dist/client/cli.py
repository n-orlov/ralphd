"""The command line of ``python -m ralphd.dist.client``."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from typing import Any, NoReturn

from ralphd.dist.client import actions, connection, contexts, selection, session, views, writes
from ralphd.dist.client.failure import DONE, INTERRUPTED, REFUSED, USAGE, Failed, Refusal
from ralphd.dist.client.output import Out, one_line

PROG = "python -m ralphd.dist.client"
WRITES = frozenset(
    {"start", "resume", "abort", "steer", "budget", "answer", "rule", "amend", "node", "token"}
)
# where argparse's messages repeat what was given: all of it up to the choices there are
_QUOTED = re.compile(r"(unrecognized arguments|invalid choice|ignored explicit argument)\b.*?(?=$| \(choose from)", re.DOTALL)


class _NeedsEngine(argparse.Action):
    """An option of ``ralphctl`` whose meaning needs the real engine: refused by its name (PRD G.1)."""

    def __init__(self, option_strings: Sequence[str], dest: str, **kwargs: Any) -> None:
        super().__init__(option_strings, dest, **{**kwargs, "help": argparse.SUPPRESS, "default": argparse.SUPPRESS})

    def __call__(self, parser: argparse.ArgumentParser, *_: Any) -> NoReturn:
        parser.error(f"{self.option_strings[0]} is not offered: it needs the real engine")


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
    _reads(verbs)
    _writes(verbs)
    return top


def _count(least: int) -> Callable[[str], int]:
    def read(text: str) -> int:
        if not (text.isascii() and text.isdigit() and len(text) < 10 and int(text) >= least):
            raise argparse.ArgumentTypeError(f"not a whole number from {least}")
        return int(text)

    return read


def _seconds(text: str) -> float:
    try:
        found = float(text)
    except ValueError:
        found = 0.0
    # `+N` tops up a job's wall clock in `ralphctl`: that is not this option's meaning
    if text.startswith("+") or not 0 < found < 10**9:
        raise argparse.ArgumentTypeError("not a number of seconds, which this client waits at most")
    return found


def _refused(made: argparse.ArgumentParser, *options: str) -> None:
    for option in options:
        made.add_argument(option, nargs="*", action=_NeedsEngine)


def _reads(verbs: Any) -> None:
    """The reads. Each takes ``--json``, and ``--raw`` to have a terminal sent what a run produced as
    it is."""
    printed = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    printed.add_argument("--json", action="store_true")
    printed.add_argument("--raw", action="store_true", help="do not escape control characters on a terminal")

    def verb(name: str, says: str, *, of_run: bool = True) -> argparse.ArgumentParser:
        made = verbs.add_parser(name, help=says, parents=[printed])
        if of_run:
            made.add_argument("run_id")
        return made

    runs = verb("runs", "the runs", of_run=False)
    runs.add_argument("--node")
    for option in ("--state", "--sort"):
        runs.add_argument(option, nargs="?", action=_NeedsEngine)
    runs.add_argument("--reverse", nargs=0, action=_NeedsEngine)

    status = verb("status", "one run's status")
    status.add_argument("--wait", action="store_true", help="until the run has its verdict")
    status.add_argument("--timeout", type=_seconds)
    tasks = verb("tasks", "one run's tasks")
    tasks.add_argument("--approach", nargs="?", action=_NeedsEngine)
    tasks.add_argument("--all", nargs=0, action=_NeedsEngine)

    logs = verb("logs", "a run's logs")
    logs.add_argument("--iteration", type=_count(1))
    logs.add_argument("--tail", type=_count(0), help="the last so many lines")
    logs.add_argument("-f", "--follow", action="store_true")

    iteration = verb("iteration", "one iteration's record and log")
    iteration.add_argument("number", type=_count(1))
    iteration.add_argument("--no-log", action="store_true")

    verb("docs", "a run's state documents").add_argument("name", nargs="?")
    verb("cost", "what a run spent")
    artifacts = verb("artifacts", "the files a run left")
    artifacts.add_argument("action", nargs="?", choices=["ls", "show", "pull"], default="ls")
    artifacts.add_argument("name", nargs="?", help="with `show` an artifact's name, with `pull` a directory")
    verb("events", "a run's events")
    verb("nodes", "the nodes", of_run=False)
    audit = verb("audit", "the audit log", of_run=False)
    for option in ("--principal", "--action", "--target"):
        audit.add_argument(option)
    audit.add_argument("--newest", action="store_true", help="newest first")


def _writes(verbs: Any) -> None:
    """The writes (PRD D.2). Each takes ``--request-id`` and ``--timeout``."""
    written = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    written.add_argument("--json", action="store_true")
    written.add_argument("--raw", action="store_true", help="do not escape control characters on a terminal")
    written.add_argument("--request-id", help="of a write whose outcome is unknown, to ask it again")
    written.add_argument("--timeout", type=_seconds, help="seconds that the whole command may take")

    def verb(name: str, says: str, *, of_run: bool = True, under: Any = verbs) -> argparse.ArgumentParser:
        made = under.add_parser(name, help=says, parents=[written])
        if of_run:
            made.add_argument("run_id")
        return made

    start = verb("start", "submit a run", of_run=False)
    start.add_argument("--run-id")
    start.add_argument("--node")
    start.add_argument("--payload", metavar="FILE", help="the job's payload, a JSON object; - is standard input")
    _refused(
        start, "--prd", "--template", "--workspace", "--iterations", "--max-approaches", "--vigilant",
        "--reflect", "--peer-plan-review", "--peer-verdict-gate", "--mid-plan-review",
        "--confirm-last-cure-pass", "--pre-review-gate", "--no-operator-input-needed-pause", "--no-route-tasks",
        "--no-prd-brief", "--model", "--model-for", "--spend-cap", "--spend-cap-approach", "--harness-for",
        "--model-for-tier", "--fast-model", "--model-strategy", "--thinking", "--price-strategy",
        "--notifier-url", "--review-clone-protocol", "--llm", "--billing-payer", "--billing-basis", "--llm-env",
        "--llm-header", "--forward-env", "--env", "--skills", "--creds", "--allow-docker", "--docker-reap",
        "--image", "--base-image", "--dockerfile", "--on-complete", "--on-complete-cmd", "--iteration-timeout",
        "--input-timeout", "--dead-end", "--infra-outage-budget", "--auto-resume", "--no-auto-resume", "--port",
        "--api-bind", "--network", "--api-token", "--on-event", "--no-detach",
    )
    resume = verb("resume", "the next epoch of a run that failed or was aborted")
    resume.add_argument("--payload", metavar="FILE")
    _refused(
        resume, "--iterations", "--approaches", "--iteration-timeout", "--rate-limit-wait", "--dead-end",
        "--workspace", "--no-workspace", "--image", "--default-image", "--llm-header", "--port", "--api-bind",
        "--network", "--allow-docker", "--no-allow-docker", "--docker-reap", "--no-detach",
    )
    _refused(verb("abort", "end a run"), "--reason")

    steer = verb("steer", "send a run's engine guidance")
    steer.add_argument("message", nargs="?")
    steer.add_argument("--file")
    steer.add_argument("--name")
    _refused(steer, "--now", "--list")
    budget = verb("budget", "change a run's budget")
    budget.add_argument("iterations", metavar="+N|N", nargs="?")
    for option in ("--approaches", "--iteration-timeout", "--cure-passes", "--rate-limit-wait", "--input-timeout"):
        budget.add_argument(option)
    for option in ("--spend", "--spend-approach"):
        budget.add_argument(option, action="append")
    answer = verb("answer", "answer the question a run is parked on")
    for option in ("--waive", "--accept"):
        answer.add_argument(option, nargs="+", action="append", metavar="FID")
    answer.add_argument("--cure-rounds", type=_count(0))
    for option in ("--approaches", "--note-file", "--name"):
        answer.add_argument(option)
    _refused(answer, "--secret-handled")
    rule = verb("rule", "record a ruling in answer to a rejection")
    rule.add_argument("--file", required=True)
    rule.add_argument("--name")
    amend = verb("amend", "record a ruling that review must honour")
    amend.add_argument("task_id", nargs="?")
    amend.add_argument("text", nargs="?")
    amend.add_argument("--file")
    amend.add_argument("--status")
    for option in ("--waive", "--wave", "--reopen"):
        amend.add_argument(option, action="store_true")
    _refused(amend, "--list", "--force", "--approach", "--repoint", "--to")

    node = verbs.add_parser("node", help="a node's enrolment and revocation")
    of_node = node.add_subparsers(dest="does", required=True)
    enrol = verb("token", "a token to enrol a node with", of_run=False, under=of_node)
    enrol.add_argument("name")
    enrol.add_argument("--expires-hours", type=_count(1))
    verb("revoke", "revoke a node's key", of_run=False, under=of_node).add_argument("name")

    token = verbs.add_parser("token", help="the API's tokens")
    of_token = token.add_subparsers(dest="does", required=True)
    create = verb("create", "make a token", of_run=False, under=of_token)
    create.add_argument("name")
    create.add_argument("--role", required=True)
    create.add_argument("--action", action="append", help="one the token is narrowed to")
    create.add_argument("--expires-days", type=_count(1))
    verb("ls", "the tokens", of_run=False, under=of_token)
    verb("revoke", "revoke a token", of_run=False, under=of_token).add_argument("id")

    remove = verbs.add_parser("rm", help="not offered")
    remove.add_argument("run_id", nargs="?")
    for option in ("--yes", "--force"):
        remove.add_argument(option, action="store_true")


def main(argv: Sequence[str], env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        asked = parser()
        args = asked.parse_args(list(argv))
        if args.verb == "rm":
            asked.error("`rm` is not offered until v1.0-c: nothing deletes a run")
    except SystemExit as ended:  # argparse has said why, or printed its help
        return ended.code if isinstance(ended.code, int) else USAGE
    try:
        if args.verb == "context":
            _context(env, args)
        elif args.verb == "whoami":
            _whoami(env, args)
        elif args.verb in WRITES:
            return _write(env, args)
        else:
            return _read(env, args)
    except Refusal as refused:
        if getattr(args, "json", False):
            Out().document(refused.document)
        print(f"ralphd client: {one_line(str(refused))}", file=sys.stderr)
        return refused.code
    except Failed as failed:
        print(f"ralphd client: {one_line(str(failed))}", file=sys.stderr)
        return failed.code
    except KeyboardInterrupt:
        return INTERRUPTED
    except BrokenPipeError:  # whoever read the output has left
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return DONE
    except OSError as error:
        print(f"ralphd client: {error}", file=sys.stderr)
        return USAGE
    return DONE


def _session(env: Mapping[str, str], args: argparse.Namespace) -> session.Session:
    target = selection.select(env, args.controller, args.token_file)
    return session.Session(env, target)


def _whoami(env: Mapping[str, str], args: argparse.Namespace) -> None:
    asking = _session(env, args)
    try:
        who = asking.get("/api/v1/whoami")
    finally:
        asking.close()
    if args.json:
        print(json.dumps(who))
    else:
        print(f"{who.get('name')} ({who.get('role')}), {who.get('id')}")


def _write(env: Mapping[str, str], args: argparse.Namespace) -> int:
    asking = _session(env, args)
    # before anything is read: what a file or standard input takes to end is part of the command's time
    asking.connection.within(writes.DEFAULT_TIMEOUT if args.timeout is None else args.timeout)
    try:
        return actions.perform(asking, Out(raw=args.raw), args)
    finally:
        asking.close()


def _read(env: Mapping[str, str], args: argparse.Namespace) -> int:
    asking = _session(env, args)
    out = Out(raw=args.raw)
    try:
        if args.verb == "runs":
            views.runs(asking, out, args.node, args.json)
        elif args.verb == "status":
            if args.timeout is not None:
                asking.connection.within(args.timeout)
            if args.wait:
                return views.wait(asking, out, args.run_id, args.json)
            views.status(asking, out, args.run_id, args.json)
        elif args.verb == "tasks":
            views.tasks(asking, out, args.run_id, args.json)
        elif args.verb == "logs":
            return views.logs(
                asking, out, args.run_id, iteration=args.iteration, tail=args.tail, following=args.follow,
                as_json=args.json,
            )
        elif args.verb == "iteration":
            views.iteration(asking, out, args.run_id, args.number, no_log=args.no_log, as_json=args.json)
        elif args.verb == "docs":
            views.docs(asking, out, args.run_id, args.name, args.json)
        elif args.verb == "cost":
            views.cost(asking, out, args.run_id, args.json)
        elif args.verb == "artifacts":
            views.artifacts(asking, out, args.run_id, args.action, args.name, args.json)
        elif args.verb == "events":
            views.events(asking, out, args.run_id, args.json)
        elif args.verb == "nodes":
            views.nodes(asking, out, args.json)
        else:
            _audit(asking, out, args)
    finally:
        asking.close()
    return DONE


def _audit(asking: session.Session, out: Out, args: argparse.Namespace) -> None:
    given = vars(args)
    query = {name: given[name] for name in ("principal", "action", "target") if given[name] is not None}
    if args.newest:
        query["order"] = "newest"
    views.audit(asking, out, query, args.json)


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
