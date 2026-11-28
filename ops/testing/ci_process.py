"""Interpreter and environment boundary for certified CI workloads."""

from __future__ import annotations

import os
import signal
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final, Never

from ops.testing.pidfd_preflight import require_pidfd_at_startup

if TYPE_CHECKING:
    from collections.abc import Iterator

AMBIENT_KEYS: Final = (
    "HOME",
    "TMPDIR",
    "RUNNER_TEMP",
    "GITHUB_ACTIONS",
    "GITHUB_JOB",
    "GITHUB_REPOSITORY",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_SHA",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "CLINIC_CI_ARTIFACT",
    "CLINIC_BROWSER_ENGINE",
    "CLINIC_EVIDENCE_ROOT",
    "CLINIC_PDF_TOOLS",
    "CLINIC_RENEWAL_BUILD_HOST_NETWORK",
    "CLINIC_RENEWAL_RESILIENCE_MODE",
    "PLAYWRIGHT_BROWSERS_PATH",
)


def gate_environment(repository: Path) -> dict[str, str]:
    """Project only declared inputs; never inherit ambient executable lookup."""
    return {
        **{key: os.environ[key] for key in AMBIENT_KEYS if key in os.environ},
        "LANG": "C.UTF-8",
        "DOCKER_CONTEXT": "default",
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(repository),
        "PYTHONTZPATH": "",
    }


def enter_gate(repository: Path) -> dict[str, bool]:
    """Check this interpreter before closing the environment in this process."""
    capabilities = require_pidfd_at_startup()
    close_gate_environment(repository)
    return capabilities


def close_gate_environment(repository: Path) -> None:
    """Close the environment after a driver with its own error contract checks."""
    environment = gate_environment(repository)
    os.environ.clear()
    os.environ.update(environment)


@contextmanager
def gate_signals() -> Iterator[None]:
    """Unwind the owned resources when the gate receives a termination signal."""
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _interrupt(_signal: int, _frame: object) -> Never:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt
