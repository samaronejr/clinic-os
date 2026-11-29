"""Refuse populated rollback before changing the guard or migration ledger."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import psycopg
import pytest
from apps.identity.models import SsoConnection
from apps.interop.migrations._export_finalize_sql import _GUARDED
from django.db import DatabaseError, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings

from identity.enterprise_support import enterprise_setup
from identity.permission_support import owner_context
from identity.test_enterprise_migration import _catalog, _source
from interop.support import org_admin
from interop.test_org_export import _receipt, _request, dispatched

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

__all__ = ("dispatched",)
pytestmark = pytest.mark.django_db(transaction=True)
DIRECT = ("interop", "0006_export_finalize")
DEEPER = ("interop", "0005_export_pending_origins")
PORTABLE = ("interop", "0007_portable_export")
GUARD = "clinic_app.interop_partner_guard()"


def _applied() -> set[tuple[str, str]]:
    return set(MigrationExecutor(connection).loader.applied_migrations)


def _restore_leaf() -> None:
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.usefixtures("dispatched")
@override_settings(CLINIC_ENTERPRISE_SYNTHETIC=True)
@pytest.mark.parametrize(
    ("seed_identity", "target"),
    [(True, DIRECT), (True, DEEPER), (False, DIRECT), (False, DEEPER)],
    ids=["identity-direct", "identity-deeper", "export-direct", "export-deeper"],
)
def test_populated_portable_rollback_refuses_before_any_change(
    rbac_graph: RbacGraph,
    seed_identity: bool,
    target: tuple[str, str],
) -> None:
    if seed_identity:
        identity = enterprise_setup(rbac_graph).connection.pk
    else:
        admin = org_admin(rbac_graph)
        export = _request(rbac_graph, admin).export_id
    applied = _applied()
    installed = _catalog()
    assert PORTABLE in applied
    executor = MigrationExecutor(connection)
    first, backwards = executor.migration_plan([target])[0]
    assert backwards
    assert (first.app_label, first.name) == PORTABLE
    try:
        with pytest.raises(DatabaseError, match="rolls back only by restore") as denied:
            executor.migrate([target])
        assert isinstance(denied.value.__cause__, psycopg.Error)
        assert denied.value.__cause__.sqlstate == "55000"
        assert _applied() == applied
        assert _catalog() == installed
        if seed_identity:
            with owner_context(rbac_graph.organization_a):
                assert SsoConnection.objects.filter(pk=identity).exists()
        else:
            assert _receipt(rbac_graph, admin, export).state == "requested"
    finally:
        _restore_leaf()


def test_unused_portable_rollback_restores_only_the_previous_guard() -> None:
    applied = _applied()
    installed = _catalog()
    assert PORTABLE in applied
    guard_names = {GUARD, "interop_partner_guard()"}
    (guard_key,) = guard_names.intersection(installed.functions)
    try:
        MigrationExecutor(connection).migrate([DIRECT])
        assert _applied() == applied - {PORTABLE}
        assert _source(GUARD) == _GUARDED.split("$f$")[1]
        restored = _catalog()
        assert restored.functions[guard_key] != installed.functions[guard_key]
        assert restored.functions[guard_key][1:] == installed.functions[guard_key][1:]
        functions = restored.functions | {guard_key: installed.functions[guard_key]}
        assert replace(restored, functions=functions) == installed
    finally:
        _restore_leaf()
    assert _applied() == applied
    assert _catalog() == installed
