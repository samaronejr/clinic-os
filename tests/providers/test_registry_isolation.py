"""Populated provider registry probes on an actual clinic_app connection."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

import psycopg
import pytest
from apps.identity.models import User, UserClinicRole
from apps.providers import lifecycle, services
from apps.providers.migrations._capability_scope_sql import (
    _REVERSE_GUARD,
    REVERSE_SQL,
)
from apps.providers.models import (
    ActivationRecord,
    CapabilityApproval,
    CapabilityVersion,
    HealthEvent,
)
from apps.providers.rls import CUSTOM_RLS_TABLES
from django.db import DatabaseError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from identity.permission_support import owner_context, permission_context
from infra.populated_probe import (
    Runtime,
    Witness,
    Writes,
    assert_read,
    assert_writes,
    foreign_staff,
    runtime_connection,
)
from patient_service_support import runtime_role
from provider_gate_support import APPROVER

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def _registry_rows(*, clinic_id: UUID | None) -> dict[str, Witness]:
    key = "synthetic_registry_isolation"
    decision = lifecycle.ApprovalInput("Synthetic reviewer", "Synthetic owner", "")
    version = lifecycle.propose_version(
        key,
        clinic_id=clinic_id,
        version_input=lifecycle.VersionInput(provider="synthetic-probe"),
    )
    lifecycle.approve_version(key, clinic_id=clinic_id, decision=decision)
    activation = lifecycle.activate_version(key, clinic_id=clinic_id, decision=decision)
    lifecycle.degrade_version(
        key, clinic_id=clinic_id, decision=decision, reason="Synthetic health note"
    )
    approval_id = activation.approval_id
    assert approval_id is not None
    approval = CapabilityApproval.objects.get(pk=approval_id)
    history = ActivationRecord.objects.get(version=version)
    health = HealthEvent.objects.get(version=version)
    return {
        "providers_providercapability": Witness("id", version.capability_id),
        "providers_capabilityversion": Witness("id", version.pk),
        "providers_capabilityapproval": Witness("id", approval.pk),
        "providers_activationrecord": Witness("id", history.pk),
        "providers_healthevent": Witness("id", health.pk),
    }


def _assert_visibility(
    db: psycopg.Connection[tuple[object, ...]],
    override: dict[str, Witness],
    platform: dict[str, Witness],
    scoped_count: str,
) -> None:
    for relation, witness in override.items():
        assert_read(db, relation, witness, scoped_count)
        assert_read(db, relation, platform[relation], "1")


def test_populated_registry_is_private_to_the_authorized_clinic(
    app_database_url: str, rbac_graph: RbacGraph
) -> None:
    graph = rbac_graph
    override = _registry_rows(clinic_id=graph.clinic_a)
    platform = _registry_rows(clinic_id=None)
    assert set(override) == set(platform) == CUSTOM_RLS_TABLES

    with runtime_connection(
        app_database_url, Runtime(graph.physician, graph.organization_a)
    ) as db:
        _assert_visibility(db, override, platform, "1")
        for rows in (override, platform):
            for relation, witness in rows.items():
                assert_writes(db, relation, witness, Writes("id"))

    outsider = foreign_staff()
    with runtime_connection(app_database_url, outsider) as db:
        _assert_visibility(db, override, platform, "0")
        # A real staff actor in another org cannot get in by asserting the
        # owning org or supplying the desired clinic in a session setting.
        db.execute(
            "SELECT set_config('app.current_tenant',%s,true), "
            "set_config('app.current_clinic_id',%s,true)",
            [str(graph.organization_a), str(graph.clinic_a)],
        )
        _assert_visibility(db, override, platform, "0")

    with runtime_connection(
        app_database_url, Runtime(graph.clinic_admin, graph.organization_a)
    ) as db:
        # Clinic B is a sibling in the very same organization.
        _assert_visibility(db, override, platform, "0")

    with psycopg.connect(app_database_url) as db:
        assert db.execute("SELECT current_user, session_user").fetchone() == (
            "clinic_app",
            "clinic_app",
        )
        _assert_visibility(db, override, platform, "0")
        db.execute(
            "SELECT set_config('app.current_tenant',%s,true), "
            "set_config('app.current_clinic_id',%s,true)",
            [str(graph.organization_a), str(graph.clinic_a)],
        )
        _assert_visibility(db, override, platform, "0")
        db.execute("SELECT set_config('app.current_user_id','not-a-uuid',true)")
        _assert_visibility(db, override, platform, "0")


@pytest.mark.parametrize("authority_loss", ["revoked", "inactive"])
def test_registry_refuses_stale_exact_clinic_authority(
    app_database_url: str, rbac_graph: RbacGraph, authority_loss: str
) -> None:
    graph = rbac_graph
    override = _registry_rows(clinic_id=graph.clinic_a)
    platform = _registry_rows(clinic_id=None)
    with runtime_connection(
        app_database_url, Runtime(graph.physician, graph.organization_a)
    ) as db:
        _assert_visibility(db, override, platform, "1")
        with owner_context(graph.organization_a):
            if authority_loss == "revoked":
                assert (
                    UserClinicRole.objects.filter(
                        user_id=graph.physician, clinic_id=graph.clinic_a
                    ).update(revoked_at=timezone.now())
                    == 1
                )
            else:
                assert (
                    User.objects.filter(pk=graph.physician).update(is_active=False) == 1
                )
        _assert_visibility(db, override, platform, "0")


def test_live_scope_never_uses_shared_default_to_bypass_authority(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = rbac_graph
    key = "tls_transport"
    override = lifecycle.propose_version(
        key,
        clinic_id=graph.clinic_a,
        version_input=lifecycle.VersionInput(provider="synthetic-override"),
    )
    lifecycle.approve_version(key, clinic_id=graph.clinic_a, decision=APPROVER)
    lifecycle.activate_version(key, clinic_id=graph.clinic_a, decision=APPROVER)
    lifecycle.propose_version(
        key, version_input=lifecycle.VersionInput(provider="synthetic-default")
    )
    lifecycle.approve_version(key, decision=APPROVER)
    default = lifecycle.activate_version(key, decision=APPROVER)
    calls: list[object] = []
    monkeypatch.setattr(services, "require_live_runtime", calls.append)
    live = {"CLINIC_DATA_MODE": "live"}

    with permission_context(graph, graph.clinic_admin):
        assert services.current_version(key) == default
        assert services.is_live(key, clinic_id=None, environment=live)
        assert services.current_version(key, clinic_id=graph.clinic_b) == default
        assert services.is_live(key, clinic_id=graph.clinic_b, environment=live)
        assert services.current_version(key, clinic_id=graph.clinic_a) is None
        assert not services.is_live(key, clinic_id=graph.clinic_a, environment=live)
    with runtime_role():
        assert services.current_version(key) == default
        assert services.current_version(key, clinic_id=graph.clinic_a) is None
        assert not services.is_live(key, clinic_id=graph.clinic_a, environment=live)
    with permission_context(graph, graph.physician):
        assert services.current_version(key, clinic_id=graph.clinic_a) == override
        assert services.is_live(key, clinic_id=graph.clinic_a, environment=live)
        assert not services.is_live(
            key, clinic_id=graph.clinic_a, environment={"CLINIC_DATA_MODE": "synthetic"}
        )
    assert len(calls) == 3

    for transition, state in (
        (lifecycle.degrade_version, CapabilityVersion.State.DEGRADED),
        (lifecycle.revoke_version, CapabilityVersion.State.REVOKED),
    ):
        assert (
            transition(
                key,
                clinic_id=graph.clinic_a,
                decision=APPROVER,
                reason="Synthetic test",
            ).state
            == state
        )
        with permission_context(graph, graph.physician):
            current = services.current_version(key, clinic_id=graph.clinic_a)
            assert current is not None
            assert (current.pk, current.state) == (override.pk, state)
            assert not services.is_live(key, clinic_id=graph.clinic_a, environment=live)
    assert len(calls) == 3


def test_populated_provider_rollback_preserves_fence(
    app_database_url: str,
    rbac_graph: RbacGraph,
    record_property: Callable[[str, str], None],
) -> None:
    override = _registry_rows(clinic_id=rbac_graph.clinic_a)
    installed = _provider_snapshot()
    with pytest.raises(DatabaseError, match="rolls back only by restore"):
        MigrationExecutor(connection).migrate([("providers", "0001_initial")])
    after = _provider_snapshot()
    assert after == installed
    for phase, snapshot in (("before", installed), ("after", after)):
        for name, rows in sorted(snapshot.items()):
            payload = repr(rows).encode()
            record_property(
                f"{phase}_{name}", f"{len(rows)}:{hashlib.sha256(payload).hexdigest()}"
            )
    with runtime_connection(app_database_url, foreign_staff()) as db:
        for relation, witness in override.items():
            assert_read(db, relation, witness, "0")


def test_downgrade_census_detects_the_old_reverse_order(rbac_graph: RbacGraph) -> None:
    _registry_rows(clinic_id=rbac_graph.clinic_a)
    before = _provider_snapshot()
    mutated = REVERSE_SQL.removeprefix(_REVERSE_GUARD)
    assert mutated != REVERSE_SQL
    # Recreate only the first, unguarded reverse step inside an always
    # rolled-back transaction. A later refusal cannot undo this step in
    # the real executor, because each reversed migration commits separately.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(mutated)
        after = _provider_snapshot()
        assert before["policies"]
        assert not after["policies"]
        assert len(before["routines"]) - len(after["routines"]) == 3
        assert before != after
        transaction.set_rollback(True)
    assert _provider_snapshot() == before


def _provider_snapshot(
    *, with_migration_receipts: bool = True
) -> dict[str, list[tuple[object, ...]]]:
    with connection.cursor() as cursor:
        relations = sorted(CUSTOM_RLS_TABLES)
        cursor.execute(
            """
            SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, c.relacl::text,
                   c.relowner::regrole::text
            FROM pg_class c WHERE c.relnamespace='clinic_app'::regnamespace
              AND c.relname=ANY(%s) ORDER BY 1
            """,
            [relations],
        )
        snapshot = {"relations": cursor.fetchall()}
        cursor.execute(
            """
            SELECT tablename, policyname, permissive, roles, cmd, qual, with_check
            FROM pg_policies WHERE schemaname='clinic_app' AND tablename=ANY(%s)
            ORDER BY 1,2
            """,
            [relations],
        )
        snapshot["policies"] = cursor.fetchall()
        cursor.execute("""
            SELECT p.oid::regprocedure::text, p.proowner::regrole::text,
                   p.proacl::text, pg_get_functiondef(p.oid)
            FROM pg_proc p WHERE p.pronamespace='clinic_app'::regnamespace
              AND left(p.proname,10)='providers_' ORDER BY 1
        """)
        snapshot["routines"] = cursor.fetchall()
        cursor.execute(
            """
            SELECT c.relname,t.tgname,t.tgenabled,pg_get_triggerdef(t.oid)
            FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            WHERE c.relnamespace='clinic_app'::regnamespace AND c.relname=ANY(%s)
              AND NOT t.tgisinternal ORDER BY 1,2
            """,
            [relations],
        )
        snapshot["triggers"] = cursor.fetchall()
        cursor.execute(
            "SELECT app, name, CASE WHEN %s THEN id END, "
            "CASE WHEN %s THEN applied END FROM django_migrations ORDER BY app,name",
            [with_migration_receipts, with_migration_receipts],
        )
        snapshot["ledger"] = cursor.fetchall()
        for relation in relations:
            cursor.execute(
                psycopg.sql.SQL(
                    "SELECT to_jsonb(r)::text FROM clinic_app.{} AS r ORDER BY id"
                ).format(psycopg.sql.Identifier(relation))
            )
            snapshot[relation] = cursor.fetchall()
    return snapshot


def test_unused_provider_rollback_reapplies_identically() -> None:
    installed = _provider_snapshot(with_migration_receipts=False)
    leaf = ("providers", "0002_capability_scope")
    try:
        MigrationExecutor(connection).migrate([("providers", "0001_initial")])
        reversed_scope = _provider_snapshot(with_migration_receipts=False)
        assert all(not row[1] and not row[2] for row in reversed_scope["relations"])
        assert not reversed_scope["policies"]
        assert len(installed["routines"]) - len(reversed_scope["routines"]) == 3
        assert (leaf[0], leaf[1], None, None) not in reversed_scope["ledger"]
        assert all(
            reversed_scope[table] == installed[table] for table in CUSTOM_RLS_TABLES
        )
    finally:
        MigrationExecutor(connection).migrate([leaf])
    assert _provider_snapshot(with_migration_receipts=False) == installed


def test_provider_policy_catalog_is_exact() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT tablename, policyname, permissive, roles, cmd
            FROM pg_catalog.pg_policies
            WHERE schemaname = 'clinic_app' AND tablename = ANY(%s)
            """,
            [sorted(CUSTOM_RLS_TABLES)],
        )
        policies = {
            (table, name, permissive, tuple(roles), command)
            for table, name, permissive, roles, command in cursor.fetchall()
        }
    assert policies == {
        (table, policy, "PERMISSIVE", (role,), command)
        for table in CUSTOM_RLS_TABLES
        for policy, role, command in (
            ("owner_setup", "clinic_owner", "ALL"),
            ("provider_read", "clinic_app", "SELECT"),
        )
    }
