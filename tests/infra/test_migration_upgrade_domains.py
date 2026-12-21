"""The staged SC-17 seed cannot silently skip a domain the candidate adds."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from uuid import UUID

import psycopg
import pytest
from apps.interop.migrations import _import_sql
from django.apps import apps
from django.db import connection, migrations
from django.db.migrations.loader import MigrationLoader
from django.test import override_settings
from ops.testing import migration_upgrade_domains as domains
from ops.testing import migration_upgrade_stages as stages
from ops.testing import migration_upgrade_witness as witness
from ops.testing.migration_upgrade_inbox_seed import write_account_key
from psycopg import sql

from infra.upgrade_base_support import upgrade_base_nodes
from scheduling.appointment_service_support import seed_appointment_setup

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from django.db.migrations.operations.base import Operation

    from rbac_fixtures import RbacGraph

Node = tuple[str, str]


def _loader() -> MigrationLoader:
    return MigrationLoader(None, ignore_no_migrations=True)


def _base_without(loader: MigrationLoader, app: str) -> set[Node]:
    """Every migration except ``app``'s and everything that depends on them."""
    removed = {node for node in loader.graph.nodes if node[0] == app}
    for node in list(removed):
        removed |= set(loader.graph.backwards_plan(node))
    return set(loader.graph.nodes) - removed


def _record(path: Path, base: set[Node], rows: list[dict[str, object]]) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": stages.SCHEMA_VERSION,
                "base_nodes": sorted(base),
                "organization_id": "10000000-0000-4000-8000-000000000020",
                "owner_id": "30000000-0000-4000-8000-000000000020",
                "physician_id": "40000000-0000-4000-8000-000000000020",
                "rows": rows,
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.mark.django_db(transaction=True)
def test_witness_opens_a_second_visit_under_lifecycle_v2(rbac_graph: RbacGraph) -> None:
    setup = seed_appointment_setup(rbac_graph)
    probe = {
        "organization_id": str(setup.organization_id),
        "owner_id": str(setup.actor_id),
        "physician_id": str(setup.practitioner_id),
    }
    with (
        patch("apps.teleconsult.services.create_session") as session,
        patch.object(
            witness,
            "_signed_prescription",
            return_value={"document": "", "signature": ""},
        ),
    ):
        visit = witness._open_visit(probe, setup.clinic_id, setup.enrollment_id)
    session.assert_called_once_with(
        clinic_id=setup.clinic_id, encounter_id=UUID(visit["open_encounter_id"])
    )


def test_blank_database_is_refused() -> None:
    with pytest.raises(RuntimeError, match="blank database"):
        stages.new_models(_loader(), [])


def test_fully_migrated_base_adds_no_model() -> None:
    loader = _loader()
    assert stages.new_models(loader, loader.graph.nodes) == {}


def test_every_model_new_since_the_upgrade_base_has_a_seed() -> None:
    """The stager refuses a new model without an entry; find that before the gate.

    The registry has no skip list: a model whose rows only product code writes
    is covered explicitly by ``Seed(adopt=...)`` naming that writer.
    """
    loader = _loader()
    new = stages.new_models(loader, upgrade_base_nodes(loader))
    assert new
    missing = sorted(
        label
        for label in new
        if label.split(".")[1] not in domains.DOMAIN_SEEDS.get(new[label], {})
    )
    assert missing == [], f"new models without a DOMAIN_SEEDS entry: {missing}"


def _creators(loader: MigrationLoader, app: str, model: str) -> list[Node]:
    """Migrations whose state operations create ``app.model``."""

    def creates(operations: Sequence[Operation]) -> bool:
        # Only these operations carry state operations of their own.
        nested = (migrations.SeparateDatabaseAndState, migrations.RunSQL)
        return any(
            (
                isinstance(operation, migrations.CreateModel)
                and operation.name_lower == model
            )
            or (isinstance(operation, nested) and creates(operation.state_operations))
            for operation in operations
        )

    return sorted(
        key
        for key in loader.graph.nodes
        if key[0] == app and creates(loader.graph.nodes[key].operations)
    )


IMPORT_SCHEMA: Node = ("interop", "0001_import_framework")


def _resolver_relations() -> set[str]:
    """Every relation interop_hide_reversible's activity predicate reads."""
    predicate = _import_sql.activity_predicate("candidate")
    return set(re.findall(r"\bclinic_app\.(\w+)", predicate))


def _unordered_creators() -> list[str]:
    """Creators of the resolver's relations that interop.0001 does not follow."""
    loader = _loader()
    before = set(loader.graph.forwards_plan(IMPORT_SCHEMA))
    tables = {model._meta.db_table: model for model in apps.get_models()}
    unordered = set()
    for table in sorted(_resolver_relations()):
        app, model = tables[table]._meta.label_lower.split(".")
        creators = _creators(loader, app, model)
        assert len(creators) == 1, f"{table}: one creating migration, not {creators}"
        (creator,) = creators
        if creator not in before:
            unordered.add(".".join(creator))
    return sorted(unordered)


def test_rollback_resolver_relations_precede_the_import_schema() -> None:
    """The stager calls interop_hide_reversible in interop.0001's own state.

    That plpgsql resolver reads every activity relation (patient, enrollment and
    intake) when it runs, so each one's creating migration must be ordered
    before interop.0001 by dependency, never by the plan's traversal order.
    """
    relations = _resolver_relations()
    activity = (*_import_sql.PATIENT_ACTIVITY, *_import_sql.ENROLLMENT_ACTIVITY)
    assert {table for table, _column in activity} <= relations
    assert {
        "intake_patientclinicenrollment",
        "intake_patientdemographics",
        "intake_patientidentifier",
    } <= relations
    unordered = _unordered_creators()
    assert not unordered, f"interop.0001 does not follow their creators: {unordered}"


def test_ordering_names_a_creator_whose_dependency_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = type(_loader().graph.nodes[IMPORT_SCHEMA])
    kept = [dep for dep in migration.dependencies if dep != ("crm", "0001_initial")]
    monkeypatch.setattr(migration, "dependencies", kept)
    assert _unordered_creators() == ["crm.0001_initial"]


def test_ordering_covers_patient_activity_relations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A later lane's patient-activity table whose creator follows interop.0001.
    later = (
        *_import_sql.PATIENT_ACTIVITY,
        ("interop_organizationexport", "patient_id"),
    )
    monkeypatch.setattr(_import_sql, "PATIENT_ACTIVITY", later)
    assert _unordered_creators() == ["interop.0002_external_api_export"]


def test_account_keys_are_created_exclusively_and_owner_only(tmp_path: Path) -> None:
    account = UUID("50000000-0000-4000-8000-000000000020")
    store = tmp_path / "secrets"
    store.mkdir(mode=0o700)
    write_account_key(store, account, "ab" * 32)
    (path,) = store.iterdir()
    assert (path.stat().st_mode & 0o777, path.read_text()) == (0o600, "ab" * 32)
    # Neither a second writer nor a planted link is adopted.
    with pytest.raises(FileExistsError):
        write_account_key(store, account, "cd" * 32)
    path.unlink()
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(FileExistsError):
        write_account_key(store, account, "cd" * 32)
    assert not (tmp_path / "elsewhere").exists()


def test_the_whatsapp_account_seed_stores_its_key_through_the_shared_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        domains, "write_account_key", lambda *args: written.append(args)
    )

    def unused(*_args: object) -> object:
        message = "storing the account key reads no seeded row"
        raise AssertionError(message)

    context = domains.SeedContext(
        organization=UUID(int=1),
        clinic=UUID(int=2),
        owner=UUID(int=3),
        physician=UUID(int=4),
        patient=UUID(int=5),
        enrollment=UUID(int=6),
        companion_patient=UUID(int=7),
        companion_enrollment=UUID(int=8),
        open_encounter=UUID(int=9),
        live_session=UUID(int=10),
        patient_session=UUID(int=11),
        signed_document=UUID(int=12),
        signed_operation=UUID(int=13),
        now=datetime(2026, 12, 2, tzinfo=UTC),
        seeded={},
        legacy=unused,
        fetch=unused,
        call=unused,
    )
    with override_settings(CLINIC_SECRET_DIR=tmp_path):
        for call in domains.DOMAIN_SEEDS["comms"]["ProviderAccount"].calls:
            call(context)

    assert written == [
        (tmp_path, context.key("whatsapp-account"), domains.INBOUND_PROOF)
    ]


def test_every_registry_entry_names_a_concrete_leaf_model() -> None:
    for app, entries in domains.DOMAIN_SEEDS.items():
        for name, seed in entries.items():
            model = apps.get_model(app, name)
            assert model._meta.managed
            assert not model._meta.proxy
            for label, _support in seed.support:
                apps.get_model(label)


def test_graph_derived_domain_without_rows_fails(tmp_path: Path) -> None:
    loader = _loader()
    base = _base_without(loader, "crm")
    required = stages.new_models(loader, base)
    assert {label for label, app in required.items() if app == "crm"} == {
        f"crm.{name}" for name in domains.CRM
    }
    record = json.loads(_record(tmp_path / "seed.json", base, []).read_bytes())
    assert stages.coverage_failures(record) == [
        f"domain {app}: new model {label} has no seeded row"
        for label, app in sorted(required.items())
    ]


def test_one_seeded_model_does_not_cover_its_domain(tmp_path: Path) -> None:
    loader = _loader()
    base = _base_without(loader, "crm")
    row: dict[str, object] = {"model": "crm.Lead", "pk": "x"}
    record = json.loads(_record(tmp_path / "seed.json", base, [row]).read_bytes())
    failures = [line for line in stages.coverage_failures(record) if "crm." in line]
    assert "domain crm: new model crm.Campaign has no seeded row" in failures
    assert not any("crm.Lead has no seeded row" in line for line in failures)


def test_unknown_record_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "seed.json"
    path.write_text("{}", encoding="utf-8")
    assert stages.verify_stages(path) == [
        "domain seed record is missing or has an unknown schema"
    ]


# A table every migrated database guards with user triggers; the tests below
# disable one inside the test transaction only (pytest-django rolls it back).
POSTURE_TABLE = "scheduling_appointment"


def _first_user_trigger() -> str:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tgname FROM pg_trigger WHERE tgrelid=%s::regclass "
            "AND NOT tgisinternal ORDER BY tgname LIMIT 1",
            ["clinic_app." + POSTURE_TABLE],
        )
        row = cursor.fetchone()
    assert row is not None
    return str(row[0])


@pytest.mark.django_db
def test_live_trigger_posture_passes_on_a_migrated_database() -> None:
    with connection.cursor() as cursor:
        assert stages.disabled_triggers(cursor) == set()
        stages._require_live_triggers(cursor)


@pytest.mark.django_db
def test_any_disabled_user_trigger_fails_the_stage() -> None:
    name = _first_user_trigger()
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("ALTER TABLE clinic_app.{} DISABLE TRIGGER {}").format(
                sql.Identifier(POSTURE_TABLE), sql.Identifier(name)
            )
        )
        assert stages.disabled_triggers(cursor) == {(POSTURE_TABLE, name)}
        with pytest.raises(RuntimeError, match=name):
            stages._require_live_triggers(cursor)


@pytest.mark.django_db
def test_replica_replication_role_fails_the_stage() -> None:
    # Only a superuser may switch the replication role (which silences every
    # ordinary trigger): run the posture check on such a session of the test
    # database, inside a transaction that is rolled back.
    target = connection.settings_dict["NAME"]
    with (
        psycopg.connect(witness.super_dsn(), dbname=target) as raw,
        raw.cursor() as cursor,
    ):
        cursor.execute("SET LOCAL session_replication_role = replica")
        with pytest.raises(RuntimeError, match="session_replication_role"):
            stages._require_live_triggers(cursor)  # type: ignore[arg-type]
        raw.rollback()


@pytest.mark.django_db
def test_insert_guard_discovery_reads_the_live_catalog() -> None:
    with connection.cursor() as cursor:
        guards = stages._insert_guards(cursor, POSTURE_TABLE)
    # The appointment lifecycle guard fires BEFORE INSERT FOR EACH ROW; its
    # AFTER receipt trigger does not guard an insert.
    assert "scheduling_appointment_guard" in guards
    assert "scheduling_appointment_lifecycle_receipt" not in guards


@pytest.mark.django_db
@pytest.mark.parametrize("name", sorted(domains.LEAF_INVARIANTS))
def test_leaf_invariant_runs_against_the_migrated_schema(name: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            domains.LEAF_INVARIANTS[name],
            {"organization": "10000000-0000-4000-8000-000000000099"},
        )
        assert cursor.fetchone() == (0,)


def _row(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "model": "crm.Lead",
        "pk": "x",
        "adopted": False,
        "history": [{}],
        "writes": [{"op": "insert", "role": "clinic_owner", "guards": ["crm_binding"]}],
    }
    return row | overrides


def test_well_formed_write_log_passes() -> None:
    transition = {"op": "update", "role": "clinic_owner", "columns": ["state"]}
    row = _row(
        history=[{}, {}, {}],
        writes=[*cast("list[object]", _row()["writes"]), transition, {"op": "product"}],
    )
    assert (
        stages.provenance_failures(
            [row, _row(adopted=True, writes=[{"op": "product"}])]
        )
        == []
    )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"history": [{}, {}]}, "2 states but 1 logged writes"),
        (
            {"writes": [{"op": "product"}]},
            "product-written first state without adoption",
        ),
        (
            {"writes": [{"op": "insert", "role": "postgres", "guards": ["g"]}]},
            "is not a product write",
        ),
        (
            {
                "history": [{}, {}],
                "writes": [
                    {"op": "insert", "role": "clinic_app", "guards": ["g"]},
                    {"op": "insert", "role": "clinic_app", "guards": ["g"]},
                ],
            },
            "inserted twice",
        ),
    ],
)
def test_unreachable_history_fails_the_leaf(
    overrides: dict[str, object], reason: str
) -> None:
    failures = stages.provenance_failures([_row(**overrides)])
    assert len(failures) == 1
    assert reason in failures[0]


def test_totp_device_seed_is_recorded_only_as_digest() -> None:
    # The seed a device holds until identity.0050 moves it: every recorded
    # state (row, history, re-recorded write) passes through _recorded.
    seed = bytes(range(20)).hex()
    recorded = stages._recorded("otp_totp.TOTPDevice", "key", seed)
    assert isinstance(recorded, str)
    assert recorded.startswith("sha256:")
    assert seed not in recorded
    assert stages._recorded("otp_totp.TOTPDevice", "key", "") == ""


@pytest.mark.parametrize("column", ["key", "session_key", "otp_seed", "pin", "nonce"])
def test_unclassified_key_named_column_fails_closed(column: str) -> None:
    with pytest.raises(LookupError, match="not classified"):
        stages._recorded("crm.Lead", column, "f" * 40)


def test_identifiers_and_counts_named_like_keys_are_not_material() -> None:
    command = UUID("00000000-0000-4000-8000-000000000001")
    assert stages._recorded("workflows.Task", "last_command_key", command) == str(
        command
    )
    assert stages._recorded("ai.AIInvocation", "tokens_in", 4) == 4
    assert stages._recorded("providers.ProviderCapability", "key", "pix") == "pix"


def test_encrypted_column_empty_in_every_row_fails() -> None:
    rows: list[dict[str, object]] = [
        {
            "model": "intake.PatientAddress",
            "values": {"street": None},
            "encrypted": ["street"],
        },
        {
            "model": "intake.PatientAddress",
            "values": {"street": ""},
            "encrypted": ["street"],
        },
    ]
    assert stages.empty_protected_failures(rows) == [
        "intake.PatientAddress.street is empty in every seeded row"
    ]
    rows.append(
        {
            "model": "intake.PatientAddress",
            "values": {"street": "Rua"},
            "encrypted": ["street"],
        }
    )
    assert stages.empty_protected_failures(rows) == []


def test_secret_columns_are_recorded_only_as_digests() -> None:
    key = bytes(range(20))
    recorded = stages._recorded("identity.TotpSecret", "secret", key)
    assert isinstance(recorded, str)
    assert recorded.startswith("sha256:")
    assert key.hex() not in recorded


@pytest.mark.parametrize(
    "column",
    [
        "client_secret",
        "otp_seed",
        "api_key",
        "access_token",
        "refresh_token",
        "signing_key",
    ],
)
def test_unclassified_secret_column_fails_closed(column: str) -> None:
    with pytest.raises(LookupError, match="not classified"):
        stages._recorded("interop.ApiClient", column, "synthetic-value")
    assert stages._recorded("interop.ApiClientSecret", "secret_digest", "a" * 64)


def test_historically_protected_plain_leaf_column_is_still_checked() -> None:
    row: dict[str, object] = {
        "values": {"name": "Synthetic Prospect", "email": ""},
        "protected": ["name", "email"],
        "encrypted": [],
    }
    checked, empty = stages.protected_columns(row, {"name", "email"})
    assert (checked, empty) == (["name"], 1)
    assert stages.envelope_failures(
        "crm.Lead",
        "name",
        "Synthetic Prospect",
        "Synthetic Prospect",
        leaf_protected=False,
    ) == ["crm.Lead.name is not stored as a ciphertext envelope"]


def test_envelope_must_hide_plaintext_and_stay_protected() -> None:
    plain = b"\x01Synthetic Prospect"
    assert stages.envelope_failures(
        "crm.Lead", "name", plain, "Synthetic Prospect", leaf_protected=True
    ) == ["crm.Lead.name stores readable plaintext"]
    assert stages.envelope_failures(
        "crm.Lead", "name", b"\x00" * 40, "Synthetic Prospect", leaf_protected=False
    ) == ["crm.Lead.name lost its envelope protection at the leaf"]
    assert not stages.envelope_failures(
        "crm.Lead", "name", b"\x00" * 40, "Synthetic Prospect", leaf_protected=True
    )
