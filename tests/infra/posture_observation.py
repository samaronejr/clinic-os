"""Payload-free observations on an owned posture test cluster and child group."""

from __future__ import annotations

import time
from threading import Lock
from typing import TYPE_CHECKING

from ops.testing.kill_domain_observation import process_rows

if TYPE_CHECKING:
    import psycopg
    from ops.testing.kill_domain_client import Process


def activity(db: psycopg.Connection) -> list[dict[str, object]]:
    rows = db.execute(
        """
        SELECT CASE usename WHEN 'clinic_app' THEN 'app' WHEN 'clinic_posture' THEN
                 'inspector' ELSE 'other' END, state, wait_event_type, wait_event,
               count(*), max(EXTRACT(EPOCH FROM(clock_timestamp()-xact_start))*1000),
               count(*) FILTER(WHERE cardinality(pg_blocking_pids(pid))>0)
        FROM pg_catalog.pg_stat_activity
        WHERE backend_type='client backend' AND pid<>pg_backend_pid()
        GROUP BY 1,2,3,4 ORDER BY 1,2,3,4
        """
    ).fetchall()
    return [
        {
            "role": role,
            "state": state,
            "wait_type": kind,
            "wait": event,
            "count": count,
            "oldest_tx_ms": int(age or 0),
            "blocked": blocked,
        }
        for role, state, kind, event, count, age, blocked in rows
    ]


def checkpoint(db: psycopg.Connection, stage: str) -> dict[str, object]:
    return {"ns": time.monotonic_ns(), "stage": stage, "backends": activity(db)}


def process_group(process: Process) -> list[dict[str, object]]:
    """Read only descendants of the still-waitable workload on this lifeline."""
    return process_rows(process.birth_identity, process.launcher_pid)


class ProcessWindow:
    """Finish in-flight procfs reads and close admission before ownership release."""

    def __init__(self, process: Process) -> None:
        self._fd: Process | None = process
        self._lock = Lock()

    def snapshot(self) -> list[dict[str, object]]:
        # No database calls or sample cadence waits inside this critical section.
        with self._lock:
            if self._fd is None:
                return []
            return process_group(self._fd)

    def close(self) -> None:
        with self._lock:
            self._fd = None
