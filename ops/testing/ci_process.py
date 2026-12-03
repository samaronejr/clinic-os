"""Interpreter and environment boundary for certified CI workloads."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final, Never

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
# uv is a declared gate input, never found on PATH: the release that
# .github/workflows/ci.yml installs (setup-uv's x86_64-unknown-linux-gnu
# archive on the glibc runners), identified by the SHA-256 of its uv binary.
# Make and the hosted jobs pass its absolute path with --uv; the gate verifies
# it before running it and hands it to the pytest stage only, whose posture
# handoff runs make db-posture. Every other process keeps the closed PATH.
UV_VERSION: Final = "0.11.28"
UV_SHA256: Final = "1cb9cd0a1749debf6049d7d2bb933882cc52d81016326ee6d99a786d6c988b03"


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


def pinned_uv(path: Path | None) -> Path:
    """Return the verified uv; refuse a missing, unknown or other-release binary."""
    if path is None or not path.is_absolute() or not path.is_file():
        _refuse("the gate needs the absolute path of the pinned uv (--uv)")
    binary = path.resolve(strict=True)
    # Read before running: only the pinned release binary is ever executed.
    if hashlib.sha256(binary.read_bytes()).hexdigest() != UV_SHA256:
        _refuse(f"--uv is not the pinned uv {UV_VERSION} release binary")
    reported = subprocess.run(  # noqa: S603 - the digest-verified binary only
        [str(binary), "--version"],
        capture_output=True,
        text=True,
        check=False,
        env={},
    )
    if reported.returncode != 0 or reported.stdout.split()[:2] != ["uv", UV_VERSION]:
        _refuse(f"--uv does not report uv {UV_VERSION}")
    return binary


def _refuse(message: str) -> Never:
    refusal = f"ci-gate: {message}"
    raise SystemExit(refusal)


def close_gate_environment(repository: Path) -> None:
    """Close the environment of a process owned by a CLI entry point."""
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
