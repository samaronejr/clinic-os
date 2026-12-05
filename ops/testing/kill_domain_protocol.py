"""Typed, payload-free messages between a lifeline owner and its launcher."""

from __future__ import annotations

import math
import os
import select
import struct
import time
from typing import Final

READY: Final = b"R"
BORN: Final = b"B"
OBSERVED_EXIT: Final = b"X"
EMPTY: Final = b"E"
REFUSED: Final = b"F"
DEADLINE: Final = b"T"
LAUNCHER_LOST: Final = b"L"
ADMIT: Final = b"G"
STOP: Final = b"S"
PROTOCOL: Final = struct.Struct("!cii")
NO_DELEGATION: Final = "no-delegated-cgroup-v2"
NO_GROUP_SIGNAL: Final = "graceful stop requires Linux 6.9+ pidfd process-group signals"
CGROUP: Final = "delegated-cgroup-v2"
RECOVERY_SECONDS: Final = 5


class NotConfirmedEmptyError(RuntimeError):
    """No complete, authenticated terminal empty record followed by EOF."""


class LauncherLostError(RuntimeError):
    """The launcher died, but independent cgroup recovery confirmed empty."""


NotConfirmedEmpty = NotConfirmedEmptyError
LauncherLost = LauncherLostError


def readable(fd: int, until: float) -> bool:
    """Return after readiness or the monotonic deadline, not a polling sleep."""
    watcher = select.poll()
    watcher.register(fd, select.POLLIN)
    return bool(watcher.poll(max(0, math.ceil(1000 * (until - time.monotonic())))))


def notify(fd: int, kind: bytes, first: int = 0, second: int = 0) -> bool:
    """Write one record shorter than PIPE_BUF; a departed client owns no work."""
    raw = PROTOCOL.pack(kind, first, second)
    try:
        return os.write(fd, raw) == len(raw)
    except BrokenPipeError:
        return False


def receive(fd: int, until: float) -> tuple[bytes, int, int]:
    """Require a complete record rather than accepting a missing or partial one."""
    if not readable(fd, until):
        message = "deadline without a complete launcher record"
        raise NotConfirmedEmpty(message)
    raw = os.read(fd, PROTOCOL.size)
    if len(raw) != PROTOCOL.size:
        message = "launcher closed without a complete record"
        raise NotConfirmedEmpty(message)
    kind, first, second = PROTOCOL.unpack(raw)
    return bytes(kind), int(first), int(second)
