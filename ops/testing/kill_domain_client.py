"""Bytes-only ownership of a lifeline launcher. Never pin, signal, or receive FDs."""

from __future__ import annotations

import errno
import json
import math
import os
import signal
import sys
import time
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, RLock, Thread, current_thread, main_thread
from typing import TYPE_CHECKING, BinaryIO

from ops.testing import kill_domain_protocol as wire
from ops.testing.kill_domain_observation import DeadlineCut
from ops.testing.runtime_paths import runtime_directory

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence
    from typing import Self

LAUNCHER = Path(__file__).with_name("kill_domain_launcher.py")
_WAIT_THIS_THREAD = 0x20000000  # Linux __WNOTHREAD: no sibling thread's child.


@contextmanager
def waitable_children() -> Iterator[str]:
    """Restore the caller's signal disposition even for an interrupted admission."""
    prior = signal.getsignal(signal.SIGCHLD)
    if prior is None:
        message = "unrestorable SIGCHLD disposition"
        raise RuntimeError(message)
    if current_thread() is not main_thread():
        if prior != signal.SIG_DFL:
            message = "non-main-thread launch requires default SIGCHLD"
            raise RuntimeError(message)
        yield "default"
        return
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    try:
        yield (
            "default"
            if prior == signal.SIG_DFL
            else "ignored"
            if prior == signal.SIG_IGN
            else "handler"
        )
    finally:
        signal.signal(signal.SIGCHLD, prior)


def _root() -> Path:
    standard = Path(f"/run/user/{os.getuid()}")
    if standard.is_dir():
        return standard
    fallback = Path.home() / ".cache" / "clinic-kek-runtime"
    fallback.mkdir(mode=0o700, parents=True, exist_ok=True)
    return fallback


@contextmanager
def private_files() -> Iterator[Path]:
    """Create a private directory for files unlinked immediately after opening."""
    with runtime_directory(_root(), purpose="kek-lifeline") as private:
        yield private


def _fifo(
    directory: Path, name: str, readers: ExitStack, writers: ExitStack
) -> tuple[BinaryIO, BinaryIO]:
    # open() owns its FD before returning to Python. os.pipe() would return
    # unowned integers that can be lost before a finally block records them.
    path = directory / name
    os.mkfifo(path, 0o600)
    with path.open("r+b", buffering=0):
        rd = readers.enter_context(path.open("rb", buffering=0))
        wr = writers.enter_context(path.open("wb", buffering=0))
    path.unlink()
    return rd, wr


def anonymous_file(directory: Path, name: str, stack: ExitStack) -> BinaryIO:
    """Keep only an owned open file description, never a visible payload file."""
    path = directory / name
    stream = stack.enter_context(path.open("x+b", buffering=0))
    path.unlink()
    return stream


def output_pipe(
    directory: Path, name: str, stack: ExitStack
) -> tuple[BinaryIO, BinaryIO]:
    """Open a private observation pipe with owned endpoints and no raw FD handoff."""
    return _fifo(directory, name, stack, stack)


@dataclass(frozen=True, slots=True)
class Launch:
    """One inherited workload specification; no shell or native entry point."""

    argv: Sequence[str]
    until: float
    stdin: int
    stdout: int
    stderr: int
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    pass_fds: tuple[int, ...] = ()
    observe: bool = False
    posture_observer: bool = False
    stoppable: bool = False


def _spawn(args: list[str], inherited: tuple[int, ...]) -> int:
    return os.posix_spawn(
        sys.executable,
        args,
        {"LANG": "C", "PATH": "/usr/bin:/bin"},
        file_actions=[(os.POSIX_SPAWN_DUP2, fd, fd) for fd in inherited],
        setsigdef=(signal.SIGCHLD,),
        setsigmask=(),
    )


def _wait_birth(pid: int | None) -> int | None:
    # This fresh, single-birth thread never adopts or spawns another child.
    # The direct recovery executable stays in our group; only its payload
    # changes session. An ambiguous native return cannot orphan the wait.
    while True:
        try:
            if pid is None:
                info = os.waitid(
                    os.P_PGID, 0, os.WEXITED | os.WNOWAIT | _WAIT_THIS_THREAD
                )
                if info is None:
                    message = "lost birth without a waitable launcher identity"
                    raise wire.NotConfirmedEmpty(message)
                pid = info.si_pid
            _, status = os.waitpid(pid, _WAIT_THIS_THREAD)
        except InterruptedError:
            continue
        except ChildProcessError:
            # No birth, or already collected. Never widen the selector.
            return None
        return os.waitstatus_to_exitcode(status)


@dataclass(slots=True)
class _CloseFault:
    """Remember the first synchronous fault while the mandatory steps finish."""

    first: BaseException | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, _typ: type[BaseException] | None, error: BaseException | None, _tb: object
    ) -> bool:
        if self.first is None:
            self.first = error
        return error is not None

    def retry[T](self, operation: Callable[[], T]) -> T:
        # Only idempotent releases, joins and clock reads use this path. In
        # particular, never retry a possibly-consumed terminal status record.
        with self:
            return operation()
        return operation()


def _recovery_deadline() -> float:
    return time.monotonic() + wire.RECOVERY_SECONDS


class Process:
    """No client method has signalling authority; closing the lifeline is enough."""

    def __init__(self) -> None:
        """Allocate owner state before entering any region that can create work."""
        self._owned = ExitStack()
        self._life: BinaryIO | None = None
        self._status: BinaryIO | None = None
        self._cut: BinaryIO | None = None
        self._thread: Thread | None = None
        self._spawned: Future[None] = Future()
        self._reaped: Future[int | None] = Future()
        self._permit: Future[None] = Future()
        self._reported = Event()
        self._birth_error: BaseException | None = None
        self._closing = RLock()
        self._terminal: tuple[bytes, int, int] | None = None
        self._closed = False
        self._not_confirmed = False
        self._admitted = False
        self._stoppable = False
        self._stop_at: float | None = None
        self._until = 0.0
        self.mode = ""
        self.pid = -1
        self.launcher_pid = -1
        self.returncode: int | None = None

    def _run_launcher(
        self, args: list[str], inherited: tuple[int, ...], child_ends: ExitStack
    ) -> None:
        pid = None
        attempted = False
        with ExitStack() as outcome:
            # Register the reporter before the permit. No fallible setup
            # or callback registration is left between birth and its wait.
            outcome.push(self._wait_error)
            try:
                with ExitStack() as birth:
                    birth.push(self._publish_birth)
                    self._permit.result()
                    birth.enter_context(child_ends)
                    attempted = True
                    pid = _spawn(args, inherited)
                    child_ends.close()
                    self._spawned.set_result(None)
            finally:
                result = _wait_birth(pid) if attempted else None
                self._reaped.set_result(result)

    def _publish_birth(
        self,
        _typ: type[BaseException] | None,
        error: BaseException | None,
        _tb: object,
    ) -> bool:
        try:
            if error is not None:
                self._birth_error = error
                try:
                    self._revoke()
                finally:
                    if not self._spawned.done():
                        self._spawned.set_exception(error)
        finally:
            self._reported.set()
        return error is not None  # The owner, not threading.excepthook, receives it.

    def _wait_error(
        self,
        _typ: type[BaseException] | None,
        error: BaseException | None,
        _tb: object,
    ) -> bool:
        if error is not None and not self._reaped.done():
            self._reaped.set_exception(error)
        return error is not None

    def _revoke(self) -> None:
        if self._life is not None:
            self._life.close()

    def _join_reap(self, until: float) -> None:
        if self._thread is None or self._thread.ident is None:
            return
        try:
            self._reaped.result(timeout=max(0, until - time.monotonic()))
        except TimeoutError as exc:
            msg = "launcher reap not confirmed empty"
            raise wire.NotConfirmedEmpty(msg) from exc
        finally:
            self._thread.join(max(0, until - time.monotonic()))
        if self._thread.is_alive():
            msg = "launcher wait thread not confirmed finished"
            raise wire.NotConfirmedEmpty(msg)

    def birth_identity(self) -> tuple[int, int]:
        """Report observer-only PID and start ticks. This never authorizes a signal."""
        p = Path(f"/proc/{self.pid}/stat")
        words = p.read_text().rsplit(")", 1)[1].split()
        if int(words[1]) != self.launcher_pid:
            message = "workload observation no longer belongs to this launcher"
            raise ProcessLookupError(message)
        return self.pid, int(words[19])

    def start(self, plan: Launch) -> None:
        """Run the isolated supervisor; data- and process-ownership never transfer."""
        if self._thread is not None or self._closed or not math.isfinite(plan.until):
            message = "invalid lifecycle or deadline"
            raise ValueError(message)
        if not plan.argv or not Path(plan.argv[0]).is_absolute():
            message = "require an absolute workload executable"
            raise ValueError(message)
        if plan.stoppable and (plan.observe or plan.posture_observer):
            message = "invalid stoppable observer"
            raise ValueError(message)
        self._stoppable = plan.stoppable
        self._until = plan.until
        required = os.environ.get("CLINIC_KEK_REQUIRE_CGROUP") == "1"
        child_ends = ExitStack()
        try:
            with private_files() as directory:
                rd, self._life = _fifo(directory, "life", child_ends, self._owned)
                self._status, wr = _fifo(directory, "status", self._owned, child_ends)
                spec = anonymous_file(directory, "request", child_ends)
                request = {
                    "argv": list(plan.argv),
                    "env": dict(os.environ if plan.env is None else plan.env),
                    "cwd": str(plan.cwd) if plan.cwd is not None else None,
                    "posture_observer": plan.posture_observer,
                }
                spec.write(json.dumps(request, separators=(",", ":")).encode())
                spec.seek(0)
                if plan.observe:
                    self._cut = anonymous_file(directory, "deadline-cut", self._owned)
                cut_fd = self._cut.fileno() if self._cut is not None else -1
                fds = [
                    rd.fileno(),
                    wr.fileno(),
                    spec.fileno(),
                    plan.stdin,
                    plan.stdout,
                    plan.stderr,
                ]
                args = [
                    sys.executable,
                    "-I",
                    "-S",
                    "-B",
                    str(LAUNCHER),
                    *map(str, fds),
                    str(plan.until),
                    "required" if required else "portable",
                    "stoppable"
                    if plan.stoppable
                    else "observe"
                    if plan.observe
                    else "run",
                    str(os.getpid()),
                    str(cut_fd),
                    *map(str, plan.pass_fds),
                ]
                allowed = {*fds, *plan.pass_fds}
                if self._cut is not None:
                    allowed.add(cut_fd)
                inherited = tuple(sorted(allowed))
            with waitable_children():
                self._start_waiter(args, inherited, child_ends, plan.until)
                self._accept_ready(plan.until, required=required)
                self._admitted = True
                self._life.write(wire.ADMIT)
                self._accept_birth(plan.until)
        except BaseException as exc:
            self._abort_start(child_ends, exc)
            raise

    def _start_waiter(
        self,
        args: list[str],
        inherited: tuple[int, ...],
        child_ends: ExitStack,
        until: float,
    ) -> None:
        self._thread = Thread(
            target=self._run_launcher,
            args=(args, inherited, child_ends),
            name="kek-owned-wait",
            daemon=True,
        )
        self._thread.start()
        self._permit.set_result(None)
        if not self._reported.wait(max(0, until - time.monotonic())):
            msg = "launcher birth was not confirmed"
            raise wire.NotConfirmedEmpty(msg)
        if self._birth_error is not None:
            raise self._birth_error
        self._spawned.result(timeout=0)

    def _abort_start(self, child_ends: ExitStack, primary: BaseException) -> None:
        try:
            try:
                if self._permit.cancel():
                    child_ends.close()
            finally:
                self.close()
        except BaseException as cleanup:
            raise primary from cleanup

    def _accept_ready(self, until: float, *, required: bool) -> None:
        kind, mode, launcher = self._read(until)
        if kind == wire.REFUSED and mode == errno.EOPNOTSUPP:
            self._terminal = (kind, mode, launcher)
            raise RuntimeError(wire.NO_GROUP_SIGNAL)
        if kind == wire.REFUSED and mode == errno.ENODEV:
            self._terminal = (kind, mode, 0)
            raise RuntimeError(wire.NO_DELEGATION)
        if (
            kind != wire.READY
            or mode not in (0, 1)
            or launcher <= 0
            or (required and not mode)
        ):
            message = "malformed launcher admission"
            raise wire.NotConfirmedEmpty(message)
        self.mode = wire.CGROUP if mode else wire.NO_DELEGATION
        self.launcher_pid = launcher

    def _accept_birth(self, until: float) -> None:
        kind, pid, identity = self._read(until)
        if kind == wire.REFUSED and pid == errno.EOPNOTSUPP:
            self._terminal = (kind, pid, identity)
            raise RuntimeError(wire.NO_GROUP_SIGNAL)
        if kind != wire.BORN or pid <= 0 or identity != self.launcher_pid:
            message = "malformed workload admission"
            raise wire.NotConfirmedEmpty(message)
        self.pid = pid

    def _read(self, until: float) -> tuple[bytes, int, int]:
        if self._status is None:
            message = "missing launcher status channel"
            raise wire.NotConfirmedEmpty(message)
        return wire.receive(self._status.fileno(), until)

    def _confirm(self, until: float) -> int:
        if self._terminal is None or self._status is None:
            message = "missing terminal empty receipt"
            raise wire.NotConfirmedEmpty(message)
        kind, code, delegated = self._terminal
        if (
            not wire.readable(self._status.fileno(), until)
            or self._status.read(1) != b""
        ):
            message = "terminal status not followed by EOF"
            raise wire.NotConfirmedEmpty(message)
        status = self._reaped.result(timeout=max(0, until - time.monotonic()))
        if kind == wire.REFUSED and (
            (code == errno.ENODEV and status in {125, None})
            or (code == errno.EOPNOTSUPP and status in {0, 125, None})
        ):
            self.returncode = 125
            return self.returncode
        if kind == wire.REFUSED:
            if not self._admitted and status in {0, None} and code == -signal.SIGKILL:
                # An owner-aborted admission: the authenticated final refusal
                # and EOF confirm that no workload was released. This is
                # distinct from an invalid STOP after admission.
                self.returncode = 125
                return self.returncode
            message = "launcher refused the workload or stop request"
            raise wire.NotConfirmedEmpty(message)
        if status not in {0, None} or (
            self.mode and delegated != int(self.mode == wire.CGROUP)
        ):
            message = "launcher or containment receipt not confirmed empty"
            raise wire.NotConfirmedEmpty(message)
        self.returncode = code
        if kind == wire.LAUNCHER_LOST:
            message = "launcher lost; independent cgroup recovery confirmed empty"
            raise wire.LauncherLost(message)
        return code

    def poll(self) -> int | None:
        """Return the workload code only after terminal empty evidence and EOF."""
        if self.returncode is not None or self._status is None:
            return self.returncode
        if not wire.readable(self._status.fileno(), time.monotonic()):
            return None
        return self.wait(time.monotonic() + wire.RECOVERY_SECONDS)

    @property
    def timed_out(self) -> bool:
        """Distinguish the launcher's actual deadline from an ordinary exit."""
        return self._terminal is not None and self._terminal[0] == wire.DEADLINE

    def deadline_observation(self, until: float) -> DeadlineCut:
        """Read the launcher's pre-kill census only after its terminal empty proof."""
        if self._cut is None:
            message = "deadline census requires observed work"
            raise wire.NotConfirmedEmpty(message)
        # This is a cleanup wait, never an extension to the success deadline.
        self.wait(time.monotonic() + wire.RECOVERY_SECONDS)
        if not self.timed_out:
            message = "no launcher timeout to attest"
            raise wire.NotConfirmedEmpty(message)
        return DeadlineCut.read(self._cut, until)

    def observe_start(self) -> None:
        """Check the handoff after birth, before publication."""
        if self.pid < 1 or self.launcher_pid < 1:
            message = "workload started without supervision"
            raise wire.NotConfirmedEmpty(message)

    def wait(self, until: float) -> int:
        """Wait on private bytes, not a process number or a received descriptor."""
        if self.returncode is not None:
            return self.returncode
        while self._terminal is None:
            result = self._read(until)
            if result[0] not in {
                wire.EMPTY,
                wire.REFUSED,
                wire.DEADLINE,
                wire.LAUNCHER_LOST,
            }:
                message = "unexpected launcher lifecycle record"
                raise wire.NotConfirmedEmpty(message)
            self._terminal = result
        return self._confirm(until)

    def exited(self, until: float) -> bool:
        """Wait without consuming status until a phase deadline."""
        if self._status is None:
            message = "missing status descriptor"
            raise wire.NotConfirmedEmpty(message)
        return self.returncode is not None or wire.readable(
            self._status.fileno(), until
        )

    def request_stop(self) -> None:
        """Request TERM once, only for this admitted stoppable workload."""
        with self._closing:
            if (
                self._admitted
                and self._stoppable
                and self.pid > 0
                and self._stop_at is None
                and not self._closed
                and self.returncode is None
            ):
                self._stop_at = time.monotonic()
                if self._life is not None and not self._life.closed:
                    try:
                        self._life.write(wire.STOP)
                    except BrokenPipeError:
                        # A naturally exited launcher still owes a terminal and a wait.
                        return

    def close(self, *, grace: float = 0.0) -> None:
        """Join one close: optional TERM/grace, then EOF, empty receipt and reap."""
        with self._closing:
            self._close(grace)

    def _close(self, grace: float) -> None:
        if self._closed:
            if self._not_confirmed:
                self._join_reap(time.monotonic() + wire.RECOVERY_SECONDS)
                message = "previous launcher close was not confirmed empty"
                raise wire.NotConfirmedEmpty(message)
            return
        fault = _CloseFault()
        try:
            with fault:
                fault.retry(self._permit.cancel)
                if fault.first is None:
                    self._polite_close(grace)
        finally:
            try:
                with fault:
                    fault.retry(self._revoke)
            finally:
                self._after_revoke(fault)
        if fault.first is not None:
            raise fault.first

    def _polite_close(self, grace: float) -> None:
        if not math.isfinite(grace) or grace < 0:
            msg = "invalid graceful stop interval"
            raise ValueError(msg)
        if grace and self._admitted and self._stoppable and self.returncode is None:
            self.request_stop()
            if self._stop_at is not None:
                self.exited(min(self._until, self._stop_at + grace))

    def _after_revoke(self, fault: _CloseFault) -> None:
        # Even an unavailable clock cannot prevent issuing EOF. On repeated
        # failure a zero bound permits only an already completed wait.
        until = 0.0
        confirmed = joined = released = False
        try:
            with fault:
                until = fault.retry(_recovery_deadline)
                self._finish_close(until)
                confirmed = True
        finally:
            try:
                with fault:
                    fault.retry(lambda: self._join_reap(until))
                    joined = True
            finally:
                with fault:
                    released = self._release_owned(fault)
                self._closed = True
                self._not_confirmed = not (confirmed and joined and released)

    def _release_owned(self, fault: _CloseFault) -> bool:
        streams = (self._cut, self._status, self._life)
        try:
            fault.retry(self._owned.close)
        finally:
            # ExitStack pops a callback before calling it. If a stream's own
            # close raised before releasing the FD, the stack cannot retry
            # that popped callback. We still own the actual stream objects.
            for stream in streams:
                if stream is not None and not stream.closed:
                    with fault:
                        fault.retry(stream.close)
        return all(stream is None or stream.closed for stream in streams)

    def _finish_close(self, until: float) -> None:
        if (
            self._thread is None
            or self._thread.ident is None
            or self.returncode is not None
        ):
            return
        if not self._reported.wait(max(0, until - time.monotonic())):
            msg = "launcher birth not confirmed empty"
            raise wire.NotConfirmedEmpty(msg)
        if self._birth_error is not None and not self._admitted:
            # No grant was sent; even here _close must still join the birth wait.
            return
        while self._terminal is None:
            result = self._read(until)
            if result[0] in {wire.READY, wire.BORN, wire.OBSERVED_EXIT}:
                continue
            if result[0] not in {
                wire.EMPTY,
                wire.REFUSED,
                wire.DEADLINE,
                wire.LAUNCHER_LOST,
            }:
                msg = "launcher not confirmed empty"
                raise wire.NotConfirmedEmpty(msg)
            self._terminal = result
        self._confirm(until)


@contextmanager
def launched(plan: Launch) -> Iterator[Process]:
    """Arm close before the first instruction of creation, including lost return."""
    process = Process()
    try:
        process.start(plan)
        yield process
    finally:
        process.close()
