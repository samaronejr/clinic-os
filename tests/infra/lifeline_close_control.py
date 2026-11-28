"""Interrupt one operation of the first close of a real, privately admitted family."""

from __future__ import annotations

import os
import signal
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, cast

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
    from collections.abc import Callable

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
    assert proc._life is not None
    assert proc._status is not None
    assert proc._thread is not None
    target, attr = {
        "permit-cancel": (proc._permit, "cancel"),
        "stop-write": (proc._life, "write"),
        "grace-wait": (proc, "exited"),
        "lifeline-close": (proc._life, "close"),
        "deadline": (client, "_recovery_deadline"),
        "birth-report": (proc._reported, "wait"),
        "terminal-read": (proc, "_read"),
        "confirm": (proc, "_confirm"),
        "reap-result": (proc._reaped, "result"),
        "reap-join": (proc, "_join_reap"),
        "thread-join": (proc._thread, "join"),
        "owned-close": (proc._owned, "close"),
        "status-eof": (proc._status, "read"),
        "status-close": (proc._status, "close"),
        "terminal-after-read": (proc, "_read"),
    }[cut]
    original = cast("Callable[..., object]", getattr(target, attr))
    calls: list[str] = []

    def once(*args: object, **kwargs: object) -> object:
        if not calls:
            calls.append(cut)
            if cut == "terminal-after-read":
                original(*args, **kwargs)
            raise fault
        result = original(*args, **kwargs)
        calls.append("completed")
        return result

    patch.setattr(target, attr, once)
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


def exercise(cut: str, disposition: str, mode: str) -> None:
    baseline = descriptors()
    fault = KeyboardInterrupt(cut)
    # The witnesses and assertions precede rescue. The outer sentinel owner
    # alone consumes its held zombie, after restoring its own disposition.
    with (
        foreign_children() as foreign,
        ExitStack() as scope,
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
