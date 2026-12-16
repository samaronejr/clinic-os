"""Bounded subprocess execution shared by contract tests."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """Captured text output and status from one bounded child process."""

    returncode: int
    stdout: str
    stderr: str


def run_process(
    arguments: tuple[str, ...],
    timeout_seconds: float = 15,
) -> ProcessResult:
    """Execute a closed argument tuple and capture bounded-time output."""
    return asyncio.run(_run_process(arguments, timeout_seconds))


async def _run_process(
    arguments: tuple[str, ...],
    timeout_seconds: float,
) -> ProcessResult:
    process = await asyncio.create_subprocess_exec(
        *arguments,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    # Keep the sole reader of both pipes alive through cancellation. Killing
    # the child alone neither consumes buffered output nor waits for its exit.
    communication = asyncio.create_task(process.communicate())
    try:
        stdout, stderr = await asyncio.wait_for(
            asyncio.shield(communication), timeout=timeout_seconds
        )
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        await communication
        raise
    return ProcessResult(
        process.returncode or 0,
        stdout.decode("utf-8"),
        stderr.decode("utf-8"),
    )
