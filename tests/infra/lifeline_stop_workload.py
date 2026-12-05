"""Inert group: announce real handler installation and acknowledge actual TERM."""

from __future__ import annotations

import os
import signal
import sys
from typing import NoReturn


def main() -> NoReturn:
    mode, writer, release = sys.argv[1:]
    wr, rd = int(writer), int(release)
    worker = os.fork()

    def on_term(_sig: int, _frame: object) -> None:
        os.write(wr, b"M" if worker else b"W")
        if mode == "resistant":
            return
        if not worker:
            os._exit(0)
        if mode == "gated" and os.read(rd, 1) != b"G":
            os._exit(71)
        _, status = os.waitpid(worker, 0)
        os._exit(23 if status == 0 else 72)

    signal.signal(signal.SIGTERM, on_term)
    os.write(wr, b"m" if worker else b"w")
    while True:
        signal.pause()


if __name__ == "__main__":
    main()
