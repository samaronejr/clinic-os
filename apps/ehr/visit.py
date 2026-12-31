"""Coordinate explicit clinical actions with the booked visit, never a GET."""

from uuid import UUID, uuid4

from apps.ehr.finalization import close_encounter
from apps.ehr.models import Encounter
from apps.ehr.services import (
    _appointment,
    _assigned,
    decided,
    open_encounter,
)
from apps.scheduling.access import AppointmentAccessDeniedError
from apps.scheduling.appointment_lifecycle import (
    AppointmentLifecycleError,
    complete,
    start,
)
from apps.scheduling.appointment_locking import acquire_appointment_write_gates
from apps.scheduling.appointment_transition_state import transition_write_target
from apps.scheduling.models import Appointment


def _lock_visit(clinic_id: UUID, appointment_id: UUID) -> Appointment:
    visit = _appointment(clinic_id, appointment_id)
    _assigned(visit)
    acquire_appointment_write_gates(target=transition_write_target(visit))
    return _appointment(clinic_id, appointment_id)


def start_visit(*, clinic_id: UUID, appointment_id: UUID) -> Encounter:
    """Serialize both starts before the encounter takes the appointment row."""
    visit = _lock_visit(clinic_id, appointment_id)
    with decided(lambda: _assigned(_appointment(clinic_id, appointment_id))):
        encounter = open_encounter(clinic_id=clinic_id, appointment_id=appointment_id)
        if visit.status == "arrived" and encounter.state == "open":
            start(
                clinic_id=clinic_id,
                appointment_id=appointment_id,
                expected_revision=visit.revision,
                command_id=uuid4(),
            )
        return encounter


def end_visit(*, clinic_id: UUID, encounter: Encounter) -> bool:
    """Keep the clinical closure even when scheduling refuses its own edge."""
    visit = (
        _lock_visit(clinic_id, encounter.appointment_id)
        if encounter.appointment_id is not None
        else None
    )
    close_encounter(clinic_id=clinic_id, encounter_id=encounter.pk)
    if visit is None or visit.status == "completed":
        return True
    if visit.status != "in_progress":
        return False
    try:
        complete(
            clinic_id=clinic_id,
            appointment_id=visit.pk,
            expected_revision=visit.revision,
            command_id=uuid4(),
        )
    except (AppointmentAccessDeniedError, AppointmentLifecycleError):
        return False
    return True
