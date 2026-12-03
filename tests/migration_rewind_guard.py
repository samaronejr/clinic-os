"""Refuse a test's backward migration plan that crosses an irreversible node.

Django unapplies a backward plan one migration at a time and commits each one
before it reaches an irreversible node, so the refusal arrives after part of
the rewind is already committed (r5: one such rewind left a worker database
without identity 0051-0060, and 236 later tests on it failed). This check
reads the whole plan first and refuses it before anything is unapplied.
"""

from __future__ import annotations

from inspect import getattr_static
from typing import TYPE_CHECKING

from apps.tenancy.migrations._protected_migration import irreversible
from apps.tenancy.migrations._resumable_schema import GuardedMigration
from django.db import migrations
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor

if TYPE_CHECKING:
    import pytest
    from django.db.migrations.migration import Migration
    from django.db.migrations.operations.base import Operation
    from django.db.migrations.state import ProjectState

_UNAPPLY_PLAN = getattr_static(MigrationExecutor, "_migrate_all_backwards")


def _reversible(operation: Operation) -> bool:
    if not operation.reversible:
        return False
    if isinstance(operation, migrations.RunPython):
        return operation.reverse_code is not irreversible
    if isinstance(operation, migrations.SeparateDatabaseAndState):
        return all(_reversible(child) for child in operation.database_operations)
    return True


def is_irreversible(migration: Migration) -> bool:
    """Name every way a migration of this repository refuses to unapply."""
    return isinstance(migration, GuardedMigration) or not all(
        _reversible(operation) for operation in migration.operations
    )


def _refuse_irreversible_plan(
    executor: MigrationExecutor,
    plan: list[tuple[Migration, bool]],
    full_plan: list[tuple[Migration, bool]],
    fake: bool,
) -> ProjectState:
    crossed = [str(migration) for migration, _ in plan if is_irreversible(migration)]
    if crossed:
        message = (
            f"backward plan crosses irreversible migrations {crossed}; "
            "refused before any migration was unapplied"
        )
        raise IrreversibleError(message)
    state: ProjectState = _UNAPPLY_PLAN(executor, plan, full_plan, fake)
    return state


def refuse_irreversible_rewinds(patch: pytest.MonkeyPatch) -> None:
    """Check every backward plan Django's executor runs in this process."""
    patch.setattr(
        MigrationExecutor, "_migrate_all_backwards", _refuse_irreversible_plan
    )
