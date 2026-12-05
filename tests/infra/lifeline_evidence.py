"""Independent, synthetic witnesses. An empty status record alone is not an oracle."""

from __future__ import annotations

import os
import signal
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ops.testing import kill_domain_protocol as wire
from ops.testing.kill_domain_client import Launch, Process

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import ExitStack
    from typing import BinaryIO

FAMILY = Path(__file__).with_name("lifeline_family.py")


def descriptors() -> dict[str, tuple[str, int, int]]:
    result = {}
    for entry in Path("/proc/self/fd").iterdir():
        try:
            target = entry.readlink()
            info = entry.stat()
        except FileNotFoundError:
            continue
        result[entry.name] = str(target), info.st_dev, info.st_ino
    return result


class Family:
    """Start a private task that signals readiness and itself retains a witness."""

    def __init__(
        self, stack: ExitStack, mode: str = "sessions", timeout: float = 8
    ) -> None:
        self.process = Process()
        self.until = time.monotonic() + timeout
        self.reader, self.write_end = self.pipe(stack)
        self.gate, self.release = self.pipe(stack)
        null = stack.enter_context(open_null())
        write, gate = self.write_end.fileno(), self.gate.fileno()
        self.plan = Launch(
            (sys.executable, "-I", "-S", str(FAMILY), mode, str(write), str(gate)),
            self.until,
            null.fileno(),
            null.fileno(),
            null.fileno(),
            pass_fds=(write, gate),
        )
        stack.callback(self.process.close)

    @staticmethod
    def pipe(stack: ExitStack) -> tuple[BinaryIO, BinaryIO]:
        rd, wr = os.pipe()
        return stack.enter_context(
            os.fdopen(rd, "rb", buffering=0)
        ), stack.enter_context(os.fdopen(wr, "wb", buffering=0))

    def start(self) -> None:
        try:
            self.process.start(self.plan)
        finally:
            self.write_end.close()
            self.gate.close()
        assert wire.readable(self.reader.fileno(), self.until)
        assert self.reader.read(1) == b"R"
        assert self.process.mode == wire.CGROUP
        assert not wire.readable(self.reader.fileno(), time.monotonic())

    def empty(self) -> None:
        assert wire.readable(self.reader.fileno(), time.monotonic() + 5)
        assert self.reader.read(1) == b""

    def remove_launcher(self) -> None:
        """A test may fault only this family's direct supervisor via its witness."""
        pid = self.process.launcher_pid
        fd = os.pidfd_open(pid)
        try:
            stem = Path("/proc") / str(pid)
            recovery = int((stem / "stat").read_text().rsplit(")", 1)[1].split()[1])
            assert (
                int(
                    (Path("/proc") / str(recovery) / "stat")
                    .read_text()
                    .rsplit(")", 1)[1]
                    .split()[1]
                )
                == os.getpid()
            )
            assert (
                int(
                    (Path("/proc") / str(self.process.pid) / "stat")
                    .read_text()
                    .rsplit(")", 1)[1]
                    .split()[1]
                )
                == pid
            )
            assert (stem / "cgroup").read_text() == Path(
                "/proc/self/cgroup"
            ).read_text()
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)


@contextmanager
def open_null() -> Iterator[BinaryIO]:
    with Path(os.devnull).open("r+b") as stream:
        yield stream
