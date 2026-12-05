"""Bind CI database routing to a live grant rather than ambient selectors."""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Never

from psycopg.conninfo import conninfo_to_dict

from ops.testing.ci_postgres_runtime import database_url
from ops.testing.isolation_common import IsolationError
from ops.testing.isolation_docker_metadata import run_docker_command
from ops.testing.isolation_stack_service import validate_loopback_port
from ops.testing.tls_contract import SOURCE_DATABASE_HOST

if TYPE_CHECKING:
    from ops.testing.ci_postgres_runtime import CiDatabaseLease
    from ops.testing.renewal_runner import ProvisionedDatabase

LEASE_MODE = 0o600
LEASE_SIZE_LIMIT = 4096


def _fail(reason: str) -> Never:
    message = f"CI database lease: {reason}"
    raise IsolationError(message)


@dataclass(frozen=True, slots=True)
class DatabaseTarget:
    """One issuer's immutable Docker and role connection information."""

    container: str
    database: str
    port: int
    label: str
    grant: str
    app_dsn: str = field(repr=False)
    owner_dsn: str = field(repr=False)
    super_dsn: str = field(repr=False)
    app_password: str = field(repr=False)
    owner_password: str = field(repr=False)
    super_password: str = field(repr=False)
    postgres_password: str = field(repr=False)
    volume: str
    # The outbox lock session's clinic_lock route and the posture inspector's
    # credential belong to the same grant as the other roles.
    lock_dsn: str = field(repr=False)
    lock_password: str = field(repr=False)
    posture_password: str = field(repr=False)

    def environment(self) -> dict[str, str]:
        """Database clients get only these constructed routes."""
        return {
            "APP_DATABASE_URL": self.app_dsn,
            "MIGRATION_DATABASE_URL": self.owner_dsn,
            "TEST_SUPERUSER_DATABASE_URL": self.super_dsn,
            "LOCKS_DATABASE_URL": self.lock_dsn,
            "CLINIC_POSTURE_PASSWORD": self.posture_password,
            "TEST_DATABASE_NAME": f"test_{self.database}",
            "DJANGO_SETTINGS_MODULE": "config.settings.test",
        }


def local_target(database: ProvisionedDatabase, grant: str) -> DatabaseTarget:
    """Use the task allocator's creation identity, not a discovery hint."""
    return DatabaseTarget(
        database.container,
        database.database,
        database.port,
        "clinic.renewal.run",
        grant,
        database.app_dsn,
        database.owner_dsn,
        database.super_dsn,
        database.app_password,
        database.owner_password,
        database.super_password,
        database.postgres_password,
        database.volume,
        database.lock_dsn,
        database.lock_password,
        database.posture_password,
    )


def hosted_target(database: CiDatabaseLease) -> DatabaseTarget:
    """Translate the claimed, dependency-linked hosted TLS grant."""
    project = f"clinic_phase1a_ci_{database.claim_id.split('-', 1)[0]}"
    return DatabaseTarget(
        database.container_id,
        database.database,
        database.host_port,
        "clinic.phase1a.claim",
        database.claim_id,
        database_url("clinic_app", database.app_password, database),
        database_url("clinic_owner", database.owner_password, database),
        database_url("clinic_super", database.super_password, database),
        database.app_password,
        database.owner_password,
        database.super_password,
        database.postgres_password,
        f"{project}_pgdata",
        database_url("clinic_lock", database.lock_password, database),
        database.lock_password,
        secrets.token_urlsafe(24),
    )


def _record(repository: Path, target: DatabaseTarget) -> dict[str, str | int]:
    return {
        "schema_version": 1,
        "worktree": str(repository.resolve(strict=True)),
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "issuer_pid": os.getpid(),
        "container": target.container,
        "database": target.database,
        "port": target.port,
        "grant_kind": target.label,
        "grant": target.grant,
        "volume": target.volume,
    }


def write_lease(path: Path, repository: Path, target: DatabaseTarget) -> None:
    """Issue a private, exclusive, credential-free lease for this invocation."""
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, LEASE_MODE
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(json.dumps(_record(repository, target), sort_keys=True).encode())


def leased(path: Path, repository: Path, issued: DatabaseTarget) -> DatabaseTarget:
    """Match the on-disk record to independently held allocator authority."""
    metadata = path.lstat()
    if (
        not path.is_absolute()
        or not stat.S_ISREG(metadata.st_mode)
        or stat.S_IMODE(metadata.st_mode) != LEASE_MODE
        or metadata.st_uid != os.getuid()
        or metadata.st_size > LEASE_SIZE_LIMIT
    ):
        _fail("invalid lease file")
    if json.loads(path.read_bytes()) != _record(repository, issued):
        _fail("lease does not match this invocation's grant")
    verify_live(issued)
    return issued


def verify_live(target: DatabaseTarget) -> None:
    """Require the immutable ID, issuer label and exact reserved host binding."""
    if not re.fullmatch(r"[0-9a-f]{64}", target.container):
        _fail("invalid allocated container identity")
    if not re.fullmatch(r"[a-z_][a-z0-9_]{0,49}", target.database):
        _fail("invalid allocated database name")
    validate_loopback_port(
        {"transport": "tcp", "host": "127.0.0.1", "port": target.port},
        published=False,
    )
    _verify_routes(target)
    observed = json.loads(
        run_docker_command(("container", "inspect", target.container))
    )
    if not isinstance(observed, list) or len(observed) != 1:
        _fail("allocated database is missing or ambiguous")
    container = observed[0]
    labels = container["Config"]["Labels"]
    if (
        container["Id"] != target.container
        or container["State"]["Running"] is not True
        or labels.get(target.label) != target.grant
        or container["NetworkSettings"]["Ports"]
        != {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(target.port)}]}
    ):
        _fail("allocated database identity or port drifted")
    if [
        (mount["Type"], mount.get("Name"), mount["RW"])
        for mount in container["Mounts"]
        if mount["Destination"] == "/var/lib/postgresql/data"
    ] != [("volume", target.volume, True)]:
        _fail("allocated database data volume drifted")
    if target.label == "clinic.phase1a.claim":
        project = f"clinic_phase1a_ci_{target.grant.split('-', 1)[0]}"
        if (
            labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.service") != "database"
            or set(container["NetworkSettings"]["Networks"]) != {f"{project}_network"}
        ):
            _fail("claimed database service or network drifted")


def _verify_routes(target: DatabaseTarget) -> None:
    hosted = target.label == "clinic.phase1a.claim"
    expected = {
        "dbname": target.database,
        "host": SOURCE_DATABASE_HOST if hosted else "127.0.0.1",
        "port": str(target.port),
    }
    for role, password, dsn in (
        ("clinic_app", target.app_password, target.app_dsn),
        ("clinic_owner", target.owner_password, target.owner_dsn),
        ("clinic_super", target.super_password, target.super_dsn),
        ("clinic_lock", target.lock_password, target.lock_dsn),
    ):
        route = conninfo_to_dict(dsn)
        if hosted:
            _verify_ca(route.pop("sslrootcert", ""))
            if route.pop("hostaddr", None) != "127.0.0.1":
                _fail("leased TLS route is not loopback")
            if route.pop("sslmode", None) != "verify-full":
                _fail("leased TLS route does not verify server identity")
        if route != {**expected, "user": role, "password": password}:
            _fail("role DSN does not match the lease")


def _verify_ca(value: object) -> None:
    if not isinstance(value, str):
        _fail("invalid leased TLS trust root")
    certificate = Path(value)
    if (
        not certificate.is_absolute()
        or certificate.is_symlink()
        or not certificate.is_file()
    ):
        _fail("missing leased TLS trust root")


def bootstrap(
    repository: Path, target: DatabaseTarget, *, initialize_main: bool
) -> None:
    """Bootstrap the issuer's ID, then create and bootstrap its test database."""
    verify_live(target)
    sql = (repository / "ops/db/bootstrap.sql").read_bytes()
    test_database = f"test_{target.database}"
    environment = {
        **os.environ,
        "PGPASSWORD": target.postgres_password,
        "CLINIC_OWNER_PASSWORD": target.owner_password,
        "CLINIC_APP_PASSWORD": target.app_password,
        "CLINIC_SUPER_PASSWORD": target.super_password,
        "CLINIC_LOCK_PASSWORD": target.lock_password,
        "CLINIC_POSTURE_PASSWORD": target.posture_password,
    }
    base = (
        "/usr/bin/docker",
        "exec",
        "-i",
        "-e",
        "PGPASSWORD",
        "-e",
        "CLINIC_OWNER_PASSWORD",
        "-e",
        "CLINIC_APP_PASSWORD",
        "-e",
        "CLINIC_SUPER_PASSWORD",
        "-e",
        "CLINIC_LOCK_PASSWORD",
        "-e",
        "CLINIC_POSTURE_PASSWORD",
        target.container,
        "psql",
        "-h",
        "127.0.0.1",
        "-U",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
    )
    commands: list[tuple[tuple[str, ...], bytes | None]] = []
    if initialize_main:
        commands.append((_bootstrap_args(target.database), sql))
    create_test = (
        "-d",
        target.database,
        "-c",
        f"CREATE DATABASE {test_database} OWNER clinic_owner",
    )
    commands.extend(((create_test, None), (_bootstrap_args(test_database), sql)))
    for arguments, stdin in commands:
        argv = (*base, *arguments)
        completed = subprocess.run(  # noqa: S603 - checked allocator identity and fixed argv.
            argv,
            check=False,
            env=environment,
            input=stdin,
            capture_output=True,
            timeout=120,
        )
        if completed.returncode:
            _fail("database bootstrap command failed")


def _bootstrap_args(database: str) -> tuple[str, ...]:
    return (
        "-d",
        database,
        "-v",
        f"database_name={database}",
        "-v",
        "app_schema=clinic_app",
        "-f",
        "-",
    )
