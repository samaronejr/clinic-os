"""Inert pipe-synchronized jobs for teardown tests; never accepts an outside PID."""

from __future__ import annotations

import os
import signal
import sys


def main() -> None:
    mode, write, release = sys.argv[1:]
    writer, gate = int(write), int(release)
    if mode == "leaf":
        os.write(writer, b"R")
        os.read(gate, 1)
        return
    if mode not in {"sessions", "leader-first", "leader-killed", "noncooperating"}:
        raise ValueError(mode)
    if os.fork() == 0:
        os.setsid()
        os.write(writer, b"R")
        os.read(gate, 1)
        os._exit(0)
    if mode == "leader-first":
        os.read(gate, 1)
    elif mode == "leader-killed":
        os.read(gate, 1)
        signal.raise_signal(signal.SIGKILL)
    else:
        signal.pause()


if __name__ == "__main__":
    main()
