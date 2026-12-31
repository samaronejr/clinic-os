"""Todo 50 portal reads: representation choices, channels, display and staff queue.

Every read goes through a patient-session resolver or the privacy permission;
the tests pin the exact rows a session sees, that staff contexts see nothing
through patient resolvers, and that display choices stay in the server-side
session instead of any browser storage.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

import pytest
from apps.crm.models import PublicBookingProfile
from apps.crm.services import publish_booking_profile
from apps.identity.clinic_configuration import latest_configuration
from apps.identity.delegates import revoke, switch_delegate
from apps.identity.models import User, UserClinicRole
from apps.intake import portal, services, views
from apps.intake.clinic_contact import ClinicContact, clinic_contact
from apps.intake.data_requests import submit_data_subject_request
from apps.intake.models import DataSubjectRequest, Patient, PatientClinicEnrollment
from apps.intake.patient_access import (
    PATIENT_SESSION_KEY,
    end_patient_session,
    patient_session_context,
    patient_session_overview,
)
from apps.intake.portal import DESTINATIONS, channel_preferences, delegate_options
from apps.intake.portal_display import PORTAL_DISPLAY_KEY
from apps.scheduling.models import Appointment
from apps.tenancy.db import tenant_context
from django.db import DatabaseError, connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from django.utils.translation import gettext

from auth.stepup_test_support import create_role_actor
from identity.permission_support import (
    owner_context,
    permission_actor,
    permission_context,
)
from otp_test_support import (
    OTP_RAW_CREDENTIAL,
    create_receptionist,
    create_totp_device,
    fixed_otp_time,
    token_for,
)
from patient_service_support import runtime_role
from patients.delegate_support import active_grant, delegate_clock, delegate_world
from renewal.test_clinic_settings import configuration
from renewal.test_patient_access import _issue, _redeem, _refusal, _seed_patients

if TYPE_CHECKING:
    from pathlib import Path
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def _patient_client(session_id: UUID) -> Client:
    client = Client()
    session = client.session
    session[PATIENT_SESSION_KEY] = str(session_id)
    session.save()
    return client


PHONE = "+5511999990000"
EMAIL = "contato@example.invalid"
CONTACT = ClinicContact(phone=PHONE, email=EMAIL)
FALLBACK = gettext(
    "This portal never answers clinical questions on its own. For anything about "
    "your care, contact the clinic team through the channels you already use."
)


def _publish_contact(graph: RbacGraph, *, phone: str = PHONE, email: str = "") -> None:
    actor = create_role_actor(graph, UserClinicRole.Role.CLINIC_ADMIN)
    with runtime_role(), tenant_context(actor.pk, graph.organization_a):
        current = latest_configuration(graph.clinic_a)
        configuration(
            graph.clinic_a,
            expected_version=current.version if current else 0,
            contact_phone=phone,
            contact_email=email,
        )


def _publish_page(graph: RbacGraph) -> None:
    actor = create_role_actor(graph, UserClinicRole.Role.CLINIC_MANAGER)
    with runtime_role(), tenant_context(actor.pk, graph.organization_a):
        publish_booking_profile(
            clinic_id=graph.clinic_a,
            code="synthetic-contact",
            description="Synthetic clinic.",
        )


def _withdraw_page(graph: RbacGraph) -> None:
    actor = create_role_actor(graph, UserClinicRole.Role.CLINIC_MANAGER)
    with runtime_role(), tenant_context(actor.pk, graph.organization_a):
        profile = PublicBookingProfile.objects.get(clinic_id=graph.clinic_a)
        profile.active = False
        profile.save(update_fields=["active"])


def test_contact_belongs_to_the_live_sessions_clinic_only(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    grant = active_grant(rbac_graph, world)
    _publish_contact(rbac_graph, email=EMAIL)
    with runtime_role(), patient_session_context(world.session_id):
        assert clinic_contact() == CONTACT
        # Naming a clinic never borrows the session: its page is not published.
        assert clinic_contact(clinic_id=rbac_graph.clinic_a) is None
        assert clinic_contact(clinic_id=rbac_graph.clinic_b) is None
        switch_delegate(clinic_id=rbac_graph.clinic_a, grant_id=grant.grant_id)
    with runtime_role(), patient_session_context(world.session_id):
        assert clinic_contact() == CONTACT

    with runtime_role():
        assert clinic_contact() is None
        with patient_session_context(uuid4()):
            assert clinic_contact() is None
    for role in UserClinicRole.Role:
        actor = create_role_actor(rbac_graph, role)
        with runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
            assert clinic_contact() is None, role
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT set_config('app.current_patient_session', %s, true)",
                    [str(world.session_id)],
                )
            assert clinic_contact() is None, role
    with runtime_role():
        end_patient_session(world.session_id)
    with runtime_role(), patient_session_context(world.session_id):
        assert clinic_contact() is None


def test_expired_representation_does_not_name_the_clinic_contact(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    grant = active_grant(rbac_graph, world)
    _publish_contact(rbac_graph, email=EMAIL)
    _publish_page(rbac_graph)
    client = _patient_client(world.session_id)
    with runtime_role(), patient_session_context(world.session_id):
        switch_delegate(clinic_id=rbac_graph.clinic_a, grant_id=grant.grant_id)
    with runtime_role():
        active = client.get("/patient/")
    assert PHONE in active.content.decode()
    assert EMAIL in active.content.decode()
    with delegate_clock(world.deadline), runtime_role():
        expired = client.get("/patient/")
    assert expired.status_code == 403
    assert gettext("Representation access expired").encode() in expired.content
    assert PHONE not in expired.content.decode()
    assert EMAIL not in expired.content.decode()


def test_only_the_newest_contact_counts_and_a_withdrawn_one_is_gone(
    rbac_graph: RbacGraph,
) -> None:
    _publish_page(rbac_graph)
    _publish_contact(rbac_graph, phone="+551133334444", email=EMAIL)
    _publish_contact(rbac_graph)
    with runtime_role():
        contact = clinic_contact(clinic_id=rbac_graph.clinic_a)
        assert contact == ClinicContact(phone=PHONE, email="")
    _publish_contact(rbac_graph, phone="")
    with runtime_role():
        assert clinic_contact(clinic_id=rbac_graph.clinic_a) is None
    _publish_contact(rbac_graph)
    _withdraw_page(rbac_graph)
    with runtime_role():
        assert clinic_contact(clinic_id=rbac_graph.clinic_a) is None


def test_entrance_tells_unknown_unpublished_and_contactless_clinics_apart_nowhere(
    rbac_graph: RbacGraph,
) -> None:
    def visit(clinic: UUID) -> tuple[object, ...]:
        """Everything a stranger can compare, without their input and form token."""
        address = f"/patient/access/{clinic}/"
        seen: list[object] = []
        with runtime_role():
            for body in (None, {"code": "bogus-code"}):
                client = Client()
                with CaptureQueriesContext(connection) as queries:
                    page = (
                        client.get(address)
                        if body is None
                        else client.post(address, body)
                    )
                seen += [
                    page.status_code,
                    _refusal(page.content.decode(), "bogus-code", clinic),
                    {
                        name: value
                        for name, value in page.headers.items()
                        if name != "X-Request-ID"
                    },
                    [
                        query["sql"].replace(clinic.hex, "").replace(str(clinic), "")
                        for query in queries
                    ],
                ]
        return tuple(seen)

    unknown = visit(uuid4())
    assert visit(rbac_graph.clinic_a) == unknown
    _publish_contact(rbac_graph, email=EMAIL)
    assert visit(rbac_graph.clinic_a) == unknown
    _publish_page(rbac_graph)
    published = visit(rbac_graph.clinic_a)
    assert published != unknown
    for page in (published[1], published[5]):
        assert isinstance(page, str)
        assert f'href="tel:{PHONE}"' in page
        assert "(11) 99999-0000" in page
        assert f'href="mailto:{EMAIL}"' in page
    _publish_contact(rbac_graph, phone="")
    assert visit(rbac_graph.clinic_a) == unknown
    _publish_contact(rbac_graph, email=EMAIL)
    _withdraw_page(rbac_graph)
    assert visit(rbac_graph.clinic_a) == unknown


def test_public_booking_entrance_shows_the_chosen_clinics_contact(
    rbac_graph: RbacGraph,
) -> None:
    _publish_page(rbac_graph)
    client = Client()
    with runtime_role():
        client.post("/book/", {"action": "select", "clinic_code": "synthetic-contact"})
        before = client.get("/book/access/").content.decode()
    assert "tel:" not in before
    assert gettext("Need a new code? Talk to the clinic.") not in before
    _publish_contact(rbac_graph)
    with runtime_role():
        for page in (
            client.get("/book/access/"),
            client.post("/book/access/", {"code": "bogus-code"}),
        ):
            assert f'href="tel:{PHONE}"' in page.content.decode()
            assert "mailto:" not in page.content.decode()


def test_portal_and_sign_out_say_whom_to_call(rbac_graph: RbacGraph) -> None:
    access = _seed_patients(rbac_graph)
    _, secret = _issue(rbac_graph, access.enrollment_id)
    session = _redeem(rbac_graph.clinic_a, secret)
    assert session is not None
    client = _patient_client(session)
    with (
        runtime_role(),
        tenant_context(rbac_graph.clinic_admin, rbac_graph.organization_a),
    ):
        configuration(rbac_graph.clinic_b, contact_phone="+552133334444")
    with runtime_role(), patient_session_context(session):
        assert clinic_contact() is None
    with runtime_role():
        without = client.get("/patient/").content.decode()
    assert escape(FALLBACK) in without
    assert "data-clinic-phone" not in without
    assert "data-clinic-email" not in without

    _publish_contact(rbac_graph)
    with runtime_role(), patient_session_context(session):
        assert clinic_contact() == ClinicContact(phone=PHONE, email="")
        with transaction.atomic(), connection.cursor() as cursor:
            with pytest.raises(DatabaseError):
                cursor.execute("SELECT 1/0")
            assert clinic_contact() is None
            transaction.set_rollback(True)
        assert clinic_contact() is not None
    _publish_contact(rbac_graph, email=EMAIL)
    with runtime_role():
        home = client.get("/patient/").content.decode()
        gate = client.post("/patient/logout/").content.decode()
        ended = client.get("/patient/")
    for page in (home, gate):
        assert page.count(f'href="tel:{PHONE}"') == 1
        assert gettext("Call %(phone)s") % {"phone": "(11) 99999-0000"} in page
        assert f'href="mailto:{EMAIL}"' in page
        assert 'href="tel:192"' in page
        assert escape(FALLBACK) not in page
    assert ended.status_code == 403
    assert escape(FALLBACK) in ended.content.decode()
    assert "data-clinic-phone" not in ended.content.decode()


def test_reception_message_carries_the_phone_when_there_is_one(
    rbac_graph: RbacGraph,
) -> None:
    access = _seed_patients(rbac_graph)
    receptionist = create_receptionist(rbac_graph)
    staff = Client()
    address = f"/intake/clinics/{rbac_graph.clinic_a}/access/"

    def message() -> str:
        with runtime_role():
            page = staff.post(
                address,
                {"action": "issue", "enrollment_id": str(access.enrollment_id)},
            ).content.decode()
        return page.split('id="patient-message"', 1)[1].split("</p>", 1)[0]

    with runtime_role():
        assert staff.login(username=receptionist.username, password=OTP_RAW_CREDENTIAL)
    assert "Dúvidas?" not in message()
    _publish_contact(rbac_graph, phone="", email=EMAIL)
    assert "Dúvidas?" not in message()
    _publish_contact(rbac_graph)
    assert message().endswith("\nDúvidas? Ligue para (11) 99999-0000.")


def test_brazilian_numbers_are_written_as_people_write_them() -> None:
    for stored, written in (
        ("+5511999990000", "(11) 99999-0000"),
        ("+551133334444", "(11) 3333-4444"),
        ("+558001234567", "+558001234567"),
        ("+351211234567", "+351211234567"),
        ("", ""),
    ):
        assert ClinicContact(phone=stored, email="").phone_label == written


def _staff_client(user_id: UUID) -> Client:
    user = User.objects.get(pk=user_id)
    device = create_totp_device(user.pk, confirmed=True)
    client = Client()
    with runtime_role():
        client.force_login(user)
        with fixed_otp_time():
            response = client.post(
                "/auth/verify/",
                {
                    "otp_device": device.persistent_id,
                    "otp_token": token_for(device),
                    "next": "/auth/protected/",
                },
            )
    assert response.status_code == 302
    return client


def test_delegate_options_list_only_active_verified_grants_of_the_original_identity(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    with runtime_role(), patient_session_context(world.session_id):
        assert delegate_options() == ()
    grant = active_grant(rbac_graph, world)
    with owner_context(rbac_graph.organization_a):
        represented = PatientClinicEnrollment.objects.get(
            pk=world.notes.enrollment_id
        ).patient
        name = Patient.objects.get(pk=represented.pk).full_name
    with runtime_role(), patient_session_context(world.session_id):
        (option,) = delegate_options()
        assert (option.grant_id, option.patient_name, option.current) == (
            grant.grant_id,
            name,
            False,
        )
        switch_delegate(clinic_id=rbac_graph.clinic_a, grant_id=grant.grant_id)
    with runtime_role(), patient_session_context(world.session_id):
        assert [(row.grant_id, row.current) for row in delegate_options()] == [
            (grant.grant_id, True)
        ]
    _, secret = _issue(rbac_graph, world.notes.enrollment_id)
    own = _redeem(rbac_graph.clinic_a, secret)
    assert own is not None
    with runtime_role(), patient_session_context(own):
        assert delegate_options() == ()
    with (
        runtime_role(),
        tenant_context(rbac_graph.physician, rbac_graph.organization_a),
    ):
        assert delegate_options() == ()
    with runtime_role(), patient_session_context(world.session_id):
        switch_delegate(clinic_id=rbac_graph.clinic_a, grant_id=None)
    with permission_context(rbac_graph, world.verifier_id):
        revoke(
            clinic_id=rbac_graph.clinic_a,
            grant_id=grant.grant_id,
            expected_revision=grant.revision,
        )
    with runtime_role(), patient_session_context(world.session_id):
        assert delegate_options() == ()


def test_channel_preferences_summarize_channels_without_destinations(
    rbac_graph: RbacGraph,
) -> None:
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_a),
    ):
        enrollment = services.create_patient(
            clinic_id=rbac_graph.clinic_a,
            full_name="Paciente Sintetico Canais",
            birth_date=date(1990, 1, 1),
            idempotency_key=uuid4(),
        ).enrollment.pk
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_a),
    ):
        services.save_contact_destination(
            clinic_id=rbac_graph.clinic_a,
            enrollment_id=enrollment,
            channel="email",
            destination="paciente-sintetico-canais@example.invalid",
            expected_version=None,
        )
        services.verify_contact(
            clinic_id=rbac_graph.clinic_a,
            enrollment_id=enrollment,
            channel="email",
            expected_version=1,
        )
        services.set_purpose_channel(
            clinic_id=rbac_graph.clinic_a,
            enrollment_id=enrollment,
            purpose="appointment_reminder",
            channel="email",
        )
    _, secret = _issue(rbac_graph, enrollment)
    session = _redeem(rbac_graph.clinic_a, secret)
    assert session is not None
    with runtime_role(), patient_session_context(session):
        rows = channel_preferences()
    assert [(row.purpose, row.channel, row.opted_in, row.verified) for row in rows] == [
        ("appointment_reminder", "email", True, True)
    ]
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_a),
    ):
        assert channel_preferences() == ()
    client = _patient_client(session)
    with runtime_role():
        page = client.get("/patient/preferences/")
    assert page.status_code == 200
    assert b'data-channel-preference="appointment_reminder:email"' in page.content
    assert b"paciente-sintetico-canais" not in page.content


def test_display_choices_stay_in_the_server_session_and_refusals_change_nothing(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    client = _patient_client(world.session_id)
    with runtime_role():
        page = client.get("/patient/preferences/")
        owner = page.context["request"].portal_owner
        saved = client.post(
            "/patient/preferences/",
            {
                "action": "display",
                "text_size": "large",
                "contrast": "high",
                "form_owner": owner,
            },
        )
        home = client.get("/patient/")
        invalid = client.post(
            "/patient/preferences/",
            {
                "action": "display",
                "text_size": "huge",
                "contrast": "high",
                "form_owner": owner,
            },
        )
        refusals = [
            client.post("/patient/preferences/", {**body, "form_owner": owner})
            for body in ({"action": "erase"}, {"action": "push", "enable": "1"})
        ]
    assert page.status_code == 200
    assert b"data-push-unavailable" in page.content
    assert b"clinic-os-portal-large-text.css" not in page.content
    assert saved.status_code == 200
    assert client.session[PORTAL_DISPLAY_KEY] == {
        "text_size": "large",
        "contrast": "high",
    }
    assert b"clinic-os-portal-large-text.css" in home.content
    assert b"clinic-os-portal-contrast.css" in home.content
    assert invalid.status_code == 400
    assert client.session[PORTAL_DISPLAY_KEY]["text_size"] == "large"
    assert [response.status_code for response in refusals] == [403, 403]
    assert refusals[0].content == refusals[1].content
    assert all("Set-Cookie" not in response.headers for response in refusals)


def test_rollback_flag_serves_the_retained_v1_home_and_destinations(
    rbac_graph: RbacGraph, tmp_path: Path, settings: SettingsWrapper
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    _, secret = _issue(rbac_graph, world.notes.enrollment_id)
    session = _redeem(rbac_graph.clinic_a, secret)
    assert session is not None
    client = _patient_client(session)
    # The destinations that existed before portal v2 keep their v1 bytes.
    paths = (
        "/patient/",
        *(
            reverse(destination.url_name)
            for destination in DESTINATIONS
            if destination.key
            not in {"results", "messages", "preferences", "data-requests"}
        ),
    )
    with runtime_role():
        current = [client.get(path) for path in paths]
    settings.PATIENT_PORTAL_V2 = False
    with runtime_role():
        rollback = [client.get(path) for path in paths]
    assert [response.status_code for response in current + rollback] == [200] * (
        2 * len(paths)
    )
    assert b"data-portal-home" in current[0].content
    for response in (current[0], rollback[0]):
        assert response.context["patient_timezone"] == "America/Sao_Paulo"
        notice = gettext("Times are shown in Brasília time.")
        assert notice.encode() not in response.content
    assert all(b"data-portal-back" in response.content for response in current[1:])
    assert rollback[0].templates[0].name == "intake/patient_home_v1.html"
    assert b"data-portal-home" not in rollback[0].content
    assert b'id="patient-name"' in rollback[0].content
    for response in rollback:
        assert b"data-portal-back" not in response.content
        assert b"data-portal-help" not in response.content
        assert b"clinic-os-portal.css" not in response.content


def test_delegate_without_booking_sees_labelled_times_but_not_on_denial(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    grant = active_grant(rbac_graph, world, operations=("enrollment_view", "records"))
    with runtime_role(), patient_session_context(world.session_id):
        switch_delegate(clinic_id=rbac_graph.clinic_a, grant_id=grant.grant_id)
    client = _patient_client(world.session_id)
    notice = gettext("Times are shown in Brasília time.").encode()
    with runtime_role():
        with CaptureQueriesContext(connection) as home_queries:
            home = client.get("/patient/")
        with CaptureQueriesContext(connection) as preference_queries:
            preferences = client.get("/patient/preferences/")
        # One of them reads the clinic's contact for "Talk to a person".
        assert len(home_queries) == 17
        assert len(preference_queries) == 16
        assert home.status_code == 200
        assert home.context["patient_timezone"] == ""
        assert notice not in home.content
        end = home.context["overview"].expires_at
        with patch.object(views, "timezone") as clock:
            clock.now.return_value = end - timedelta(minutes=10)
            warning = client.get("/patient/")
        assert warning.status_code == 200
        assert warning.context["patient_timezone"] == ""
        assert warning.content.count(notice) == 1
        deadline = warning.content.split("Seu acesso termina às".encode())[1]
        assert b"<br>" + notice in deadline.split(b"</p>")[0]
        for response in (
            preferences,
            client.get("/patient/records/"),
            client.get("/patient/documents/"),
        ):
            assert response.status_code == 200
            assert response.context["patient_timezone"] == ""
            assert response.content.count(notice) == 1
        denied = client.get(reverse("intake:questionnaires"))
    assert denied.status_code == 403
    assert "patient_timezone" not in denied.context
    assert notice not in denied.content


def test_switch_refuses_a_previous_portals_forms(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    client = _patient_client(world.session_id)
    with runtime_role():
        alone = client.get("/patient/appointments/")
        assert not alone.context["request"].booking_name
    grant = active_grant(rbac_graph, world)
    key = str(uuid4())
    with runtime_role():
        owner = client.get("/patient/appointments/").context["request"].portal_owner
        form = {
            "form_owner": owner,
            "action": "submit",
            "kind": "correction",
            "details": "Correção sintética",
            "idempotency_key": key,
        }
        switch = client.post(
            "/patient/delegation/switch/",
            {"clinic_id": str(rbac_graph.clinic_a), "grant_id": str(grant.grant_id)},
        )
        assert switch.status_code == 302
        page = client.get("/patient/appointments/")
        assert page.context["request"].portal_owner != owner
        assert page.context["request"].booking_name
        stale = client.post("/patient/data-requests/", form)
        assert stale.status_code == 403
        assert stale["X-Form-Changed"] == "1"
        assert form["details"] not in stale.content.decode()
        assert (
            client.post(
                "/patient/preferences/",
                {
                    "form_owner": owner,
                    "action": "display",
                    "text_size": "large",
                    "contrast": "high",
                },
            ).status_code
            == 403
        )
        assert PORTAL_DISPLAY_KEY not in client.session
    with owner_context(rbac_graph.organization_a):
        assert not DataSubjectRequest.objects.filter(idempotency_key=key).exists()


def test_home_offers_the_switcher_only_for_verified_active_grants(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    client = _patient_client(world.session_id)
    with runtime_role():
        before = client.get("/patient/")
    assert before.status_code == 200
    assert b"data-portal-switch" not in before.content
    grant = active_grant(rbac_graph, world)
    with runtime_role():
        after = client.get("/patient/")
        switched = client.post(
            "/patient/delegation/switch/",
            {"clinic_id": str(rbac_graph.clinic_a), "grant_id": str(grant.grant_id)},
        )
        acting = client.get("/patient/")
        returned = client.post(
            "/patient/delegation/switch/",
            {"clinic_id": str(rbac_graph.clinic_a), "grant_id": ""},
            follow=True,
        )
    assert b"data-portal-switch" in after.content
    assert f'value="{grant.grant_id}"'.encode() in after.content
    assert switched.status_code == 302
    assert b"data-portal-delegate" in acting.content
    assert b"selected data-portal-switch-option" in acting.content
    represented = acting.context["overview"].patient_name.split()[0]
    assert f"Portal de {represented}</h1>".encode() in acting.content
    assert "Olá,".encode() not in acting.content
    assert b"data-portal-delegate" not in returned.content
    for page in (before, after, returned):
        assert "Olá, Ana</h1>".encode() in page.content


@pytest.mark.parametrize(
    ("social", "first"),
    [("Ariel Sintética", "Ariel"), ("Sol", "Sol"), ("da Luz", "da")],
    ids=("social", "single", "particle"),
)
def test_greeting_uses_only_the_displayed_name(
    rbac_graph: RbacGraph, social: str, first: str
) -> None:
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_a),
    ):
        outcome = services.register_patient(
            clinic_id=rbac_graph.clinic_a,
            idempotency_key=uuid4(),
            legal_name="Registro Sintético",
            social_name=social,
            birth_date=date(1990, 1, 1),
        )
    _, secret = _issue(rbac_graph, outcome.registration.enrollment.pk)
    session = _redeem(rbac_graph.clinic_a, secret)
    assert session is not None
    client = _patient_client(session)
    with runtime_role():
        html = client.get("/patient/").content.decode()
    assert f"Olá, {first}</h1>" in html
    assert f'id="patient-name">{social}<' in html
    assert "Registro Sintético" not in html
    assert first not in html.split("<title>")[1].split("</title>")[0]


def test_session_facts_move_and_only_the_final_quarter_hour_warns(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    client = _patient_client(world.session_id)
    with runtime_role(), patient_session_context(world.session_id):
        overview = patient_session_overview()
    assert overview is not None
    end = datetime(2031, 5, 7, 3, 5, tzinfo=UTC)
    log = reverse("identity:patient-access-log")
    with runtime_role():
        with CaptureQueriesContext(connection) as home_queries:
            home = client.get("/patient/")
        with CaptureQueriesContext(connection) as preference_queries:
            preferences = client.get("/patient/preferences/")
    assert len(home_queries) == 25
    # One display lookup, then the appointments service revalidates the session.
    assert sum("patient_booking_scope()" in q["sql"] for q in home_queries) == 2
    assert len(preference_queries) == 18
    for fact in (
        log,
        gettext("Enrolled"),
        gettext("Session ends"),
        "portal-switch-hint",
    ):
        assert fact.encode() not in home.content
        assert fact.encode() in preferences.content
    assert preferences.context["overview"].session_id == overview.session_id
    assert preferences.context["patient_timezone"] == "America/Sao_Paulo"
    with (
        runtime_role(),
        patch.object(
            views,
            "patient_session_overview",
            return_value=replace(overview, expires_at=end),
        ),
        patch.object(views, "timezone") as clock,
    ):
        for minutes, visible in ((16, False), (15, True), (10, True), (0, False)):
            clock.now.return_value = end - timedelta(minutes=minutes)
            html = client.get("/patient/").content.decode()
            assert ("Seu acesso termina às 00:05" in html) is visible
            if minutes == 10:
                assert "07/05/2031" in html


def test_next_visit_skips_cancelled_and_started_visits(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    client = _patient_client(world.session_id)
    now = datetime(2031, 5, 7, 12, tzinfo=UTC)
    visits = [
        Appointment(start_at=now + timedelta(hours=offset), status=status)
        for offset, status in enumerate(
            ("scheduled", "in_progress", "cancelled", "requested", "scheduled"), -1
        )
    ]
    with (
        runtime_role(),
        patch.object(portal, "timezone") as clock,
        patch.object(portal, "patient_appointments", return_value=visits),
    ):
        clock.now.return_value = now
        page = client.get("/patient/")
        visits.clear()
        empty = client.get("/patient/")
    assert b'datetime="2031-05-07T11:00">11:00</time>' in page.content
    assert b'data-visit-state="requested"' in page.content
    warning = gettext("The clinic still has to confirm this time.")
    assert warning.encode() in page.content
    assert b"data-portal-next" not in empty.content
    assert gettext("Book an appointment").encode() in empty.content


def test_staff_queue_admits_privacy_staff_and_hides_requests_from_others(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    with runtime_role(), patient_session_context(world.session_id):
        receipt = submit_data_subject_request(
            clinic_id=rbac_graph.clinic_a,
            kind="correction",
            details="Sintetico: telefone antigo no cadastro",
            purpose="",
            idempotency_key=uuid4(),
        )
    manager, _ = permission_actor(rbac_graph, "clinic_manager")
    url = f"/intake/clinics/{rbac_graph.clinic_a}/data-requests/"
    allowed = _staff_client(manager)
    with runtime_role():
        page = allowed.get(url)
        started = allowed.post(
            url,
            {
                "action": "start",
                "request_id": str(receipt.request_id),
                "expected_revision": "1",
            },
        )
        stale = allowed.post(
            url,
            {
                "action": "start",
                "request_id": str(receipt.request_id),
                "expected_revision": "1",
            },
        )
    assert page.status_code == 200
    assert b'data-staff-request-state="received"' in page.content
    assert b"telefone antigo" in page.content
    assert started.status_code == 302
    assert stale.status_code == 409
    for role in ("receptionist", "physician", "finance"):
        actor, _ = permission_actor(rbac_graph, role)
        refused = _staff_client(actor)
        with runtime_role():
            responses = [
                refused.get(url),
                refused.post(
                    url,
                    {
                        "action": "fulfill",
                        "request_id": str(receipt.request_id),
                        "expected_revision": "2",
                    },
                ),
            ]
        assert [response.status_code for response in responses] == [404, 404], role
        assert all(b"telefone antigo" not in response.content for response in responses)


def test_staff_queue_refuses_unknown_actions_and_unlisted_reasons_in_place(
    rbac_graph: RbacGraph, tmp_path: Path
) -> None:
    world = delegate_world(rbac_graph, tmp_path)
    with runtime_role(), patient_session_context(world.session_id):
        receipt = submit_data_subject_request(
            clinic_id=rbac_graph.clinic_a,
            kind="correction",
            details="Sintetico: nome social desatualizado",
            purpose="",
            idempotency_key=uuid4(),
        )
    manager, _ = permission_actor(rbac_graph, "clinic_manager")
    url = f"/intake/clinics/{rbac_graph.clinic_a}/data-requests/"
    client = _staff_client(manager)
    body = {"request_id": str(receipt.request_id), "expected_revision": "1"}
    with runtime_role():
        unknown = client.post(url, {**body, "action": "erase"})
        selectors = [
            client.post(url, {**body, "action": "start", "request_id": value})
            for value in (str(uuid4()), "not-a-request")
        ]
        unlisted = client.post(url, {**body, "action": "reject", "reason": "other"})
        page = client.get(url)
    assert [response.status_code for response in (unknown, *selectors)] == [404] * 3
    assert len({response.content for response in (unknown, *selectors)}) == 1
    assert unlisted.status_code == 400
    assert b"data-focus-error" in unlisted.content
    assert b'data-staff-request-state="received"' in page.content
