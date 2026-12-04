"""Dispatch hosted job workloads and hold their invocation-owned database."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ops.testing.ci_local import _run, prepare_database, run_python, run_quality
from ops.testing.ci_process import close_gate_environment, gate_signals, pinned_uv
from ops.testing.ci_pytest_partition import SHARDS
from ops.testing.pidfd_preflight import require_pidfd_at_startup, write_hosted_record

if TYPE_CHECKING:
    from ops.testing.ci_database_dispatch import DatabaseTarget


async def _contracts(database: DatabaseTarget) -> None:
    await run_python(
        "ops.testing.image_smoke_controller", "build", "--sha", os.environ["GITHUB_SHA"]
    )
    await run_python(
        "ops.testing.browser_runner_controller",
        "probe",
        "--require-suite",
        "availability",
        "--require-suite",
        "patient",
        "--require-suite",
        "scheduling",
    )
    await run_python(
        "pytest",
        "-q",
        "--reuse-db",
        "tests/infra/test_schema_policy.py",
        "tests/audit/test_phase1_audit_migration.py",
        "tests/browser/test_browser_runner_contract.py",
        "tests/isolation/test_container_contract.py",
        workload=True,
        extra=database.environment(),
    )
    await run_python("ops.testing.tls_stack_controller", "smoke")


async def _run_job(args: argparse.Namespace, database: DatabaseTarget) -> None:
    await prepare_database(
        database, initialize_main=True, posture=args.job in {"test", "contracts"}
    )
    match args.job:
        case "test":
            await run_quality(
                database,
                "--workers",
                "4",
                "--work-root",
                str(args.database_lease.parent / "clinic-ci-pytest"),
                "--shard",
                args.shard,
                "--artifact-root",
                str(args.artifact),
                uv=args.uv,
            )
        case "contracts":
            await _contracts(database)
        case "worker-integration":
            await run_python(
                "pytest",
                "-q",
                "--reuse-db",
                f"--junitxml={args.artifact / 'junit.xml'}",
                "tests/renewal/test_broker_delivery.py",
                "tests/resilience/test_broker_worker_death.py",
                "tests/realtime/",
                workload=True,
                extra={**database.environment(), "CLINIC_BROKER_GATE": "required"},
            )
        case "migration-upgrade":
            await _upgrade(args, database)


_RUN_NONCE = re.compile(r"^migration-upgrade: run_nonce=([0-9a-f]{32})$", re.MULTILINE)
_MIN_LANDLOCK_ABI = 6


def require_upgrade_verdict(path: Path, output: str, run_id: str, commit: str) -> None:
    """Accept only this invocation's PASS, produced under kernel confinement.

    The wrapper announces one run nonce and binds its verdict to the attempt and
    commit it was given; a stale, planted or concurrent verdict fails here. A
    verdict from the opt-in Wave H differential, which skips F6's domain
    rehearsal, is never this gate's PASS.
    """
    verdict = json.loads(path.read_text(encoding="utf-8"))
    if _RUN_NONCE.findall(output) != [verdict.get("run_nonce")] or (
        verdict.get("result"),
        verdict.get("run_id"),
        verdict.get("commit_sha"),
    ) != ("PASS", run_id, commit):
        message = "upgrade verdict does not belong to this invocation"
        raise SystemExit(message)
    if "differential" in verdict:
        message = "upgrade verdict comes from the opt-in differential path"
        raise SystemExit(message)
    abi = verdict.get("landlock_abi")
    if not isinstance(abi, int) or abi < _MIN_LANDLOCK_ABI:
        message = "upgrade verdict records no usable Landlock ABI"
        raise SystemExit(message)
    print(f"upgrade verdict: landlock_abi {abi}")  # noqa: T201 - gate transcript


async def _upgrade(args: argparse.Namespace, database: DatabaseTarget) -> None:
    attempt = (os.environ.get("GITHUB_RUN_ID"), os.environ.get("GITHUB_RUN_ATTEMPT"))
    run_id = f"ci-{attempt[0]}-{attempt[1]}" if all(attempt) else secrets.token_hex(16)
    commit = await _run("/usr/bin/git", "rev-parse", "HEAD", capture=True)
    output = await _run(
        "/usr/bin/bash",
        "ops/testing/migration_upgrade.sh",
        args.base_sha,
        sys.executable,
        str(args.uv),
        str(args.artifact),
        tee=True,
        extra={
            **database.environment(),
            "POSTGRES_CONTAINER": database.container,
            "POSTGRES_PASSWORD": database.postgres_password,
            "CLINIC_APP_PASSWORD": database.app_password,
            "CLINIC_OWNER_PASSWORD": database.owner_password,
            "CLINIC_SUPER_PASSWORD": database.super_password,
            "CLINIC_LOCK_PASSWORD": database.lock_password,
            "UPGRADE_RUN_ID": run_id,
            "UPGRADE_COMMIT_SHA": commit,
        },
    )
    require_upgrade_verdict(args.artifact / "verdict.json", output, run_id, commit)


async def _browser_shard(suites: str, artifact: Path) -> int:
    if "@" in suites:
        await run_python(
            "playwright", "install", "--with-deps", "firefox", "webkit", workload=True
        )
    await run_python("playwright", "install", "ffmpeg", workload=True)
    failed = False
    for entry in suites.split(","):
        suite, _, engine = entry.partition("@")
        try:
            await run_python(
                "ops.testing.renewal_runner",
                "browser",
                "--suite",
                suite,
                "--engine",
                engine or "chromium",
                "--artifact-root",
                str(artifact / entry),
            )
        except SystemExit:
            failed = True
    return int(failed)


def _database_job(args: argparse.Namespace, repository: Path) -> None:
    from ops.testing.ci_database_dispatch import (  # noqa: PLC0415
        hosted_target,
        leased,
        write_lease,
    )
    from ops.testing.ci_postgres_runtime import ci_database_lease  # noqa: PLC0415
    from ops.testing.ci_postgres_settings import TEST_DATABASE_SETTINGS  # noqa: PLC0415
    from ops.testing.tls_export import public_ca_export  # noqa: PLC0415
    from ops.testing.tls_materializer import materializer_lease  # noqa: PLC0415

    lease: Path = args.database_lease
    lease_issued = False
    try:
        with (
            materializer_lease(repository) as materializer,
            public_ca_export(materializer) as public_ca,
            ci_database_lease(
                repository,
                materializer,
                public_ca,
                server_settings=TEST_DATABASE_SETTINGS,
            ) as issued,
        ):
            target = hosted_target(issued)
            write_lease(lease, repository, target)
            lease_issued = True
            database = leased(lease, repository, target)
            if args.job in {"test", "worker-integration"}:
                # The snapshot alias is only needed to acquire the live ledger.
                alias = repository / ".omo"
                if alias.is_symlink() and alias.resolve() == repository:
                    alias.unlink()
            asyncio.run(_run_job(args, database))
    finally:
        if lease_issued:
            lease.unlink()


def main() -> int:
    """Record this interpreter and run the exact job with a scoped grant."""
    repository = Path.cwd()
    capabilities = require_pidfd_at_startup()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "job",
        choices=(
            "test",
            "contracts",
            "worker-integration",
            "migration-upgrade",
            "actionlint",
            "renewal-browser",
        ),
    )
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--database-lease", type=Path)
    parser.add_argument("--base-sha")
    parser.add_argument("--shard", choices=tuple(map(str, SHARDS)))
    parser.add_argument("--suites")
    parser.add_argument("--uv", type=Path)
    args = parser.parse_args()
    if args.job == "actionlint":
        from ops.testing.validate_action_pins import (  # noqa: PLC0415
            main as action_pins,
        )

        write_hosted_record(args.artifact, args.job, capabilities)
        return action_pins()
    if args.job == "renewal-browser":
        browser_pattern = r"[a-z-]+(?:@[a-z]+)?(?:,[a-z-]+(?:@[a-z]+)?)*"
        if not re.fullmatch(browser_pattern, args.suites or ""):
            parser.error("renewal-browser requires --suites")
        with gate_signals():
            return asyncio.run(_browser_shard(args.suites, args.artifact))
    if args.database_lease is None or not args.database_lease.is_absolute():
        parser.error("database job requires an absolute --database-lease path")
    if args.database_lease.exists() or args.database_lease.is_symlink():
        parser.error("database lease must not already exist")
    if args.job == "test" and args.shard is None:
        parser.error("test requires --shard")
    if args.job == "migration-upgrade" and not re.fullmatch(
        r"[0-9a-f]{40}", args.base_sha or ""
    ):
        parser.error("migration-upgrade requires a full --base-sha")
    if args.job in {"test", "migration-upgrade"}:
        # Verified before any record, lease or workload is started.
        args.uv = pinned_uv(args.uv)
    if args.job != "test":
        write_hosted_record(args.artifact, args.job, capabilities)
    with gate_signals():
        _database_job(args, repository)
    return 0


if __name__ == "__main__":
    close_gate_environment(Path.cwd())
    raise SystemExit(main())
