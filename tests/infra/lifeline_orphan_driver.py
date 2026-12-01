"""The orphan-driver payload: leave a live separate session behind a normal exit."""

import os
import signal
import sys


def main() -> None:
    rd, wr = os.pipe()
    if os.fork() == 0:
        os.close(rd)
        os.setsid()
        if len(sys.argv) > 1:
            os.write(int(sys.argv[1]), b"R")
        os.write(wr, b"R")
        os.close(wr)
        signal.pause()
        os._exit(0)
    os.close(wr)
    if os.read(rd, 1) != b"R":
        raise RuntimeError
    os.close(rd)
    if len(sys.argv) > 1:
        signal.pause()


if __name__ == "__main__":
    main()
