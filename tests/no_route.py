"""Run a command with no route out: ``python tests/no_route.py PROGRAM [ARG]...``.

Before it execs PROGRAM, this installs a seccomp filter (``PR_SET_NO_NEW_PRIVS`` then
``PR_SET_SECCOMP``). The kernel applies the filter to PROGRAM and to every process below it,
whatever language it is written in and whatever environment it is given (``env -i``,
``python -I``, a shell's ``/dev/tcp``, a static binary). The filter fails these calls with EPERM:

- ``connect`` to any address, loopback and unix sockets included, so nothing below can open a
  connection or a UDP peer (a name lookup through DNS fails with it).
- ``sendto`` with a destination address, and ``sendmsg``/``sendmmsg``, so nothing can send a
  datagram (or a TCP fast-open) to an address of its own choosing. ``sendto`` with no address
  is what ``send`` on an accepted socket is, so a server can still answer on loopback.
- ``io_uring_setup``, so the calls above cannot be queued around the filter.
- any call made through another ABI (x32, or 32-bit compat), which would number them differently.

Binding and accepting stay allowed: a server below can listen on loopback and answer a client
outside the filter. Linux on x86_64 and aarch64 only.
"""
from __future__ import annotations

import ctypes
import errno
import os
import platform
import struct
import sys

# machine: (audit arch, connect, sendto, sendmsg, sendmmsg, io_uring_setup, x32 syscall bit)
_ARCH = {"x86_64": (0xC000003E, 42, 44, 46, 307, 425, 0x40000000),
         "aarch64": (0xC00000B7, 203, 206, 211, 269, 425, None)}
_LD_ABS, _JEQ, _JGE, _RET = 0x20, 0x15, 0x35, 0x06
_ALLOW, _DENY = 0x7FFF0000, 0x00050000 | errno.EPERM      # SECCOMP_RET_ALLOW, RET_ERRNO|EPERM
_NR, _ARCH_OFF, _ARG4_LO, _ARG4_HI = 0, 4, 48, 52           # offsets into struct seccomp_data


def _ins(code: int, jt: int, jf: int, k: int) -> bytes:
    return struct.pack("HBBI", code, jt, jf, k)


def program(machine: str | None = None) -> bytes:
    """The classic-BPF filter for ``machine`` (default: this one)."""
    arch, connect, sendto, sendmsg, sendmmsg, uring, x32 = _ARCH[machine or platform.machine()]
    p = [_ins(_LD_ABS, 0, 0, _ARCH_OFF), _ins(_JEQ, 1, 0, arch), _ins(_RET, 0, 0, _DENY),
         _ins(_LD_ABS, 0, 0, _NR)]
    if x32:
        p += [_ins(_JGE, 0, 1, x32), _ins(_RET, 0, 0, _DENY)]
    for nr in (connect, sendmsg, sendmmsg, uring):
        p += [_ins(_JEQ, 0, 1, nr), _ins(_RET, 0, 0, _DENY)]
    # sendto is allowed only when its destination (argument 4) is NULL
    p += [_ins(_JEQ, 0, 5, sendto), _ins(_LD_ABS, 0, 0, _ARG4_LO), _ins(_JEQ, 0, 2, 0),
          _ins(_LD_ABS, 0, 0, _ARG4_HI), _ins(_JEQ, 1, 0, 0), _ins(_RET, 0, 0, _DENY)]
    return b"".join([*p, _ins(_RET, 0, 0, _ALLOW)])


def install() -> None:
    """Install the filter on this process (and so on everything it later starts)."""
    libc = ctypes.CDLL(None, use_errno=True)
    code = program()
    buf = ctypes.create_string_buffer(code, len(code))

    class _Fprog(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    prog = _Fprog(len(code) // 8, ctypes.cast(buf, ctypes.c_void_p))
    if libc.prctl(38, 1, 0, 0, 0) != 0:                      # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS)")
    if libc.prctl(22, 2, ctypes.byref(prog), 0, 0) != 0:     # PR_SET_SECCOMP, SECCOMP_MODE_FILTER
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_SECCOMP)")


if __name__ == "__main__":
    install()
    os.execvp(sys.argv[1], sys.argv[1:])
