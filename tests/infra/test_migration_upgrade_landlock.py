"""The Landlock layer confines a child by kernel policy, and refuses to be absent."""

import errno
import os
import socket
import struct
import subprocess
import sys
import textwrap
import types
from collections.abc import Callable
from pathlib import Path

import pytest
from ops.testing import migration_upgrade_landlock as landlock

from infra import landlock_probe as probe

MODULE = Path(landlock.__file__)
INFRA = Path(__file__).resolve().parent
# Asked once, without raising, through a subprocess: an old kernel must not stop the
# suite collecting, and the test process loads no native code (KEK's tripwire).
ABI = probe.kernel_abi()
requires_landlock = pytest.mark.skipif(
    ABI < landlock.MIN_ABI,
    reason=f"needs Landlock ABI {landlock.MIN_ABI} or newer; this kernel has {ABI}",
)
requires_unix_rights = pytest.mark.skipif(
    ABI < landlock.UNIX_ABI,
    reason=f"pathname sockets need ABI {landlock.UNIX_ABI}; this kernel has {ABI}",
)
requires_udp_rights = pytest.mark.skipif(
    ABI < landlock.UDP_ABI,
    reason=f"UDP rights exist from ABI {landlock.UDP_ABI}; this kernel has {ABI}",
)


class _Kernel:
    """A kernel whose landlock_create_ruleset answers as a given kernel would."""

    def __init__(self, answer: int, code: int = 0) -> None:
        self.answer = answer
        self.code = code

    def syscall(self, *_arguments: object) -> int:
        return self.answer

    def errno(self) -> int:
        return self.code if self.answer < 0 else 0


def test_a_kernel_without_landlock_is_refused_by_name() -> None:
    with pytest.raises(landlock.LandlockUnavailableError, match="landlock_unavailable"):
        landlock.abi(_Kernel(-1, errno.ENOSYS))  # type: ignore[arg-type]
    with pytest.raises(landlock.LandlockUnavailableError, match="landlock_unavailable"):
        landlock.apply([], [], libc=_Kernel(-1, errno.EOPNOTSUPP))  # type: ignore[arg-type]


def test_a_kernel_below_the_minimum_abi_is_refused_by_name() -> None:
    with pytest.raises(landlock.LandlockUnavailableError, match="landlock_abi_too_old"):
        landlock.abi(_Kernel(landlock.MIN_ABI - 1))  # type: ignore[arg-type]
    assert landlock.abi(_Kernel(landlock.MIN_ABI)) == landlock.MIN_ABI  # type: ignore[arg-type]


def test_asking_for_the_abi_never_raises() -> None:
    assert landlock.kernel_abi(_Kernel(-1, errno.ENOSYS)) == 0  # type: ignore[arg-type]
    assert landlock.kernel_abi(_Kernel(8)) == 8  # type: ignore[arg-type]


@requires_landlock
def test_this_host_enforces_a_usable_abi() -> None:
    assert probe.refusal() is None
    assert probe.kernel_abi() >= landlock.MIN_ABI


INDEPENDENT_QUERY = (
    "import ctypes\nprint(max(int(ctypes.CDLL(None).syscall(444, None, 0, 1)), 0))\n"
)


def _real_abi() -> int:
    """The kernel's own answer, by a second route that shares no code with the probe."""
    result = subprocess.run(  # noqa: S603 - fixed interpreter and closed script
        [sys.executable, "-I", "-c", INDEPENDENT_QUERY],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return int(result.stdout)


def test_the_probe_agrees_with_an_independent_kernel_query() -> None:
    ceiling = probe.active_ceiling()
    real = _real_abi()

    assert probe.kernel_abi() == (real if ceiling is None else min(ceiling, real))


@pytest.mark.parametrize("ceiling", [0, 3, 8])
def test_the_probe_answers_as_a_kernel_of_the_asked_ceiling_would(ceiling: int) -> None:
    effective = min(ceiling, _real_abi())

    assert probe.kernel_abi(ceiling=ceiling) == effective
    if ceiling == 0:
        assert probe.refusal(ceiling=0) == "landlock_unavailable: ENOSYS"
    elif effective >= landlock.MIN_ABI:
        assert probe.refusal(ceiling=ceiling) is None
    elif effective > 0:
        assert probe.refusal(ceiling=ceiling) == (
            f"landlock_abi_too_old: {effective} < {landlock.MIN_ABI}"
        )


CONFINED = textwrap.dedent(
    """
    import errno, os, socket, sys, tempfile
    sys.path.insert(0, os.path.dirname(sys.argv[1]))
    import migration_upgrade_landlock as landlock

    base = tempfile.mkdtemp(prefix="landlock.")
    run, foreign = os.path.join(base, "run"), os.path.join(base, "foreign")
    os.mkdir(run)
    os.mkdir(foreign)
    victim = os.path.join(foreign, "victim")
    open(victim, "w").write("ORIGINAL")
    os.symlink(victim, os.path.join(run, "planted"))
    held = os.open(run, os.O_PATH)
    version = landlock.apply(
        [held], ["/usr", "/lib", "/lib64", "/etc", sys.prefix, sys.base_prefix, foreign]
    )

    def attempt(label, action):
        try:
            action()
            print(label, "ALLOWED")
        except OSError as error:
            print(label, errno.errorcode.get(error.errno, error.errno))

    def reopen():
        return open(f"/proc/self/fd/{os.open(victim, os.O_RDONLY)}", "w").write("PWN")

    attempt("inside-write", lambda: open(os.path.join(run, "ok"), "w").write("x"))
    attempt("inside-mkdir", lambda: os.mkdir(os.path.join(run, "d")))
    ok, ok2 = os.path.join(run, "ok"), os.path.join(run, "ok2")
    attempt("inside-rename", lambda: os.rename(ok, ok2))
    planted = os.path.join(run, "planted")
    attempt("planted-link", lambda: open(planted, "w").write("PWN"))
    attempt("foreign-write", lambda: open(victim, "w").write("PWN"))
    attempt("foreign-append", lambda: open(victim, "a").write("PWN"))
    attempt("foreign-truncate", lambda: os.truncate(victim, 0))
    attempt("foreign-unlink", lambda: os.unlink(victim))
    attempt("foreign-rename", lambda: os.rename(victim, victim + "2"))
    attempt("foreign-create", lambda: open(os.path.join(foreign, "new"), "w"))
    attempt("foreign-mkdir", lambda: os.mkdir(os.path.join(foreign, "nd")))
    hard = os.path.join(run, "hard")
    attempt("foreign-hardlink-in", lambda: os.link(victim, hard))
    attempt("proc-fd-reopen", reopen)
    attempt("foreign-read", lambda: open(victim).read())
    print("VICTIM", open(victim).read())
    """
)


@requires_landlock
def test_the_kernel_refuses_every_write_outside_the_one_root() -> None:
    result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
        ["/usr/bin/python3", "-c", CONFINED, str(MODULE)],
        capture_output=True,
        text=True,
        check=False,
    )

    lines = dict(line.split(" ", 1) for line in result.stdout.splitlines())
    assert result.returncode == 0, result.stderr
    for allowed in ("inside-write", "inside-mkdir", "inside-rename", "foreign-read"):
        assert lines[allowed] == "ALLOWED", (allowed, result.stdout)
    for refused in (
        "planted-link",
        "foreign-write",
        "foreign-append",
        "foreign-truncate",
        "foreign-unlink",
        "foreign-rename",
        "foreign-create",
        "foreign-mkdir",
        "foreign-hardlink-in",
        "proc-fd-reopen",
    ):
        assert lines[refused] != "ALLOWED", (refused, result.stdout)
    assert lines["VICTIM"] == "ORIGINAL"


@requires_landlock
def test_tcp_reaches_only_the_named_port() -> None:
    probe = textwrap.dedent(
        """
        import errno, os, socket, sys
        sys.path.insert(0, os.path.dirname(sys.argv[1]))
        import migration_upgrade_landlock as landlock
        allowed, other = int(sys.argv[2]), int(sys.argv[3])
        landlock.apply([], ["/usr", "/lib", "/lib64", "/etc", sys.prefix], [allowed])
        for label, port in (("allowed", allowed), ("other", other)):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=5).close()
                print(label, "CONNECTED")
            except OSError as error:
                print(label, errno.errorcode.get(error.errno, error.errno))
        """
    )
    first, second = socket.socket(), socket.socket()
    try:
        for server in (first, second):
            server.bind(("127.0.0.1", 0))
            server.listen(4)
        ports = [first.getsockname()[1], second.getsockname()[1]]
        result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
            ["/usr/bin/python3", "-c", probe, str(MODULE), *map(str, ports)],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        first.close()
        second.close()

    assert result.stdout.splitlines() == ["allowed CONNECTED", "other EACCES"], (
        result.stdout + result.stderr
    )


UDP_PROBE = textwrap.dedent(
    """
    import errno, os, socket, sys
    sys.path.insert(0, os.path.dirname(sys.argv[1]))
    import migration_upgrade_landlock as landlock

    mode, datagram_port, tcp_port = sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    landlock.apply(
        [],
        ["/usr", "/lib", "/lib64", "/etc", sys.prefix],
        [tcp_port] if mode == "ports" else None,
    )

    def attempt(label, action):
        try:
            action()
            print(label, "ALLOWED")
        except OSError as error:
            print(label, errno.errorcode.get(error.errno, error.errno))

    def datagram(port):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.sendto(b"x", ("127.0.0.1", port))

    def bind():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.bind(("127.0.0.1", 0))

    def connect():
        socket.create_connection(("127.0.0.1", tcp_port), timeout=5).close()

    attempt("send-host", lambda: datagram(datagram_port))
    attempt("send-dns", lambda: datagram(53))
    attempt("bind", bind)
    attempt("resolve", lambda: socket.getaddrinfo("localhost", tcp_port))
    attempt("tcp", connect)
    """
)


def _probe_udp(mode: str) -> dict[str, str]:
    """Run the confined probe; the host listener must have received nothing."""
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener,
        socket.socket() as server,
    ):
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(0)
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
            [
                "/usr/bin/python3",
                "-c",
                UDP_PROBE,
                str(MODULE),
                mode,
                str(listener.getsockname()[1]),
                str(server.getsockname()[1]),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        with pytest.raises(BlockingIOError):
            listener.recv(1)
    return dict(line.split(" ", 1) for line in result.stdout.splitlines())


@requires_udp_rights
def test_no_datagram_is_sent_bound_or_connected_while_tcp_ports_are_named() -> None:
    assert _probe_udp("ports") == {
        "send-host": "EACCES",
        "send-dns": "EACCES",
        "bind": "EACCES",
        "resolve": "ALLOWED",
        "tcp": "ALLOWED",
    }


@requires_udp_rights
def test_a_fetching_child_reaches_only_the_dns_port_over_udp() -> None:
    seen = _probe_udp("open")

    assert seen["send-host"] == "EACCES"
    assert seen["send-dns"] == "ALLOWED"
    assert seen["tcp"] == "ALLOWED"


UNIX_PROBE = textwrap.dedent(
    """
    import errno, os, socket, sys, tempfile
    sys.path.insert(0, os.path.dirname(sys.argv[1]))
    import migration_upgrade_landlock as landlock

    base = tempfile.mkdtemp(prefix="ll")
    path = os.path.join(base, "s.sock")
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.listen(1)
    landlock.apply([], ["/usr", "/lib", "/lib64", "/etc", sys.prefix, base])
    try:
        socket.socket(socket.AF_UNIX).connect(path)
        print("CONNECTED")
    except OSError as error:
        print(errno.errorcode.get(error.errno, error.errno))
    """
)


@requires_unix_rights
def test_a_pathname_unix_socket_is_refused() -> None:
    result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
        ["/usr/bin/python3", "-c", UNIX_PROBE, str(MODULE)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.stdout.strip() == "EACCES", result.stdout + result.stderr


# --- the socket filter ------------------------------------------------------
ALLOW = landlock.SECCOMP_RET_ALLOW
DENY = landlock.SECCOMP_RET_ERRNO | errno.EACCES
NO_RING = landlock.SECCOMP_RET_ERRNO | errno.ENOSYS
KILL = landlock.SECCOMP_RET_KILL_PROCESS
FLAGS = 0x80000 | 0x800  # SOCK_CLOEXEC | SOCK_NONBLOCK
STREAM, DGRAM, RAW, SEQPACKET = 1, 2, 3, 5
UNIX, INET, INET6, NETLINK, PACKET, VSOCK, SMC = 1, 2, 10, 16, 17, 40, 43
MPTCP, SCTP, UDPLITE, ICMP = 262, 132, 136, 1
# (domain, type, protocol): the decision for a restricted child, then a fetching one.
SOCKET_TABLE = {
    "unix stream": ((UNIX, STREAM, 0), ALLOW, ALLOW),
    "unix datagram": ((UNIX, DGRAM, 0), ALLOW, ALLOW),
    "tcp4": ((INET, STREAM, 0), ALLOW, ALLOW),
    "tcp4 with type flags and protocol 6": ((INET, STREAM | FLAGS, 6), ALLOW, ALLOW),
    "tcp6": ((INET6, STREAM, 0), ALLOW, ALLOW),
    "mptcp": ((INET, STREAM, MPTCP), DENY, DENY),
    "mptcp6": ((INET6, STREAM | FLAGS, MPTCP), DENY, DENY),
    "sctp": ((INET, STREAM, SCTP), DENY, DENY),
    "udp4": ((INET, DGRAM, 0), DENY, ALLOW),
    "udp4 with type flags": ((INET, DGRAM | FLAGS, 17), DENY, ALLOW),
    "udp6": ((INET6, DGRAM, 0), DENY, ALLOW),
    "udp-lite": ((INET, DGRAM, UDPLITE), DENY, DENY),
    "icmp datagram": ((INET, DGRAM, ICMP), DENY, DENY),
    "raw": ((INET, RAW, 1), DENY, DENY),
    "seqpacket": ((INET, SEQPACKET, 0), DENY, DENY),
    "packet": ((PACKET, RAW, 0), DENY, DENY),
    "netlink route": ((NETLINK, RAW, 0), DENY, ALLOW),
    "netlink uevent": ((NETLINK, RAW, 15), DENY, DENY),
    "smc": ((SMC, STREAM, 0), DENY, DENY),
    "vsock": ((VSOCK, STREAM, 0), DENY, DENY),
}


def _decide(
    program: bytes,
    number: int,
    arguments: tuple[int, int, int] = (0, 0, 0),
    arch: int = landlock.AUDIT_ARCH_X86_64,
) -> int:
    """Run the emitted classic BPF over a synthetic seccomp_data, as the kernel does."""
    data = struct.pack("<iIQ6Q", number, arch, 0, *arguments, 0, 0, 0)
    steps = [
        struct.unpack_from("<HBBI", program, n * 8) for n in range(len(program) // 8)
    ]
    accumulator, counter = 0, 0
    while True:
        code, yes, no, value = steps[counter]
        if code == landlock.BPF_LOAD:
            accumulator = struct.unpack_from("<I", data, value)[0]
        elif code == landlock.BPF_AND:
            accumulator &= value
        elif code == landlock.BPF_JEQ:
            counter += yes if accumulator == value else no
        elif code == landlock.BPF_JSET:
            counter += yes if accumulator & value else no
        elif code == landlock.BPF_JUMP:
            counter += value
        elif code == landlock.BPF_RETURN:
            return int(value)
        else:
            message = f"unknown BPF opcode {code:#x}"
            raise AssertionError(message)
        counter += 1


@pytest.mark.parametrize("kind", SOCKET_TABLE)
def test_the_emitted_filter_decides_each_socket_as_the_table_says(kind: str) -> None:
    arguments, restricted, fetching = SOCKET_TABLE[kind]

    assert (
        _decide(landlock.socket_filter(fetching=False), landlock.SYS_SOCKET, arguments)
        == restricted
    )
    assert (
        _decide(landlock.socket_filter(fetching=True), landlock.SYS_SOCKET, arguments)
        == fetching
    )


@pytest.mark.parametrize("fetching", [False, True])
def test_the_emitted_filter_refuses_a_ring_a_foreign_arch_and_x32(
    fetching: bool,
) -> None:
    program = landlock.socket_filter(fetching=fetching)

    assert _decide(program, landlock.SYS_IO_URING_SETUP) == NO_RING
    assert (
        _decide(program, landlock.SYS_SOCKET, (INET, STREAM, 0), arch=0x40000003)
        == KILL
    )
    assert _decide(program, landlock.SYS_SOCKET | landlock.X32_SYSCALL_BIT) == KILL
    assert _decide(program, landlock.SYS_SOCKETPAIR, (UNIX, STREAM, 0)) == ALLOW
    assert _decide(program, landlock.SYS_SOCKETPAIR, (INET, STREAM, 0)) == DENY
    assert _decide(program, 0) == ALLOW  # read(2) and every other call


def test_an_unsupported_machine_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "uname", lambda: types.SimpleNamespace(machine="aarch64"))

    with pytest.raises(
        landlock.LandlockUnavailableError, match="unsupported_machine: aarch64"
    ):
        landlock.socket_filter(fetching=False)


def test_a_filter_the_kernel_will_not_install_is_refused_by_name() -> None:
    class Refusing:
        def prctl(self, option: int, *_rest: object) -> int:
            assert option == landlock.PR_SET_NO_NEW_PRIVS
            return 0

        def seccomp_filter(self, program: bytes) -> int:
            assert program
            return -1

        def errno(self) -> int:
            return errno.EPERM

    with pytest.raises(
        landlock.LandlockUnavailableError, match="socket_filter_failed: EPERM"
    ):
        landlock.restrict_sockets(fetching=False, libc=Refusing())  # type: ignore[arg-type]


SOCKET_KINDS = textwrap.dedent(
    """
    import ctypes, errno, os, socket, subprocess, sys
    sys.path.insert(0, os.path.dirname(sys.argv[1]))
    import migration_upgrade_landlock as landlock

    landlock.restrict_sockets(sys.argv[2] == "fetching")

    def attempt(label, *arguments):
        try:
            socket.socket(*arguments).close()
            print(label, "ALLOWED")
        except OSError as error:
            print(label, errno.errorcode.get(error.errno, error.errno))

    flags = socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK
    attempt("raw", socket.AF_INET, socket.SOCK_RAW, 1)
    attempt("packet", 17, socket.SOCK_RAW, 0)
    attempt("netlink-uevent", socket.AF_NETLINK, socket.SOCK_RAW, 15)
    attempt("netlink-route", socket.AF_NETLINK, socket.SOCK_RAW, 0)
    attempt("sctp", socket.AF_INET, socket.SOCK_STREAM, 132)
    attempt("smc", 43, socket.SOCK_STREAM, 0)
    attempt("vsock", 40, socket.SOCK_STREAM, 0)
    attempt("udp-lite", socket.AF_INET, socket.SOCK_DGRAM, 136)
    attempt("icmp-datagram", socket.AF_INET, socket.SOCK_DGRAM, 1)
    attempt("udp", socket.AF_INET, socket.SOCK_DGRAM)
    attempt("tcp", socket.AF_INET, socket.SOCK_STREAM)
    attempt("tcp6-flags", socket.AF_INET6, socket.SOCK_STREAM | flags, 6)
    attempt("unix-stream", socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        first, second = socket.socketpair()
        first.close()
        second.close()
        print("unix-pair ALLOWED")
    except OSError as error:
        print("unix-pair", errno.errorcode.get(error.errno, error.errno))
    ring = ctypes.CDLL(None, use_errno=True).syscall(425, 4, None)
    named = errno.errorcode.get(ctypes.get_errno())
    print("io-uring", "ALLOWED" if ring >= 0 else named)
    after = subprocess.run(
        [sys.executable, "-c", sys.argv[3]], capture_output=True, text=True
    )
    print("udp-after-exec", after.stdout.strip())
    """
)
UDP_AFTER_EXEC = (
    "import errno, socket\n"
    "try:\n"
    "    socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
    "    print('ALLOWED')\n"
    "except OSError as error:\n"
    "    print(errno.errorcode[error.errno])\n"
)


def _kinds(profile: str) -> dict[str, str]:
    result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
        ["/usr/bin/python3", "-c", SOCKET_KINDS, str(MODULE), profile, UDP_AFTER_EXEC],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split(" ", 1) for line in result.stdout.splitlines())


def test_a_restricted_child_can_create_only_unix_and_plain_tcp_sockets() -> None:
    refused = "EACCES"

    assert _kinds("restricted") == {
        "raw": refused,
        "packet": refused,
        "netlink-uevent": refused,
        "netlink-route": refused,
        "sctp": refused,
        "smc": refused,
        "vsock": refused,
        "udp-lite": refused,
        "icmp-datagram": refused,
        "udp": refused,
        "tcp": "ALLOWED",
        "tcp6-flags": "ALLOWED",
        "unix-stream": "ALLOWED",
        "unix-pair": "ALLOWED",
        "io-uring": "ENOSYS",
        "udp-after-exec": refused,
    }


def test_a_fetching_child_adds_only_udp_and_route_netlink() -> None:
    seen = _kinds("fetching")

    assert seen["udp"] == "ALLOWED"
    assert seen["netlink-route"] == "ALLOWED"
    assert seen["udp-after-exec"] == "ALLOWED"
    assert seen["tcp"] == "ALLOWED"
    for kind in ("raw", "packet", "netlink-uevent", "sctp", "smc", "vsock", "udp-lite"):
        assert seen[kind] == "EACCES", kind
    assert seen["icmp-datagram"] == "EACCES"
    assert seen["io-uring"] == "ENOSYS"


DELIVERY = textwrap.dedent(
    """
    import errno, os, socket, sys
    sys.path.insert(0, os.path.dirname(sys.argv[1]))
    import migration_upgrade_landlock as landlock

    ceiling, infra = int(sys.argv[2]), sys.argv[3]
    udp4, udp6, mptcp_port, database = (int(value) for value in sys.argv[4:8])
    if ceiling:
        # A kernel of this ABI as well, with the policy the launcher applies.
        sys.path.insert(0, infra)
        import landlock_emulated_kernel
        landlock_emulated_kernel.install(landlock, ceiling)
        readable = ["/usr", "/lib", "/lib64", "/etc", sys.prefix]
        print("ABI", landlock.apply([], readable, [database]))
    landlock.restrict_sockets(False)

    def attempt(label, action):
        try:
            action()
            print(label, "ALLOWED")
        except OSError as error:
            print(label, errno.errorcode.get(error.errno, error.errno))

    flags = socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK

    def send(family, port, extra=0):
        with socket.socket(family, socket.SOCK_DGRAM | extra) as udp:
            udp.sendto(b"x", ("127.0.0.1" if family == socket.AF_INET else "::1", port))

    attempt("udp4-send", lambda: send(socket.AF_INET, udp4))
    attempt("udp4-send-flags", lambda: send(socket.AF_INET, udp4, flags))
    attempt("udp6-send", lambda: send(socket.AF_INET6, udp6))
    def datagram():
        return socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def multipath():
        return socket.socket(socket.AF_INET, socket.SOCK_STREAM, 262)

    attempt("udp-bind", lambda: datagram().bind(("127.0.0.1", 0)))
    attempt("udp-connect", lambda: datagram().connect(("127.0.0.1", udp4)))
    attempt("mptcp", lambda: multipath().connect(("127.0.0.1", mptcp_port)))
    """
)


@pytest.mark.parametrize(
    "ceiling",
    [
        pytest.param(0, id="filter_alone"),
        pytest.param(8, id="emulated_abi_8", marks=requires_landlock),
    ],
)
def test_no_datagram_and_no_mptcp_reaches_a_host_listener(
    ceiling: int, record_property: Callable[[str, object], None]
) -> None:
    """The filter refuses these on its own, so the result does not depend on the ABI."""
    try:
        socket.socket(socket.AF_INET, socket.SOCK_STREAM, 262).close()
        available = True
    except OSError:
        available = False
    record_property("mptcp_available_to_an_unconfined_process", str(available))
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp4,
        socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as udp6,
        socket.socket() as mptcp_target,
        socket.socket() as database,
    ):
        udp4.bind(("127.0.0.1", 0))
        udp6.bind(("::1", 0))
        mptcp_target.bind(("127.0.0.1", 0))
        mptcp_target.listen(4)
        database.bind(("127.0.0.1", 0))
        database.listen(4)
        for held in (udp4, udp6, mptcp_target):
            held.settimeout(0)
        result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
            [
                "/usr/bin/python3",
                "-c",
                DELIVERY,
                str(MODULE),
                str(ceiling),
                str(INFRA),
                str(udp4.getsockname()[1]),
                str(udp6.getsockname()[1]),
                str(mptcp_target.getsockname()[1]),
                str(database.getsockname()[1]),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        seen = dict(line.split(" ", 1) for line in result.stdout.splitlines())

        assert result.returncode == 0, result.stderr
        for attempt in (
            "udp4-send",
            "udp4-send-flags",
            "udp6-send",
            "udp-bind",
            "udp-connect",
            "mptcp",
        ):
            assert seen[attempt] == "EACCES", (attempt, result.stdout)
        if ceiling:
            assert seen["ABI"] == str(ceiling)
        with pytest.raises(BlockingIOError):
            udp4.recv(1)
        with pytest.raises(BlockingIOError):
            udp6.recv(1)
        with pytest.raises(BlockingIOError):
            mptcp_target.accept()


PORTS = textwrap.dedent(
    """
    import errno, os, socket, sys
    sys.path.insert(0, os.path.dirname(sys.argv[1]))
    import migration_upgrade_landlock as landlock

    allowed, other = int(sys.argv[2]), int(sys.argv[3])
    landlock.apply([], ["/usr", "/lib", "/lib64", "/etc", sys.prefix], [allowed])
    landlock.restrict_sockets(False)

    def attempt(label, action):
        try:
            action()
            print(label, "ALLOWED")
        except OSError as error:
            named = errno.errorcode.get(error.errno, error.errno)
            # A non-blocking connect that has begun reports EINPROGRESS.
            print(label, "ALLOWED" if named == "EINPROGRESS" else named)

    flags = socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK

    def connect(port, flags_=0, protocol=0):
        kind = socket.SOCK_STREAM | flags_
        socket.socket(socket.AF_INET, kind, protocol).connect(("127.0.0.1", port))

    def fast_open_send():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.sendto(b"x", 0x20000000, ("127.0.0.1", other))

    def fast_open_connect():
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_TCP, 30, 1)
        sock.connect(("127.0.0.1", other))

    attempt("allowed", lambda: connect(allowed))
    attempt("allowed-flags-protocol", lambda: connect(allowed, flags, 6))
    attempt("other", lambda: connect(other))
    attempt("other-fast-open-send", fast_open_send)
    attempt("other-fast-open-connect", fast_open_connect)
    attempt("bind", lambda: socket.socket().bind(("127.0.0.1", 0)))
    """
)


@requires_landlock
def test_only_the_database_port_connects_and_nothing_binds() -> None:
    with socket.socket() as database, socket.socket() as other:
        for server in (database, other):
            server.bind(("127.0.0.1", 0))
            server.listen(8)
            server.settimeout(0)
        result = subprocess.run(  # noqa: S603 - fixed probe in a throwaway process
            [
                "/usr/bin/python3",
                "-c",
                PORTS,
                str(MODULE),
                str(database.getsockname()[1]),
                str(other.getsockname()[1]),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        seen = dict(line.split(" ", 1) for line in result.stdout.splitlines())

        assert result.returncode == 0, result.stderr
        assert seen["allowed"] == "ALLOWED"
        assert seen["allowed-flags-protocol"] == "ALLOWED"
        for refused in (
            "other",
            "other-fast-open-send",
            "other-fast-open-connect",
            "bind",
        ):
            assert seen[refused] == "EACCES", (refused, result.stdout)
        with pytest.raises(BlockingIOError):
            other.accept()
