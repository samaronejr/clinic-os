"""Observe the posture workload; only its private lifeline launcher owns cleanup."""

from __future__ import annotations

import os
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ops.testing.kill_domain_client import (
    Launch,
    Process,
    anonymous_file,
    launched,
    output_pipe,
    private_files,
    waitable_children,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import BinaryIO

__all__ = ["waitable_children"]
ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class Observation:
    process: Process
    stdout: BinaryIO
    stderr: BinaryIO

    @property
    def returncode(self) -> int | None:
        return self.process.returncode


def worker_output(proc: Observation, until: float) -> bytes:
    if not proc.process.exited(until):
        message = "posture worker exceeded its outer deadline"
        raise TimeoutError(message)
    if proc.process.wait(until) != 0:
        message = "posture trace worker failed"
        raise RuntimeError(message)
    proc.stdout.seek(0)
    return proc.stdout.read()


@contextmanager
def owned_spawn(kind: Literal["worker", "make"], until: float) -> Iterator[Observation]:
    command = (
        ("/usr/bin/make", "db-posture", "DOCKER=true")
        if kind == "make"
        else (sys.executable, "-m", "infra.posture_trace_worker")
    )
    with ExitStack() as streams:
        null = streams.enter_context(Path(os.devnull).open("r+b", buffering=0))
        with private_files() as directory:
            stdout = anonymous_file(directory, "output", streams)
            rd, wr = output_pipe(directory, "stages", streams)
        with launched(
            Launch(
                command,
                until,
                null.fileno(),
                stdout.fileno(),
                wr.fileno(),
                ROOT,
                observe=kind == "make",
                posture_observer=kind == "worker",
            )
        ) as child:
            wr.close()
            yield Observation(child, stdout, rd)
