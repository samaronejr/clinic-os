"""Run the Make CI gates inside one fail-closed interpreter boundary."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import secrets
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ops.testing.ci_process import close_gate_environment, gate_signals, pinned_uv
from ops.testing.pidfd_preflight import (
    group_signal_api,
    require_pidfd_at_startup,
    signal_group,
)

if TYPE_CHECKING:
    from ops.testing.ci_database_dispatch import DatabaseTarget

BROWSER_SUITES_DIGEST = (
    "4c6e14cdf93690d1c38bba4b5a7c36cf657bf795bc3a003a17ad5bc3e67067c5"
)


def _pin_child(pid: int) -> int | None:
    """Hold a child by pidfd while it is provably still ours, else return None.

    A child already reaped (its number free, or reused by a process we did not
    spawn) yields no handle, so nothing is signalled through a stale number.
    """
    try:
        handle = os.pidfd_open(pid)
    except OSError:
        return None
    try:
        os.waitid(os.P_PIDFD, handle, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        os.close(handle)
        return None
    return handle


async def _run(
    *argv: str,
    capture: bool = False,
    tee: bool = False,
    extra: dict[str, str] | None = None,
) -> str:
    """Run one child; ``tee`` streams its stdout live and also returns it."""
    if not group_signal_api():
        message = "ci-local: stopping a gate command needs Linux >= 6.9 group pidfds"
        raise SystemExit(message)
    process = await asyncio.create_subprocess_exec(
        *argv,
        env={**os.environ, **(extra or {})},
        start_new_session=True,
        stdout=asyncio.subprocess.PIPE if capture or tee else None,
    )
    leader = _pin_child(process.pid)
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
        if leader is not None:
            signal_group(leader, signal.SIGTERM)
        try:
            async with asyncio.timeout(10):
                await process.wait()
        except TimeoutError:
            if leader is not None:
                signal_group(leader, signal.SIGKILL)
            await process.wait()
        raise
    finally:
        if leader is not None:
            os.close(leader)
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
    uv: Path,
    run_static_checks: bool = True,
) -> None:
    """Run lint, types, protected pytest phases, and dependency audit.

    ``uv`` is the verified pinned uv (``ci_process.pinned_uv``). Only the pytest
    stage receives it, as ``UV``: the posture handoff's ``make db-posture``
    runs ``$(UV)``. No stage gains an executable search path.
    """
    from ops.testing.ci_database_dispatch import verify_live  # noqa: PLC0415

    if run_static_checks:
        await run_python("ruff", "check", ".", workload=True)
        await run_python("ruff", "format", "--check", ".", workload=True)
        await run_python("mypy", ".", workload=True)
    verify_live(database)
    await run_python(
        "ops.testing.ci_pytest",
        *pytest_options,
        extra={
            **database.environment(),
            "CELERY_BROKER_URL": "memory://",
            "UV": str(uv),
        },
    )
    if run_static_checks:
        await run_python("pip_audit", "--local", workload=True)


async def _quality(workers: str, uv: Path) -> None:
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
            database, "--workers", workers, "--work-root", str(work / "pytest"), uv=uv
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
    quality.add_argument("--uv", type=Path)
    args = parser.parse_args()
    with gate_signals():
        if args.gate == "browser":
            asyncio.run(_browser())
        elif args.gate == "image":
            asyncio.run(_image())
        else:
            # Verified before any lease, database or workload is started.
            uv = pinned_uv(args.uv)
            asyncio.run(_quality(args.workers, uv))


if __name__ == "__main__":
    close_gate_environment(Path.cwd())
    main()
