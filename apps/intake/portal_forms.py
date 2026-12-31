"""Bind a portal form to the person and representation that saw it."""

from __future__ import annotations

from functools import wraps
from typing import TYPE_CHECKING

from django.db import connection
from django.shortcuts import render

from apps.core.form_recovery import check_form_owner, form_owner
from apps.core.secrets import secret_store
from apps.tenancy.envelope import KEK_SECRET_NAME

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Literal

    from django.http import HttpRequest, HttpResponse, HttpResponseBase


def portal_form[T: HttpResponseBase](
    view: Callable[[HttpRequest], T],
) -> Callable[[HttpRequest], T | HttpResponse]:
    """Bind the native forms of a patient-only view before dispatch."""

    @wraps(view)
    def bound(request: HttpRequest) -> T | HttpResponse:
        return bind_portal_form(request) or view(request)

    return bound


def bind_portal_form(
    request: HttpRequest,
    *,
    screen: Literal["booking", "preferences", "default"] = "default",
) -> HttpResponse | None:
    """Check before dispatch, inside the transaction that locked this session.

    A fresh invitation can restore the same enrollment and grant. A different
    representative cannot take over a draft, even for the same child.
    """
    with connection.cursor() as cursor:
        if screen == "booking":
            kek = secret_store().get_secret(KEK_SECRET_NAME)
            cursor.execute(
                "SELECT enrollment_id, delegate_grant_id, "
                "CASE WHEN delegate_grant_id IS NOT NULL THEN "
                "(SELECT patient_name FROM clinic_app.patient_delegate_options(%s) "
                "WHERE current) WHEN EXISTS "
                "(SELECT FROM clinic_app.patient_delegate_options(%s)) "
                "THEN (SELECT patient_name "
                "FROM clinic_app.patient_session_overview(%s)) "
                "END FROM clinic_app.current_patient_authority('booking')",
                [kek, kek, kek],
            )
        elif screen == "preferences":
            # Keep the page's existing alias read and owner check in one trip.
            cursor.execute(
                "SELECT enrollment_id, delegate_grant_id, "
                "clinic_app.patient_alias_overview() "
                "FROM clinic_app.current_patient_authority(NULL)"
            )
        else:
            cursor.execute(
                "SELECT enrollment_id, delegate_grant_id, NULL "
                "FROM clinic_app.current_patient_authority(NULL)"
            )
        row = cursor.fetchone()
    if row is None:
        return render(request, "intake/patient_gate.html", status=403)
    enrollment, grant, detail = row
    owner = form_owner(f"portal:{enrollment}:{grant}")
    if request.method == "POST" and request.POST.getlist("form_owner") != [owner]:
        response = render(
            request, "intake/patient_gate.html", {"state": "changed"}, status=403
        )
        response["X-Form-Changed"] = "1"
        return response
    vars(request)["portal_owner"] = owner
    if screen == "booking":
        vars(request)["booking_name"] = detail
    elif screen == "preferences":
        vars(request)["unified_at"] = detail
    return check_form_owner(request, expected=owner)
