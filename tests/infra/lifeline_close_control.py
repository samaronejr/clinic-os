"""Interrupt one operation of the first close of a real, privately admitted family."""

from __future__ import annotations

import os
import select
import signal
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

import pytest
from ops.testing import kill_domain_client as client
from ops.testing import kill_domain_protocol as wire

from infra.lifeline_evidence import Family, descriptors
from infra.owned_family_witness import (
    SupervisorPair,
    foreign_children,
    no_longer_waitable,
    require_hangup,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

CUTS = (
    "permit-cancel",
    "stop-write",
    "grace-wait",
    "lifeline-close",
    "deadline",
    "birth-report",
    "terminal-read",
    "confirm",
    "reap-result",
    "reap-join",
    "thread-join",
    "owned-close",
    "status-eof",
    "status-close",
    "terminal-after-read",
)


def interrupt(
    proc: client.Process, cut: str, patch: pytest.MonkeyPatch, fault: KeyboardInterrupt
) -> list[str]:
    life, status, thread = proc._life, proc._status, proc._thread
    assert life is not None
    assert status is not None
    assert thread is not None
    calls: list[str] = []

    def wrap(original: Callable[..., object]) -> Callable[..., object]:
        def once(*args: object, **kwargs: object) -> object:
            if not calls:
                calls.append(cut)
                if cut == "terminal-after-read":
                    original(*args, **kwargs)
                raise fault
            result = original(*args, **kwargs)
            calls.append("completed")
            return result

        return once

    # Each mutation names its actual receiver and a literal attribute. Only
    # the selected operation is replaced; the refusal guard can inspect them all.
    def read_cut() -> None:
        patch.setattr(proc, "_read", wrap(proc._read))

    installers: dict[str, Callable[[], None]] = {
        "permit-cancel": lambda: patch.setattr(
            proc._permit, "cancel", wrap(proc._permit.cancel)
        ),
        "stop-write": lambda: patch.setattr(life, "write", wrap(life.write)),
        "grace-wait": lambda: patch.setattr(proc, "exited", wrap(proc.exited)),
        "lifeline-close": lambda: patch.setattr(life, "close", wrap(life.close)),
        "deadline": lambda: patch.setattr(
            client, "_recovery_deadline", wrap(client._recovery_deadline)
        ),
        "birth-report": lambda: patch.setattr(
            proc._reported, "wait", wrap(proc._reported.wait)
        ),
        "terminal-read": read_cut,
        "confirm": lambda: patch.setattr(proc, "_confirm", wrap(proc._confirm)),
        "reap-result": lambda: patch.setattr(
            proc._reaped, "result", wrap(proc._reaped.result)
        ),
        "reap-join": lambda: patch.setattr(proc, "_join_reap", wrap(proc._join_reap)),
        "thread-join": lambda: patch.setattr(thread, "join", wrap(thread.join)),
        "owned-close": lambda: patch.setattr(
            proc._owned, "close", wrap(proc._owned.close)
        ),
        "status-eof": lambda: patch.setattr(status, "read", wrap(status.read)),
        "status-close": lambda: patch.setattr(status, "close", wrap(status.close)),
        "terminal-after-read": read_cut,
    }
    installers[cut]()
    return calls


def _pin(pid: int, scope: ExitStack) -> int:
    fd = os.pidfd_open(pid)
    scope.callback(os.close, fd)
    return fd


@dataclass(frozen=True)
class Witness:
    job: Family
    direct: int
    work: int
    inner: int | None
    consumed: list[int]


def _verify_first(witness: Witness, *, default: bool) -> None:
    proc = witness.job.process
    assert proc._reaped.done(), "first close did not complete the direct-child wait"
    assert proc._thread is not None
    assert not proc._thread.is_alive()
    assert proc._life is not None
    assert proc._life.closed, "first close did not revoke the lifeline"
    assert proc._status is not None
    assert proc._status.closed
    assert wire.readable(witness.job.reader.fileno(), time.monotonic()), (
        "no witness EOF on first close"
    )
    assert witness.job.reader.read(1) == b""
    require_hangup(witness.work)
    if witness.inner is not None:
        require_hangup(witness.inner)
    if not default:
        # With SIGCHLD ignored the kernel reaps, and waitpid can end with ECHILD
        # just before the PID is released. POLLHUP, always reported, is that event.
        release = select.poll()
        release.register(witness.direct, 0)
        release.poll(5000)
    require_hangup(witness.direct)
    no_longer_waitable(witness.direct)
    if default:
        assert len(witness.consumed) == 1, (
            "default disposition did not consume one direct status"
        )
        assert proc._reaped.result(timeout=0) == 0
    else:
        assert proc._reaped.result(timeout=0) is None
        assert not witness.consumed


def _admitted(
    scope: ExitStack, patch: pytest.MonkeyPatch, disposition: str, mode: str
) -> Witness:
    job = Family(scope, mode="leaf", timeout=20)
    proc = job.process
    real_wait = os.waitpid
    consumed: list[int] = []

    def wait(pid: int, flags: int) -> tuple[int, int]:
        result = real_wait(pid, flags)
        if flags == client._WAIT_THIS_THREAD:
            consumed.append(pid)
        return result

    patch.setattr(os, "waitpid", wait)
    old = signal.signal(
        signal.SIGCHLD,
        {"default": signal.SIG_DFL, "ignore": signal.SIG_IGN}[disposition],
    )
    scope.callback(signal.signal, signal.SIGCHLD, old)
    proc.start(replace(job.plan, stoppable=True))
    job.write_end.close()
    job.gate.close()
    assert wire.readable(job.reader.fileno(), job.until)
    assert job.reader.read(1) == b"R"
    assert proc.mode == mode
    workload = _pin(proc.pid, scope)
    if mode == wire.CGROUP:
        pair = SupervisorPair.pin(proc.launcher_pid, scope)
        return Witness(job, pair.direct, workload, pair.inner, consumed)
    return Witness(job, _pin(proc.launcher_pid, scope), workload, None, consumed)


@contextmanager
def close_test_scope() -> Iterator[ExitStack]:
    """A rescue close must not replace the failed first-close observation."""
    with ExitStack() as scope:
        try:
            yield scope
        except BaseException as first:
            try:
                scope.close()
            except wire.NotConfirmedEmpty as rescue:
                first.add_note(
                    f"rescue close also unconfirmed: {type(rescue).__name__}"
                )
            raise


def exercise(cut: str, disposition: str, mode: str) -> None:
    baseline = descriptors()
    fault = KeyboardInterrupt(cut)
    # The witnesses and assertions precede rescue. The outer sentinel owner
    # alone consumes its held zombie, after restoring its own disposition.
    with (
        foreign_children() as foreign,
        close_test_scope() as scope,
        pytest.MonkeyPatch.context() as patch,
    ):
        witness = _admitted(scope, patch, disposition, mode)
        proc = witness.job.process
        calls = interrupt(proc, cut, patch, fault)
        grace = 3.0 if cut in {"stop-write", "grace-wait"} else 0.0
        with pytest.raises(KeyboardInterrupt) as thrown:
            proc.close(grace=grace)
        assert thrown.value is fault, "close replaced the injected interruption"
        assert calls[:1] == [cut]
        if cut in {
            "permit-cancel",
            "lifeline-close",
            "deadline",
            "reap-result",
            "reap-join",
            "thread-join",
            "owned-close",
            "status-close",
        }:
            assert "completed" in calls, "mandatory owner operation was not completed"
        _verify_first(witness, default=disposition == "default")
        foreign.unchanged()
        # A lost receive must remain unconfirmed. Family's cleanup callback
        # cannot serve as a second chance to rescue any of the assertions.
        if proc._not_confirmed:
            with pytest.raises(wire.NotConfirmedEmpty):
                scope.close()
    assert descriptors() == baseline


if __name__ == "__main__":
    exercise(*sys.argv[1:])
