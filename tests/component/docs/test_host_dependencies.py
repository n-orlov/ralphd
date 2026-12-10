"""The agent contract (steer 007, docs/ci.md "The agent contract"): a CI agent offers a docker daemon,
a docker CLI, git and a POSIX sh, and nothing else. Every script the Jenkinsfile runs on the agent
(through an `sh` step, or through another ci/*.sh a host script calls) is therefore a POSIX sh script
whose command words are all on one short documented list. Whatever else it needs (python, pip, uv, a
JRE, jq, bash) runs inside a container through the lane wrapper (ci/jenkins-lane.sh) or its thin
sibling (ci/jenkins-step.sh), whose text after `--` is the container's command and is not the
agent's.

The guard derives the host-run scripts from the Jenkinsfile and reads every command word in them
with a small shell scanner. It fails closed: a word that is not on the list is an offence, and so is
a command word the scanner cannot read (a computed word, an `eval`, a construct it does not model).
The planted cases below put each tool back, in a scratch copy of the tree, and show the guard turn red
for it on the host and stay green for the same command through a wrapper.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

# The documented host-allowed list (docs/ci.md "The agent contract" repeats it, and a test below
# holds the two equal). docker and git are the agent's own tools; the POSIX utilities are the few the
# scripts use (file handling, text filtering, ids); the builtins are the POSIX sh's own commands.
HOST_TOOLS = ("docker", "git")
POSIX_UTILITIES = ("awk", "basename", "cat", "chmod", "cp", "df", "dirname", "grep", "head", "id", "ls",
                   "mkdir", "mv", "rm", "sed", "sleep", "tr", "uname")
SH_BUILTINS = (":", "[", "break", "cd", "command", "continue", "echo", "exit", "export", "kill", "printf",
               "pwd", "read", "return", "set", "sh", "shift", "trap", "true", "wait")
HOST_ALLOWED = frozenset((*HOST_TOOLS, *POSIX_UTILITIES, *SH_BUILTINS))
# The wrappers that run a command inside a container: the text after their `--` is the container's.
WRAPPERS = ("ci/jenkins-lane.sh", "ci/jenkins-step.sh")
# A container the agent starts runs a command, so outside the two wrappers it is an offence: the
# wrappers fix the image, the lane uid and the read-only wheelhouse, an ad-hoc `docker run` fixes
# none of them. The docker subcommands that start one, and the one script the wrappers cannot serve
# (with why). The subcommand is read fail-closed: a computed one, or a global option before it,
# is an offence too.
DOCKER_STARTS = {"run", "exec", "start"}
DOCKER_RUN_OUTSIDE_THE_WRAPPERS = {
    "ci/jenkins-reap.sh": "chowns the workspace back to the agent as root (--user 0:0); the "
                          "wrappers run only as the lane uid 1000:1000",
}
CONTROL_KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}"}
END_KEYWORDS = {"fi", "done", "esac"}


class Unreadable(Exception):
    """A construct the scanner does not model: reported as an offence, never skipped."""


@dataclass
class Word:
    raw: str
    literal: str | None  # the unquoted text, None when the word expands something
    subs: list[str] = field(default_factory=list)  # command substitutions inside it, as text


@dataclass
class Command:
    words: list[Word]
    subs: list[str]  # substitutions of its assignments, redirections and non-command words


# --- a small POSIX shell scanner -------------------------------------------------------------------

def _match_close(text: str, start: int) -> int:
    """The index of the `)` closing the `(` at ``start``, quotes and escapes skipped."""
    depth = 0
    i = start
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            i = text.index("'", i + 1) + 1 if "'" in text[i + 1:] else len(text)
            continue
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise Unreadable(f"unbalanced ( in {text[start:start + 40]!r}")


def _subs_in(text: str) -> list[str]:
    """The command substitutions (`$(...)` and backticks) written anywhere in ``text``."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text.startswith("$((", i):
            i = _match_close(text, i + 1) + 1
        elif text.startswith("$(", i):
            end = _match_close(text, i + 1)
            out.append(text[i + 2:end])
            i = end + 1
        elif text[i] == "`":
            end = text.find("`", i + 1)
            if end < 0:
                raise Unreadable("unbalanced backtick")
            out.append(text[i + 1:end])
            i = end + 1
        else:
            i += 1
    return out


def tokenize(text: str) -> list[tuple[str, object]]:
    """Words and operators of ``text``. A word is ('word', Word), an operator ('op', str). Heredoc
    bodies are consumed (their command substitutions kept when the delimiter is unquoted)."""
    tokens: list[tuple[str, object]] = []
    i, n = 0, len(text)
    raw: list[str] = []
    lit: list[str] = []
    subs: list[str] = []
    expands = False
    in_word = False
    pending: list[tuple[str, bool, Word | None]] = []
    heredoc_target = False

    def flush():
        nonlocal raw, lit, subs, expands, in_word, heredoc_target
        if not in_word:
            return
        word = Word("".join(raw), None if expands else "".join(lit), subs)
        if heredoc_target:
            quoted = word.raw != (word.literal or "")
            pending.append((word.literal or "", quoted, word))
            heredoc_target = False
        tokens.append(("word", word))
        raw, lit, subs, expands, in_word = [], [], [], False, False

    while i < n:
        c = text[i]
        if c in " \t":
            flush()
            i += 1
        elif c == "\n":
            flush()
            tokens.append(("op", "\n"))
            i += 1
            for delim, quoted, word in pending:
                body_start = i
                while i < n:
                    end = text.find("\n", i)
                    end = n if end < 0 else end
                    if text[i:end].strip("\t") == delim:
                        body = text[body_start:i]
                        i = min(end + 1, n)
                        if not quoted and word is not None:
                            word.subs.extend(_subs_in(body))
                        break
                    i = end + 1
                else:
                    raise Unreadable(f"heredoc {delim!r} is not closed")
            pending.clear()
        elif c == "#" and not in_word:
            while i < n and text[i] != "\n":
                i += 1
        elif c == "\\":
            if text[i + 1:i + 2] == "\n":
                i += 2
                continue
            in_word = True
            raw.append(text[i:i + 2])
            lit.append(text[i + 1:i + 2])
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise Unreadable("unbalanced '")
            in_word = True
            raw.append(text[i:end + 1])
            lit.append(text[i + 1:end])
            i = end + 1
        elif c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                if text[j] == "\\":
                    j += 2
                elif text.startswith("$(", j) and not text.startswith("$((", j):
                    j = _match_close(text, j + 1) + 1
                elif text[j] == "`":
                    j = text.index("`", j + 1) + 1
                else:
                    j += 1
            if j >= n:
                raise Unreadable('unbalanced "')
            body = text[i + 1:j]
            in_word = True
            raw.append(text[i:j + 1])
            if "$" in body or "`" in body:
                expands = True
                subs.extend(_subs_in(body))
            lit.append(body)
            i = j + 1
        elif c == "$":
            in_word = True
            if text.startswith("$((", i):
                end = _match_close(text, i + 1)
                expands = True
                subs.extend(_subs_in(text[i + 3:end]))
            elif text.startswith("$(", i):
                end = _match_close(text, i + 1)
                expands = True
                subs.append(text[i + 2:end])
            elif text.startswith("${", i):
                depth, end = 0, i + 1
                while end < n:
                    if text[end] == "{":
                        depth += 1
                    elif text[end] == "}":
                        depth -= 1
                        if depth == 0:
                            break
                    end += 1
                else:
                    raise Unreadable("unbalanced ${")
                expands = True
                subs.extend(_subs_in(text[i + 2:end]))
            else:
                m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])", text[i:])
                end = i + (len(m.group(0)) - 1 if m else 0)
                expands = True
            raw.append(text[i:end + 1])
            lit.append(text[i:end + 1])
            i = end + 1
        elif c == "`":
            end = text.find("`", i + 1)
            if end < 0:
                raise Unreadable("unbalanced backtick")
            in_word = True
            expands = True
            subs.append(text[i + 1:end])
            raw.append(text[i:end + 1])
            i = end + 1
        elif c in ";&|()<>":
            if in_word and c in "<>" and "".join(raw).isdigit():
                raw, lit, in_word = [], [], False  # an io number: 2>&1
            else:
                flush()
            two = text[i:i + 2]
            if text[i:i + 3] == "<<-":
                op = "<<-"
            elif two in (";;", "&&", "||", ">>", "<<", ">&", "<&", ">|", "<>"):
                op = two
            else:
                op = c
            if op == "<<<":
                raise Unreadable("here-string")
            tokens.append(("op", op))
            if op in ("<<", "<<-"):
                heredoc_target = True
            i += len(op)
        else:
            in_word = True
            raw.append(c)
            lit.append(c)
            i += 1
    flush()
    if pending:
        raise Unreadable("heredoc without a body")
    return tokens


def _function_names(tokens) -> set[str]:
    names = set()
    for k in range(len(tokens) - 2):
        a, b, c = tokens[k], tokens[k + 1], tokens[k + 2]
        if (a[0] == "word" and b == ("op", "(") and c == ("op", ")")
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", a[1].literal or "")):
            names.add(a[1].literal)
    return names


_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def commands(text: str) -> tuple[list[Command], set[str]]:
    """The simple commands of ``text`` and the function names it defines. Redirection targets,
    `for` and `case` words, case patterns and assignments are not command words; their command
    substitutions still are reported, as the `subs` of the command they sit in."""
    tokens = tokenize(text)
    funcs = _function_names(tokens)
    out: list[Command] = []
    cur: list[Word] = []
    extra: list[str] = []
    case_depth = 0
    expect_pattern = False
    skip_target = False
    k = 0

    def finish():
        nonlocal cur, extra
        words = list(cur)
        while words and (_ASSIGN.match(words[0].raw) or words[0].literal in CONTROL_KEYWORDS | END_KEYWORDS):
            if _ASSIGN.match(words[0].raw):
                extra.extend(words[0].subs)
            words.pop(0)
        if words and words[0].literal in ("for", "case"):
            for w in words:
                extra.extend(w.subs)
            words = []
        if words or extra:
            out.append(Command(words, extra))
        cur, extra = [], []

    while k < len(tokens):
        kind, tok = tokens[k]
        k += 1
        if kind == "word":
            if skip_target:
                extra.extend(tok.subs)
                skip_target = False
                continue
            if expect_pattern:
                extra.extend(tok.subs)
                if tok.literal == "esac":
                    case_depth -= 1
                    expect_pattern = False
                continue
            cur.append(tok)
            if tok.literal == "in" and len(cur) >= 3 and cur[0].literal == "case":
                case_depth += 1
                expect_pattern = True
                finish()
            if tok.literal == "esac" and len(cur) == 1:
                case_depth -= 1
                finish()
            continue
        op = tok
        if op in ("<", ">", ">>", "<<", "<<-", ">&", "<&", ">|", "<>"):
            skip_target = True
        elif expect_pattern:
            if op == ")":
                expect_pattern = False
        elif op == "(" and len(cur) == 1 and cur[0].literal in funcs and k < len(tokens) and tokens[k] == ("op", ")"):
            cur = []
            k += 1
        elif op == ";;":
            finish()
            expect_pattern = case_depth > 0
        else:
            finish()
    finish()
    if skip_target:
        raise Unreadable("a redirection without a target")
    return out, funcs


# --- what runs on the host -----------------------------------------------------------------------

@dataclass
class HostRun:
    scripts: set[str] = field(default_factory=set)
    words: dict[str, set[str]] = field(default_factory=dict)  # command word -> where it is used
    offences: list[str] = field(default_factory=list)
    funcs: dict[str, set[str]] = field(default_factory=dict)  # script -> functions it defines


_SCRIPT_REF = re.compile(r'"?(?:\$\{?here\}?/|\./)?(ci/(?:[A-Za-z0-9_.-]+\.sh|node-health))"?')


def _script_of(word: Word) -> str | None:
    m = _SCRIPT_REF.fullmatch(word.raw)
    return m.group(1) if m else None


def _check(text: str, where: str, root: Path, run: HostRun, queue: list[str], depth: int = 0) -> None:
    if depth > 8:
        run.offences.append(f"{where}: command substitutions nest too deep to read")
        return
    try:
        cmds, funcs = commands(text)
    except (Unreadable, ValueError) as err:
        run.offences.append(f"{where}: cannot read the shell text ({err})")
        return
    run.funcs.setdefault(where, set()).update(funcs)
    for cmd in cmds:
        for sub in cmd.subs + [s for w in cmd.words for s in w.subs]:
            _check(sub, where, root, run, queue, depth + 1)
        if cmd.words:
            _check_command(cmd.words, where, root, run, queue, depth)


def _check_command(words: list[Word], where: str, root: Path, run: HostRun, queue: list[str], depth: int) -> None:
    head = words[0]
    script = _script_of(head)
    if script:
        run.words.setdefault(script, set()).add(where)
        if not (root / script).is_file():
            run.offences.append(f"{where}: runs {script}, which is not a file of the tree")
        elif script not in run.scripts:
            run.scripts.add(script)
            queue.append(script)
        return
    if head.literal is None:
        run.offences.append(f"{where}: the command word {head.raw} is computed, so it cannot be read")
        return
    word = head.literal
    run.words.setdefault(word, set()).add(where)
    if word not in HOST_ALLOWED:
        if word in run.funcs.get(where, set()):
            return
        run.offences.append(f"{where}: {word} is not on the host-allowed list")
        return
    rest = words[1:]
    if word == "docker":
        _check_docker(rest, where, run)
    elif word == "sh":
        if rest and rest[0].literal == "-c" and len(rest) >= 2 and rest[1].literal is not None:
            _check(rest[1].literal, where, root, run, queue, depth + 1)
        elif rest and rest[0].literal is not None and not rest[0].literal.startswith("-") \
                and _script_of(rest[0]):
            _check_command(rest, where, root, run, queue, depth)
        else:
            run.offences.append(f"{where}: sh is run with something other than -c <text> or a ci script")
    elif word == "exec" and rest:
        _check_command([w for w in rest], where, root, run, queue, depth)
    elif word == "command" and rest and rest[0].literal not in ("-v", "-V"):
        _check_command(rest, where, root, run, queue, depth)
    elif word == "trap" and rest and rest[0].literal not in (None, "", "-"):
        _check(rest[0].literal, where, root, run, queue, depth + 1)
    elif word == "trap" and rest and rest[0].literal is None:
        run.offences.append(f"{where}: a trap whose text is computed cannot be read")



def _check_docker(rest: list[Word], where: str, run: HostRun) -> None:
    if not rest:
        return
    sub = rest[0].literal
    if sub is None or sub.startswith("-"):
        run.offences.append(f"{where}: docker's subcommand {rest[0].raw} cannot be read")
        return
    if sub == "container" and len(rest) > 1:
        sub = rest[1].literal
    if (sub is None or sub in DOCKER_STARTS) and where not in WRAPPERS \
            and where not in DOCKER_RUN_OUTSIDE_THE_WRAPPERS:
        run.offences.append(f"{where}: starts a container with docker {sub} outside "
                            f"ci/jenkins-lane.sh and ci/jenkins-step.sh")


# --- the Jenkinsfile's sh steps ---------------------------------------------------------------------

def groovy_tokens(text: str) -> list[tuple[str, str]]:
    """Groovy source as (kind, text): str (the literal's value, or the literal with each ${..} or
    $name interpolation as `@`), id, num, op or nl. Comments are dropped."""
    out: list[tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\n":
            out.append(("nl", "\n"))
            i += 1
        elif c in " \t\r":
            i += 1
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
        elif text.startswith("/*", i):
            i = text.index("*/", i) + 2
        elif text.startswith("'''", i) or text.startswith('"""', i):
            q = text[i:i + 3]
            end = text.index(q, i + 3)
            out.append(("str", text[i + 3:end]))
            i = end + 3
        elif c in "'\"":
            j, buf = i + 1, []
            while j < n and text[j] != c:
                if text[j] == "\\":
                    nxt = text[j + 1]
                    buf.append({"n": "\n", "t": "\t"}.get(nxt, nxt))
                    j += 2
                elif c == '"' and text[j] == "$":
                    if text[j + 1:j + 2] == "{":
                        depth, j = 0, j + 1
                        while j < n:
                            depth += text[j] == "{"
                            depth -= text[j] == "}"
                            j += 1
                            if depth == 0:
                                break
                    else:
                        m = re.match(r"\$[A-Za-z_][A-Za-z0-9_.]*", text[j:])
                        j += len(m.group(0)) if m else 1
                    buf.append("@")
                else:
                    buf.append(text[j])
                    j += 1
            out.append(("str", "".join(buf)))
            i = j + 1
        elif c.isalpha() or c == "_":
            m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", text[i:])
            out.append(("id", m.group(0)))
            i += len(m.group(0))
        elif c.isdigit():
            m = re.match(r"\d+(\.\d+)?", text[i:])
            out.append(("num", m.group(0)))
            i += len(m.group(0))
        else:
            out.append(("op", c))
            i += 1
    return out


def _balanced(tokens, k: int) -> int:
    """The index just past the bracket group that opens at tokens[k]."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    depth = 0
    for j in range(k, len(tokens)):
        if tokens[j][0] == "op" and tokens[j][1] in pairs:
            depth += 1
        elif tokens[j][0] == "op" and tokens[j][1] in pairs.values():
            depth -= 1
            if depth == 0:
                return j + 1
    raise Unreadable("unbalanced bracket in the Jenkinsfile")


class Groovy:
    """Just enough of a Jenkinsfile to read what an `sh` step runs: string literals joined by `+`,
    a name bound once to such an expression, and a method whose `return`s are such expressions. An
    expression it cannot read is an offence, and so is a non-literal first command word."""

    def __init__(self, text: str):
        self.tokens = groovy_tokens(text)
        self._active: set[str] = set()
        self.defs: dict[str, list[int]] = {}
        self.methods: dict[str, int] = {}
        for k, (kind, tok) in enumerate(self.tokens):
            if kind == "id" and tok == "def" and k + 3 < len(self.tokens):
                name = self.tokens[k + 1]
                after = self.tokens[k + 2]
                if name[0] == "id" and after == ("op", "="):
                    self.defs.setdefault(name[1], []).append(k + 3)
                elif name[0] == "id" and after == ("op", "("):
                    self.methods[name[1]] = k + 2

    def expression(self, k: int, *, in_parens: bool) -> tuple[list[str], int]:
        """The strings the expression starting at token k can be, and the index after it."""
        terms: list[list[str]] = []
        expect_term = True
        depth_stop = {",", ")"} if in_parens else set()
        while k < len(self.tokens):
            kind, tok = self.tokens[k]
            if kind == "nl":
                nxt = next((t for t in self.tokens[k + 1:] if t[0] != "nl"), ("op", ""))
                if expect_term or nxt == ("op", "+"):
                    k += 1
                    continue
                break
            if kind == "op" and tok in depth_stop and not expect_term:
                break
            if kind == "op" and tok == ";" or (kind == "op" and tok == "}" and not expect_term):
                break
            if expect_term:
                if kind == "str":
                    terms.append([tok])
                    k += 1
                elif kind == "id":
                    j = k + 1
                    while j < len(self.tokens) and (self.tokens[j] == ("op", ".") or self.tokens[j][0] == "id"
                                                    and self.tokens[j - 1] == ("op", ".")):
                        j += 1
                    called = None
                    if j < len(self.tokens) and self.tokens[j] == ("op", "(") and j == k + 1:
                        called = tok
                    while j < len(self.tokens) and self.tokens[j][0] == "op" and self.tokens[j][1] in "([":
                        j = _balanced(self.tokens, j)
                        while j + 1 < len(self.tokens) and self.tokens[j] == ("op", ".") \
                                and self.tokens[j + 1][0] == "id":
                            j += 2
                    terms.append(self._resolve(tok, called, j == k + 1))
                    k = j
                elif kind == "num":
                    terms.append([tok])
                    k += 1
                elif kind == "op" and tok == "(":
                    end = _balanced(self.tokens, k)
                    terms.append(["@"])
                    k = end
                else:
                    raise Unreadable(f"unreadable Groovy term {tok!r}")
                expect_term = False
            else:
                if (kind, tok) == ("op", "+"):
                    expect_term = True
                    k += 1
                    if self.tokens[k:k + 1] == [("op", "=")]:
                        k += 1
                else:
                    raise Unreadable(f"unreadable Groovy operator {tok!r}")
        out = [""]
        for term in terms:
            out = [a + b for a in out for b in term]
            if len(out) > 16:
                raise Unreadable("an expression with too many forms to read")
        return out, k

    def _resolve(self, name: str, called: str | None, bare: bool) -> list[str]:
        if name in self._active:
            return ["@"]  # a name defined in terms of itself is not a literal
        self._active.add(name)
        try:
            return self._resolve_once(name, called, bare)
        finally:
            self._active.discard(name)

    def _resolve_once(self, name: str, called: str | None, bare: bool) -> list[str]:
        if called and called in self.methods:
            start = self.methods[called]
            end = _balanced(self.tokens, start)
            body_end = _balanced(self.tokens, end)
            forms: list[str] = []
            try:
                for j in range(end, body_end):
                    if self.tokens[j] == ("id", "return"):
                        got, _ = self.expression(j + 1, in_parens=False)
                        forms.extend(got)
            except Unreadable:
                forms = []
            return forms or ["@"]  # a value that is not a string literal: a word that starts nothing
        if bare and len(self.defs.get(name, [])) == 1:
            try:
                got, _ = self.expression(self.defs[name][0], in_parens=False)
                return got
            except Unreadable:
                pass
        return ["@"]

    def sh_steps(self) -> tuple[list[str], list[str]]:
        """The text of every `sh` step, and the offences for steps that cannot be read."""
        steps, bad = [], []
        for k, (kind, tok) in enumerate(self.tokens):
            if kind != "id" or tok != "sh" or (k and self.tokens[k - 1] == ("op", ".")):
                continue
            nxt = self.tokens[k + 1] if k + 1 < len(self.tokens) else ("nl", "")
            if nxt[0] in ("nl", "op") and nxt != ("op", "("):
                if nxt[0] == "op" and nxt[1] in "=.,)":
                    continue
            try:
                if nxt == ("op", "("):
                    start, in_parens = k + 2, True
                    close = _balanced(self.tokens, k + 1)
                    for j in range(k + 2, close):
                        if self.tokens[j] == ("id", "script") and self.tokens[j + 1] == ("op", ":"):
                            start = j + 2
                            break
                elif nxt == ("id", "script") and self.tokens[k + 2] == ("op", ":"):
                    start, in_parens = k + 3, False
                elif nxt[0] in ("str", "id"):
                    start, in_parens = k + 1, False
                else:
                    continue
                forms, _ = self.expression(start, in_parens=in_parens)
            except (Unreadable, IndexError) as err:
                bad.append(f"Jenkinsfile: an sh step at token {k} cannot be read ({err})")
                continue
            steps.extend(forms)
        return steps, bad


def host_run(root: Path) -> HostRun:
    """Everything the Jenkinsfile runs on an agent, found from its `sh` steps through the ci
    scripts they run, and the offences in it."""
    run = HostRun()
    queue: list[str] = []
    groovy = Groovy((root / "Jenkinsfile").read_text())
    steps, bad = groovy.sh_steps()
    run.offences.extend(bad)
    for text in steps:
        if text.lstrip().startswith("@"):
            run.offences.append(f"Jenkinsfile: an sh step starts with a computed word: {text!r}")
            continue
        _check(text, "Jenkinsfile", root, run, queue)
    while queue:
        script = queue.pop()
        body = (root / script).read_text()
        try:
            run.funcs[script] = commands(body)[1]
        except (Unreadable, ValueError):
            pass  # _check reports it
        _check(body, script, root, run, queue)
    return run


# --- the tests -----------------------------------------------------------------------------------

def _tree(tmp_path: Path) -> Path:
    """A scratch copy of what the guard reads: the Jenkinsfile and every ci script."""
    root = tmp_path / "tree"
    (root / "ci").mkdir(parents=True)
    shutil.copy(REPO / "Jenkinsfile", root / "Jenkinsfile")
    for path in (*(REPO / "ci").glob("*.sh"), REPO / "ci" / "node-health"):
        shutil.copy(path, root / "ci" / path.name)
    return root


def _append(root: Path, script: str, text: str) -> None:
    path = root / script
    path.write_text(path.read_text().rstrip("\n") + "\n" + text + "\n")


def test_the_host_run_scripts_are_the_ones_the_jenkinsfile_reaches():
    run = host_run(REPO)
    assert {"ci/jenkins-reap.sh", "ci/jenkins-wheelhouse.sh", "ci/jenkins-images.sh",
            "ci/jenkins-plan.sh", "ci/jenkins-risky.sh", "ci/jenkins-coverage.sh",
            "ci/jenkins-report.sh", "ci/jenkins-arm64-image.sh", "ci/jenkins-arm64-worker.sh",
            "ci/jenkins-lane.sh", "ci/jenkins-step.sh", "ci/node-health"} <= run.scripts, sorted(run.scripts)
    # what runs inside the lane's or a step's container is not the agent's
    assert not {"ci/jenkins-tier.sh", "ci/jenkins-lane-entry.sh", "ci/jenkins-venv.sh"} & run.scripts


def test_every_command_word_the_host_runs_is_on_the_documented_list():
    run = host_run(REPO)
    assert run.offences == []
    for word, where in run.words.items():
        assert word in HOST_ALLOWED or word.startswith("ci/") or any(
            word in run.funcs.get(w, ()) for w in where), (word, where)


def test_a_container_is_started_only_by_the_wrappers_and_the_named_exception():
    """No host-run script starts a container of its own where a wrapper can serve, and the one
    exception still exists, still runs on the agent and still starts one (no stale entry)."""
    assert host_run(REPO).offences == []
    run = host_run(REPO)
    for script in DOCKER_RUN_OUTSIDE_THE_WRAPPERS:
        assert script in run.scripts, f"{script} is excepted but the Jenkinsfile does not reach it"
        root_less = HostRun()
        _check((REPO / script).read_text(), "planted-elsewhere", REPO, root_less, [])
        assert any("starts a container" in o for o in root_less.offences), (
            f"{script} is excepted but starts no container")
    assert set(DOCKER_RUN_OUTSIDE_THE_WRAPPERS) == {"ci/jenkins-reap.sh"}


def test_the_list_has_no_entry_nothing_uses():
    run = host_run(REPO)
    unused = sorted(HOST_ALLOWED - set(run.words) - {"sh"})
    assert unused == [], f"{unused} are on the host-allowed list and no host script uses them: shrink it"


def test_the_list_in_the_test_is_the_list_in_the_docs():
    text = (REPO / "docs" / "ci.md").read_text()
    section = text[text.index("## The agent contract"):]
    section = section.split("\n## ", 1)[0] if "\n## " in section[5:] else section
    documented = {}
    for label, members in (("Tools", HOST_TOOLS), ("POSIX utilities", POSIX_UTILITIES),
                           ("Shell builtins", SH_BUILTINS)):
        m = re.search(rf"^\*\*{re.escape(label)}:\*\* (.+)$", section, re.M)
        assert m, f"docs/ci.md's agent contract has no `**{label}:**` line"
        documented[label] = set(re.findall(r"`([^`]+)`", m.group(1)))
        assert documented[label] == set(members), (label, documented[label] ^ set(members))
    assert "git" in section and "docker" in section


# Planted cases: a command put into a host script of a scratch copy turns the guard red, and the same
# command through a wrapper does not.
RED = [
    ("python3", "python3 -c 'print(1)'"),
    ("python", "python ci/shard_plan.py"),
    ("pip", "pip install requests"),
    ("uv", "uv pip install x"),
    ("bash-c", "bash -c 'true'"),
    ("bash-script", "bash ci/jenkins-tier.sh x"),
    ("jq", "jq .a x.json"),
    ("curl", "curl -fsS https://example.invalid/x"),
    ("java", "java -version"),
    ("node", "node x.js"),
    ("an-unknown-command", "frobnicate --now"),
    ("env-prefix", "env python3 -V"),
    ("xargs", "echo x | xargs echo"),
    ("find", "find . -name x"),
    ("sudo", "sudo true"),
    ("a-computed-word", 'tool=python3; "$tool" -V'),
    ("a-computed-word-by-substitution", "$(echo python3) -V"),
    ("eval", 'eval "$cmd"'),
    ("source", ". ./x.sh"),
    ("python-in-a-substitution", 'x=$(python3 -V)'),
    ("python-in-a-quoted-substitution", 'echo "$(python3 -V)"'),
    ("python-in-backticks", "echo `python3 -V`"),
    ("python-after-an-assignment", "FOO=1 python3 -V"),
    ("python-in-a-condition", "if python3 -V; then :; fi"),
    ("python-in-a-loop", "while python3 -V; do :; done"),
    ("python-after-a-pipe", "echo x | python3 -"),
    ("python-after-and", "true && python3 -V"),
    ("python-in-a-group", "{ python3 -V; }"),
    ("python-in-a-subshell", "(python3 -V)"),
    ("python-in-a-case-arm", 'case "$1" in x) python3 -V ;; esac'),
    ("python-in-a-function", "f() { python3 -V; }\nf"),
    ("python-after-exec", "exec python3 -V"),
    ("python-after-command", "command python3 -V"),
    ("python-in-sh-c", "sh -c 'python3 -V'"),
    ("python-in-a-trap", "trap 'python3 -V' EXIT"),
    ("sh-run-with-a-computed-text", 'sh -c "$text"'),
    ("python-in-a-redirect-target", "echo x > $(python3 -V)"),
    ("python-in-a-heredoc-substitution", "cat <<EOF\n$(python3 -V)\nEOF"),
    ("a-here-string", "cat <<< x"),
    ("python-in-a-for-list", "for x in $(python3 -V); do :; done"),
    ("python-in-a-default", 'echo "${x:-$(python3 -V)}"'),
    ("an-unbalanced-quote", "echo 'x"),
    ("python-in-an-ad-hoc-docker-run", 'docker run --rm "$PY_IMAGE" python3 -V'),
    ("bash-in-an-ad-hoc-docker-run-as-the-agent", 'docker run --rm --user "$(id -u):$(id -g)" "$PY_IMAGE" bash -c true'),
    ("an-ad-hoc-docker-container-run", 'docker container run --rm "$PY_IMAGE" pip install x'),
    ("an-ad-hoc-docker-exec", 'docker exec "$cid" python3 -V'),
    ("an-ad-hoc-docker-start", 'docker start -a "$cid"'),
    ("a-computed-docker-subcommand", 'docker "$sub" "$PY_IMAGE" python3 -V'),
    ("a-docker-global-option-before-run", 'docker --context x run "$PY_IMAGE" python3 -V'),
    ("python-through-a-wrapper-that-runs-it-on-the-host", "ci/jenkins-step.sh planted \"$(python3 -V)\" -- true"),
]
GREEN = [
    ("python-in-a-step", 'ci/jenkins-step.sh planted "$PY_IMAGE" -- python3 -c \'print(1)\''),
    ("pip-in-a-step", 'ci/jenkins-step.sh planted "$PY_IMAGE" -- pip install requests'),
    ("bash-in-a-step", 'ci/jenkins-step.sh planted "$PY_IMAGE" -- bash -c true'),
    ("jq-in-a-step", 'ci/jenkins-step.sh planted "$PY_IMAGE" -- jq .a x.json'),
    ("an-unknown-command-in-a-step", 'ci/jenkins-step.sh planted "$PY_IMAGE" -- frobnicate --now'),
    ("python-in-a-lane", 'ci/jenkins-lane.sh planted 1 "$PY_IMAGE" --cpus=2 -- python3 -c \'print(1)\''),
    ("jq-in-a-lane", 'ci/jenkins-lane.sh planted 1 "$PY_IMAGE" -- jq .a x.json'),
    ("python-in-a-step-through-here", '"$here/ci/jenkins-step.sh" planted "$PY_IMAGE" -- python3 -V'),
    ("docker-that-starts-no-container", 'docker ps -aq --filter "label=x"; docker image inspect "$PY_IMAGE"'),
    ("only-allowed-words", "printf '%s\\n' x | sed s/x/y/ | awk '{print}' | head -n 1"),
    ("a-function-of-the-script", "f() { echo x; }\nf"),
    ("a-case-statement", 'case "$1" in a|b) echo ab ;; *) echo other ;; esac'),
    ("a-quoted-command-name-in-text", "echo 'python3 and jq and bash are only text'"),
    ("a-comment", "# python3 -V"),
    ("a-heredoc-body", "cat <<'EOF'\npython3 -V\nEOF"),
]


@pytest.mark.parametrize("name,line", RED, ids=[r[0] for r in RED])
def test_a_tool_put_back_on_the_host_turns_the_guard_red(tmp_path, name, line):
    root = _tree(tmp_path)
    assert host_run(root).offences == [], "the scratch copy is not clean before the plant"
    _append(root, "ci/jenkins-plan.sh", line)
    assert host_run(root).offences, f"{line!r} on the host did not turn the guard red"


@pytest.mark.parametrize("name,line", GREEN, ids=[g[0] for g in GREEN])
def test_the_same_tool_run_through_the_wrapper_is_not_an_offence(tmp_path, name, line):
    root = _tree(tmp_path)
    _append(root, "ci/jenkins-plan.sh", line)
    assert host_run(root).offences == [], line


def test_a_planted_sh_step_in_the_jenkinsfile_is_read_too(tmp_path):
    root = _tree(tmp_path)
    text = (root / "Jenkinsfile").read_text()
    anchor = "    sh 'git clean -ffdxq'\n"
    assert anchor in text
    for planted, red in (("sh 'python3 x.py'", True), ('sh "jq . x"', True), ("sh 'pip install x'", True),
                         ("sh(returnStdout: true, script: 'bash -c true')", True),
                         ("sh script: 'curl x', returnStatus: true", True),
                         ("sh params.COMMAND", True),
                         ("sh 'ci/jenkins-step.sh planted \"$PY_IMAGE\" -- python3 x.py'", False),
                         ("sh 'ci/jenkins-lane.sh planted 1 \"$PY_IMAGE\" -- jq . x'", False),
                         ("sh 'git status'", False)):
        (root / "Jenkinsfile").write_text(text.replace(anchor, anchor + "    " + planted + "\n", 1))
        assert bool(host_run(root).offences) is red, planted


def test_a_new_host_script_the_jenkinsfile_reaches_is_read_and_one_it_does_not_is_not(tmp_path):
    root = _tree(tmp_path)
    (root / "ci" / "jenkins-new.sh").write_text("#!/bin/sh\npython3 -V\n")
    assert host_run(root).offences == []  # nothing runs it: it is not the agent's
    text = (root / "Jenkinsfile").read_text()
    anchor = "    sh 'git clean -ffdxq'\n"
    (root / "Jenkinsfile").write_text(text.replace(anchor, anchor + "    sh 'ci/jenkins-new.sh'\n", 1))
    assert any("jenkins-new.sh: python3" in o for o in host_run(root).offences)
    (root / "ci" / "jenkins-new.sh").write_text("#!/bin/sh\nci/jenkins-step.sh new \"$PY_IMAGE\" -- python3 -V\n")
    assert host_run(root).offences == []
    # reached through another host script rather than the Jenkinsfile
    (root / "Jenkinsfile").write_text(text)
    _append(root, "ci/jenkins-plan.sh", "ci/jenkins-other.sh")
    (root / "ci" / "jenkins-other.sh").write_text("#!/bin/sh\njq . x\n")
    assert any("jenkins-other.sh: jq" in o for o in host_run(root).offences)


def test_the_scanner_reads_what_the_host_scripts_hold():
    cmds, funcs = commands("f() { echo hi; }\nx=$(uname -m) git clean\nfor a in 1 2; do cat <<'E'\nbody\nE\ndone\n")
    assert funcs == {"f"}
    assert [[w.literal for w in c.words] for c in cmds if c.words] == [["echo", "hi"], ["git", "clean"], ["cat"]]
    assert [s for c in cmds for s in c.subs] == ["uname -m"]


# --- POSIX sh only -------------------------------------------------------------------------------

BASHISMS = [
    (r"\[\[", "[[ ]]"), (r"<<<", "a here-string"), (r"&>", "&>"), (r"\$'", "$'...'"),
    (r"\$\{[A-Za-z_0-9]*(//|\^|,,|:[0-9]|\[|%%%)", "a bash parameter expansion"),
    (r"(^|[;&|{(]\s*)function\s+\w", "the function keyword"), (r"(^|\s)local\s", "local"),
    (r"\bset\s+-[A-Za-z]*o\s+pipefail", "set -o pipefail"), (r"(^|\s)source\s", "source"), (r"(?<!\$)\(\(", "(( ))"), (r"<\(", "process substitution"),
    (r"(^|\s)(declare|typeset|mapfile|readarray|shopt|let)\s", "a bash builtin"),
    (r"(?m)^\s*[A-Za-z_]\w*=\(", "an array"), (r"\$\{[A-Za-z_]\w*\[[@*]\]\}", "an array expansion"),
    (r"\[ [^\]]*==", "== inside [ ]"), (r"(^|[^<])<<<", "a here-string"),
    (r"(?m)^\s*(\w+\s+)*\w+\+=", "+="), (r"\bcp\s+-a\b", "cp -a"), (r"\bstat\s+-c\b", "stat -c"),
    (r"\bmktemp\b", "mktemp"), (r"\bdate\s+\+%s", "date +%s"),
]


def posix_problems(text: str) -> list[str]:
    """What in a host script is not POSIX sh: the shebang, and the bash and GNU habits that dash and
    busybox ash reject or do not have."""
    problems = []
    if text.splitlines()[0] != "#!/bin/sh":
        problems.append(f"the first line is {text.splitlines()[0]!r}, not '#!/bin/sh'")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    code = re.sub(r"'[^']*'", "''", code)
    for pattern, what in BASHISMS:
        if re.search(pattern, code):
            problems.append(what)
    return problems


def _other_shells() -> list[str]:
    """A POSIX shell that is not bash: dash, busybox ash, or /bin/sh when it is neither bash."""
    found = [p for p in (shutil.which("dash"),) if p]
    busybox = shutil.which("busybox")
    if busybox:
        found.append(f"{busybox} ash")
    sh = shutil.which("sh")
    if sh:
        out = subprocess.run([sh, "-c", "echo ${BASH_VERSION:-none}"], capture_output=True, text=True).stdout.strip()
        if out == "none" and not any(Path(f.split()[0]).resolve() == Path(sh).resolve() for f in found):
            found.append(sh)
    return found


def test_every_host_run_script_is_posix_sh_and_parses_under_a_shell_that_is_not_bash():
    run = host_run(REPO)
    assert run.scripts
    for script in sorted(run.scripts):
        text = (REPO / script).read_text()
        assert posix_problems(text) == [], script
        for shell in _other_shells():
            done = subprocess.run([*shell.split(), "-n", str(REPO / script)], capture_output=True, text=True)
            assert done.returncode == 0, f"{script} does not parse under {shell}: {done.stderr}"


@pytest.mark.parametrize("name,text", [
    ("env-bash", "#!/usr/bin/env bash\ntrue\n"),
    ("no-shebang", "true\n"),
    ("double-brackets", "#!/bin/sh\n[[ -n x ]]\n"),
    ("an-array", "#!/bin/sh\na=(1 2)\n"),
    ("pipefail", "#!/bin/sh\nset -euo pipefail\n"),
    ("local", "#!/bin/sh\nf() { local x=1; }\n"),
    ("substitution", "#!/bin/sh\nx=${y//a/b}\n"),
    ("a-here-string", "#!/bin/sh\ncat <<< x\n"),
    ("process-substitution", "#!/bin/sh\ncat <(true)\n"),
    ("function-keyword", "#!/bin/sh\nfunction f { true; }\n"),
    ("cp-a", "#!/bin/sh\ncp -a x y\n"),
    ("stat-c", "#!/bin/sh\nstat -c %g x\n"),
    ("mktemp", "#!/bin/sh\nmktemp -d\n"),
    ("date-seconds", "#!/bin/sh\ndate +%s\n"),
    ("source", "#!/bin/sh\nsource x.sh\n"),
])
def test_a_bash_habit_in_a_host_script_is_caught(name, text):
    assert posix_problems(text), name


def test_a_plain_posix_script_has_no_problem():
    assert posix_problems("#!/bin/sh\nset -eu\nf() { echo \"$1\"; }\ncase $1 in a) f x ;; esac\n") == []


def test_dash_or_busybox_rejects_an_array_so_the_parse_check_can_fail(tmp_path):
    shells = _other_shells()
    assert shells, "no POSIX shell other than bash on this host to run `sh -n` with"
    bad = tmp_path / "bad.sh"
    bad.write_text("#!/bin/sh\na=(1 2)\n")
    for shell in shells:
        assert subprocess.run([*shell.split(), "-n", str(bad)], capture_output=True).returncode != 0, shell
