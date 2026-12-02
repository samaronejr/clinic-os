"""Run the Make CI gates inside one fail-closed interpreter boundary."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import secrets
import signal
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from ops.testing.ci_process import close_gate_environment, gate_signals
from ops.testing.pidfd_preflight import require_pidfd_at_startup

if TYPE_CHECKING:
    from ops.testing.ci_database_dispatch import DatabaseTarget

BROWSER_SUITES_DIGEST = (
    "4c6e14cdf93690d1c38bba4b5a7c36cf657bf795bc3a003a17ad5bc3e67067c5"
)


async def _run(
    *argv: str,
    capture: bool = False,
    tee: bool = False,
    extra: dict[str, str] | None = None,
) -> str:
    """Run one child; ``tee`` streams its stdout live and also returns it."""
    process = await asyncio.create_subprocess_exec(
        *argv,
        env={**os.environ, **(extra or {})},
        start_new_session=True,
        stdout=asyncio.subprocess.PIPE if capture or tee else None,
    )
    try:
        if tee and process.stdout is not None:
            chunks = []
            while line := await process.stdout.readline():
                sys.stdout.buffer.write(line)
                sys.stdout.flush()
                chunks.append(line)
            await process.wait()
            stdout = b"".join(chunks)
        else:
            stdout, _ = await process.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            async with asyncio.timeout(10):
                await process.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        raise
    if process.returncode:
        code = process.returncode
        raise SystemExit(code if code > 0 else 128 - code)
    return stdout.decode().strip() if capture or tee else ""


async def run_python(
    module: str,
    *argv: str,
    workload: bool = False,
    extra: dict[str, str] | None = None,
) -> None:
    """Exec the checked interpreter, with an entry check for external modules."""
    modules = ("ops.testing.ci_python_workload", module) if workload else (module,)
    await _run(sys.executable, "-m", *modules, *argv, extra=extra)


async def _browser() -> None:
    path = Path("ops/testing/ci-required-browser-suites.txt")
    manifest = await asyncio.to_thread(path.read_bytes)
    suites = ("availability", "patient", "scheduling")
    if (
        hashlib.sha256(manifest).hexdigest() != BROWSER_SUITES_DIGEST
        or tuple(manifest.decode().splitlines()) != suites
    ):
        message = "ci-local: invalid required browser suite manifest"
        raise SystemExit(message)
    options = [item for suite in suites for item in ("--require-suite", suite)]
    await run_python("ops.testing.browser_runner_controller", "probe", *options)
    await run_python(
        "ops.testing.renewal_runner",
        "browser",
        "--suite",
        "clinical-inbox",
    )


async def _image() -> None:
    await run_python("ops.testing.ci_image_contracts")
    sha = await _run("git", "rev-parse", "HEAD", capture=True)
    await run_python("ops.testing.image_smoke_controller", "build", "--sha", sha)
    await run_python("ops.testing.tls_stack_controller", "smoke")


async def prepare_database(
    database: DatabaseTarget, *, initialize_main: bool, posture: bool
) -> None:
    """Run the same checked bootstrap/migration/posture path in local and hosted CI."""
    from ops.testing.ci_database_dispatch import bootstrap, verify_live  # noqa: PLC0415

    repository = Path.cwd()
    await asyncio.to_thread(
        bootstrap, repository, database, initialize_main=initialize_main
    )
    verify_live(database)
    await run_python(
        "manage.py",
        "migrate",
        "--no-input",
        workload=True,
        extra={
            "APP_DATABASE_URL": database.owner_dsn,
            "CLINIC_DATA_MODE": "synthetic",
            "DJANGO_SETTINGS_MODULE": "config.settings.base",
        },
    )
    if posture:
        verify_live(database)
        await run_python("ops.db.posture", workload=True, extra=database.environment())


async def run_quality(
    database: DatabaseTarget,
    *pytest_options: str,
) -> None:
    """Run lint, types, protected pytest phases, and dependency audit."""
    from ops.testing.ci_database_dispatch import verify_live  # noqa: PLC0415

    await run_python("ruff", "check", ".", workload=True)
    await run_python("ruff", "format", "--check", ".", workload=True)
    await run_python("mypy", ".", workload=True)
    verify_live(database)
    await run_python(
        "ops.testing.ci_pytest",
        *pytest_options,
        extra={**database.environment(), "CELERY_BROKER_URL": "memory://"},
    )
    await run_python("pip_audit", "--local", workload=True)


async def _quality(workers: str) -> None:
    from ops.testing.ci_database_dispatch import (  # noqa: PLC0415
        leased,
        local_target,
        write_lease,
    )
    from ops.testing.renewal_runner import _provision_database  # noqa: PLC0415
    from ops.testing.runtime_paths import runtime_directory  # noqa: PLC0415

    repository = Path.cwd()
    token = secrets.token_hex(12)
    run_root = repository / "var" / "ci-dispatch"
    run_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (
        runtime_directory(run_root, purpose="ci-quality") as work,
        _provision_database(repository, token) as issued,
    ):
        lease = work / "database-lease.json"
        target = local_target(issued, token)
        write_lease(lease, repository, target)
        database = leased(lease, repository, target)
        await prepare_database(database, initialize_main=False, posture=True)
        await run_quality(
            database, "--workers", workers, "--work-root", str(work / "pytest")
        )
    await _image()
    await _browser()


def main() -> None:
    """Refuse unsupported interpreters before any contract work is dispatched."""
    require_pidfd_at_startup()
    parser = argparse.ArgumentParser(description=__doc__)
    gates = parser.add_subparsers(dest="gate", required=True)
    gates.add_parser("browser")
    gates.add_parser("image")
    quality = gates.add_parser("quality")
    quality.add_argument("--workers", required=True)
    args = parser.parse_args()
    with gate_signals():
        if args.gate == "browser":
            asyncio.run(_browser())
        elif args.gate == "image":
            asyncio.run(_image())
        else:
            asyncio.run(_quality(args.workers))


if __name__ == "__main__":
    close_gate_environment(Path.cwd())
    main()
