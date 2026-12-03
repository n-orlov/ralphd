"""Worker-held secrets (S14): sealed-box crypto, pluggable reference sources, the 0600 store.

Nothing in this module is ever given to the controller except ``key_id``/public key and ciphertext.

* ``Keys``     the worker's key pair, generated the first time it starts (its "join"), kept in
               ``<state>/keys/worker.key`` (0600) and re-read on every later start, so a secret sealed
               to it stays readable across a worker restart.
* ``seal``     what a client does: libsodium ``crypto_box_seal`` (X25519 + XSalsa20-Poly1305) to the
               worker's public key. Only the holder of the private key can open it.
* sources      ``ref: <source>:<path>`` is resolved by a source on the worker: ``env`` (``path`` is the
               name of a variable in the worker's own environment) and ``file`` (``path`` is relative to
               the worker's ``--secret-file-root``; ``..`` and absolute paths are refused; one trailing
               newline is stripped). A source is advertised only if the worker was started with it.
* ``Store``    by-value secrets, decrypted once on receipt and kept as ``<state>/secrets/<run>/<name>``
               (directory 0700, file 0600) until the run is deleted through the run service.

Error reasons name the secret and the source, never a value.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shutil

from nacl.exceptions import CryptoError
from nacl.public import PrivateKey, PublicKey, SealedBox

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SAFE_RUN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
SOURCE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class SecretError(Exception):
    """A secret could not be resolved; ``str(exc)`` is a reason that is safe to log and to send."""


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def key_id(public: bytes) -> str:
    return hashlib.sha256(public).hexdigest()[:16]


def parse_ref(ref: str) -> tuple[str, str]:
    source, sep, path = str(ref).partition(":")
    if not sep or not SOURCE_RE.match(source) or not path:
        raise SecretError("bad_ref")
    return source, path


def seal(public_b64: str, value: str) -> str:
    """Client side: seal ``value`` to a worker's public key (base64 in, base64 out)."""
    return b64(SealedBox(PublicKey(base64.b64decode(public_b64))).encrypt(value.encode()))


class Keys:
    def __init__(self, state_dir: str):
        d = os.path.join(state_dir, "keys")
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, "worker.key")
        if os.path.exists(path):
            with open(path, "rb") as fh:
                self.private = PrivateKey(fh.read())
            self.created = False
        else:
            self.private = PrivateKey.generate()
            fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(bytes(self.private))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(path + ".tmp", path)
            self.created = True
        self.public = bytes(self.private.public_key)
        self.public_b64 = b64(self.public)
        self.key_id = key_id(self.public)

    def unseal(self, ciphertext_b64: str) -> bytes:
        try:
            return SealedBox(self.private).decrypt(base64.b64decode(ciphertext_b64))
        except (CryptoError, ValueError):
            raise SecretError("undecryptable") from None


class Sources:
    """The pluggable sources this worker advertises. ``resolve`` is called on EVERY launch, so a
    resume sees the source's current value."""

    def __init__(self, names: list[str], file_root: str | None = None):
        self.file_root = os.path.realpath(file_root) if file_root else None
        self.fns = {"env": self._env, "file": self._file}
        unknown = [n for n in names if n not in self.fns]
        if unknown:
            raise ValueError(f"unknown secret source(s): {unknown}")
        if "file" in names and not self.file_root:
            raise ValueError("the file source needs --secret-file-root")
        self.names = sorted(set(names))

    def resolve(self, ref: str) -> bytes:
        source, path = parse_ref(ref)
        if source not in self.names:
            raise SecretError(f"source_not_advertised:{source}")
        return self.fns[source](path)

    @staticmethod
    def _env(path: str) -> bytes:
        value = os.environ.get(path)
        if value is None:
            raise SecretError("env_unset")
        return value.encode()

    def _file(self, path: str) -> bytes:
        if os.path.isabs(path):
            raise SecretError("file_path_not_relative")
        full = os.path.realpath(os.path.join(self.file_root, path))
        if os.path.commonpath([full, self.file_root]) != self.file_root:
            raise SecretError("file_path_outside_root")
        try:
            with open(full, "rb") as fh:
                data = fh.read(1 << 20)
        except OSError as exc:
            raise SecretError(f"file_unreadable:{type(exc).__name__}") from None
        return data[:-1] if data.endswith(b"\n") else data


class Store:
    """By-value secrets of the runs this worker holds, plaintext, 0600, until the run is deleted."""

    def __init__(self, state_dir: str):
        self.root = os.path.join(state_dir, "secrets")
        os.makedirs(self.root, mode=0o700, exist_ok=True)

    def run_dir(self, run_id: str) -> str:
        return os.path.join(self.root, run_id)

    def put(self, run_id: str, name: str, value: bytes) -> None:
        d = self.run_dir(run_id)
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        tmp = os.path.join(d, f".{name}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(value)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, os.path.join(d, name))

    def get(self, run_id: str, name: str) -> bytes:
        try:
            with open(os.path.join(self.run_dir(run_id), name), "rb") as fh:
                return fh.read()
        except OSError:
            raise SecretError("missing") from None

    def delete_run(self, run_id: str) -> None:
        shutil.rmtree(self.run_dir(run_id), ignore_errors=True)
