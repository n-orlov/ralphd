"""Node keys (PRD C.1) and what they sign (C.2): the key file at the worker, the controller's check
of a public key, and that a signature covers each part it names. The private key is looked for in what
the key shows, in the errors of its file, and in the frames and the output of a worker that holds it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import stat
import traceback
from collections.abc import Iterator

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ralphd.testing.distfake import needs

needs.require_websockets()

from ralphd.dist.controller import node_keys
from ralphd.dist.controller.ledger import Decision, Write
from ralphd.dist.protocol import codec, frames, signing, transport
from ralphd.dist.protocol.durable import Filesystem, UnreadableRecord, is_temporary
from ralphd.dist.worker import keys
from ralphd.dist.worker.records import WorkerRecords
from ralphd.testing.distfake.proxy import Data, FrameProxy
from ralphd.testing.distfake.relay import FrameRelay
from tests.component.distributed.test_dist_assignment import ask, world  # noqa: F401  (`world` is a fixture)
from tests.component.distributed.test_dist_resume import (
    HELD,
    live_at_epoch,
    replied,
    submitted,
    verdict_of_epoch,
)
from tests.event_wait import wait_bound

pytestmark = pytest.mark.component

PARTS = {
    "version": frames.PROTOCOL_VERSION,
    "catalogue": "0123456789abcdef0123456789abcdef",
    "random": "ab" * 32,
    "stage1": '{"identity":"node-a-installation","name":"node-a","type":"connect","version":2}',
}
# one part changed, each alone
CHANGES = {
    "version": frames.PROTOCOL_VERSION + 1,
    "catalogue": "1123456789abcdef0123456789abcdef",
    "random": "ab" * 31 + "ac",
    "stage1": PARTS["stage1"].replace(",", ", ", 1),
}


def _secret(path: str) -> str:
    """The private key in the file, hex."""
    with open(path, "rb") as handle:
        return codec.decode_canonical(handle.read())["private_key"]


def _forms(secret_hex: str) -> tuple[str, ...]:
    """The ways the private key could show in a text."""
    raw = bytes.fromhex(secret_hex)
    return (secret_hex, secret_hex.upper(), repr(raw)[2:-1], base64.b64encode(raw).decode().rstrip("="))


def _found(secret_hex: str, text: str) -> list[str]:
    return [form for form in _forms(secret_hex) if form in text]


# ---- the key file ------------------------------------------------------------------------------


class _Steps(Filesystem):
    """The steps of a write in order; `fail` makes one of them raise."""

    def __init__(self, fail: str | None = None) -> None:
        self.steps: list[str] = []
        self.fail = fail

    def _step(self, name: str) -> None:
        self.steps.append(name)
        if name == self.fail:
            raise OSError(5, f"planted failure of {name}")

    def create_temp(self, directory: str, name: str) -> tuple[int, str]:
        self._step("create_temp")
        return super().create_temp(directory, name)

    def write(self, fd: int, data: bytes) -> None:
        self._step("write")
        super().write(fd, data)

    def fsync(self, fd: int) -> None:
        self._step("fsync")
        super().fsync(fd)

    def rename(self, source: str, target: str) -> None:
        self._step("rename")
        super().rename(source, target)

    def fsync_dir(self, directory: str) -> None:
        self._step("fsync_dir")
        super().fsync_dir(directory)


def test_a_key_is_written_owner_only_by_the_atomic_replacement_and_read_back(tmp_path) -> None:
    path = str(tmp_path / keys.CURRENT_FILE)
    assert keys.read(path) is None
    key, fs = keys.generate(), _Steps()

    previous = os.umask(0)
    try:
        keys.write(path, key, fs)
    finally:
        os.umask(previous)

    assert fs.steps == ["create_temp", "write", "fsync", "rename", "fsync_dir"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert os.listdir(tmp_path) == [keys.CURRENT_FILE]
    again = keys.read(path)
    assert (again.public_key, again.key_id) == (key.public_key, key.key_id)
    # it is an Ed25519 private key, and the public key is its own
    private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(_secret(path)))
    assert private.public_key().public_bytes_raw().hex() == key.public_key


@pytest.mark.parametrize("step", ["create_temp", "write", "fsync", "rename"])
def test_a_write_that_fails_leaves_the_old_key_and_tells_nothing_of_either(tmp_path, step, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    path = str(tmp_path / keys.CANDIDATE_FILE)
    old = keys.generate()
    keys.write(path, old)
    new = keys.generate()
    keys.write(tmp_path / "elsewhere", new)
    both = [_secret(path), _secret(str(tmp_path / "elsewhere"))]
    os.unlink(tmp_path / "elsewhere")

    with pytest.raises(OSError) as failed:
        keys.write(path, new, _Steps(fail=step))

    assert keys.read(path).key_id == old.key_id
    assert [name for name in os.listdir(tmp_path) if is_temporary(name)] == []
    shown = "".join(traceback.format_exception(failed.value)) + caplog.text
    assert [_found(secret, shown) for secret in both] == [[], []]


# the file of a key, damaged so that each rule of the reader refuses it, the private key still in it
DAMAGED = {
    "torn": lambda s: '{"private_key":"' + s,
    "not_canonical": lambda s: '{"private_key": "' + s + '"}',
    "duplicate_member": lambda s: '{"' + s + '":1,"' + s + '":1}',
    "unknown_member": lambda s: '{"' + s + '":1,"private_key":"' + s + '"}',
    "not_an_object": lambda s: '["' + s + '"]',
    "a_number": lambda s: '{"private_key":1,"x":"' + s + '"}',
    "not_the_key_alone": lambda s: '{"private_key":"' + s + ' "}',
    "upper_case": lambda s: '{"private_key":"' + s.upper() + '"}',
    "not_utf8": lambda s: '{"private_key":"' + s + '\udcff"}',
}


@pytest.mark.parametrize("damage", DAMAGED)
def test_an_unreadable_key_file_is_reported_without_what_it_holds(tmp_path, damage, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    path = str(tmp_path / keys.CURRENT_FILE)
    keys.write(path, keys.generate())
    secret = _secret(path)
    with open(path, "wb") as handle:
        handle.write(DAMAGED[damage](secret).encode("utf-8", "surrogateescape"))

    with pytest.raises(UnreadableRecord) as refused:
        keys.read(path)

    error = refused.value
    shown = "".join(traceback.format_exception(error)) + repr(error) + repr(error.args) + error.detail
    assert error.path == path
    assert _found(secret, shown + caplog.text) == []


def test_the_private_key_is_in_no_log_line_or_text_of_the_key(tmp_path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    path = str(tmp_path / keys.CURRENT_FILE)
    keys.write(path, keys.generate())
    key = keys.read(path)
    secret = _secret(path)

    # what it shows, and all that it hands out
    given = [key.public_key, key.key_id, key.sign_proof(**PARTS), key.sign_enrol(**PARTS)]
    shown = " ".join([repr(key), str(key), f"{key}", *given])

    assert _found(secret, shown + caplog.text) == []
    assert not hasattr(key, "__dict__")
    # the search finds the key where it is
    for form in _forms(secret):
        assert _found(secret, f"a line with {form} in it")


# ---- frames ------------------------------------------------------------------------------------


def _strings(value: object) -> Iterator[str]:
    """Every string in a decoded frame, the names of its members included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, member in value.items():
            yield name
            yield from _strings(member)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _found_in_frame(secret_hex: str, frame: str) -> list[str]:
    """`_found` in a frame's text and in each of its strings, which the text may hold escaped."""
    return _found(secret_hex, "\n".join([frame, *_strings(codec.decode(frame))]))


def test_the_search_finds_a_private_key_a_frame_carries() -> None:
    # characters that `repr` or JSON escapes: quotes, a backslash, a control and a high one
    secret = (b"'\"\\\n\x00\xff" + bytes(range(26))).hex()

    for form in _forms(secret):
        leak = frames.encode_frame("evidence", link=1, attempt=1, number=1, id=1, kind="k", body=[{"text": form}])
        assert _found_in_frame(secret, leak.decode())


async def test_the_private_key_is_in_no_frame_or_output_of_a_worker_that_holds_it(
    world, caplog, capfd  # noqa: F811
) -> None:
    """The real worker, both key files in its state directory, over a whole run and a restart in it.
    Every frame of either direction is read off the wire."""
    caplog.set_level(logging.DEBUG)
    node, controller, admin = world
    held = []
    for name in (keys.CURRENT_FILE, keys.CANDIDATE_FILE):
        keys.write(node.state / name, keys.generate())
        held.append(_secret(str(node.state / name)))
    current = keys.read(node.state / keys.CURRENT_FILE)
    carried: list[str] = []

    def keep(data: Data) -> bool:
        assert isinstance(data, str)
        carried.append(data)
        return False  # the frame goes on as it is

    proxy = FrameProxy(seed=16)
    proxy.set_mode("drop", match=keep)
    await submitted(admin, HELD)
    controller.ledger.transition(lambda view: Decision([Write(
        "INSERT INTO node_keys (key_id, node, public_key, current, created_generation, installation) VALUES (?, ?, ?, 1, ?, 'inst-a')",
        (current.key_id, "node-a", current.public_key, view.next_generation),
    )]))
    controller.controller.node_auth = "key"  # node-a has a key, which each link proves
    async with node.launching(), controller.listening() as url, FrameRelay(proxy, url, name="node-a") as relay:
        async with node.running(relay.url):
            await live_at_epoch(node, controller, 1)
        node.records = WorkerRecords(node.state)  # the next process: its `hello` has a run to name
        async with node.running(relay.url):
            release = asyncio.ensure_future(
                ask(admin, "command", id="c-release", run="run-1", kind="release", arguments={})
            )
            [verdict] = await verdict_of_epoch(node, controller, 1)
            assert (verdict[1], (await replied(node, release))["answer"]) == ("succeeded", "ok")

    decoded = [codec.decode(frame) for frame in carried]
    assert {"connect", "challenge", "proof", "proceed"} <= {f["type"] for f in decoded}
    assert {"hello", "accepted", "live", "events", "result", "finished", "link_ack"} <= {f["type"] for f in decoded}
    hellos = [frame for frame in decoded if frame["type"] == "hello"]
    assert hellos[0]["entries"] == [] and hellos[-1]["entries"] != []
    output = capfd.readouterr()
    said = caplog.text + output.out + output.err
    assert "installation inst-a checked" in said
    for secret in held:
        assert [frame for frame in carried if _found_in_frame(secret, frame)] == []
        assert _found(secret, said) == []


@pytest.mark.parametrize("first", ["connect", "join"])
async def test_the_private_key_is_in_no_frame_a_key_opens_a_link_with(tmp_path, first, caplog) -> None:
    """The frames of the opening that are made with a key (PRD C.2), sent over a real connection and
    judged from the text that arrived: the signature verifies, and the private key is nowhere."""
    caplog.set_level(logging.DEBUG)
    path = str(tmp_path / keys.CURRENT_FILE)
    keys.write(path, keys.generate())
    key, secret = keys.read(path), _secret(path)
    arrived: asyncio.Queue[str] = asyncio.Queue()
    random = secrets.token_hex(32)
    challenge = {"type": "challenge", "catalogue": PARTS["catalogue"], "random": random}

    async def controller(connection) -> None:
        arrived.put_nowait(await transport.recv_text(connection))
        await transport.send_text(connection, codec.canonical_dumps(challenge).decode())
        arrived.put_nowait(await transport.recv_text(connection))

    async with (
        transport.listen(controller, "127.0.0.1", 0) as server,
        transport.dial(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}") as connection,
    ):
        stage1 = frames.encode_frame(
            first, version=frames.PROTOCOL_VERSION, name="node-a", identity="inst-a", key=key.key_id
        ).decode()
        await transport.send_text(connection, stage1)
        asked = frames.decode_frame(await asyncio.wait_for(transport.recv_text(connection), wait_bound()))
        signed = {
            "version": frames.PROTOCOL_VERSION, "catalogue": asked["catalogue"], "random": asked["random"],
            "stage1": stage1,
        }
        if first == "connect":
            second = frames.encode_frame("proof", signature=key.sign_proof(**signed))
        else:
            second = frames.encode_frame(
                "enrol", public_key=key.public_key, signature=key.sign_enrol(**signed), token=secrets.token_hex(32)
            )
        await transport.send_text(connection, second.decode())
        texts = [await asyncio.wait_for(arrived.get(), wait_bound()) for _ in range(2)]

    opening, answer = (codec.decode(text) for text in texts)
    public = node_keys.parse(key.public_key)
    verify = {"proof": node_keys.verify_proof, "enrol": node_keys.verify_enrol}[answer["type"]]
    assert opening["key"] == public.key_id
    assert verify(
        public, answer["signature"], version=opening["version"], catalogue=PARTS["catalogue"], random=random,
        stage1=texts[0],
    )
    assert [_found_in_frame(secret, text) for text in texts] == [[], []]
    assert _found(secret, caplog.text) == []


# ---- the public key at the controller ----------------------------------------------------------


def test_a_node_keys_id_is_the_sha256_of_its_public_key_at_both_ends() -> None:
    for _ in range(64):
        key = keys.generate()
        public = node_keys.parse(key.public_key)
        assert public.hex == key.public_key
        assert public.key_id == key.key_id == hashlib.sha256(bytes.fromhex(key.public_key)).hexdigest()


# RFC 8032, 7.1, TEST 1 and TEST 2
@pytest.mark.parametrize(
    "public",
    [
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
    ],
)
def test_the_public_keys_of_the_rfc_are_keys(public) -> None:
    assert node_keys.parse(public).hex == public


GOOD = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
_ORDER_8 = (
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc",
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03",
)
# the eight points of small order
SMALL_ORDER = {
    "neutral": "01" + "00" * 31,
    "order_2": "ec" + "ff" * 30 + "7f",
    "order_4": "00" * 32,
    "order_4_negative": "00" * 31 + "80",
    "order_8_a": _ORDER_8[0] + "05",
    "order_8_a_negative": _ORDER_8[0] + "85",
    "order_8_b": _ORDER_8[1] + "7a",
    "order_8_b_negative": _ORDER_8[1] + "fa",
}
NOT_A_KEY = {
    "none": None,
    "a_number": 7,
    "bytes": bytes.fromhex(GOOD),
    "empty": "",
    "short": GOOD[:-2],
    "long": GOOD + "00",
    "upper_case": GOOD.upper(),
    "spaced": GOOD[:-2] + " " + GOOD[-2:],
    "a_newline": GOOD + "\n",
    "not_hex": "g" * 64,
    "y_not_below_p": "ff" * 32,
    "y_is_p": "ed" + "ff" * 30 + "7f",
    "not_on_the_curve": "02" + "00" * 31,
    "negative_zero_x": "01" + "00" * 30 + "80",
    **SMALL_ORDER,
}


@pytest.mark.parametrize("offered", NOT_A_KEY.values(), ids=NOT_A_KEY)
def test_what_is_no_public_key_is_refused(offered) -> None:
    with pytest.raises(node_keys.InvalidPublicKey):
        node_keys.parse(offered)


def test_the_library_alone_lets_a_signature_be_made_without_a_private_key() -> None:
    """Why `parse` looks at the point: the library loads the neutral point and verifies this."""
    neutral = bytes.fromhex(SMALL_ORDER["neutral"])
    library = Ed25519PublicKey.from_public_bytes(neutral)
    library.verify(neutral + bytes(32), b"any message at all")  # does not raise
    with pytest.raises(node_keys.InvalidPublicKey):
        node_keys.parse(neutral.hex())


# ---- what is signed ----------------------------------------------------------------------------


def test_a_workers_signatures_verify_at_the_controller() -> None:
    key = keys.generate()
    public = node_keys.parse(key.public_key)
    proof, enrol = key.sign_proof(**PARTS), key.sign_enrol(**PARTS)

    assert node_keys.verify_proof(public, proof, **PARTS)
    assert node_keys.verify_enrol(public, enrol, **PARTS)
    assert not node_keys.verify_enrol(public, proof, **PARTS)
    assert not node_keys.verify_proof(public, enrol, **PARTS)
    other = node_keys.parse(keys.generate().public_key)
    assert not node_keys.verify_proof(other, proof, **PARTS)
    assert not node_keys.verify_enrol(other, enrol, **PARTS)


@pytest.mark.parametrize("part", CHANGES)
@pytest.mark.parametrize("frame", ["proof", "enrol"])
def test_a_signature_fails_when_one_part_alone_is_changed(frame, part) -> None:
    key = keys.generate()
    public = node_keys.parse(key.public_key)
    sign = {"proof": key.sign_proof, "enrol": key.sign_enrol}[frame]
    verify = {"proof": node_keys.verify_proof, "enrol": node_keys.verify_enrol}[frame]
    signature = sign(**PARTS)

    assert verify(public, signature, **PARTS)
    assert not verify(public, signature, **{**PARTS, part: CHANGES[part]})


def _signed(private: Ed25519PrivateKey, domain: str, public_key: str | None = None) -> str:
    return private.sign(signing.signed_message(domain, **PARTS, public_key=public_key)).hex()


def test_a_signature_under_the_other_domain_label_fails() -> None:
    private = Ed25519PrivateKey.generate()
    public = node_keys.parse(private.public_key().public_bytes_raw().hex())
    assert signing.PROOF_DOMAIN != signing.ENROL_DOMAIN

    assert node_keys.verify_proof(public, _signed(private, signing.PROOF_DOMAIN), **PARTS)
    assert not node_keys.verify_proof(public, _signed(private, signing.ENROL_DOMAIN), **PARTS)
    assert node_keys.verify_enrol(public, _signed(private, signing.ENROL_DOMAIN, public.hex), **PARTS)
    assert not node_keys.verify_enrol(public, _signed(private, signing.PROOF_DOMAIN, public.hex), **PARTS)


def test_an_enrol_signature_over_another_public_key_fails() -> None:
    private = Ed25519PrivateKey.generate()
    public = node_keys.parse(private.public_key().public_bytes_raw().hex())
    other = keys.generate().public_key

    assert not node_keys.verify_enrol(public, _signed(private, signing.ENROL_DOMAIN, other), **PARTS)
    assert not node_keys.verify_enrol(public, _signed(private, signing.ENROL_DOMAIN), **PARTS)


def test_the_message_holds_the_hash_of_the_exact_stage_1_text() -> None:
    message = codec.decode_canonical(signing.proof_message(**PARTS))

    assert message == {
        "domain": signing.PROOF_DOMAIN,
        "version": PARTS["version"],
        "catalogue": PARTS["catalogue"],
        "random": PARTS["random"],
        "stage1_sha256": hashlib.sha256(PARTS["stage1"].encode()).hexdigest(),
    }


@pytest.mark.parametrize("shape", [None, 1, "", "00", "A" * 128, "g" * 128, "00" * 64 + " "])
def test_what_is_no_signature_verifies_nothing(shape) -> None:
    public = node_keys.parse(keys.generate().public_key)

    assert not node_keys.verify_proof(public, shape, **PARTS)
    with pytest.raises(InvalidSignature):
        public._key.verify(bytes(64), b"m")
