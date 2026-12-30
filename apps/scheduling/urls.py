"""Clinic-scoped scheduling routes whose paths carry no clinical state."""

from django.urls import path
from django.urls.resolvers import URLPattern

from apps.comms.views import reminders_view
from apps.scheduling import (
    agenda_board_views,
    agenda_grid_views,
    agenda_views,
    booking_views,
    lifecycle_views,
    patient_views,
    reception_views,
    resource_views,
    transition_views,
    views,
    waitlist_views,
)

app_name = "scheduling"

urlpatterns: list[URLPattern] = [
    path(
        "scheduling/clinics/<uuid:clinic_id>/reception/",
        reception_views.reception_view,
        name="reception",
    ),
    path(
        "waiting-display/",
        reception_views.waiting_display,
        name="waiting-display",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/settings/",
        resource_views.resource_settings,
        name="resource-settings",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/reminders/",
        reminders_view,
        name="reminders",
    ),
    path("patient/offers/", waitlist_views.patient_offers_view, name="patient-offers"),
    path(
        "scheduling/clinics/<uuid:clinic_id>/waitlist/",
        waitlist_views.waitlist_view,
        name="waitlist",
    ),
    path(
        "patient/appointments/",
        patient_views.patient_booking_view,
        name="patient-booking",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/availability/",
        views.availability_list_view,
        name="availability-list",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/availability/"
        "<uuid:availability_id>/retire/",
        views.availability_retire_view,
        name="availability-retire",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/appointments/new/",
        booking_views.appointment_create_view,
        name="appointment-create",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/appointments/lifecycle/",
        lifecycle_views.appointment_lifecycle_view,
        name="appointment-lifecycle",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/my-patients/",
        agenda_views.agenda_view,
        {"view": "week"},
        name="my-patients",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/agenda/",
        agenda_views.agenda_view,
        name="agenda",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/agenda/<str:view>/<str:day>/<int:page>/",
        agenda_views.agenda_view,
        name="agenda-at",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/agenda/grid/move/",
        agenda_grid_views.agenda_grid_move_view,
        name="agenda-grid-move",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/agenda/grid/action/",
        agenda_board_views.agenda_board_action_view,
        name="agenda-grid-action",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/agenda/grid/<str:day>/",
        agenda_grid_views.agenda_grid_view,
        name="agenda-grid",
    ),
    path(
        "scheduling/clinics/<uuid:clinic_id>/agenda/board/<str:view>/<str:day>/",
        agenda_grid_views.agenda_grid_view,
        name="agenda-board",
    ),
    path(
        "scheduling/appointments/<uuid:appointment_id>/reschedule/",
        transition_views.appointment_reschedule_view,
        name="appointment-reschedule",
    ),
    path(
        "scheduling/appointments/<uuid:appointment_id>/cancel/",
        transition_views.appointment_cancel_view,
        name="appointment-cancel",
    ),
]
