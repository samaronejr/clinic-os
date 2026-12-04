"""Real kernel identities, wait disposition and unpublished lifeline recovery."""

from __future__ import annotations

import os
import signal
from contextlib import ExitStack

import pytest
from ops.testing.kill_domain_client import Process, waitable_children

from infra.lifeline_evidence import Family, descriptors
from infra.owned_family_witness import FamilyWitness, SupervisorPair, foreign_children


def test_native_interrupted_constructor_recovers_escrowed_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    baseline = descriptors()
    try:
        with ExitStack() as stack:
            job = Family(stack)
            ordinary = Process._read
            launcher: list[int] = []
            witnessed: list[SupervisorPair] = []

            def interrupted(proc: Process, until: float) -> tuple[bytes, int, int]:
                record = ordinary(proc, until)
                if not launcher:
                    launcher.append(record[2])
                    witnessed.append(SupervisorPair.pin(record[2], stack))
                    message = "interrupted native receipt publication"
                    raise OSError(message)
                return record

            monkeypatch.setattr(Process, "_read", interrupted)
            with pytest.raises(OSError, match="interrupted native receipt publication"):
                job.start()
            assert len(launcher) == 1
            assert launcher[0] > 0
            job.empty()
            (parent_pair,) = witnessed
            parent_pair.verify()
            assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN
        assert descriptors() == baseline
    finally:
        signal.signal(signal.SIGCHLD, saved)


@pytest.mark.parametrize("prior", ["default", "ignore"])
def test_native_child_remains_waitable_and_disposition_is_restored(prior: str) -> None:
    disposition = {"default": signal.SIG_DFL, "ignore": signal.SIG_IGN}[prior]
    saved = signal.signal(signal.SIGCHLD, disposition)
    try:
        with waitable_children() as inherited, ExitStack() as stack:
            assert inherited == ("ignored" if prior == "ignore" else "default")
            assert signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL
            rd, wr = Family.pipe(stack)
            child = os.posix_spawn(
                "/usr/bin/cat",
                ("/usr/bin/cat",),
                os.environ,
                file_actions=[(os.POSIX_SPAWN_DUP2, rd.fileno(), 0)],
            )
            fd = os.pidfd_open(child)
            try:
                wr.close()
                state = os.waitid(os.P_PIDFD, fd, os.WEXITED | os.WNOWAIT)
                assert state is not None
                assert state.si_pid == child
                assert state.si_status == 0
                assert os.waitpid(child, 0) == (child, 0)
            finally:
                os.close(fd)
        assert signal.getsignal(signal.SIGCHLD) == disposition
    finally:
        signal.signal(signal.SIGCHLD, saved)


@pytest.mark.parametrize("retain_links", [False, True], ids=["native", "kernfs-links"])
def test_outer_watchdog_handle_terminates_its_owned_session(
    monkeypatch: pytest.MonkeyPatch, *, retain_links: bool
) -> None:
    with foreign_children(), ExitStack() as stack:
        job = Family(stack)
        job.start()
        witness = FamilyWitness.pin(job.process, stack)
        job.process.close()
        assert job.process.returncode == -signal.SIGKILL
        if retain_links:
            original_stat = os.fstat

            def refreshed_kernfs_stat(fd: int) -> os.stat_result:
                result = original_stat(fd)
                if fd == witness.directory:
                    return os.stat_result((*result[:3], 2, *result[4:]))
                return result

            monkeypatch.setattr(os, "fstat", refreshed_kernfs_stat)
        witness.verify(job)
