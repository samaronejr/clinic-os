"""The recovery and upgrade fixtures register an arrival on the visit's own day."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from apps.scheduling.appointment_lifecycle import AppointmentLifecycleError
from apps.scheduling.services import arrive
from apps.tenancy.db import tenant_context
from ops.testing import migration_upgrade_witness as witness
from ops.testing.restore_fixture import clock_on_visit_day

from patient_service_support import runtime_role
from scheduling.appointment_service_support import (
    create_synthetic_appointment,
    seed_appointment_setup,
)

if TYPE_CHECKING:
    from pathlib import Path

    from apps.scheduling.models import Appointment

    from rbac_fixtures import RbacGraph

CLOCK = """
SELECT pg_get_functiondef(oid), proacl::text, proowner::regrole::text
FROM pg_proc WHERE oid = 'clinic_app.scheduling_clock()'::regprocedure
"""
SHOWS_NOW = "SELECT clinic_app.scheduling_clock() < now() + interval '1 day'"


def _arrive(appointment: Appointment) -> Appointment:
    return arrive(
        clinic_id=appointment.clinic_id,
        appointment_id=appointment.pk,
        expected_revision=appointment.revision,
        command_id=uuid4(),
    )


def _interrupted(appointment: Appointment) -> None:
    assert _arrive(appointment).status == "arrived"
    message = "interrupted"
    raise RuntimeError(message)


@pytest.mark.django_db(transaction=True)
def test_a_visit_years_ahead_arrives_on_its_own_day_and_leaves_the_clock(
    rbac_graph: RbacGraph, superuser_database_url: str
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    scope = (setup.actor_id, setup.organization_id)
    with psycopg.connect(superuser_database_url, autocommit=True) as other:
        before = other.execute(CLOCK).fetchone()
        with runtime_role(), tenant_context(*scope):
            appointment = create_synthetic_appointment(setup)
        with (
            pytest.raises(AppointmentLifecycleError, match="arrival_day"),
            runtime_role(),
            tenant_context(*scope),
        ):
            _arrive(appointment)
        # An error under the set clock takes the clock and the arrival back.
        with (
            pytest.raises(RuntimeError, match="interrupted"),
            runtime_role(),
            tenant_context(*scope),
            clock_on_visit_day(appointment.start_at),
        ):
            _interrupted(appointment)
        assert other.execute(CLOCK).fetchone() == before
        with runtime_role(), tenant_context(*scope):
            appointment.refresh_from_db()
            assert appointment.status == "scheduled"
            with clock_on_visit_day(appointment.start_at):
                assert _arrive(appointment).status == "arrived"
                # No other session ever reads the visit's day.
                assert other.execute(SHOWS_NOW).fetchone() == (True,)
            with pytest.raises(AppointmentLifecycleError):
                _arrive(appointment)
        assert other.execute(CLOCK).fetchone() == before
        assert other.execute(SHOWS_NOW).fetchone() == (True,)


def test_the_visit_day_clock_is_never_set_outside_a_transaction() -> None:
    with (
        pytest.raises(RuntimeError, match="own transaction"),
        clock_on_visit_day(None),  # type: ignore[arg-type] # refused before use
    ):
        pytest.fail("the clock was set outside a transaction")


def test_only_the_exact_known_base_is_seeded_by_the_candidate_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {name: name.encode() for name in witness.STALE_ARRIVAL_BASE}
    for name, content in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(content)
    assert not witness._seeds_with_candidate_fixture(tmp_path)
    known = {name: sha256(content).hexdigest() for name, content in files.items()}
    monkeypatch.setattr(witness, "STALE_ARRIVAL_BASE", known)
    assert witness._seeds_with_candidate_fixture(tmp_path)
    for name, content in files.items():
        (tmp_path / name).write_bytes(content + b"\n")
        assert not witness._seeds_with_candidate_fixture(tmp_path)
        (tmp_path / name).unlink()
        assert not witness._seeds_with_candidate_fixture(tmp_path)
        (tmp_path / name).write_bytes(content)
