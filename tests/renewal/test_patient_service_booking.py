"""Todo 50 portal booking by service type over the todo 21 resource model.

Written test-first; its red run is in the todo 50 evidence. The portal adds the
patient service projection to ``apps.scheduling.patient_booking``:
``PatientService``, ``patient_services()`` and
``patient_slots(day, appointment_id=None, *, service_type_id=...)``, whose
signed slot token binds the service and the free resources the slot found.
Booking still goes through ``book_patient_slot`` and the shared
``_create_appointment`` path, so todo 21's ``booking_selection``,
``validate_resource_window`` and the capacity guard's per-resource units decide
the write; nothing here duplicates those checks in Python. The screen takes
the service choice in a POST body (``action=slots``), never in a URL.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time, timedelta
from html.parser import HTMLParser
from threading import Barrier
from types import SimpleNamespace
from typing import TYPE_CHECKING, Final
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from apps.identity.models import User
from apps.identity.templatetags.clinic_locale import visit_state
from apps.intake.patient_access import patient_session_context
from apps.scheduling import patient_views
from apps.scheduling.models import (
    Appointment,
    AppointmentResource,
    PatientBookingEvent,
)
from apps.scheduling.patient_authority import require_patient_booking_scope
from apps.scheduling.patient_booking import (
    PatientService,
    book_patient_slot,
    patient_services,
    patient_slots,
)
from apps.scheduling.resource_errors import SchedulingRuleError
from apps.scheduling.resource_services import (
    ResourceInput,
    ServiceInput,
    TemplateInput,
    create_resource,
    create_service_type,
    create_template,
    generate_availability,
    retire_definition,
)
from apps.scheduling.services import (
    AppointmentAccessDeniedError,
    AppointmentLocalRange,
    create_appointment,
)
from apps.tenancy.db import tenant_context
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from patient_service_support import runtime_role
from renewal.test_self_booking import DAY, URL, _client, _session
from scheduling.appointment_service_support import (
    create_synthetic_appointment,
    seed_appointment_setup,
    seed_cross_clinic_appointment_setups,
)
from scheduling.resource_test_support import independent_setup

if TYPE_CHECKING:
    from apps.scheduling.models import Resource, ServiceType
    from apps.scheduling.patient_booking import PatientSlot

    from conftest import RbacGraph
    from scheduling.appointment_service_support import AppointmentSetup

pytestmark = pytest.mark.django_db(transaction=True)
SERVICE_NAME: Final = "Sintetico consulta com sala do portal"
DURATION: Final = timedelta(minutes=30)
BUFFER: Final = timedelta(minutes=10)
OPENING: Final = time(8)
CLOSING: Final = time(12)


def _catalog(setup: AppointmentSetup) -> tuple[Resource, ServiceType]:
    room = create_resource(
        clinic_id=setup.clinic_id,
        content=ResourceInput(name="Sintetico sala do portal", kind="room"),
    )
    service = create_service_type(
        clinic_id=setup.clinic_id,
        content=ServiceInput(
            name=SERVICE_NAME,
            duration_min=30,
            buffer_before=10,
            buffer_after=10,
            required_resource_kinds=("room",),
        ),
    )
    template = create_template(
        clinic_id=setup.clinic_id,
        content=TemplateInput(
            resource_id=room.pk,
            weekdays=(DAY.weekday(),),
            start_local=OPENING,
            end_local=CLOSING,
            valid_from=DAY,
            valid_to=DAY,
        ),
    )
    generate_availability(
        clinic_id=setup.clinic_id,
        template_id=template.pk,
        start_date=DAY,
        end_date=DAY,
    )
    return room, service


def _local(moment: time) -> datetime:
    zone = ZoneInfo(require_patient_booking_scope().timezone)
    return datetime.combine(DAY, moment, tzinfo=zone)


def _buffered_windows_apart(slot: PatientSlot, appointment: Appointment) -> bool:
    return (
        slot.end_at + BUFFER <= appointment.start_at - BUFFER
        or slot.start_at - BUFFER >= appointment.end_at + BUFFER
    )


class _Attributes(HTMLParser):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.name = name
        self.values: list[str] = []
        self.targets: list[str] = []
        self.slot_tokens: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "input" and fields.get("name") == "slot":
            self.slot_tokens.append(fields.get("value") or "")
        for key, value in attrs:
            if key == self.name:
                self.values.append(value or "")
            if key in {"href", "action", "hx-get", "hx-post"} and value:
                self.targets.append(value)


def _parse(content: bytes, name: str) -> _Attributes:
    parser = _Attributes(name)
    parser.feed(content.decode())
    return parser


def test_patient_sees_only_active_services_of_the_session_clinic(
    rbac_graph: RbacGraph,
) -> None:
    first, second = seed_cross_clinic_appointment_setups(rbac_graph)
    with runtime_role(), tenant_context(first.actor_id, first.organization_id):
        _, service = _catalog(first)
        retired = create_service_type(
            clinic_id=first.clinic_id,
            content=ServiceInput(name="Sintetico servico retirado", duration_min=30),
        )
        retire_definition(
            clinic_id=first.clinic_id, kind="service", record_id=retired.pk
        )
        foreign = create_service_type(
            clinic_id=second.clinic_id,
            content=ServiceInput(
                name="Sintetico servico de outra clinica", duration_min=30
            ),
        )
    session_id = _session(first)
    with runtime_role(), patient_session_context(session_id):
        assert patient_services() == (
            PatientService(
                service_type_id=service.pk, name=SERVICE_NAME, duration_min=30
            ),
        )
        for selector in (retired.pk, foreign.pk, uuid4()):
            with pytest.raises(AppointmentAccessDeniedError):
                patient_slots(DAY, service_type_id=selector)
        assert Appointment.objects.count() == 0
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT NULLIF(current_setting('app.current_tenant',true),''), "
                "NULLIF(current_setting('app.current_user_id',true),'')"
            )
            assert cursor.fetchone() == (None, None)


def test_service_slots_bind_duration_buffers_and_the_free_room(
    rbac_graph: RbacGraph,
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        room, service = _catalog(setup)
    session_id = _session(setup)
    with runtime_role(), patient_session_context(session_id):
        slots = patient_slots(DAY, service_type_id=service.pk)
        assert slots
        for slot in slots:
            assert slot.end_at - slot.start_at == DURATION
            assert slot.start_at - BUFFER >= _local(OPENING)
            assert slot.end_at + BUFFER <= _local(CLOSING)
        booked = book_patient_slot(token=slots[0].token, idempotency_key=uuid4())
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        appointment = Appointment.objects.get(pk=booked.pk)
        assert appointment.service_type_id == service.pk
        assert (appointment.buffer_before, appointment.buffer_after) == (10, 10)
        assert list(
            AppointmentResource.objects.filter(appointment=appointment).values_list(
                "resource_id", flat=True
            )
        ) == [room.pk]
        assert list(
            PatientBookingEvent.objects.filter(
                appointment_id=appointment.pk
            ).values_list("action", flat=True)
        ) == ["created"]
    other_session = _session(independent_setup(setup, 1))
    with runtime_role(), patient_session_context(other_session):
        remaining = patient_slots(DAY, service_type_id=service.pk)
        assert remaining
        assert all(_buffered_windows_apart(slot, appointment) for slot in remaining)


def test_service_without_a_free_required_resource_offers_no_slot(
    rbac_graph: RbacGraph,
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        _catalog(setup)
        scan = create_service_type(
            clinic_id=setup.clinic_id,
            content=ServiceInput(
                name="Sintetico exame sem equipamento",
                duration_min=30,
                required_resource_kinds=("equipment",),
            ),
        )
    session_id = _session(setup)
    with runtime_role(), patient_session_context(session_id):
        assert patient_slots(DAY, service_type_id=scan.pk) == ()
        assert Appointment.objects.count() == 0


def test_two_patients_racing_for_the_last_room_get_one_booking(
    rbac_graph: RbacGraph,
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        _, service = _catalog(setup)
    other = independent_setup(setup, 1)
    targets = (setup, other)
    labels = dict(
        User.objects.filter(
            pk__in=[target.practitioner_id for target in targets]
        ).values_list("pk", "username")
    )
    sessions = tuple(_session(target) for target in targets)
    chosen: list[PatientSlot] = []
    for session_id, target in zip(sessions, targets, strict=True):
        with runtime_role(), patient_session_context(session_id):
            own = [
                slot
                for slot in patient_slots(DAY, service_type_id=service.pk)
                if slot.practitioner == labels[target.practitioner_id]
            ]
            chosen.append(min(own, key=lambda slot: slot.start_at))
    assert chosen[0].start_at == chosen[1].start_at
    barrier = Barrier(2, timeout=30)

    def book(index: int) -> str:
        connections.close_all()
        try:
            with runtime_role(), patient_session_context(sessions[index]):
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL statement_timeout='30s'")
                barrier.wait()
                try:
                    book_patient_slot(
                        token=chosen[index].token, idempotency_key=uuid4()
                    )
                except SchedulingRuleError as error:
                    return error.code
                return "booked"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(book, range(2), timeout=45))
    assert sorted(results) == ["booked", "resource_conflict"]
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        assert Appointment.objects.count() == 1
        assert AppointmentResource.objects.count() == 1


def test_booking_screen_takes_the_service_choice_in_the_post_body(
    rbac_graph: RbacGraph,
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        room, service = _catalog(setup)
    client = _client(_session(setup))
    selector = str(service.pk)
    with runtime_role():
        screen = client.get(URL)
        assert screen.status_code == 200
        assert _parse(screen.content, "data-service-option").values == [selector]
        chosen = client.post(
            URL,
            {
                "action": "slots",
                "day": DAY.isoformat(),
                "service_type_id": selector,
                "form_owner": screen.context["request"].portal_owner,
            },
        )
        assert chosen.status_code == 200
        page = _parse(chosen.content, "data-slot-service")
        assert page.values
        assert set(page.values) == {selector}
        assert all(selector not in target for target in page.targets)
        tokens = page.slot_tokens
        assert len(tokens) == len(page.values)
        body = {
            "form_owner": _Forms(chosen.content).slots()[0]["form_owner"],
            "action": "book",
            "slot": tokens[0],
            "idempotency_key": str(uuid4()),
            "day": DAY.isoformat(),
        }
        review = client.post(URL, body)
        assert review.status_code == 200
        assert service.name in review.content.decode()
        booked = client.post(
            URL, {**body, "confirmation": review.context["confirmation"]}
        )
        assert booked.status_code == 303
        assert selector not in booked["Location"]
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        assert list(
            AppointmentResource.objects.values_list("resource_id", flat=True)
        ) == [room.pk]


class _Forms(HTMLParser):
    """The fields of every form of the page, and what its buttons submit."""

    def __init__(self, content: bytes) -> None:
        super().__init__()
        self.forms: list[dict[str, str]] = []
        self.feed(content.decode())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = {key: value or "" for key, value in attrs}
        if tag == "form":
            self.forms.append({})
        elif tag in {"input", "button", "select"} and self.forms:
            name = fields.get("name", "")
            shown = f"button:{fields.get('value')}" if tag == "button" else name
            self.forms[-1][shown] = fields.get("value", "")
        elif tag == "option" and "selected" in fields:
            self.forms[-1]["selected"] = fields["value"]

    def slots(self) -> list[dict[str, str]]:
        return [form for form in self.forms if "slot" in form]


def _choice(form: dict[str, str]) -> dict[str, str]:
    return {key: form[key] for key in ("slot", "idempotency_key")}


def _visit(status: str, start: datetime) -> Appointment:
    return Appointment(
        pk=uuid4(),
        status=status,
        start_at=start,
        end_at=start + timedelta(minutes=30),
    )


@pytest.mark.parametrize("status", Appointment.Status.values)
def test_every_visit_reads_its_own_state_and_only_a_booked_one_can_change(
    status: str, rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(_session(seed_appointment_setup(rbac_graph)))
    # 23:14 on the last day of the clinic's year; the next year in UTC.
    start = datetime(2036, 1, 1, 2, 14, tzinfo=UTC)
    clock = SimpleNamespace(**vars(timezone))
    clock.now = lambda: start + timedelta(minutes=20)
    monkeypatch.setattr(patient_views, "timezone", clock)
    monkeypatch.setattr(
        patient_views, "patient_appointments", lambda: (_visit(status, start),)
    )
    with runtime_role():
        page = client.get(URL)
    text = page.content.decode()
    assert "Segunda, 31 de dezembro de 2035" in text
    assert "23:14\N{EN DASH}23:44" in text
    shown = re.findall(
        r'data-visit-state="\w+">.*?</svg>\s*([^<]+)</span>', text, re.DOTALL
    )
    assert shown == [visit_state(status).word]
    assert visit_state("scheduled", late=True).word not in text
    buttons = {key for form in _Forms(page.content).forms for key in form}
    assert ({"button:choose", "button:cancel"} <= buttons) is (status == "scheduled")
    assert ("button:cancel" in buttons) is (status == "scheduled")
    assert ("não pode ser desfeito" in text) is (status == "scheduled")


def test_visits_to_come_lead_and_the_booked_one_comes_first(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(_session(seed_appointment_setup(rbac_graph)))
    noon = timezone.now().replace(hour=15, minute=0, second=0, microsecond=0)
    visits = tuple(
        _visit(status, noon + timedelta(days=days))
        for status, days in (
            ("completed", -40),
            ("scheduled", -8),
            ("cancelled", 2),
            ("scheduled", 7),
        )
    )
    monkeypatch.setattr(patient_views, "patient_appointments", lambda: visits)
    with runtime_role():
        page = client.get(URL)
    order = _parse(page.content, "data-appointment").values
    assert order == [str(visits[index].pk) for index in (3, 2, 1, 0)]
    assert page.content.count(b"data-work-start") == 1


def test_a_visit_over_midnight_is_past_only_when_it_has_ended(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(_session(seed_appointment_setup(rbac_graph)))
    # 00:05 in the clinic. In UTC the whole evening before is this same day.
    midnight = datetime(2035, 6, 3, 3, tzinfo=UTC)
    clock = SimpleNamespace(**vars(timezone))
    clock.now = lambda: midnight + timedelta(minutes=5)
    monkeypatch.setattr(patient_views, "timezone", clock)
    evening, last, under_way = visits = tuple(
        _visit("scheduled", midnight - timedelta(minutes=minutes))
        for minutes in (120, 30, 10)
    )
    monkeypatch.setattr(patient_views, "patient_appointments", lambda: visits)
    with runtime_role():
        page = client.get(URL).content
    coming, _, past = page.partition(b"Consultas anteriores")
    assert _parse(coming, "data-appointment").values == [str(under_way.pk)]
    assert _parse(past, "data-appointment").values == [str(last.pk), str(evening.pk)]


def test_a_refused_move_stays_a_move_of_the_same_visit(rbac_graph: RbacGraph) -> None:
    setup = seed_appointment_setup(rbac_graph)
    other = independent_setup(setup, 1)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        own = create_appointment(
            clinic_id=setup.clinic_id,
            enrollment_id=setup.enrollment_id,
            practitioner_id=setup.practitioner_id,
            local_range=AppointmentLocalRange("2035-06-02T08:00", "2035-06-02T08:30"),
            idempotency_key=uuid4(),
        )
    client = _client(_session(setup))
    body = {"day": DAY.isoformat(), "appointment_id": str(own.pk)}
    with runtime_role():
        body["form_owner"] = client.get(URL).context["request"].portal_owner
        chosen = _Forms(client.post(URL, {**body, "action": "choose"}).content)
    form = chosen.slots()[4]
    # A day without times still says which visit moves, and that it stands.
    with runtime_role():
        none = client.post(URL, {**body, "action": "choose", "day": "2035-06-03"})
    assert not _Forms(none.content).slots()
    text = none.content.decode()
    assert "sábado, 2 de junho de 2035, 08:00</strong>, continua marcada" in text
    assert "Escolha outra data ou fale com a clínica." in text
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        create_appointment(
            clinic_id=setup.clinic_id,
            enrollment_id=other.enrollment_id,
            practitioner_id=setup.practitioner_id,
            local_range=AppointmentLocalRange("2035-06-02T10:00", "2035-06-02T10:30"),
            idempotency_key=uuid4(),
        )
    taken = {**body, "action": "reschedule", "slot": form["slot"]}
    for _attempt in range(2):
        with runtime_role():
            refused = client.post(URL, taken)
        assert refused.status_code == 409
        text = refused.content.decode()
        assert (
            "Você tinha escolhido sábado, 2 de junho de 2035, 10:00\N{EN DASH}10:30."
        ) in text
        # The visit on the move can have another length than the open times.
        assert "30 minutos" not in text
        fresh = _Forms(refused.content).slots()
        assert len(fresh) == len(chosen.slots()) - 1
        assert all("button:reschedule" in slot for slot in fresh)
        assert {slot["appointment_id"] for slot in fresh} == {str(own.pk)}
        assert not any("button:book" in slot for slot in fresh)
    with runtime_role():
        body = {**taken, "slot": fresh[1]["slot"]}
        review = client.post(URL, body)
        moved = client.post(
            URL, {**body, "confirmation": review.context["confirmation"]}
        )
    assert moved.status_code == 303
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        assert Appointment.objects.filter(patient_id=own.patient_id).count() == 1


@pytest.mark.parametrize("withdrawn", [False, True])
def test_a_refused_service_time_keeps_the_type_of_visit(
    rbac_graph: RbacGraph, *, withdrawn: bool
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        room, service = _catalog(setup)
    client = _client(_session(setup))
    ask = {
        "action": "slots",
        "day": DAY.isoformat(),
        "service_type_id": str(service.pk),
    }
    with runtime_role():
        ask["form_owner"] = client.get(URL).context["request"].portal_owner
        offered = _Forms(client.post(URL, ask).content).slots()
    assert offered
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        retire_definition(
            clinic_id=setup.clinic_id,
            kind="service" if withdrawn else "resource",
            record_id=service.pk if withdrawn else room.pk,
        )
    with runtime_role():
        refused = client.post(URL, {**ask, "action": "book", **_choice(offered[0])})
    assert refused.status_code == 409
    page = _Forms(refused.content)
    assert "Você tinha escolhido sábado" in refused.content.decode()
    choices = [form["selected"] for form in page.forms if "selected" in form]
    assert choices == ([] if withdrawn else [str(service.pk)])
    # Only the general times are left where the service itself is gone.
    assert bool(page.slots()) is withdrawn


def test_the_type_and_the_day_are_one_form_that_names_a_wrong_day(
    rbac_graph: RbacGraph,
) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        _catalog(setup)
    client = _client(_session(setup))
    with runtime_role():
        # The general visit is still there, and its choice needs no service.
        owner = client.get(URL).context["request"].portal_owner
        general = client.post(
            URL,
            {
                "action": "slots",
                "day": DAY.isoformat(),
                "service_type_id": "",
                "form_owner": owner,
            },
        )
        wrong = client.post(
            URL,
            {
                "action": "slots",
                "day": "2035-02-30",
                "service_type_id": "",
                "form_owner": owner,
            },
        )
    days = [
        form
        for form in _Forms(general.content).forms
        if "day" in form and not {"slot", "appointment_id"} & form.keys()
    ]
    assert len(days) == 1
    assert "service_type_id" in days[0]
    assert len(_Forms(general.content).slots()) == 8
    assert wrong.status_code == 409
    assert "Confira a data e tente novamente." in wrong.content.decode()


def test_the_page_costs_the_reads_it_had(rbac_graph: RbacGraph) -> None:
    setup = seed_appointment_setup(rbac_graph)
    with runtime_role(), tenant_context(setup.actor_id, setup.organization_id):
        _, service = _catalog(setup)
        visit = create_synthetic_appointment(setup)
    client = _client(_session(setup))
    day = {"day": DAY.isoformat()}
    with runtime_role():
        owner = client.get(URL).context["request"].portal_owner
    # Whole requests, session and tenant included, as before the page was rebuilt.
    for expected, choice in (
        (26, {}),
        (29, {"action": "choose", "appointment_id": str(visit.pk)}),
        (34, {"action": "slots", "service_type_id": str(service.pk)}),
    ):
        ask = client.post if choice else client.get
        if choice:
            choice["form_owner"] = owner
        with runtime_role(), CaptureQueriesContext(connection) as queries:
            assert ask(URL, {**day, **choice}).status_code == 200
        # Booking scope has the clinic name and zone, not its phone or e-mail.
        contacts = sum("clinic_app.clinic_public_contact(" in q["sql"] for q in queries)
        assert contacts == 1
        assert len(queries) - contacts == expected
