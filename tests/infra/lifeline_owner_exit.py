"""An owner which deliberately exits without running a Python cleanup handler."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

from ops.testing.kill_domain_client import Launch, Process


def main() -> None:
    mode, ready, witness, gate, loss = sys.argv[1:]
    family = Path(__file__).with_name("lifeline_family.py")
    wr, rd = int(witness), int(gate)
    job = Process()
    with Path(os.devnull).open("r+b") as null:
        fd = null.fileno()
        argv = (sys.executable, "-I", "-S", str(family), "sessions", witness, gate)
        if mode == "stop-exit":
            argv = (
                sys.executable,
                "-I",
                "-S",
                str(family.with_name("lifeline_stop_workload.py")),
                "resistant",
                witness,
                gate,
            )
        job.start(
            Launch(
                argv,
                time.monotonic() + 30,
                fd,
                fd,
                fd,
                pass_fds=(wr, rd),
                stoppable=mode == "stop-exit",
            )
        )
    os.close(wr)
    os.close(rd)
    os.write(int(ready), b"B")
    os.close(int(ready))
    if os.read(int(loss), 1) != b"G":
        raise RuntimeError
    if mode == "stop-exit":
        job.request_stop()
        if os.read(int(loss), 1) != b"X":
            raise RuntimeError
    os.close(int(loss))
    if mode == "sigkill":
        signal.raise_signal(signal.SIGKILL)
    os._exit(31)


if __name__ == "__main__":
    main()
