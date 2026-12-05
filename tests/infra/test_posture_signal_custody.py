"""Deterministic lost-identity and constructor-fault controls; no foreign OS signals."""

from __future__ import annotations

import os
import signal
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, cast

import pytest
from ops.testing import kill_domain_protocol as wire
from ops.testing.kill_domain_client import Process

from infra import posture_observation as observation
from infra import posture_trace_worker as worker
from infra.lifeline_evidence import Family, descriptors

if TYPE_CHECKING:
    import psycopg


def _lost_identity(job: Family) -> None:
    job.process.pid = 41
    with ExitStack() as scope:
        scope.callback(job.process.close)
        message = "fixture observation failed after identity loss"
        raise OSError(message)


@pytest.mark.parametrize(
    ("disposition", "partial"),
    [(signal.SIG_IGN, False), (signal.SIG_DFL, False), (signal.SIG_IGN, True)],
    ids=["inherited-ignore", "inherited-default", "partial-spawn"],
)
def test_lost_number_cannot_authorize_error_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    disposition: signal.Handlers,
    partial: bool,
) -> None:
    saved = signal.signal(signal.SIGCHLD, disposition)
    try:
        baseline = descriptors()
        with ExitStack() as stack:
            job = Family(stack, mode="leaf")
            dispositions = []
            foreign = []
            handles = []
            created = []
            read = Process._read

            def numeric(pid: int, sig: int) -> None:
                foreign.append((pid, sig))

            def tracked(proc: Process, until: float) -> tuple[bytes, int, int]:
                record = read(proc, until)
                if record[0] == wire.READY:
                    dispositions.append(signal.getsignal(signal.SIGCHLD))
                if record[0] == wire.BORN:
                    created.append(record[1])
                    if partial:
                        # The workload is live even though its observation ID
                        # has not reached the client. Never lend it to cleanup.
                        assert wire.readable(job.reader.fileno(), until)
                        assert job.reader.read(1) == b"R"
                        message = "fixture constructor interrupted after child creation"
                        raise OSError(message)
                if record[0] == wire.EMPTY:
                    handles.append(record[1])
                return record

            monkeypatch.setattr(os, "killpg", numeric)
            monkeypatch.setattr(os, "kill", numeric)
            monkeypatch.setattr(Process, "_read", tracked)
            if partial:
                with pytest.raises(OSError, match="fixture constructor interrupted"):
                    job.start()
            else:
                job.start()
                # A released/reallocated observation number cannot authorize
                # error cleanup. No numeric operation can reach the OS here.
                with pytest.raises(OSError, match="observation failed"):
                    _lost_identity(job)
            assert len(created) == 1
            reaped = not Path(f"/proc/{created[0]}").exists()
            assert reaped
            job.empty()
            request.node.user_properties.append(
                (
                    "posture-custody",
                    {
                        "inherited": "ignored"
                        if disposition == signal.SIG_IGN
                        else "default",
                        "default_at_spawn": dispositions == [signal.SIG_DFL],
                        "restored": signal.getsignal(signal.SIGCHLD) == disposition,
                        "foreign_signals": len(foreign),
                        "owned_kill_receipts": len(handles),
                        "partial_spawn": partial,
                        "partial_child_reaped": reaped and partial,
                    },
                )
            )
            assert foreign == []
            assert handles == [-signal.SIGKILL]
            assert dispositions == [signal.SIG_DFL]
            assert signal.getsignal(signal.SIGCHLD) == disposition
        assert descriptors() == baseline
    finally:
        signal.signal(signal.SIGCHLD, saved)


def test_closing_process_window_precedes_late_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted, resume = Event(), Event()
    reads: list[int] = []

    def snapshot(fd: int) -> list[dict[str, object]]:
        reads.append(fd)
        return []

    monkeypatch.setattr(observation, "process_group", snapshot)
    window = observation.ProcessWindow(Process())

    def late_sample() -> list[dict[str, object]]:
        admitted.set()
        assert resume.wait(timeout=3)
        return window.snapshot()

    with ThreadPoolExecutor(max_workers=1) as pool:
        sample = pool.submit(late_sample)
        assert admitted.wait(timeout=3)
        window.close()
        resume.set()
        assert sample.result(timeout=3) == []
    assert reads == []


def test_inflight_proc_read_finishes_before_release_not_database_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reading, allow_read, closing = Event(), Event(), Event()
    db_started, allow_db, closed, stop = Event(), Event(), Event(), Event()
    order: list[str] = []

    def read_proc(_fd: int) -> list[dict[str, object]]:
        reading.set()
        assert allow_read.wait(timeout=3)
        order.append("proc-read-complete")
        return []

    def read_db(_db: object) -> list[dict[str, object]]:
        db_started.set()
        assert allow_db.wait(timeout=3)
        return []

    monkeypatch.setattr(observation, "process_group", read_proc)
    monkeypatch.setattr(worker, "activity", read_db)
    window = observation.ProcessWindow(Process())

    def release() -> None:
        closing.set()
        window.close()
        order.append("released")
        closed.set()

    records: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        task = pool.submit(
            worker._sample, cast("psycopg.Connection", None), window, stop, records
        )
        assert reading.wait(timeout=3)
        cleanup = pool.submit(release)
        try:
            assert closing.wait(timeout=3)
            allow_read.set()
            assert db_started.wait(timeout=3)
            assert closed.wait(timeout=3)  # The DB read still has not returned.
            assert window.snapshot() == []
        finally:
            stop.set()
            allow_read.set()
            allow_db.set()
        task.result(timeout=3)
        cleanup.result(timeout=3)
    assert order == ["proc-read-complete", "released"]
    assert records
