"""Observation-only pidfds for a known family and independently owned sentinels."""

from __future__ import annotations

import errno
import os
import re
import select
import signal
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from infra.lifeline_evidence import Family, open_null

if TYPE_CHECKING:
    from collections.abc import Iterator

    from ops.testing.kill_domain_client import Process

_PEEK = os.WEXITED | os.WNOHANG | os.WNOWAIT
_EXIT = 37
_CG = Path("/sys/fs/cgroup")


def _fields(pid: int) -> list[str]:
    return (Path("/proc") / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()


def mask(fd: int) -> int:
    p = select.poll()
    p.register(fd, select.POLLIN)
    return dict(p.poll(0)).get(fd, 0)


def _pin(pid: int, stack: ExitStack) -> int:
    before = _fields(pid)
    handle = os.pidfd_open(pid)
    stack.callback(os.close, handle)
    after = _fields(pid)
    assert (before[1], before[19]) == (after[1], after[19])
    assert not mask(handle)
    return handle


def no_longer_waitable(handle: int) -> None:
    with pytest.raises(ChildProcessError) as absent:
        os.waitid(os.P_PIDFD, handle, _PEEK)
    assert absent.value.errno == errno.ECHILD


def await_release(child: int) -> None:
    """Let the kernel release our own exited child when it reaps it by itself.

    With SIGCHLD ignored, waitpid can end with ECHILD just before the PID is
    released. POLLHUP, always reported, is that release. A live child gets no
    time, nor does the default disposition: there waitpid returns after it.
    """
    ignored = signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN
    if ignored and mask(child) == select.POLLIN:
        release = select.poll()
        release.register(child, 0)
        release.poll(5000)


def require_hangup(fd: int) -> None:
    observed = mask(fd)
    assert observed & select.POLLHUP, (
        f"owned member still live or waitable: mask {observed}"
    )


@dataclass(frozen=True)
class SupervisorPair:
    direct: int
    inner: int

    @classmethod
    def pin(cls, launcher: int, stack: ExitStack) -> SupervisorPair:
        inner = _pin(launcher, stack)
        parent = int(_fields(launcher)[1])
        assert int(_fields(parent)[1]) == os.getpid()
        direct = _pin(parent, stack)
        assert os.waitid(os.P_PIDFD, direct, _PEEK) is None
        # The running inner launcher is not pytest's child; ECHILD on it
        # before admission would say nothing about successful teardown.
        assert int(_fields(launcher)[1]) == parent
        return cls(direct, inner)

    def both_reaped(self) -> bool:
        await_release(self.direct)
        return all(mask(fd) & select.POLLHUP for fd in (self.direct, self.inner))

    def verify(self) -> None:
        assert self.both_reaped(), "owned supervisor still live or waitable"
        no_longer_waitable(self.direct)


@dataclass(frozen=True)
class FamilyWitness:
    supervisors: SupervisorPair
    directory: int
    events: int
    path: Path
    members: tuple[int, ...]

    @classmethod
    def pin(cls, proc: Process, stack: ExitStack) -> FamilyWitness:
        pair = SupervisorPair.pin(proc.launcher_pid, stack)
        assert int(_fields(proc.pid)[1]) == proc.launcher_pid
        relative = (Path("/proc") / str(proc.pid) / "cgroup").read_text().strip()
        prefix = Path("/proc/self/cgroup").read_text().strip() + "/"
        assert relative.startswith(prefix)
        assert re.fullmatch("clinic-kek-[a-f0-9]{32}", relative.removeprefix(prefix))
        path = _CG / relative.removeprefix("0::/")
        directory = os.open(
            path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        )
        stack.callback(os.close, directory)
        d = Path(f"/proc/self/fd/{directory}")
        assert os.path.samestat(path.stat(), os.fstat(directory))
        events = os.open(
            "cgroup.events",
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=directory,
        )
        stack.callback(os.close, events)
        assert b"populated 1" in os.pread(events, 4096, 0).splitlines()
        assert not any(p.is_dir() for p in d.iterdir())
        pids = {int(s) for s in (d / "cgroup.procs").read_text().splitlines()}
        assert proc.pid in pids
        assert any(pid != proc.pid and int(_fields(pid)[3]) == pid for pid in pids)
        members = tuple(_pin(pid, stack) for pid in sorted(pids))
        assert pids == {int(s) for s in (d / "cgroup.procs").read_text().splitlines()}
        return cls(pair, directory, events, path, members)

    def verify(self, family: Family) -> None:
        # Process.wait/close consumed the terminal record and protocol EOF.
        assert family.process._reaped.result(timeout=0) == 0
        family.empty()
        for fd in self.members:
            require_hangup(fd)
        self.supervisors.verify()
        assert not self.path.exists()
        # Kernfs can refresh directory link metadata even after unlink. The
        # already-owned control file must instead have been deactivated.
        with pytest.raises(OSError, check=lambda error: error.errno == errno.ENODEV):
            os.pread(self.events, 4096, 0)


@dataclass(frozen=True)
class ForeignChildren:
    live: int
    exited: int

    def unchanged(self) -> None:
        assert os.waitid(os.P_PIDFD, self.live, _PEEK) is None
        state = os.waitid(os.P_PIDFD, self.exited, _PEEK)
        assert state is not None
        assert (state.si_code, state.si_status) == (os.CLD_EXITED, _EXIT)
        assert not mask(self.live)
        assert mask(self.exited) & select.POLLIN
        assert not mask(self.exited) & select.POLLHUP


@contextmanager
def foreign_children() -> Iterator[ForeignChildren]:
    """Only this sentinel owner releases or consumes either sentinel's status."""
    with ExitStack() as stack:
        prior = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        stack.callback(signal.signal, signal.SIGCHLD, prior)
        rd, release = Family.pipe(stack)
        null = stack.enter_context(open_null())
        live = os.posix_spawn(
            "/usr/bin/cat",
            ("/usr/bin/cat",),
            {},
            file_actions=[
                (os.POSIX_SPAWN_DUP2, rd.fileno(), 0),
                (os.POSIX_SPAWN_DUP2, null.fileno(), 1),
            ],
        )
        p_live = os.pidfd_open(live)
        stack.callback(os.close, p_live)

        def reclaim_live() -> None:
            release.close()
            status = os.waitid(os.P_PIDFD, p_live, os.WEXITED)
            assert status is not None
            assert (status.si_code, status.si_status) == (
                os.CLD_EXITED,
                0,
            )

        stack.callback(reclaim_live)
        zombie = os.posix_spawn(
            sys.executable,
            (sys.executable, "-I", "-S", "-c", "raise SystemExit(37)"),
            {},
        )
        p_dead = os.pidfd_open(zombie)
        stack.callback(os.close, p_dead)

        def reclaim_dead() -> None:
            status = os.waitid(os.P_PIDFD, p_dead, os.WEXITED)
            assert status is not None
            assert (status.si_code, status.si_status) == (
                os.CLD_EXITED,
                _EXIT,
            )

        stack.callback(reclaim_dead)
        initial = os.waitid(os.P_PIDFD, p_dead, os.WEXITED | os.WNOWAIT)
        assert initial is not None
        assert initial.si_status == _EXIT
        witness = ForeignChildren(p_live, p_dead)
        witness.unchanged()
        try:
            yield witness
        finally:
            witness.unchanged()
