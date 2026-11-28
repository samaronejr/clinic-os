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
    ack, notify = os.pipe()
    if os.fork() == 0:
        os.close(ack)
        os.setsid()
        if mode in {"leader-first", "leader-killed"}:
            # Only the leader may consume G. Keep our independent writer
            # open until death; do not race the leader to read that byte.
            os.write(writer, b"R")
            os.close(gate)
            os.write(notify, b"C")
            os.close(notify)
            signal.pause()
            os._exit(0)
        os.close(notify)
        os.write(writer, b"R")
        os.read(gate, 1)
        os._exit(0)
    os.close(notify)
    if mode in {"leader-first", "leader-killed"}:
        assert os.read(ack, 1) == b"C"
        os.close(ack)
        assert os.read(gate, 1) == b"G"
        if mode == "leader-killed":
            signal.raise_signal(signal.SIGKILL)
    else:
        os.close(ack)
        signal.pause()


if __name__ == "__main__":
    main()
