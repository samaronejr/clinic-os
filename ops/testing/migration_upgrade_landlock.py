"""Confine one rehearsal child with a Landlock ruleset the kernel enforces.

Mount flags, bind mounts and name checks all belong to a namespace that the
invoking user owns, so a process of the same user can reach into that namespace
and loosen them. A Landlock domain is different: it is attached to the child's
own credentials, it cannot be loosened by anyone, and every open, create,
remove, rename and truncate is checked against it at access time. A late mount,
a planted link or a descriptor reopened through ``/proc`` all resolve to the
same object, and the object is judged by where it sits, not by how it was named.

The policy is one write root, handed over as a descriptor the wrapper already
holds, read and execute access to the listed inputs only, and optionally TCP to
named ports only. A second layer, a seccomp filter on ``socket()``, decides the
kind of socket a child may create: Landlock's TCP rules see a port and not a
protocol (MPTCP reaches ports plain TCP cannot), and below ABI 10 it has no UDP
rule at all. Everything else is refused. There is no fallback: a kernel without
Landlock, or one older than ABI 6, and a machine the filter does not cover, are
refused by name so the caller can stop instead of running unconfined.

This file is deliberately self-contained, with standard-library imports only,
because the sandbox launcher embeds its source in the stub that runs inside the
sandbox, so no file on a path the invoking user can rewrite decides the policy.

It loads no native code when it is imported. ``ctypes`` is imported only when a
process builds the real kernel interface (``Libc``): the child that confines
itself, or a probe process that asks the kernel. A test therefore imports this
file freely, and reaches the kernel through a subprocess that returns typed facts.
"""

import errno
import os
import stat
import struct
from pathlib import Path
from typing import Protocol

MIN_ABI = 6  # cross-directory rename, truncation, TCP ports, device ioctl, scopes
UNIX_ABI = 9  # connecting to a pathname socket can be refused
UDP_ABI = 10  # UDP bind and connect/send rights
DNS_PORT = 53
SYS_CREATE_RULESET = 444
SYS_ADD_RULE = 445
SYS_RESTRICT_SELF = 446
CREATE_RULESET_VERSION = 1 << 0
RULE_PATH_BENEATH = 1
RULE_NET_PORT = 2
PR_SET_NO_NEW_PRIVS = 38

EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
REMOVE_DIR = 1 << 4
REMOVE_FILE = 1 << 5
MAKE_CHAR = 1 << 6
MAKE_DIR = 1 << 7
MAKE_REG = 1 << 8
MAKE_SOCK = 1 << 9
MAKE_FIFO = 1 << 10
MAKE_BLOCK = 1 << 11
MAKE_SYM = 1 << 12
REFER = 1 << 13  # ABI 2
TRUNCATE = 1 << 14  # ABI 3
IOCTL_DEV = 1 << 15  # ABI 5
RESOLVE_UNIX = 1 << 16  # ABI 9: connecting to a pathname socket
NET_BIND_TCP = 1 << 0  # ABI 4
NET_CONNECT_TCP = 1 << 1  # ABI 4
NET_BIND_UDP = 1 << 2  # ABI 10
NET_CONNECT_SEND_UDP = 1 << 3  # ABI 10
SCOPE_ABSTRACT_UNIX = 1 << 0  # ABI 6
SCOPE_SIGNAL = 1 << 1  # ABI 6

MAKE_ANY = (
    MAKE_CHAR | MAKE_DIR | MAKE_REG | MAKE_SOCK | MAKE_FIFO | MAKE_BLOCK | MAKE_SYM
)
READS = EXECUTE | READ_FILE | READ_DIR
WRITES = WRITE_FILE | REMOVE_DIR | REMOVE_FILE | MAKE_ANY
FILE_RIGHTS = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
SYSTEM_DEVICES = "/dev"


class LandlockUnavailableError(OSError):
    """The kernel cannot confine this child, so it must not run."""


class Kernel(Protocol):
    """What the policy needs of the kernel: system calls, and the errno of the last."""

    def syscall(self, number: int, *arguments: int | bytes | None) -> int:
        """Make one raw system call; a negative result sets ``errno()``."""
        ...

    def prctl(self, option: int, *arguments: int) -> int:
        """Make one ``prctl`` call."""
        ...

    def seccomp_filter(self, program: bytes) -> int:
        """Install a classic BPF program as a seccomp filter."""
        ...

    def errno(self) -> int:
        """Return the errno of the last failed call."""
        ...


class Libc:
    """The real kernel, through libc. ``ctypes`` loads here, not with this file."""

    def __init__(self) -> None:
        """Load libc; this is the one place native code enters this file."""
        import ctypes  # noqa: PLC0415 - only a confining child or a probe loads native code

        self._ctypes = ctypes
        self._libc = ctypes.CDLL(None, use_errno=True)

    def syscall(self, number: int, *arguments: int | bytes | None) -> int:
        """Make one raw system call through libc."""
        return int(self._libc.syscall(number, *arguments))

    def prctl(self, option: int, *arguments: int) -> int:
        """Make one ``prctl`` call through libc."""
        return int(self._libc.prctl(option, *arguments))

    def seccomp_filter(self, program: bytes) -> int:
        """Install a classic BPF program; the kernel copies it before this returns."""
        held = self._ctypes.create_string_buffer(program, len(program))
        # struct sock_fprog: an instruction count and a pointer, natively aligned.
        header = struct.pack("@HP", len(program) // 8, self._ctypes.addressof(held))
        prog = self._ctypes.create_string_buffer(header, len(header))
        return int(self._libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, prog, 0, 0))

    def errno(self) -> int:
        """Return the errno of this thread's last call, as ``ctypes`` recorded it."""
        return int(self._ctypes.get_errno())


def _libc() -> Kernel:
    return Libc()


def _query(libc: Kernel) -> tuple[int, int]:
    """Ask the kernel for its Landlock ABI; return the answer and its errno."""
    version = libc.syscall(SYS_CREATE_RULESET, None, 0, CREATE_RULESET_VERSION)
    return int(version), libc.errno()


def kernel_abi(libc: Kernel | None = None) -> int:
    """Return the kernel's Landlock ABI, or 0 when it has none. Never raises."""
    version, _ = _query(libc or _libc())
    return max(version, 0)


def abi(libc: Kernel | None = None) -> int:
    """Return the kernel's Landlock ABI, or refuse by name when it is unusable."""
    version, code = _query(libc or _libc())
    if version < 0:
        message = f"landlock_unavailable: {errno.errorcode.get(code, code)}"
        raise LandlockUnavailableError(code, message)
    if version < MIN_ABI:
        message = f"landlock_abi_too_old: {version} < {MIN_ABI}"
        raise LandlockUnavailableError(errno.ENOSYS, message)
    return version


def _filesystem_rights(version: int) -> int:
    rights = READS | WRITES | REFER | TRUNCATE | IOCTL_DEV
    return rights | RESOLVE_UNIX if version >= UNIX_ABI else rights


def _check(libc: Kernel, result: int, what: str) -> int:
    if result < 0:
        code = libc.errno()
        raise OSError(code, f"landlock_{what}_failed: {os.strerror(code)}")
    return result


def _rule_path(libc: Kernel, ruleset: int, target: int | str, access: int) -> None:
    """Allow ``access`` beneath one directory, or on one file, named by descriptor."""
    held = (
        os.open(target, os.O_PATH | os.O_CLOEXEC) if isinstance(target, str) else target
    )
    try:
        if not stat.S_ISDIR(os.fstat(held).st_mode):
            access &= FILE_RIGHTS
        attribute = struct.pack("<Qi", access, held)  # packed: no padding
        _check(
            libc,
            libc.syscall(SYS_ADD_RULE, ruleset, RULE_PATH_BENEATH, attribute, 0),
            "add_rule",
        )
    finally:
        if isinstance(target, str):
            os.close(held)


def _rule_net(libc: Kernel, ruleset: int, access: int, port: int) -> None:
    allowed = struct.pack("<QQ", access, port)
    _check(
        libc,
        libc.syscall(SYS_ADD_RULE, ruleset, RULE_NET_PORT, allowed, 0),
        "add_net_rule",
    )


def apply(
    write_roots: list[int],
    read_paths: list[str],
    connect_ports: list[int] | None = None,
    libc: Kernel | None = None,
) -> int:
    """Confine this process and everything it starts; return the ABI that applied.

    ``write_roots`` are descriptors of directories that may be written, created
    in, renamed within and removed from. ``read_paths`` may be read and
    executed. ``/dev`` is writable as a device directory only. With
    ``connect_ports`` TCP may connect to those ports and to nothing else; without
    it TCP is unrestricted. From ABI 10 UDP is handled too: refused outright with
    ports, and only port 53 without. Below ABI 10 Landlock has no UDP rule, and
    ``restrict_sockets`` is what keeps a datagram socket from being created.
    """
    found = libc or _libc()
    version = abi(found)
    net = NET_BIND_TCP | NET_CONNECT_TCP if connect_ports is not None else 0
    if version >= UDP_ABI:
        net |= NET_BIND_UDP | NET_CONNECT_SEND_UDP
    scoped = SCOPE_ABSTRACT_UNIX | SCOPE_SIGNAL
    attribute = struct.pack("<QQQ", _filesystem_rights(version), net, scoped)
    ruleset = found.syscall(SYS_CREATE_RULESET, attribute, len(attribute), 0)
    if ruleset < 0 and found.errno() == errno.EINVAL:
        # An ABI newer than this table names a right this build does not know.
        attribute = struct.pack(
            "<QQQ", _filesystem_rights(version) & ~RESOLVE_UNIX, net, scoped
        )
        ruleset = found.syscall(SYS_CREATE_RULESET, attribute, len(attribute), 0)
    ruleset = _check(found, ruleset, "create_ruleset")
    try:
        everything = _filesystem_rights(version)
        for root in write_roots:
            _rule_path(found, ruleset, root, everything)
        for path in read_paths:
            if Path(path).exists():
                _rule_path(found, ruleset, path, READS)
        if Path(SYSTEM_DEVICES).is_dir():
            devices = WRITE_FILE | TRUNCATE | IOCTL_DEV | READS
            _rule_path(found, ruleset, SYSTEM_DEVICES, devices)
        for port in connect_ports or []:
            _rule_net(found, ruleset, NET_CONNECT_TCP, port)
        if connect_ports is None and version >= UDP_ABI:
            # Name resolution only. Both UDP rights are handled, so the resolver's
            # automatic ephemeral source port needs BIND_UDP on port 0.
            _rule_net(found, ruleset, NET_CONNECT_SEND_UDP, DNS_PORT)
            _rule_net(found, ruleset, NET_BIND_UDP, 0)
        _check(found, found.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "no_new_privs")
        _check(found, found.syscall(SYS_RESTRICT_SELF, ruleset, 0), "restrict_self")
    finally:
        os.close(ruleset)
    return version


# --- the socket filter ------------------------------------------------------
# A classic BPF program on ``socket()`` and ``socketpair()``, installed with
# seccomp after Landlock. It allows the kinds of socket the rehearsal uses and
# refuses every other with EACCES (the errno Landlock gives). It cannot see the
# address ``connect()`` is given, so the port rule stays Landlock's.
SYS_SOCKET = 41
SYS_SOCKETPAIR = 53
SYS_IO_URING_SETUP = 425
AUDIT_ARCH_X86_64 = 0xC000003E
X32_SYSCALL_BIT = 0x40000000
PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_KILL_PROCESS = 0x80000000
SECCOMP_RET_ERRNO = 0x00050000
AF_UNIX, AF_INET, AF_INET6, AF_NETLINK = 1, 2, 10, 16
SOCK_STREAM, SOCK_DGRAM, SOCK_TYPE_MASK = 1, 2, 0xF
IPPROTO_TCP, IPPROTO_UDP, NETLINK_ROUTE = 6, 17, 0
OFFSET_NR, OFFSET_ARCH, OFFSET_ARG0, OFFSET_ARG1, OFFSET_ARG2 = 0, 4, 16, 24, 32
BPF_LOAD, BPF_AND, BPF_JUMP, BPF_JEQ, BPF_JSET, BPF_RETURN = (
    0x20,
    0x54,
    0x05,
    0x15,
    0x45,
    0x06,
)
_Step = tuple[str | None, int, str | None, str | None, int]


class _Program:
    """Collect steps with named jump targets, then resolve them to offsets."""

    def __init__(self) -> None:
        self.steps: list[_Step] = []

    def load(self, offset: int, label: str | None = None) -> None:
        self.steps.append((label, BPF_LOAD, None, None, offset))

    def mask(self, value: int) -> None:
        self.steps.append((None, BPF_AND, None, None, value))

    def equal(self, value: int, yes: str | None = None, no: str | None = None) -> None:
        self.steps.append((None, BPF_JEQ, yes, no, value))

    def anyof(self, value: int, yes: str) -> None:
        self.steps.append((None, BPF_JSET, yes, None, value))

    def jump(self, target: str, label: str | None = None) -> None:
        self.steps.append((label, BPF_JUMP, target, None, 0))

    def answer(self, label: str, value: int) -> None:
        self.steps.append((label, BPF_RETURN, None, None, value))

    def assemble(self) -> bytes:
        places = {label: n for n, (label, *_) in enumerate(self.steps) if label}
        out = b""
        for n, (_, code, yes, no, value) in enumerate(self.steps):
            near: dict[str | None, int] = {None: 0}
            near.update({name: place - n - 1 for name, place in places.items()})
            if code == BPF_JUMP:
                out += struct.pack("<HBBI", code, 0, 0, near[yes])
            else:
                out += struct.pack("<HBBI", code, near[yes], near[no], value)
        return out


def socket_filter(fetching: bool) -> bytes:
    """Return the BPF program for a restricted child, or for a fetching one.

    A fetching child (dependency sync) may also create UDP sockets and route
    netlink, which name resolution needs. No other kind is ever allowed, and
    ``io_uring_setup`` is refused because a ring can open sockets without
    calling ``socket()``. A foreign architecture is killed: its call numbers
    differ and ``socketcall`` would bypass the table.
    """
    machine = os.uname().machine
    if machine != "x86_64":
        message = f"socket_filter_unsupported_machine: {machine}"
        raise LandlockUnavailableError(errno.ENOSYS, message)
    deny = SECCOMP_RET_ERRNO | errno.EACCES
    program = _Program()
    program.load(OFFSET_ARCH)
    program.equal(AUDIT_ARCH_X86_64, no="kill")
    program.load(OFFSET_NR)
    program.anyof(X32_SYSCALL_BIT, "kill")
    program.equal(SYS_IO_URING_SETUP, yes="no_ring")
    program.equal(SYS_SOCKET, yes="socket")
    program.equal(SYS_SOCKETPAIR, yes="pair")
    program.jump("allow")
    program.load(OFFSET_ARG0, "socket")
    program.equal(AF_UNIX, yes="allow")
    program.equal(AF_INET, yes="inet")
    program.equal(AF_INET6, yes="inet")
    program.equal(AF_NETLINK, yes="netlink")
    program.jump("deny")
    program.load(OFFSET_ARG1, "inet")
    program.mask(SOCK_TYPE_MASK)
    program.equal(SOCK_STREAM, yes="stream")
    program.equal(SOCK_DGRAM, yes="datagram")
    program.jump("deny")
    program.load(OFFSET_ARG2, "stream")
    program.equal(0, yes="allow")
    program.equal(IPPROTO_TCP, yes="allow")
    program.jump("deny")
    if fetching:
        program.load(OFFSET_ARG2, "datagram")
        program.equal(0, yes="allow")
        program.equal(IPPROTO_UDP, yes="allow")
        program.jump("deny")
        program.load(OFFSET_ARG2, "netlink")
        program.equal(NETLINK_ROUTE, yes="allow")
        program.jump("deny")
    else:
        program.jump("deny", "datagram")
        program.jump("deny", "netlink")
    program.load(OFFSET_ARG0, "pair")
    program.equal(AF_UNIX, yes="allow")
    program.jump("deny")
    program.answer("allow", SECCOMP_RET_ALLOW)
    program.answer("deny", deny)
    program.answer("no_ring", SECCOMP_RET_ERRNO | errno.ENOSYS)
    program.answer("kill", SECCOMP_RET_KILL_PROCESS)
    return program.assemble()


def restrict_sockets(fetching: bool, libc: Kernel | None = None) -> None:
    """Install the socket filter on this process and everything it starts."""
    found = libc or _libc()
    program = socket_filter(fetching)
    if (
        found.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
        or found.seccomp_filter(program) != 0
    ):
        code = found.errno()
        message = f"socket_filter_failed: {errno.errorcode.get(code, code)}"
        raise LandlockUnavailableError(code, message)
