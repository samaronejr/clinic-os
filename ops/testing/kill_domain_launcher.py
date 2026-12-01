"""Standalone lifeline subreaper. This module has no in-process native API."""

from __future__ import annotations

import errno
import fcntl
import importlib
import math
import os
import re
import select
import signal
import socket
import sys
import time
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

if (
    __name__ != "__main__"
    or not sys.flags.isolated
    or not sys.flags.no_site
    or Path("/proc/self/cmdline").read_bytes().split(b"\0")[1:5]
    != [b"-I", b"-S", b"-B", os.fsencode(Path(__file__).resolve())]
):
    message = "the kill-domain launcher is an isolated executable, not a module"
    raise ImportError(message)
else:
    import ctypes as c

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ops.testing import kill_domain_protocol as wire
from ops.testing.cgroup_probe_child import run_armed_probe
from ops.testing.f3_cli import supervisor_entry
from ops.testing.kill_domain_cgroup import Domain, DomainError, private_domain
from ops.testing.kill_domain_fds import validate
from ops.testing.kill_domain_observation import DeadlineCut, private_sink
from ops.testing.kill_domain_payload import prepare

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from typing import Never

_PEEK: Final = os.WEXITED | os.WNOHANG | os.WNOWAIT
_SUBREAPER: Final = 36
_RESET_MASK: Final = 0x08
_SETSID: Final = 0x80
_INTO_CGROUP: Final = 0x100
_ARGS: Final = 11
_CLEANUP: Final = wire.RECOVERY_SECONDS
_LAST_STDIO: Final = 2
_RENAME_ARGS: Final = 4
_PRIVATE_CHANNELS: Final = 3
_DSN_LIMIT: Final = 8192
_DATABASE_PORT: Final = 5432
_PIDFD_SIGNAL_PROCESS_GROUP: Final = 1 << 2  # Linux 6.9 UAPI, linux/pidfd.h.
_GROUP_FLOOR: Final = (6, 9)


class _Attributes(c.Structure):
    _fields_ = (
        ("flags", c.c_short),
        ("pgrp", c.c_int),
        ("defaults", c.c_ulong * (128 // c.sizeof(c.c_ulong))),
        ("mask", c.c_ulong * (128 // c.sizeof(c.c_ulong))),
        ("priority", c.c_int),
        ("policy", c.c_int),
        ("cgroup", c.c_int),
        ("reserved", c.c_int * 15),
    )


class _Actions(c.Structure):
    _fields_ = (
        ("allocated", c.c_int),
        ("used", c.c_int),
        ("actions", c.c_void_p),
        ("reserved", c.c_int * 16),
    )


def _check(code: int) -> None:
    if code:
        raise OSError(code, os.strerror(code))


def _library() -> c.CDLL:
    lib = c.CDLL("libc.so.6", use_errno=True)
    lib.prctl.argtypes = (c.c_int, c.c_ulong, c.c_ulong, c.c_ulong, c.c_ulong)
    lib.posix_spawnattr_init.argtypes = (c.POINTER(_Attributes),)
    lib.posix_spawnattr_destroy.argtypes = (c.POINTER(_Attributes),)
    lib.posix_spawnattr_setflags.argtypes = (c.POINTER(_Attributes), c.c_short)
    lib.posix_spawnattr_setcgroup_np.argtypes = (c.POINTER(_Attributes), c.c_int)
    lib.posix_spawnattr_setsigmask.argtypes = (c.POINTER(_Attributes), c.c_void_p)
    lib.posix_spawn_file_actions_init.argtypes = (c.POINTER(_Actions),)
    lib.posix_spawn_file_actions_destroy.argtypes = (c.POINTER(_Actions),)
    lib.posix_spawn_file_actions_adddup2.argtypes = (
        c.POINTER(_Actions),
        c.c_int,
        c.c_int,
    )
    lib.pidfd_spawn.argtypes = (
        c.POINTER(c.c_int),
        c.c_char_p,
        c.POINTER(_Actions),
        c.POINTER(_Attributes),
        c.POINTER(c.c_char_p),
        c.POINTER(c.c_char_p),
    )
    return lib


def _rename_no_replace(args: list[str]) -> int:
    """Perform exactly one no-replace rename with the caller's directory FDs."""
    if len(args) != _RENAME_ARGS:
        return errno.EINVAL
    src, source, dst, destination = args
    if any(
        not name or name in {".", ".."} or "/" in name for name in (source, destination)
    ):
        return errno.EINVAL
    library = _library()
    operation = library.renameat2
    operation.argtypes = (c.c_int, c.c_char_p, c.c_int, c.c_char_p, c.c_uint)
    operation.restype = c.c_int
    if operation(int(src), os.fsencode(source), int(dst), os.fsencode(destination), 1):
        return c.get_errno()
    return 0


def _subreaper(lib: c.CDLL) -> None:
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    if lib.prctl(_SUBREAPER, 1, 0, 0, 0) != 0:
        code = c.get_errno()
        raise OSError(code, os.strerror(code))


def _vector(values: Sequence[str]) -> c.Array[c.c_char_p]:
    encoded = tuple(os.fsencode(value) for value in values)
    if any(b"\0" in value for value in encoded):
        message = "invalid launch argument"
        raise ValueError(message)
    return (c.c_char_p * (len(encoded) + 1))(*encoded, None)


@dataclass(frozen=True, slots=True)
class Request:
    """Describe only the file actions and deadline of this one private job."""

    life: int
    status: int
    spec: int
    input_fd: int
    output_fd: int
    error_fd: int
    until: float
    required: bool
    observe: bool
    stoppable: bool
    owner: int
    cut: int
    inherit: tuple[int, ...]

    def drop_workload_fds(self) -> None:
        """No supervisor copy may keep a browser listener or a witness alive."""
        for fd in {
            self.spec,
            self.input_fd,
            self.output_fd,
            self.error_fd,
            *self.inherit,
        }:
            if fd > _LAST_STDIO:
                os.close(fd)

    @classmethod
    def read(cls, args: list[str]) -> Request:
        """Validate and close unrelated handles before creating any process."""
        if (
            len(args) < _ARGS
            or args[7] not in {"required", "portable"}
            or args[8] not in {"observe", "run", "stoppable"}
        ):
            message = "invalid launcher invocation"
            raise ValueError(message)
        life, status, spec, stdin, stdout, stderr = map(int, args[:6])
        until = float(args[6])
        caller = int(args[9])
        if caller <= 1 or os.getppid() != caller:
            message = "lifeline creator exited before admission"
            raise DomainError(message)
        cut = int(args[10])
        observe = args[8] == "observe"
        inherit = tuple(map(int, args[11:]))
        private = {life, status, spec}
        if (
            len(private) != _PRIVATE_CHANNELS
            or min(private) <= _LAST_STDIO
            or private.intersection((stdin, stdout, stderr, *inherit))
            or len(set(inherit)) != len(inherit)
            or not math.isfinite(until)
        ):
            message = "invalid private channel or deadline"
            raise ValueError(message)
        allowed = {life, status, spec, stdin, stdout, stderr, *inherit}
        _add_observation_sink(allowed, cut, observe=observe)
        # Close even pre-existing inheritable descriptors belonging to other
        # caller threads. The launcher is now a private, single-thread process.
        for entry in Path("/proc/thread-self/fd").iterdir():
            fd = int(entry.name)
            if fd > _LAST_STDIO and fd not in allowed:
                with suppress(OSError):
                    os.close(fd)
        # No control endpoint, directory FD or inherited non-CLOEXEC handle
        # will survive the next exec except through the explicit action table.
        for n in allowed:
            if n > _LAST_STDIO:
                flags = fcntl.fcntl(n, fcntl.F_GETFD)
                fcntl.fcntl(n, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)
        validate(spec, (stdin, stdout, stderr), inherit)
        return cls(
            life,
            status,
            spec,
            stdin,
            stdout,
            stderr,
            until,
            args[7] == "required",
            observe,
            args[8] == "stoppable",
            caller,
            cut,
            inherit,
        )


def _add_observation_sink(allowed: set[int], cut: int, *, observe: bool) -> None:
    if not observe:
        if cut != -1:
            message = "unexpected deadline observation channel"
            raise ValueError(message)
        return
    if cut <= _LAST_STDIO or cut in allowed or not private_sink(cut):
        message = "invalid or shared deadline observation sink"
        raise ValueError(message)
    allowed.add(cut)


def _birth(
    lib: c.CDLL, request: Request, domain: Domain | None, exec_gate: int | None
) -> int:
    """Only the fixed stdlib payload bootstrap, never caller code, runs natively."""
    entry = Path(__file__).resolve()
    mode = wire.CGROUP if domain is not None else wire.NO_DELEGATION
    command = (
        sys.executable,
        "-I",
        "-S",
        "-B",
        str(entry),
        "--payload",
        mode,
        str(request.spec),
        *((str(exec_gate),) if exec_gate is not None else ()),
    )
    env = ("LANG=C", "PATH=/usr/bin:/bin")
    attrs, actions = _Attributes(), _Actions()
    mask = (c.c_ulong * (128 // c.sizeof(c.c_ulong)))()
    fd = c.c_int(-1)
    with ExitStack() as state:
        _check(lib.posix_spawnattr_init(c.byref(attrs)))
        state.callback(lib.posix_spawnattr_destroy, c.byref(attrs))
        _check(lib.posix_spawn_file_actions_init(c.byref(actions)))
        state.callback(lib.posix_spawn_file_actions_destroy, c.byref(actions))
        flags = _SETSID | _RESET_MASK
        if domain is not None:
            _check(lib.posix_spawnattr_setcgroup_np(c.byref(attrs), domain.directory))
            flags |= _INTO_CGROUP
        _check(lib.posix_spawnattr_setsigmask(c.byref(attrs), c.byref(mask)))
        _check(lib.posix_spawnattr_setflags(c.byref(attrs), flags))
        transfers = [(n, n) for n in (request.spec, *request.inherit)]
        if exec_gate is not None:
            transfers.append((exec_gate, exec_gate))
        transfers.extend(
            enumerate((request.input_fd, request.output_fd, request.error_fd))
        )
        for target, source in transfers:
            _check(
                lib.posix_spawn_file_actions_adddup2(c.byref(actions), source, target)
            )
        _check(
            lib.pidfd_spawn(
                c.byref(fd),
                os.fsencode(command[0]),
                c.byref(actions),
                c.byref(attrs),
                _vector(command),
                _vector(env),
            )
        )
    return fd.value


def _identity(handle: int) -> int:
    for row in Path(f"/proc/self/fdinfo/{handle}").read_text().splitlines():
        if row.startswith("Pid:"):
            return int(row.split()[1])
    message = "kernel did not identify the direct child"
    raise DomainError(message)


def _code(status: os.waitid_result) -> int:
    return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status


def _birth_identity(handle: int) -> tuple[int, int]:
    """Read the birth identity of the direct, still-unreaped child."""
    pid = _identity(handle)
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    if int(fields[1]) != os.getpid():
        message = "deadline observation lost its direct child"
        raise DomainError(message)
    return pid, int(fields[19])


def _drain(*, kill_live: bool) -> None:
    """Drain only the children of this otherwise jobless private subreaper."""
    while True:
        try:
            status = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG)
        except ChildProcessError:
            return
        if status is not None:
            continue
        if not kill_live:
            # Membership is already empty. Wait for the last adopted zombie.
            os.waitid(os.P_ALL, 0, os.WEXITED)
            continue
        for word in Path("/proc/thread-self/children").read_text().split():
            with suppress(ChildProcessError, ProcessLookupError):
                child = os.pidfd_open(int(word))
                try:
                    os.waitid(os.P_PIDFD, child, _PEEK)
                    signal.pidfd_send_signal(child, signal.SIGKILL)
                    os.waitid(os.P_PIDFD, child, os.WEXITED)
                finally:
                    os.close(child)


def _wake(handles: Sequence[int], until: float) -> set[int]:
    poller = select.poll()
    for handle in handles:
        poller.register(handle, select.POLLIN)
    remaining = max(0, math.ceil((until - time.monotonic()) * 1000))
    return {fd for fd, _ in poller.poll(remaining)}


def _record_timeout(req: Request, handle: int) -> None:
    if req.observe:
        # Only the deadline owner can observe this cut before cgroup.kill.
        cut = DeadlineCut.capture(
            req.until, lambda: _birth_identity(handle), os.getpid()
        )
        cut.write(req.cut)


def _group_capable(handle: int) -> bool:
    try:
        signal.pidfd_send_signal(handle, 0, None, _PIDFD_SIGNAL_PROCESS_GROUP)
    except (AttributeError, OSError):
        return False
    return True


def _group_api() -> bool:
    version = re.match(r"^(\d+)\.(\d+)", os.uname().release)
    return (
        version is not None
        and tuple(map(int, version.groups())) >= _GROUP_FLOOR
        and callable(getattr(signal, "pidfd_send_signal", None))
        and callable(getattr(os, "pidfd_open", None))
        and hasattr(os, "P_PIDFD")
    )


def _start_stoppable(
    req: Request, handle: int, channel: socket.socket, controls: Sequence[int]
) -> bool:
    # No application executes until we have probed the pinned group. The ACK
    # comes from inside bwrap, not from the outer monitor's exec.
    channel.sendall(wire.ADMIT)
    wake = _wake([*controls, handle, channel.fileno()], req.until)
    return (
        not set(controls).intersection(wake)
        and channel.fileno() in wake
        and channel.recv(1) == wire.READY
    )


def _grace_family(domain: Domain | None, controls: Sequence[int], until: float) -> None:
    """After leader exit, keep draining until the family exits or force is due."""
    if domain is not None:
        poller = select.poll()
        for fd in controls:
            poller.register(fd, select.POLLIN)
        poller.register(domain.events, select.POLLPRI | select.POLLERR)
        while domain.populated():
            events = dict(
                poller.poll(max(0, math.ceil((until - time.monotonic()) * 1000)))
            )
            if not events or set(controls).intersection(events):
                break
        return
    # Portable mode: only this single-job subreaper's own adopted children.
    while True:
        try:
            status = os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG)
        except ChildProcessError:
            return
        if status is not None:
            continue
        words = Path("/proc/thread-self/children").read_text().split()
        if words:
            fd = os.pidfd_open(int(words[0]))
            try:
                os.waitid(os.P_PIDFD, fd, _PEEK)
                wake = _wake([*controls, fd], until)
                if fd not in wake or set(controls).intersection(wake):
                    return
            finally:
                os.close(fd)


def _finish_work(
    req: Request, handle: int, controls: Sequence[int], domain: Domain | None
) -> tuple[bytes, int]:
    stopped = False
    while True:
        arrived = _wake([*controls, handle], req.until)
        if not arrived:
            _record_timeout(req, handle)
            return wire.DEADLINE, -int(signal.SIGKILL)
        if any(fd in arrived for fd in controls if fd != req.life):
            return wire.EMPTY, -int(signal.SIGKILL)
        if req.life in arrived:
            msg = os.read(req.life, 1)
            if not msg:
                return wire.EMPTY, -int(signal.SIGKILL)
            if msg != wire.STOP or not req.stoppable or stopped:
                return wire.REFUSED, -int(signal.SIGKILL)
            _stop_group(handle)
            stopped = True
        if handle in arrived:
            code = _leader_exit(handle)
            if stopped:
                _grace_family(domain, controls, req.until)
            elif req.observe and wire.notify(req.status, wire.OBSERVED_EXIT, code):
                _wake(controls, req.until)
            return wire.EMPTY, code


def _leader_exit(handle: int) -> int:
    observed = os.waitid(os.P_PIDFD, handle, _PEEK)
    if observed is None:
        message = "missing workload exit status"
        raise DomainError(message)
    return _code(observed)


def _stop_group(handle: int) -> None:
    with suppress(ProcessLookupError):
        signal.pidfd_send_signal(
            handle, signal.SIGTERM, None, _PIDFD_SIGNAL_PROCESS_GROUP
        )


def _launch(
    lib: c.CDLL, req: Request, domain: Domain | None, guard: int | None
) -> tuple[bytes, int]:
    _subreaper(lib)
    controls = [req.life] if guard is None else [req.life, guard]
    code = -int(signal.SIGKILL)
    reason = wire.REFUSED
    handle = -1
    try:
        if not wire.notify(
            req.status, wire.READY, int(domain is not None), os.getpid()
        ):
            return reason, code
        arrived = _wake(controls, req.until)
        if (
            req.life not in arrived
            or guard in arrived
            or os.read(req.life, 1) != wire.ADMIT
        ):
            return reason, code
        if req.stoppable:
            # Keep wrapper processes alive throughout application drain. Only
            # the fixed application-side exec resets this inherited disposition.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            channel, child = socket.socketpair()
            with channel, child:
                handle = _birth(lib, req, domain, child.fileno())
                child.close()
                req.drop_workload_fds()
                if not _group_capable(handle):
                    return wire.REFUSED, errno.EOPNOTSUPP
                if not _start_stoppable(req, handle, channel, controls):
                    return reason, code
        else:
            handle = _birth(lib, req, domain, None)
            req.drop_workload_fds()
        if not wire.notify(req.status, wire.BORN, _identity(handle), os.getpid()):
            return reason, code
        reason, code = _finish_work(req, handle, controls, domain)
    finally:
        if domain is not None:
            domain.empty(time.monotonic() + _CLEANUP)
        _drain(kill_live=domain is None)
        if handle >= 0:
            os.close(handle)
    return reason, code


def _fork_launcher(lib: c.CDLL, req: Request, domain: Domain) -> tuple[int, int, int]:
    guard_reader, guard_writer = os.pipe2(os.O_CLOEXEC)
    report_reader, report_writer = os.pipe2(os.O_CLOEXEC)
    primary = os.fork()
    if primary == 0:
        os.close(guard_writer)
        os.close(report_reader)
        try:
            if os.read(guard_reader, 1) != wire.ADMIT:
                os._exit(125)
            kind, code = _launch(lib, req, domain, guard_reader)
            success = wire.notify(report_writer, kind, code)
        except (OSError, ValueError, RuntimeError):
            success = False
        os._exit(0 if success else 125)
    os.close(guard_reader)
    os.close(report_writer)
    return primary, guard_writer, report_reader


def _guarded(
    lib: c.CDLL, req: Request, domain: Domain, owner: int
) -> tuple[bytes, int]:
    """Hold the outer cgroup lease independently before the launcher exists."""
    primary, guard_writer, report_reader = _fork_launcher(lib, req, domain)
    handle = -1
    try:
        req.drop_workload_fds()
        # Nobody admits a workload before the independent recovery owner can
        # observe this one direct launcher and stop it without a PID.
        handle = os.pidfd_open(primary)
        os.waitid(os.P_PIDFD, handle, _PEEK)
        os.write(guard_writer, wire.ADMIT)
        watcher = select.poll()
        watcher.register(handle, select.POLLIN)
        watcher.register(req.life, select.POLLHUP)
        watcher.register(owner, select.POLLIN)
        wake = dict(
            watcher.poll(max(0, math.ceil((req.until - time.monotonic()) * 1000)))
        )
        if owner in wake:
            os.close(guard_writer)
            guard_writer = -1
        if handle not in wake and not wire.readable(
            handle, time.monotonic() + _CLEANUP / 2
        ):
            # An unresponsive launcher cannot repopulate an empty domain:
            # stop admission first and wait for that launcher's exit.
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(handle, signal.SIGKILL)
        status = os.waitid(os.P_PIDFD, handle, os.WEXITED | os.WNOWAIT)
        if status is None:
            message = "lost launcher wait status"
            raise DomainError(message)
        if _code(status) != 0:
            domain.empty(time.monotonic() + _CLEANUP)
            _drain(kill_live=False)
            return wire.LAUNCHER_LOST, -int(signal.SIGKILL)
        kind, code, reserved = wire.receive(report_reader, time.monotonic() + _CLEANUP)
        if reserved or kind not in {wire.EMPTY, wire.REFUSED, wire.DEADLINE}:
            message = "invalid private launcher outcome"
            raise DomainError(message)
        if domain.populated():
            domain.empty(time.monotonic() + _CLEANUP)
            _drain(kill_live=False)
            message = "launcher reported empty for a populated private cgroup"
            raise DomainError(message)
        _drain(kill_live=False)
        return kind, code
    finally:
        if guard_writer >= 0:
            os.close(guard_writer)
        os.close(report_reader)
        if handle >= 0:
            os.close(handle)
        else:
            # The admission pipe was never opened to the child. Closing it
            # above makes the inert launcher exit; it never had a payload.
            os.waitpid(primary, 0)


def _native_exec(argv: Sequence[str], env: Mapping[str, str]) -> Never:
    """Replace the directly placed process without publishing any native object."""
    if not argv or not Path(argv[0]).is_absolute():
        message = "expected an absolute workload executable"
        raise ValueError(message)
    operation = _library().execve
    operation.argtypes = (c.c_char_p, c.POINTER(c.c_char_p), c.POINTER(c.c_char_p))
    operation.restype = c.c_int
    operation(
        os.fsencode(argv[0]),
        _vector(argv),
        _vector(tuple(f"{k}={v}" for k, v in env.items())),
    )
    code = c.get_errno()
    raise OSError(code, os.strerror(code))


def _fixed_operation() -> int | None:
    if sys.argv[1:] == ["--serving-role"]:
        return _serving_role()
    if sys.argv[1:2] == ["--payload"]:
        _native_exec(*prepare(sys.argv[2], sys.argv[3], sys.argv[4:]))
    if sys.argv[1:2] == ["--stoppable-exec"]:
        channel = int(sys.argv[2])
        if os.read(channel, 1) != wire.ADMIT:
            return 125
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
        os.write(channel, wire.READY)
        os.close(channel)
        _native_exec(sys.argv[3:], os.environ)
    if sys.argv[1:2] == ["--f3-supervisor"]:
        return supervisor_entry(sys.argv[2:], lambda: _subreaper(_library()))
    if sys.argv[1:2] == ["--existing-f3-barrier"]:
        parent, ready, release = map(int, sys.argv[2:5])
        payload = sys.argv[5:]
        _arm_parent(parent)
        os.setsid()
        os.write(ready, b"R")
        os.close(ready)
        if os.read(release, 1) != wire.ADMIT or os.getppid() != parent:
            return 125
        os.close(release)
        _native_exec(payload, os.environ)
    if sys.argv[1:2] == ["--existing-probe-child"]:
        _arm_parent(int(sys.argv[5]))
        run_armed_probe(
            int(sys.argv[2]),
            int(sys.argv[3]),
            int(sys.argv[4]),
            int(sys.argv[5]),
            sys.argv[6],
        )
    if sys.argv[1:2] == ["--rename-no-replace"]:
        return _rename_no_replace(sys.argv[2:])
    return None


def _serving_role() -> int:
    """Authenticate one local synthetic DSN in a disposable, sandboxed probe.

    The locked psycopg imports ctypes.util even when using its binary backend.
    Neither that dependency nor an already-resolved symbol enters the owner.
    No code path in the cleanup supervisor loads the database driver.
    """
    raw = sys.stdin.buffer.read(_DSN_LIMIT + 1)
    if not raw or len(raw) > _DSN_LIMIT:
        return os.EX_DATAERR
    text = raw.decode()
    url = urlsplit(text)
    if (
        url.scheme != "postgresql"
        or url.hostname not in {"127.0.0.1", "localhost", "::1"}
        or url.port in (None, _DATABASE_PORT)
        or url.username != "clinic_app"
        or not url.password
        or url.query
        or url.fragment
    ):
        return os.EX_DATAERR
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    packages = Path(sys.executable).parent.parent / "lib" / version / "site-packages"
    if not (packages / "psycopg_binary").is_dir():
        return os.EX_UNAVAILABLE
    sys.path.append(str(packages))
    os.environ["PSYCOPG_IMPL"] = "binary"
    db = importlib.import_module("psycopg")
    try:
        with db.connect(text, connect_timeout=5) as connection:
            row = connection.execute(
                "SELECT current_user, (SELECT rolsuper OR rolbypassrls FROM pg_roles "
                "WHERE rolname = current_user)"
            ).fetchone()
    except (OSError, db.Error):
        return os.EX_UNAVAILABLE
    return 0 if row == ("clinic_app", False) else os.EX_NOPERM


def main() -> int:
    """Hold the external recovery lease through final ECHILD and terminal EOF."""
    fixed = _fixed_operation()
    if fixed is not None:
        return fixed
    req = Request.read(sys.argv[1:])
    if req.stoppable and not _group_api():
        wire.notify(req.status, wire.REFUSED, errno.EOPNOTSUPP)
        return 125
    lib = _library()
    _subreaper(lib)
    try:
        with ExitStack() as state:
            owner = _live_owner(req, state)
            domain = state.enter_context(private_domain(required=req.required))
            kind, code = (
                _launch(lib, req, None, owner)
                if domain is None
                else _guarded(lib, req, domain, owner)
            )
    except DomainError as exc:
        if str(exc) == wire.NO_DELEGATION:
            wire.notify(req.status, wire.REFUSED, errno.ENODEV)
        return 125
    wire.notify(req.status, kind, code, int(domain is not None))
    return 0


def _arm_parent(parent: int) -> None:
    """Arm the inherited capability probe in its existing, isolated child."""
    if _library().prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0 or os.getppid() != parent:
        os._exit(71)


def _live_owner(req: Request, state: ExitStack) -> int:
    owner = os.pidfd_open(req.owner)
    state.callback(os.close, owner)
    if os.getppid() != req.owner:
        message = "lifeline owner exited before containment"
        raise DomainError(message)
    return owner


if __name__ == "__main__":
    raise SystemExit(main())
