"""Bound local commands with a private lifeline, never a numeric signal."""

from __future__ import annotations

import subprocess
import time
from contextlib import ExitStack
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .kill_domain_client import Launch, anonymous_file, launched, private_files

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path
    from typing import BinaryIO


@dataclass(frozen=True, slots=True)
class Command:
    """Bound one argv execution and choose its data channels."""

    timeout: float
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    stdin: bytes | None = None
    log: BinaryIO | None = None
    pass_fds: tuple[int, ...] = ()


def run_bytes(
    argv: Sequence[str], options: Command
) -> subprocess.CompletedProcess[bytes]:
    """Collect output only after confirmed domain teardown; never use communicate."""
    until = time.monotonic() + options.timeout
    with ExitStack() as stack:
        with private_files() as private:
            stdin = anonymous_file(private, "stdin", stack)
            out = options.log or anonymous_file(private, "stdout", stack)
            err = options.log or anonymous_file(private, "stderr", stack)
        if options.stdin:
            stdin.write(options.stdin)
            stdin.seek(0)
        plan = Launch(
            argv,
            until,
            stdin.fileno(),
            out.fileno(),
            err.fileno(),
            options.cwd,
            options.env,
            options.pass_fds,
        )
        with launched(plan) as child:
            if not child.exited(until) or time.monotonic() >= until:
                raise subprocess.TimeoutExpired(argv, options.timeout)
            code = child.wait(until)
        if options.log is not None:
            return subprocess.CompletedProcess(argv, code, b"", b"")
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(argv, code, out.read(), err.read())


def run_text(
    argv: Sequence[str], options: Command, *, check: bool = False
) -> subprocess.CompletedProcess[str]:
    """Text-mode counterpart for bounded commands."""
    raw = run_bytes(argv, options)
    result = subprocess.CompletedProcess(
        argv, raw.returncode, raw.stdout.decode(), raw.stderr.decode()
    )
    if check:
        result.check_returncode()
    return result
