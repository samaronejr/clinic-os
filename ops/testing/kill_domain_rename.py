"""Expose the fixed rename-no-replace operation, not a library or symbol resolver."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from ops.testing.kill_domain_client import LAUNCHER, Launch, launched


def rename_no_replace(src: int, source: str, dst: int, destination: str) -> None:
    """Atomically rename two directory-relative single components without replacing."""
    until = time.monotonic() + 10
    argv = (
        sys.executable,
        "-I",
        "-S",
        "-B",
        str(LAUNCHER),
        "--rename-no-replace",
        str(src),
        source,
        str(dst),
        destination,
    )
    with Path(os.devnull).open("r+b") as stream:
        fd = stream.fileno()
        with launched(
            Launch(argv, until, fd, fd, fd, pass_fds=tuple(sorted({src, dst})))
        ) as child:
            code = child.wait(until)
    if code:
        raise OSError(code, os.strerror(code), destination)
