"""Tokens through a kill between the journal's mark and the catalogue (PRD P.2.5, F.3): each kind is left
void, with its audit row, and the caller's next request works; the first admin's file and the file of
``--new-admin-token`` are replaced, and only where they hold that void token; and no credential that a
controller makes or is shown reaches its journal or mark.

The controllers are the product's own, over stores that `--init` made; a doomed one is a process of its own
(``killed_controllers``).
"""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import itertools
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from ralphd.testing.distfake import needs

needs.require_websockets()

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.exceptions import ConnectionClosed

from ralphd.dist.controller import audit, enrolment, first_admin, tokens
from ralphd.dist.protocol import codec
from ralphd.dist.protocol.durable import Filesystem, is_temporary
from ralphd.dist.worker import keys
from ralphd.testing.distfake.crashes import CrashFilesystem
from tests.component.distributed.killed_controllers import Stores, arm, die_here, killed, patched
from tests.component.distributed.test_dist_admin import short  # noqa: F401 - fixture
from tests.component.distributed.test_dist_enrolment import asked_for, enrolled
from tests.component.distributed.test_dist_first_admin import Dying
from tests.component.distributed.test_dist_opening import listening

pytestmark = pytest.mark.component

UNSAFE = "first_admin_file_unsafe"
AFTER_THE_MARK = "after-the-mark"


def _asked_token(controller, ledger, request_id: str, name: str = "ci") -> dict:
    given = tokens.shape({"name": name, "role": "viewer"})
    request = audit.Request(
        audit.LOCAL, "socket", tokens.CREATE, name, codec.canonical_dumps(given), request_id, given=given
    )
    return tokens.create(controller, ledger, request)


def _asked_enrolment(controller, ledger, request_id: str) -> dict:
    return enrolment.issue(controller, ledger, asked_for("node-a", request_id))


ASKED = {"api": _asked_token, "enrolment": _asked_enrolment}


def _record_minted(root: Path) -> None:
    """In a process that is to die: every token it makes is written to ``minted``, as no caller gets it."""

    def around(real, *args):
        minted = real(*args)
        with open(root / "minted", "a") as log:
            log.write(f"{minted.token}\n")
        return minted

    patched(tokens, "mint", around)


def doomed_request(root: str, kind: str) -> None:
    """A controller that is killed after the mark of the token it is asked for. It prints the answer."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem()
    _record_minted(stores.root)

    async def serve(controller, ledger) -> None:
        arm(fs, AFTER_THE_MARK)
        print(ASKED[kind](controller, ledger, "r-1"), flush=True)

    stores.start(serve, fs=fs)


def doomed_publisher(root: str, form: str, at: str) -> None:
    """A start, or ``--new-admin-token``, that is killed once it has published a token: ``published`` before
    anything of the row is written, ``committed`` after the mark of its entry."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem()

    def around(real, *args, **options):
        minted = real(*args, **options)
        if at == "published":
            die_here()
        arm(fs, AFTER_THE_MARK)
        return minted

    patched(first_admin, "publish", around)
    if form == "start":
        stores.start(fs=fs)
    else:
        stores.recover(stores.files / "recovered", fs=fs)


class _Dead(Dying):
    """`Dying`, as a process: SIGKILL, and with the replacing rename too."""

    def die(self):
        die_here()

    def rename(self, source, target):
        return self.around("rename", lambda: super(_Dead, self).rename(source, target))


def doomed_replacing(root: str, form: str, step: str, moment: str) -> None:
    """A start, or ``--new-admin-token``, that is killed before or after `step` of publishing its file."""
    stores = Stores(Path(root), made=True)

    def around(real, path, catalogue_id, known, fs, **options):
        return real(path, catalogue_id, known, _Dead(step, moment), **options)

    patched(first_admin, "publish", around)
    if form == "start":
        stores.start()
    else:
        stores.recover(stores.files / "recovered")


def _look(stores: Stores, look):
    """`look(ledger)` on a start of its own."""
    found = []

    async def serve(controller, ledger) -> None:
        found.append(look(ledger))

    assert stores.start(serve) == 0
    return found[0]


def _rows(ledger, sql: str, *params) -> list[tuple]:
    return ledger.read(lambda view: view.rows(sql, params))


def _authenticates(ledger, token: str) -> bool:
    return ledger.read(lambda view: tokens.match(view, token)) is not None


def _audited(ledger, action: str) -> list[tuple]:
    return _rows(ledger, "SELECT principal, target, outcome FROM audit_log WHERE action = ? ORDER BY number", action)


# -- a token that a client asked for ---------------------------------------------------------------------


def test_an_api_token_lost_with_its_commit_is_void_and_its_name_is_free(short) -> None:  # noqa: F811
    stores = Stores(short, auth="token")
    assert stores.start() == 0

    assert killed(doomed_request, short, "api") == ""

    lost = (short / "minted").read_text().strip()
    lost_id = tokens.named(lost)[1]

    async def next_start(controller, ledger) -> None:
        assert _rows(ledger, "SELECT token_id, void, token_sha256 FROM api_tokens WHERE name = 'ci'") == [
            (lost_id, 1, None)
        ]
        assert _audited(ledger, "token_create") == [("local", "ci", "accepted")]
        assert not _authenticates(ledger, lost)
        again = _asked_token(controller, ledger, "r-1")  # the lost request's own retry has no secret
        assert (again["id"], "token" in again) == (lost_id, False)
        made = _asked_token(controller, ledger, "r-2")
        assert _authenticates(ledger, made["token"])

    assert stores.start(next_start) == 0


def test_an_enrolment_token_lost_with_its_commit_is_void_and_another_enrols(short) -> None:  # noqa: F811
    stores = Stores(short, auth="none")
    assert stores.start() == 0

    assert killed(doomed_request, short, "enrolment") == ""

    lost = (short / "minted").read_text().strip()
    key = keys.generate()

    async def next_start(controller, ledger) -> None:
        assert _rows(ledger, "SELECT node, state, void, token_sha256 FROM enrolment_tokens") == [
            ("node-a", "closed", 1, None)
        ]
        assert _audited(ledger, "enrolment_token") == [("local", "node-a", "accepted")]
        async with listening(SimpleNamespace(controller=controller, ledger=ledger)) as url:
            assert await _enrolled(url, key, lost) == "enrolment_token_invalid"
            made = _asked_enrolment(controller, ledger, "r-2")
            assert await _enrolled(url, key, made["token"]) == "enrolled"

    assert stores.start(next_start) == 0


async def _enrolled(url: str, key: keys.NodeKey, token: str) -> str:
    with contextlib.suppress(ConnectionClosed):
        return await enrolled(url, "node-a", "inst-a", key, token)
    return ""


# -- the two files ----------------------------------------------------------------------------------------

# the form that publishes a file, the file, its audit action and its principal
FORMS = {
    "start": ("first-admin", "first_admin", "bootstrap"),
    "recovery": ("recovered", "new_admin_token", "offline"),
}


def _set_up(root: Path, form: str) -> tuple[Stores, Path]:
    """Stores on which the next publication by `form` is the first of its kind."""
    stores = Stores(root, auth="token")
    if form == "recovery":
        assert stores.start() == 0
    return stores, stores.files / FORMS[form][0]


def _again(stores: Stores, form: str) -> int:
    return stores.start() if form == "start" else stores.recover(stores.files / "recovered")


def _made_by(ledger, form: str) -> list[tuple]:
    return _rows(
        ledger, "SELECT token_id, void, token_sha256 IS NULL FROM api_tokens WHERE creator = ? ORDER BY rowid",
        FORMS[form][2],
    )


def _assert_replaced(stores: Stores, form: str, void: list[str]) -> str:
    """The file holds one live token of `form`, beside the `void` ones; each has its audit row. Its id."""
    file = stores.files / FORMS[form][0]
    token = file.read_text().removesuffix("\n")
    token_id = tokens.named(token)[1]
    assert sorted(path.name for path in stores.files.iterdir()) == sorted(
        {file.name} | ({"first-admin"} if form == "recovery" else set())
    ), "a temporary file stayed"

    def look(ledger) -> None:
        assert _made_by(ledger, form) == [(one, 1, 1) for one in void] + [(token_id, 0, 0)]
        assert _audited(ledger, FORMS[form][1]) == [
            (FORMS[form][2], one, "accepted") for one in [*void, token_id]
        ]
        assert _authenticates(ledger, token)
        assert _rows(ledger, "SELECT first_admin_generation IS NULL FROM catalogue_meta") == [(0,)]

    _look(stores, look)
    return token_id


def _void_of(file: Path) -> str:
    return tokens.named(file.read_text().removesuffix("\n"))[1]


# who applies the entry that the killed run left: the run that replaces the file, or a start before it. (Before
# a first start's own next run there is no such case: any other run that applies it sets the mark or replaces
# the file.)
REPLACED = [("start", "the_next_run"), ("recovery", "the_next_run"), ("recovery", "a_start_before_it")]


@pytest.mark.parametrize("form, applied_by", REPLACED)
def test_a_file_whose_token_was_left_void_is_replaced(short, form: str, applied_by: str) -> None:  # noqa: F811
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    held, void = file.read_bytes(), _void_of(file)
    if applied_by == "a_start_before_it":
        assert stores.start() == 0
        assert file.read_bytes() == held

    assert _again(stores, form) == 0

    assert file.read_bytes() != held
    _look(stores, lambda ledger: _assert_never_authenticates(ledger, held))
    _assert_replaced(stores, form, [void])


def _assert_never_authenticates(ledger, held: bytes) -> None:
    assert not _authenticates(ledger, held.decode().removesuffix("\n"))


@pytest.mark.parametrize("second", ["published", "committed"])
@pytest.mark.parametrize("form", FORMS)
def test_a_second_kill_while_a_file_is_replaced_loses_nothing(short, form: str, second: str) -> None:  # noqa: F811
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    void = [_void_of(file)]

    killed(doomed_publisher, short, form, second)

    published = file.read_bytes()
    assert _void_of(file) != void[0]
    if second == "committed":
        void.append(_void_of(file))
    assert _again(stores, form) == 0
    assert (file.read_bytes() == published) is (second == "published")
    _assert_replaced(stores, form, void)


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename", "fsync_dir"])
def test_a_kill_at_any_step_of_replacing_a_file_leaves_one_to_replace_or_adopt(
    short, step: str, moment: str  # noqa: F811
) -> None:
    # the two forms by turns: they publish by the same function
    form = "start" if moment == "before" else "recovery"
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    held, void = file.read_bytes(), _void_of(file)

    killed(doomed_replacing, short, form, step, moment)

    replaced = (step, moment) in (("rename", "after"), ("fsync_dir", "before"), ("fsync_dir", "after"))
    assert (file.read_bytes() != held) is replaced
    assert _again(stores, form) == 0
    _assert_replaced(stores, form, [void])


class _Failing(Filesystem):
    def __init__(self, step: str) -> None:
        self.step = step

    def _fail(self, step: str) -> None:
        if step == self.step:
            raise OSError(5, f"planted failure of {step}")

    def write(self, fd, data):
        self._fail("write")
        super().write(fd, data)

    def fsync(self, fd):
        self._fail("fsync")
        super().fsync(fd)

    def rename(self, source, target):
        self._fail("rename")
        super().rename(source, target)

    def fsync_dir(self, directory):
        self._fail("fsync_dir")
        super().fsync_dir(directory)


# the step that fails, and which file a power loss leaves after it: after a failed directory sync, either
FAILURES = {
    "write": "old", "fsync": "old", "rename": "old",
    "fsync_dir-rename-kept": "new", "fsync_dir-rename-lost": "old",
}


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failed_step_of_replacing_a_file_commits_nothing(short, monkeypatch, failure: str) -> None:  # noqa: F811
    stores, file = _set_up(short, "start")
    killed(doomed_publisher, short, "start", "committed")
    held, void = file.read_bytes(), _void_of(file)
    real = first_admin.publish

    def failing(path, catalogue_id, known, fs, **options):
        return real(path, catalogue_id, known, _Failing(failure.partition("-")[0]), **options)

    with monkeypatch.context() as patch:
        patch.setattr(first_admin, "publish", failing)
        assert stores.start() == 1

    if failure == "fsync_dir-rename-lost":
        file.write_bytes(held)  # what a power loss leaves of a rename that no directory sync confirmed
    assert (file.read_bytes() == held) is (FAILURES[failure] == "old")
    assert stores.start() == 0
    _assert_replaced(stores, "start", [void])


# -- what is not that void token --------------------------------------------------------------------------


def _token(file: Path) -> str:
    return file.read_text().removesuffix("\n")


def _write(file: Path, content: str, mode: int = 0o600) -> None:
    file.unlink(missing_ok=True)
    file.write_text(content)
    file.chmod(mode)


def _symlink(file: Path) -> None:
    file.rename(file.with_name("elsewhere"))
    file.symlink_to(file.with_name("elsewhere"))


def _another_controller(file: Path) -> None:
    _, _, token_id, secret = _token(file).rsplit("_", 3)
    _write(file, f"{tokens.PREFIX}{'f' * 32}_{token_id}_{secret}\n")


# what is made of the file that holds the void token; none of these is a file that b1's rules take
FOREIGN = {
    "junk": lambda file: _write(file, "hello\n"),
    "another_controllers_with_its_id": _another_controller,
    "an_enrolment_token_with_its_id": lambda file: _write(file, _token(file).replace("rdc_t_", "rdc_n_") + "\n"),
    "no_newline": lambda file: _write(file, _token(file)),
    "mode_0644": lambda file: file.chmod(0o644),
    "a_second_link": lambda file: os.link(file, file.with_name("second")),
    "a_symlink": _symlink,
}


def _tree(directory: Path) -> dict[str, tuple]:
    found = {}
    for path in sorted(directory.iterdir()):
        status = path.lstat()
        found[path.name] = (status.st_mode, status.st_ino, status.st_nlink, path.read_bytes())
    return found


def _assert_refused_unchanged(stores: Stores, run, capsys) -> None:
    held, files = stores.held(), _tree(stores.files)

    assert run() == 1

    assert f"controller: {UNSAFE}: " in capsys.readouterr().err
    assert (stores.held(), _tree(stores.files)) == (held, files)


@pytest.mark.parametrize("kind", FOREIGN)
@pytest.mark.parametrize("form", FORMS)
def test_any_other_file_is_refused_with_nothing_changed(short, capsys, form: str, kind: str) -> None:  # noqa: F811
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    FOREIGN[kind](file)

    # the catalogue is still one entry behind: refused before it is applied
    _assert_refused_unchanged(stores, lambda: _again(stores, form), capsys)


@pytest.mark.parametrize("form", FORMS)
def test_a_token_that_the_catalogue_does_not_know_is_still_taken_over(short, form: str) -> None:  # noqa: F811
    stores, file = _set_up(short, form)
    killed(doomed_publisher, short, form, "committed")
    void = _void_of(file)
    other = tokens.mint(tokens.named(_token(file))[0]).token
    _write(file, f"{other}\n")

    assert _again(stores, form) == 0

    assert _token(file) == other
    _assert_replaced(stores, form, [void])


@pytest.mark.parametrize("applied", [False, True], ids=["one_entry_behind", "applied"])
def test_the_recovery_takes_no_void_token_of_a_first_start(short, capsys, applied: bool) -> None:  # noqa: F811
    stores, file = _set_up(short, "start")
    killed(doomed_publisher, short, "start", "committed")
    if applied:
        assert stores.recover(stores.files / "other") == 0

    _assert_refused_unchanged(stores, lambda: stores.recover(file), capsys)


def test_a_start_takes_no_void_token_of_a_recovery(short, capsys) -> None:  # noqa: F811
    stores = Stores(short, auth="token")
    killed(doomed_publisher, short, "recovery", "committed")
    stores.configure(auth="token", first_admin=stores.files / "recovered")

    _assert_refused_unchanged(stores, stores.start, capsys)


def test_a_start_takes_no_live_token_and_no_void_token_of_a_client(short, capsys) -> None:  # noqa: F811
    stores = Stores(short, auth="none")
    assert stores.start() == 0
    killed(doomed_request, short, "api")
    stores.files.joinpath("first-admin").write_text((short / "minted").read_text())
    stores.first_admin.chmod(0o600)
    stores.configure(auth="token")

    _assert_refused_unchanged(stores, stores.start, capsys)


# -- no credential in the journal or the mark -------------------------------------------------------------

CANARY = "c0ffee5ec2e7"


def _canary_mint(root: Path, real, catalogue_id: str, prefix: str = tokens.PREFIX) -> tokens.Minted:
    """A token with the canary in its secret, noted in ``minted``."""
    token_id = real(catalogue_id, prefix).token_id
    token = f"{prefix}{catalogue_id}_{token_id}_{CANARY}{os.urandom(26).hex()}"
    with open(root / "minted", "a") as log:
        log.write(f"{token}\n")
    return tokens.Minted(token_id, token)


def _canary_key(number: int) -> tuple[bytes, keys.NodeKey]:
    seed = f"canary-private-key-number-{number:06d}".encode()
    assert len(seed) == 32
    return seed, keys.NodeKey(Ed25519PrivateKey.from_private_bytes(seed))


class _Recording(CrashFilesystem):
    """Keeps every byte written to the journal, the mark and their temporary files in ``written``."""

    def write(self, fd: int, data: bytes) -> None:
        with open(os.path.join(os.path.dirname(self.root), "written"), "ab") as log:
            log.write(data)
        super().write(fd, data)


# the keys of the first run's enrolments and of the next one's: a key is taken once
KEYS = ((1, 2), (3, 4))


async def _every_credential(controller, ledger, numbers: tuple[int, int] = KEYS[0]) -> None:
    """Token issue, an enrolment and a rotation, with canary keys."""
    _asked_token(controller, ledger, uuid.uuid4().hex, name=f"c-{uuid.uuid4().hex}")
    async with listening(SimpleNamespace(controller=controller, ledger=ledger)) as url:
        for number in numbers:  # a registration or a rotation, then a rotation
            token = _asked_enrolment(controller, ledger, uuid.uuid4().hex)["token"]
            assert await _enrolled(url, _canary_key(number)[1], token) == "enrolled"


def doomed_canary(root: str) -> None:
    """The first admin, every credential, and then a token whose commit is lost."""
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem(_Recording)
    patched(tokens, "mint", functools.partial(_canary_mint, stores.root))

    async def serve(controller, ledger) -> None:
        await _every_credential(controller, ledger)
        arm(fs, AFTER_THE_MARK)
        _asked_token(controller, ledger, "lost", name="lost")

    stores.start(serve, fs=fs)


def doomed_canary_recovery(root: str) -> None:
    stores = Stores(Path(root), made=True)
    fs = stores.filesystem(_Recording)
    patched(tokens, "mint", functools.partial(_canary_mint, stores.root))

    def around(real, *args, **options):
        minted = real(*args, **options)
        arm(fs, AFTER_THE_MARK)
        return minted

    patched(first_admin, "publish", around)
    stores.recover(stores.files / "recovered", fs=fs)


def _forms(value: bytes) -> list[bytes]:
    return [value, value.hex().encode(), value.hex().upper().encode(), base64.b64encode(value).rstrip(b"=")]


def _needles(minted: list[str]) -> list[bytes]:
    needles = [CANARY.encode()]
    for token in minted:
        secret = token.rsplit("_", 1)[1]
        for text in (token, secret):
            needles += [text.encode(), *_forms(hashlib.sha256(text.encode()).digest())]
        needles += _forms(bytes.fromhex(secret))
    for number in itertools.chain(*KEYS):
        seed = _canary_key(number)[0]
        needles += [*_forms(seed), *_forms(hashlib.sha256(seed).digest())]
    return needles


def test_no_token_private_key_or_hash_of_either_reaches_the_journal_or_the_mark(short, monkeypatch) -> None:  # noqa: F811
    stores = Stores(short, auth="token")
    recording = stores.filesystem(_Recording)

    def looked() -> None:
        written = (short / "written").read_bytes()
        files = [path for path in stores.disk.rglob("*") if path.is_file()]
        assert {path.name for path in files if not is_temporary(path.name)} == {"journal.jsonl", "mark.json"}
        texts = [written, *(path.read_bytes() for path in files)]
        minted = (short / "minted").read_text().split()
        for needle in _needles(minted):
            assert not any(needle in text for text in texts), needle
        # the search finds what is there: every token's id was written, and the catalogue holds digests
        assert all(tokens.named(token, token[:6])[1].encode() in written for token in minted[:-1])

    killed(doomed_canary, short)
    looked()

    # the next start applies the lost entry, and the rest runs to its end
    monkeypatch.setattr(tokens, "mint", functools.partial(_canary_mint, short, tokens.mint))
    assert stores.start(functools.partial(_every_credential, numbers=KEYS[1]), fs=recording) == 0
    killed(doomed_canary_recovery, short)
    assert stores.recover(stores.files / "recovered", fs=stores.filesystem(_Recording)) == 0
    looked()

    minted = (short / "minted").read_text().split()
    catalogue = b"".join(path.read_bytes() for path in stores.catalogue.parent.glob("catalogue.db*"))
    live = (stores.files / "recovered").read_text().removesuffix("\n")
    assert live in minted and hashlib.sha256(live.encode()).hexdigest().encode() in catalogue
