"""Pin the pg_dump dialect without relaxing the logical schema comparison."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from apps.tenancy.migration_preflight import _dump_schema, _normalize
from apps.tenancy.migrations._resumable_schema import MigrationRecoveryError
from django.db.backends.base.base import BaseDatabaseWrapper

if TYPE_CHECKING:
    from pathlib import Path

HEADER = (
    b"--\n-- Name: patient selected; Type: POLICY; Schema: clinic_app;"
    b" Owner: clinic_owner\n--\n\n"
)
POLICY = b'CREATE POLICY "selected" ON "clinic_app"."patient" AS RESTRICTIVE TO '
TRAILER = b"\n\n--\n-- PostgreSQL database dump complete\n--\n"


def test_policy_role_order_is_ignored_but_actual_drift_is_detected() -> None:
    def dump(roles: bytes, expression: bytes) -> bytes:
        return _normalize(
            HEADER + POLICY + roles + b" USING (" + expression + b");" + TRAILER
        )

    roles = b'"clinic_owner", "clinic_app", "role ""with"", a comma"'
    reordered = b'"role ""with"", a comma", "clinic_app", "clinic_owner"'
    assert dump(roles, b"true") == dump(reordered, b"true")
    assert dump(roles, b"true") != dump(b'"clinic_app"', b"true")
    assert dump(roles, b"true") != dump(reordered, b"false")


@pytest.mark.parametrize(
    ("version", "approved"),
    [
        ("pg_dump (PostgreSQL) 16.14 (Debian 16.14-1.pgdg13+1)", True),
        ("pg_dump (PostgreSQL) 18.7 (Ubuntu 18.7-1.pgdg26.04+5)", False),
        ("not a version", False),
    ],
)
def test_only_the_approved_dump_client_may_read_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str, *, approved: bool
) -> None:
    client = tmp_path / "pg_dump"
    client.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then\n'
        f"    printf '%s\\n' '{version}'\n"
        "    exit 0\n"
        "fi\n"
        f"touch '{tmp_path / 'snapshot-read'}'\n"
        "printf 'dump from approved client'\n"
    )
    client.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    db = MagicMock(spec=BaseDatabaseWrapper)
    db.connection = MagicMock()
    db.connection.info.host = ""
    db.connection.info.port = 5432
    db.connection.info.user = ""
    db.connection.info.dbname = ""
    db.connection.info.password = ""
    db.connection.info.get_parameters.return_value = {}

    if approved:
        assert _dump_schema(db) == b"dump from approved client"
    else:
        with pytest.raises(MigrationRecoveryError, match="requires a PostgreSQL 16"):
            _dump_schema(db)
    assert (tmp_path / "snapshot-read").exists() is approved
