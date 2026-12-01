"""Distinguish release of a pipe, exit and reaping using one owned fixed child."""

from __future__ import annotations

import errno
import os
import select
import sys
from contextlib import ExitStack

import pytest

from infra.lifeline_evidence import Family, open_null
from infra.owned_family_witness import (
    foreign_children,
    mask,
    no_longer_waitable,
    require_hangup,
)


def _finish(fd: int) -> None:
    status = os.waitid(os.P_PIDFD, fd, os.WEXITED)
    assert status is not None
    assert status.si_code == os.CLD_EXITED
    assert status.si_status == 0


def _assert_member_reaped(fd: int) -> None:
    require_hangup(fd)
    no_longer_waitable(fd)


def _own_child(stack: ExitStack, argv: tuple[str, ...], fds: tuple[int, ...]) -> int:
    null = stack.enter_context(open_null())
    pid = os.posix_spawn(
        argv[0],
        argv,
        {},
        file_actions=[
            (os.POSIX_SPAWN_DUP2, null.fileno(), 1),
            *((os.POSIX_SPAWN_DUP2, d, d) for d in fds),
        ],
    )
    fd = os.pidfd_open(pid)
    stack.callback(os.close, fd)

    # Only this fixture owns this child. Even a deliberately withheld reap is
    # recovered here; never use a broad wait to synthesize a failure.
    def recover() -> None:
        try:
            _finish(fd)
        except ChildProcessError as exc:
            if exc.errno != errno.ECHILD:
                raise

    stack.callback(recover)
    assert os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
    return fd


def test_owned_outer_exit_must_be_reaped_even_after_eof() -> None:
    with foreign_children(), ExitStack() as owned:
        hold, go = Family.pipe(owned)
        rd, wr = Family.pipe(owned)
        argv = (
            sys.executable,
            "-I",
            "-S",
            "-c",
            "import os,sys;os.read(int(sys.argv[1]),1)",
            str(hold.fileno()),
        )
        fd = _own_child(owned, argv, (hold.fileno(), wr.fileno()))
        owned.callback(go.close)
        wr.close()
        go.close()
        assert rd.read(1) == b""
        peek = os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOWAIT)
        assert peek is not None
        assert mask(fd) & select.POLLIN
        assert not mask(fd) & select.POLLHUP
        _finish(fd)
        _assert_member_reaped(fd)


def test_closed_writer_cannot_certify_a_live_owned_member() -> None:
    with foreign_children(), ExitStack() as owned:
        hold, go = Family.pipe(owned)
        rd, wr = Family.pipe(owned)
        code = "import os,sys;os.close(int(sys.argv[2]));os.read(int(sys.argv[1]),1)"
        argv = (
            sys.executable,
            "-I",
            "-S",
            "-c",
            code,
            str(hold.fileno()),
            str(wr.fileno()),
        )
        fd = _own_child(owned, argv, (hold.fileno(), wr.fileno()))
        owned.callback(go.close)
        wr.close()
        assert rd.read(1) == b""
        assert os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
        with pytest.raises(AssertionError, match="owned member still live or waitable"):
            _assert_member_reaped(fd)
        go.close()
        _finish(fd)
        _assert_member_reaped(fd)
