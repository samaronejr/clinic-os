"""Inbox migration contracts that do not require a database."""

from __future__ import annotations

from inspect import getfile
from runpy import run_path

import pytest
from apps.comms.migrations import _atomic_attempt_admission_sql, _settled_attempt_sql
from apps.tenancy.migrations._resumable_schema import GuardedMigration
from django.db import migrations
from django.db.migrations.loader import MigrationLoader

KEY = ("comms", "0008_omnichannel_inbox")


def test_tables_and_contract_commit_together_and_cannot_be_reversed() -> None:
    migration = MigrationLoader(None).disk_migrations[KEY]
    # Tables and authority publish in one journaled step before Django records
    # the migration. The step also grants access to an earlier table.
    assert isinstance(migration, GuardedMigration)
    assert migration.atomic is False
    (operation,) = migration.operations
    assert isinstance(operation, migrations.SeparateDatabaseAndState)
    assert operation.atomic is True
    assert operation.reversible is False
    kinds = [type(step) for step in operation.database_operations]
    assert kinds[-1] is migrations.RunSQL
    assert migrations.RunSQL not in kinds[:-1]
    assert not any(
        isinstance(step, migrations.RunSQL) for step in operation.state_operations
    )


@pytest.mark.parametrize("duplicate", [False, True], ids=["missing", "duplicate"])
@pytest.mark.parametrize(
    "anchor",
    [
        pytest.param(_atomic_attempt_admission_sql._GUARD_START, id="guard-start"),
        pytest.param(_atomic_attempt_admission_sql._GUARD_END, id="guard-end"),
        pytest.param(_atomic_attempt_admission_sql._ADMISSION_START, id="admission"),
        pytest.param("AS $f$\nBEGIN", id="body"),
    ],
)
def test_atomic_attempt_admission_refuses_ambiguous_or_missing_anchors(
    monkeypatch: pytest.MonkeyPatch, anchor: str, *, duplicate: bool
) -> None:
    prior = _settled_attempt_sql.SQL
    second = anchor.lstrip("\n") if anchor.endswith("\n") else anchor
    changed = prior.replace(anchor, anchor + second if duplicate else "", 1)
    assert changed != prior
    monkeypatch.setattr(_settled_attempt_sql, "SQL", changed)

    # Execute the real module builder without changing its cached SQL exports.
    with pytest.raises(
        RuntimeError, match="released attempt guard anchor moved"
    ) as error:
        run_path(getfile(_atomic_attempt_admission_sql))
    assert repr(anchor) in str(error.value)
