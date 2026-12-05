"""Seed representative pre-upgrade data through the *base* revision.

This file is piped into ``manage.py shell`` inside a worktree checked out
at the verified PR base, so it may only use schema and service entrypoints
that exist there. It writes one organization with a clinic, an owner user
and clinic role, one patient + enrollment, one availability block, one
appointment, and two hash-chained audit events — the representative
patient/scheduling/role/audit state the candidate upgrade must preserve.
A base that ships the staff inbox also writes its retry histories through
``migration_upgrade_inbox_seed.py``. It then loads the base's populated
Phase 1A fixture into a second tenant and records its byte/audit-chain
witnesses (``migration_upgrade_witness``).

Marker values are exported to ``$UPGRADE_SEED_FILE`` as JSON so the
post-migration verifier can bind to exactly these rows.
"""

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path
from typing import TYPE_CHECKING, Protocol, cast
from unittest.mock import patch
from uuid import uuid4

from apps.audit.canonical import AuditEventInput
from apps.audit.services import record_event
from apps.identity.models import Clinic, Organization, User, UserClinicRole
from apps.intake.patient_creation import create_patient
from apps.scheduling.appointment_creation import create_appointment
from apps.scheduling.appointment_values import AppointmentLocalRange
from apps.scheduling.availability_creation import create_availability
from apps.tenancy.db import tenant_context
from apps.tenancy.envelope import issue_tenant_key
from django.db import connection, transaction
from django.utils import timezone

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


class _CheckHistories(Protocol):
    def __call__(
        self, markers: "Mapping[str, object]", required: list[str]
    ) -> None: ...


state = run_path(
    str(
        Path(os.environ["UPGRADE_HELPER_ROOT"])
        / "ops/testing/migration_upgrade_seed_state.py"
    )
)

seed_path = Path(os.environ["UPGRADE_SEED_FILE"])
seed_database = cast("Callable[[], list[str | int]]", state["database_identity"])()
begin_seed = cast("Callable[[Path], list[str]]", state["begin_seed"])
publish_seed = cast("Callable[[Path, str], None]", state["publish_seed"])
required = begin_seed(seed_path)

ORGANIZATION_ID = uuid4()
CLINIC_ID = uuid4()
OWNER_ID = uuid4()
PRACTITIONER_ID = uuid4()
core = run_path(
    str(
        Path(os.environ["UPGRADE_HELPER_ROOT"])
        / "ops/testing/migration_upgrade_core_fixture.py"
    )
)
OWNER_USERNAME = core["OWNER_USERNAME"]
PRACTITIONER_USERNAME = core["PRACTITIONER_USERNAME"]
PATIENT_NAME = core["PATIENT_NAME"]
PATIENT_BIRTH_DATE = core["PATIENT_BIRTH_DATE"]

with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute(
        "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
        [str(ORGANIZATION_ID)],
    )
    organization = Organization.objects.create(
        id=ORGANIZATION_ID,
        name=core["ORGANIZATION_NAME"],
        cnpj=core["ORGANIZATION_CNPJ"],
    )
    clinic = Clinic.objects.create(
        id=CLINIC_ID,
        organization=organization,
        name=core["CLINIC_NAME"],
        crm_uf=core["CLINIC_REGION"],
        timezone=core["CLINIC_TIMEZONE"],
    )
    owner = User.objects.create(
        id=OWNER_ID,
        username=OWNER_USERNAME,
    )
    practitioner = User.objects.create(
        id=PRACTITIONER_ID,
        username=PRACTITIONER_USERNAME,
    )
    UserClinicRole.objects.create(
        user=owner,
        organization=organization,
        clinic=clinic,
        role=UserClinicRole.Role.OWNER,
    )
    UserClinicRole.objects.create(
        user=practitioner,
        organization=organization,
        clinic=clinic,
        role=UserClinicRole.Role.PHYSICIAN,
    )
    # The tenant DEK must exist before clinic_app writes reach any
    # envelope-protected field.
    issue_tenant_key()

with connection.cursor() as cursor:
    cursor.execute("SET ROLE clinic_app")
try:
    with tenant_context(OWNER_ID, ORGANIZATION_ID):
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE NONE")
            cursor.execute(
                "CREATE TABLE upgrade_rehearsal.seed_start ("
                "started_at timestamptz NOT NULL DEFAULT transaction_timestamp())"
            )
            cursor.execute(
                "INSERT INTO upgrade_rehearsal.seed_start DEFAULT VALUES "
                "RETURNING started_at"
            )
            (seed_started_at,) = cursor.fetchone()
            cursor.execute("SET LOCAL ROLE clinic_app")
        registration = create_patient(
            clinic_id=CLINIC_ID,
            full_name=PATIENT_NAME,
            birth_date=PATIENT_BIRTH_DATE,
            idempotency_key=uuid4(),
        )
        with patch.object(timezone, "now", return_value=seed_started_at):
            availability = create_availability(
                clinic_id=CLINIC_ID,
                practitioner_id=PRACTITIONER_ID,
                start_local=core["AVAILABILITY_START"],
                end_local=core["AVAILABILITY_END"],
                idempotency_key=uuid4(),
            )
        appointment = create_appointment(
            clinic_id=CLINIC_ID,
            enrollment_id=registration.enrollment.pk,
            practitioner_id=PRACTITIONER_ID,
            local_range=AppointmentLocalRange(
                core["APPOINTMENT_START"], core["APPOINTMENT_END"]
            ),
            idempotency_key=uuid4(),
        )
        for index in range(2):
            record_event(
                AuditEventInput(
                    event_type="upgrade.seed.marker",
                    component_id="migration-upgrade-gate",
                    component_ip=None,
                    affected_record_type="upgrade.seed",
                    affected_record_id=str(appointment.pk),
                    occurred_at_utc=datetime.now(UTC),
                ),
                payload={
                    "clinic_id": str(CLINIC_ID),
                    "object_verb": "upgrade.seed",
                    "request_id": str(uuid4()),
                    "reason_code": f"seed-marker-{index}",
                },
            )
finally:
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")

markers = {
    "appointment_id": str(appointment.pk),
    "audit_events": 2,
    "availability_id": str(availability.pk),
    "clinic_id": str(CLINIC_ID),
    "database": seed_database,
    "organization_id": str(ORGANIZATION_ID),
    "owner_id": str(OWNER_ID),
    "patient_birth_date": PATIENT_BIRTH_DATE.isoformat(),
    "patient_id": str(registration.patient.pk),
    "practitioner_id": str(PRACTITIONER_ID),
    "patient_name": PATIENT_NAME,
}
seeds = ["core"]


def _helper(
    name: str, entry: str
) -> "Callable[[dict[str, object]], dict[str, object]]":
    path = Path(os.environ["UPGRADE_HELPER_ROOT"]) / f"ops/testing/{name}"
    return cast(
        "Callable[[dict[str, object]], dict[str, object]]", run_path(str(path))[entry]
    )


def _present(table: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [f"clinic_app.{table}"])
        row = cursor.fetchone()
    return bool(row and row[0])


def _has_column(table: str, column: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns"
            " WHERE table_schema = 'clinic_app' AND table_name = %s"
            " AND column_name = %s)",
            [table, column],
        )
        row = cursor.fetchone()
    return bool(row and row[0])


# The inbox histories come first: the AI seed snapshots whole tables when it
# finishes, so every row written before that snapshot is preserved with it.
# They are pre-sequence histories: a base that already orders attempts
# (comms 0013 applied) has none to write, so ``inbox`` is then left out.
if _present("comms_message") and not _has_column(
    "comms_integrationoperation", "attempt_sequence"
):
    markers["inbox"] = _helper("migration_upgrade_inbox_seed.py", "seed_inbox")(markers)
    seeds.append("inbox")
markers["ai_present"] = _present("ai_aiinvocation")
if markers["ai_present"]:
    markers["ai"] = _helper("migration_upgrade_ai_seed.py", "seed_ai")(markers)
    seeds.append("ai")
# The populated Phase 1A fixture in a second tenant carries the S1-S6 byte
# and audit-chain witnesses, and is the legacy graph new domains build on. Only
# the domain rehearsal names a witness file; its verifier and stager require
# the witness, so that rehearsal fails closed without it. The fixture
# rehearsal seeds none, and the witness is not one of the base histories the
# seed receipt declares.
if os.environ.get("UPGRADE_WITNESS_FILE"):
    markers["witness"] = _helper("migration_upgrade_witness.py", "seed_witness")(
        markers
    )
markers["seeds"] = seeds
cast("_CheckHistories", state["check_histories"])(markers, required)
publish_seed(seed_path, json.dumps(markers, indent=2, sort_keys=True) + "\n")
print(f"seeded: {json.dumps(markers, sort_keys=True)}")  # noqa: T201 - piped stdout
