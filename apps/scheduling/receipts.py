"""Show the result for the affected appointment, never the current banner.

Redirects keep a single reference in the server session. Resolve it only on
the authorized destination; no name in a flash cookie, URL or page title.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from django.utils.translation import gettext

from apps.scheduling.access import authorized_agenda_scope
from apps.scheduling.models import Appointment

if TYPE_CHECKING:
    from uuid import UUID

    from django.http import HttpRequest


RECEIPT: Final = "scheduling.receipt"


def named(appointment: Appointment, outcome: str = "") -> str:
    """Use an existing outcome sentence or the booking confirmation."""
    name = appointment.patient.full_name
    if outcome:
        return f"{name} · {outcome}"
    return gettext("Appointment booked for %(name)s.") % {"name": name}


def arrival_outcome(ticket: str, desk: str) -> str:
    """Say the queue number: the agenda has no queue to read it from."""
    if not ticket:
        return gettext("Arrival recorded.")
    said = gettext("Arrival recorded. Ticket %(ticket)s.") % {"ticket": ticket}
    return f"{desk} · {said}" if desk else said


def remember(
    request: HttpRequest,
    target: str,
    appointment: Appointment,
    outcome: str = "",
    hint: str = "",
) -> None:
    """Remember a reference and non-identifying sentences for the target's GET."""
    request.session[RECEIPT] = [target, str(appointment.pk), outcome, hint]


def take_receipt(request: HttpRequest, clinic_id: UUID) -> tuple[str, str]:
    """Return the named sentence and its hint, after rechecking agenda scope."""
    pending = request.session.get(RECEIPT)
    if not pending or request.method != "GET" or request.path != pending[0]:
        return "", ""
    scope = authorized_agenda_scope(clinic_id)
    rows = Appointment.objects.filter(clinic_id=clinic_id, pk=pending[1])
    if scope.practitioner_id is not None:
        rows = rows.filter(practitioner_id=scope.practitioner_id)
    appointment = rows.select_related("patient").defer("patient__birth_date").first()
    del request.session[RECEIPT]
    return (named(appointment, pending[2]), pending[3]) if appointment else ("", "")
