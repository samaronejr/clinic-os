"""Read-only clinic-local day and ISO-week agenda screen.

The route carries only the civil view, civil date, and page. Every UTC bound
comes from Todo 3 through Todo 12, so no naive midnight is ever constructed.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Final
from uuid import UUID

from django.conf import settings
from django.http import Http404, HttpResponseBase
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.identity.otp import privileged_totp_required
from apps.scheduling.agenda_board_presenter import board_url
from apps.scheduling.agenda_presenter import (
    DAY_VIEW,
    AgendaScreen,
    agenda_screen,
    clinic_local_today,
    navigation,
    presented_days,
)
from apps.scheduling.appointment_forms import AGENDA_INPUT_MESSAGE
from apps.scheduling.receipts import take_receipt
from apps.scheduling.reception import arrival_locations
from apps.scheduling.services import (
    AgendaInputError,
    AgendaPage,
    AvailabilityAccessDeniedError,
    view_agenda,
)

if TYPE_CHECKING:
    from django.http import HttpRequest

AGENDA_TEMPLATE: Final = "scheduling/agenda.html"
MAX_PAGE_DIGITS: Final = 9


def agenda_continuation(
    clinic_id: UUID,
    view: str = DAY_VIEW,  # noqa: ARG001 - only the clinic may reach a URL
    day: str = "",  # noqa: ARG001 - only the clinic may reach a URL
    page: int = 1,  # noqa: ARG001 - only the clinic may reach a URL
) -> str:
    """Resume an agenda challenge at the default clinic agenda."""
    return reverse("scheduling:agenda", args=(clinic_id,))


def _context(
    clinic_id: UUID,
    screen: AgendaScreen,
    agenda: AgendaPage | None,
    banner: str,
) -> dict[str, object]:
    context: dict[str, object] = {
        "agenda": agenda,
        "banner": banner,
        "realtime_enabled": settings.REALTIME_ENABLED,
        "realtime_polling": settings.REALTIME_POLLING_FALLBACK,
        "can_manage": screen.can_manage,
        "can_transition": screen.can_manage,
        "clinic_id": clinic_id,
        "days": (),
        "timezone_key": screen.timezone_key,
        "today_url": reverse("scheduling:agenda", args=(clinic_id,)),
    }
    if agenda is not None:
        days = presented_days(agenda, screen=screen)
        context["days"] = days
        if any(
            action == "arrive"
            for day in days
            for row in day.rows
            for action, _label in row.lifecycle_actions
        ):
            context["locations"] = arrival_locations(clinic_id=clinic_id)
        context["can_transition"] = screen.can_manage or any(
            row.reschedule_url for day in days for row in day.rows
        )
        context["board_url"] = board_url(
            clinic_id, "day" if agenda.view == DAY_VIEW else "week", agenda.date
        )
        context["month_url"] = board_url(clinic_id, "month", agenda.date)
    return context


def _viewer(request: HttpRequest) -> UUID | None:
    pk = getattr(request.user, "pk", None)
    return pk if isinstance(pk, UUID) else None


def _patient_week(request: HttpRequest, today: str) -> tuple[str, int]:
    day = request.GET.get("day") or today
    raw = request.GET.get("page", "1")
    if not raw.isdecimal() or len(raw) > MAX_PAGE_DIGITS:
        raise AgendaInputError
    # Leave room for a complete civil week and both neighbours.
    if day.startswith(("0001-", "9999-")):
        raise AgendaInputError
    return day, int(raw)


@privileged_totp_required(agenda_continuation)
@require_http_methods(["GET"])
def agenda_view(
    request: HttpRequest,
    clinic_id: UUID,
    view: str = DAY_VIEW,
    day: str = "",
    page: int = 1,
) -> HttpResponseBase:
    """Render one authorized clinic-local day or ISO-week appointment page."""
    my_patients = bool(
        request.resolver_match and request.resolver_match.url_name == "my-patients"
    )
    try:
        screen = replace(agenda_screen(clinic_id), viewer_id=_viewer(request))
        today = clinic_local_today(screen.timezone_key)
        selected_day = day or today
        try:
            if my_patients:
                selected_day, page = _patient_week(request, today)
            agenda = view_agenda(
                clinic_id=clinic_id,
                view=view,
                date=selected_day,
                page=page,
            )
        except AgendaInputError:
            context = _context(clinic_id, screen, None, str(AGENDA_INPUT_MESSAGE))
        else:
            context = _context(clinic_id, screen, agenda, "")
            context["receipt"], context["receipt_hint"] = take_receipt(
                request, clinic_id
            )
            context.update(
                navigation(clinic_id, agenda, today=today, my_patients=my_patients)
            )
    except AvailabilityAccessDeniedError as error:
        raise Http404 from error
    context["my_patients"] = my_patients
    return render(request, AGENDA_TEMPLATE, context)
