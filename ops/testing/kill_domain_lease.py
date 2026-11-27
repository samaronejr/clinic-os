"""Recognize only the fixed external PostgreSQL lease operations used by renewal."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

_ID: Final = re.compile(r"clinic_renewal_db_([a-z0-9_]{1,70})\Z")
_ENV: Final = frozenset(
    {
        "POSTGRES_PASSWORD",
        "CLINIC_OWNER_PASSWORD",
        "CLINIC_APP_PASSWORD",
        "CLINIC_SUPER_PASSWORD",
    }
)
_TMPFS: Final = [
    "--driver",
    "local",
    "--opt",
    "type=tmpfs",
    "--opt",
    "device=tmpfs",
    "--opt",
    "o=size=2g,mode=0700",
]
_ROOT: Final = Path(__file__).resolve().parents[2]
_PAIR: Final = 2
_VOLUME_FORM: Final = 3
_REMOVE_FORM: Final = 4
_RUN_HEADER: Final = 5
_MIN_PORT: Final = 1024
_MAX_PORT: Final = 65535
_PG_PORT: Final = 5432


def _identity(container: str) -> str:
    m = _ID.fullmatch(container)
    return m[1] if m else ""


def _create_volume(args: list[str]) -> bool:
    if args[: len(_TMPFS)] == _TMPFS:
        args = args[len(_TMPFS) :]
    if len(args) != _VOLUME_FORM or not args[2].endswith("_data"):
        return False
    token = _identity(args[2].removesuffix("_data"))
    return bool(token) and args[:2] == ["--label", "clinic.renewal.run=" + token]


def _pg_run(args: list[str]) -> bool:
    if len(args) < _RUN_HEADER or args[:2] != ["--detach", "--name"]:
        return False
    container = args[2]
    token = _identity(container)
    if not token or args[3:5] != ["--label", "clinic.renewal.run=" + token]:
        return False
    rest = args[5:]
    if rest[:4] == ["--memory", "6g", "--memory-swap", "6g"]:
        rest = rest[4:]
    if len(rest) < _PAIR or rest[0] != "--publish":
        return False
    port = re.fullmatch(r"127\.0\.0\.1:(\d{1,5}):5432/tcp", rest[1])
    if (
        port is None
        or not _MIN_PORT < int(port[1]) <= _MAX_PORT
        or int(port[1]) == _PG_PORT
    ):
        return False
    rest = rest[2:]
    env = {}
    while len(rest) >= _PAIR and rest[0] == "--env":
        name, sep, value = rest[1].partition("=")
        if not sep or name in env or not value:
            return False
        env[name] = value
        rest = rest[2:]
    return (
        set(env) == _ENV | {"POSTGRES_DB", "POSTGRES_USER"}
        and env["POSTGRES_DB"] == "clinic"
        and env["POSTGRES_USER"] == "postgres"
        and rest
        == [
            "--mount",
            f"type=volume,src={container}_data,dst=/var/lib/postgresql/data",
            "--mount",
            f"type=bind,src={_ROOT / 'ops/db/bootstrap.sql'},"
            "dst=/opt/clinic/bootstrap.sql,readonly",
            "--mount",
            f"type=bind,src={_ROOT / 'ops/db/init'},"
            "dst=/docker-entrypoint-initdb.d,readonly",
            "postgres:16",
            "-c",
            "max_locks_per_transaction=512",
        ]
    )


def _pg_exec(args: list[str]) -> bool:
    if args and _identity(args[0]):
        return args[1:] == ["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]
    if args[:1] != ["-i"]:
        return False
    rest = args[1:]
    names = set()
    while len(rest) >= _PAIR and rest[0] == "-e":
        key = rest[1].partition("=")[0]
        if key in names or key not in _ENV | {"PGPASSWORD", "CLINIC_POSTURE_PASSWORD"}:
            return False
        names.add(key)
        rest = rest[2:]
    if not rest or not _identity(rest[0]):
        return False
    prefix = ["psql", "-h", "127.0.0.1", "-U", "postgres", "-d"]
    return rest[1:] == [
        *prefix,
        "clinic",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        "CREATE DATABASE test_clinic OWNER clinic_owner",
    ] or rest[1:] == [
        *prefix,
        "test_clinic",
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        "database_name=test_clinic",
        "-v",
        "app_schema=clinic_app",
        "-f",
        "-",
    ]


def permitted(argv: list[str]) -> bool:
    """Grant a daemon connection only to this finite, non-shell CLI grammar."""
    if argv[:1] != ["/usr/bin/docker"]:
        return False
    args = argv[1:]
    if args[:2] == ["volume", "create"]:
        return _create_volume(args[2:])
    if args[:2] == ["volume", "rm"] and len(args) == _VOLUME_FORM:
        return args[2].endswith("_data") and bool(
            _identity(args[2].removesuffix("_data"))
        )
    if args[:3] == ["container", "rm", "-f"] and len(args) == _REMOVE_FORM:
        return bool(_identity(args[3]))
    if args[:1] == ["run"]:
        return _pg_run(args[1:])
    return args[:1] == ["exec"] and _pg_exec(args[1:])
