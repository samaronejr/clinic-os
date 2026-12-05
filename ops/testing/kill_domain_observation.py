"""Read only owned process metadata, and retain the deadline cut before cleanup."""

from __future__ import annotations

import json
import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import BinaryIO

_NAMES: Final = {"make", "sh", "bash", "uv", "python", "python3", "python3.12", "other"}
_KEYS: Final = {"process", "state", "wchan", "major_faults", "cpu_ticks"}
_MAX_BYTES: Final = 1 << 20


def private_sink(fd: int) -> bool:
    """Accept only the creator's empty, unlinked, ordinary observation file."""
    st = os.fstat(fd)
    return (
        stat.S_ISREG(st.st_mode)
        and st.st_nlink == 0
        and st.st_uid == os.geteuid()
        and st.st_size == 0
    )


def process_rows(
    identity: Callable[[], tuple[int, int]], launcher: int
) -> list[dict[str, object]]:
    """Pin each proc directory while checking ancestry, session and root birth."""
    rows: list[dict[str, object]] = []
    try:
        root, started = identity()
    except (FileNotFoundError, ProcessLookupError):
        return rows
    pending = [(root, launcher)]
    seen: set[int] = set()
    while pending:
        pid, parent = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        try:
            directory = os.open(f"/proc/{pid}", os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                proc = Path(f"/proc/self/fd/{directory}")
                fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
                if int(fields[1]) != parent or int(fields[3]) != root:
                    continue
                if pid == root and (
                    int(fields[19]) != started or identity() != (root, started)
                ):
                    return []
                name = (proc / "comm").read_text().strip()
                rows.append(
                    {
                        "process": name if name in _NAMES else "other",
                        "state": fields[0],
                        "wchan": (proc / "wchan").read_text().strip(),
                        "major_faults": int(fields[9]),
                        "cpu_ticks": int(fields[11]) + int(fields[12]),
                    }
                )
                pending.extend(
                    (int(x), pid)
                    for x in (proc / "task" / str(pid) / "children").read_text().split()
                )
            finally:
                os.close(directory)
        except (FileNotFoundError, ProcessLookupError):
            continue
    return rows


@dataclass(frozen=True, slots=True)
class DeadlineCut:
    """A distinct, one-shot pre-kill observation; never a periodic sample."""

    cutoff_ns: int
    started_ns: int
    finished_ns: int
    processes: list[dict[str, object]]

    @classmethod
    def capture(
        cls, until: float, identity: Callable[[], tuple[int, int]], launcher: int
    ) -> DeadlineCut:
        """Observe only after the success deadline and before the owner reaps."""
        start = time.monotonic_ns()
        rows = process_rows(identity, launcher)
        return cls(round(until * 1e9), start, time.monotonic_ns(), rows)

    def write(self, fd: int) -> None:
        """Publish only the closed schema; an incomplete write cannot pass."""
        raw = json.dumps(
            [self.cutoff_ns, self.started_ns, self.finished_ns, self.processes],
            separators=(",", ":"),
            allow_nan=False,
        ).encode("ascii")
        if len(raw) > _MAX_BYTES or os.pwrite(fd, raw, 0) != len(raw):
            message = "incomplete pre-kill deadline observation"
            raise RuntimeError(message)

    @classmethod
    def read(cls, source: BinaryIO, until: float) -> DeadlineCut:
        """Reject empty, stale, malformed and unbounded reports rather than guessing."""
        raw = os.pread(source.fileno(), _MAX_BYTES + 1, 0)
        if not raw or len(raw) > _MAX_BYTES:
            message = "missing or oversized pre-kill deadline observation"
            raise ValueError(message)
        cutoff, begin, end, rows = json.loads(raw)
        if not (
            type(cutoff) is type(begin) is type(end) is int
            and cutoff == round(until * 1e9)
            and cutoff <= begin <= end <= time.monotonic_ns()
            and isinstance(rows, list)
            and rows
            and all(_valid(row) for row in rows)
        ):
            message = "invalid pre-kill deadline observation"
            raise ValueError(message)
        return cls(cutoff, begin, end, rows)


def _valid(row: object) -> bool:
    return (
        isinstance(row, dict)
        and set(row) == _KEYS
        and row["process"] in _NAMES
        and isinstance(row["state"], str)
        and re.fullmatch(r"[A-Za-z]", row["state"]) is not None
        and isinstance(row["wchan"], str)
        and re.fullmatch(r"[\w.+-]+", row["wchan"]) is not None
        and all(
            type(row[k]) is int and row[k] >= 0 for k in ("cpu_ticks", "major_faults")
        )
    )
