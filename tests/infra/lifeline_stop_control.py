"""Shared real shutdown oracle; the driver remains outside its workload."""

from __future__ import annotations

import os
import select
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from ops.testing import browser_server_supervisor as browser
from ops.testing import kill_domain_protocol as wire
from ops.testing.kill_domain_client import Launch, Process

from infra.lifeline_evidence import Family

if TYPE_CHECKING:
    from typing import BinaryIO


def _markers(stream: BinaryIO, count: int) -> bytes:
    until = time.monotonic() + 8
    received = b""
    while len(received) < count:
        assert wire.readable(stream.fileno(), until), (
            "workload did not acknowledge TERM"
        )
        chunk = stream.read(count - len(received))
        assert chunk, "workload disappeared before its marker"
        received += chunk
    return bytes(sorted(received))


def exercise(mode: str, log: Path, expected: str | None = None) -> None:
    with ExitStack() as stack:
        out, wr = Family.pipe(stack)
        gate, release = Family.pipe(stack)
        fds = wr.fileno(), gate.fileno()
        argv = [
            sys.executable,
            "-I",
            "-S",
            str(Path(__file__).with_name("lifeline_stop_workload.py")),
            mode,
            *map(str, fds),
        ]
        if mode == "undeclared":
            proc = Process()
            null = stack.enter_context(Path(os.devnull).open("r+b"))
            fd = null.fileno()
            proc.start(Launch(argv, time.monotonic() + 20, fd, fd, fd, pass_fds=fds))
            master = browser.SupervisedMaster(proc)
        else:
            master = browser.start_master(argv, {}, log, owner=[], pass_fds=fds)
            proc = master.process
        stack.callback(proc.close)
        wr.close()
        gate.close()
        assert _markers(out, 2) == b"mw"
        if expected is not None:
            assert proc.mode == expected
        pin = os.pidfd_open(proc.pid)
        stack.callback(os.close, pin)
        assert not select.select([pin], [], [], 0)[0]
        if mode == "gated":
            with ThreadPoolExecutor(max_workers=1) as pool:
                closing = pool.submit(master.terminate)
                try:
                    assert _markers(out, 2) == b"MW"
                    assert not select.select([pin], [], [], 0)[0], (
                        "monitor exited before application drain"
                    )
                    assert not closing.done(), "grace did not wait for the drain"
                finally:
                    release.write(b"G")
                closing.result(timeout=8)
        elif mode == "resistant":
            proc.request_stop()
            proc.request_stop()
            assert _markers(out, 2) == b"MW"
            assert not proc.exited(time.monotonic())
            proc.close()
        else:
            assert master.pgid == master.pid
            master.terminate()
            if mode != "undeclared":
                assert _markers(out, 2) == b"MW"
        assert proc.returncode == (
            -signal.SIGKILL if mode in {"resistant", "undeclared"} else 23
        ), "shutdown lost the workload's terminal status"
        assert wire.readable(out.fileno(), time.monotonic() + 5)
        assert out.read() == b""
        assert proc._reaped.result(timeout=0) == 0
        master.terminate()


if __name__ == "__main__":
    exercise(sys.argv[1], Path(sys.argv[2]), wire.NO_DELEGATION)
