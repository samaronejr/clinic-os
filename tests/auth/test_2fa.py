from __future__ import annotations

from typing import TYPE_CHECKING, Literal, assert_never

import pytest
from apps.identity.models import User
from django.test import Client

from otp_test_support import (
    create_receptionist,
    create_totp_device,
    fixed_otp_time,
    get_totp_device,
    login,
    runtime_role,
    token_for,
    totp_device_exists,
)
from rbac_fixtures import RBAC_RAW_CREDENTIAL

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("actor", ["physician", "clinic_admin"])
def test_privileged_user_without_confirmed_totp_is_sent_to_enrollment(
    rbac_graph: RbacGraph,
    actor: Literal["physician", "clinic_admin"],
) -> None:
    client = Client()
    match actor:
        case "physician":
            user_id = rbac_graph.physician
        case "clinic_admin":
            user_id = rbac_graph.clinic_admin
        case unreachable:
            assert_never(unreachable)
    username = User.objects.get(pk=user_id).username

    with runtime_role():
        assert client.login(username=username, password=RBAC_RAW_CREDENTIAL)
        response = client.get("/auth/protected/")

    assert response.status_code == 302
    assert response.headers["Location"].startswith("/auth/enroll/")


def test_enrollment_and_verification_grant_privileged_access(
    rbac_graph: RbacGraph,
) -> None:
    client = Client()
    username = User.objects.get(pk=rbac_graph.physician).username

    with runtime_role():
        assert client.login(
            username=username,
            password=RBAC_RAW_CREDENTIAL,
        )
        enrollment = client.get("/auth/enroll/")
        started = client.post(
            "/auth/enroll/",
            {"action": "start", "next": "/auth/protected/"},
        )
        device = get_totp_device(rbac_graph.physician, confirmed=False)
        with fixed_otp_time():
            confirmation = client.post(
                "/auth/enroll/",
                {
                    "otp_device": device.persistent_id,
                    "otp_token": token_for(device),
                    "next": "/auth/protected/",
                },
            )
        protected = client.get("/auth/protected/")

    confirmed_device = get_totp_device(rbac_graph.physician, confirmed=True)
    assert enrollment.status_code == 200
    assert b"data:image/png;base64," not in enrollment.content
    assert started.status_code == 200
    assert b"data:image/png;base64," in started.content
    # The device seed no longer lives in otp_totp_totpdevice.key; it is
    # resolver-held, and no provisioning material leaks into the HTML.
    assert device.key == ""
    assert b"otpauth://" not in started.content
    assert confirmation.status_code == 302
    assert confirmation.headers["Location"] == "/auth/protected/"
    assert confirmed_device.pk == device.pk
    assert protected.status_code == 200


def test_unconfirmed_device_never_satisfies_privileged_enforcement(
    rbac_graph: RbacGraph,
) -> None:
    create_totp_device(rbac_graph.clinic_admin, confirmed=False)
    client = Client()
    username = User.objects.get(pk=rbac_graph.clinic_admin).username

    with runtime_role():
        assert client.login(username=username, password=RBAC_RAW_CREDENTIAL)
        response = client.get("/auth/protected/")

    assert response.status_code == 302
    assert response.headers["Location"].startswith("/auth/enroll/")


def test_nonprivileged_user_reaches_protected_view_without_totp(
    rbac_graph: RbacGraph,
) -> None:
    user = create_receptionist(rbac_graph)
    client = Client()

    with runtime_role():
        response = login(client, user.username)
        protected = client.get("/auth/protected/")

    assert response.status_code == 302
    assert protected.status_code == 200
    assert not totp_device_exists(user.pk, confirmed=True)


def test_login_sets_deterministic_active_organization(
    rbac_graph: RbacGraph,
) -> None:
    user = create_receptionist(rbac_graph)
    client = Client()

    with runtime_role():
        response = login(client, user.username, next_url="")

    assert response.status_code == 302
    assert response.headers["Location"] == "/workspace/"
    assert client.session["active_org_id"] == str(rbac_graph.organization_a)


def test_a_sign_in_without_a_target_asks_for_the_code_then_opens_the_day(
    rbac_graph: RbacGraph,
) -> None:
    device = create_totp_device(rbac_graph.physician, confirmed=True)
    username = User.objects.get(pk=rbac_graph.physician).username
    client = Client()

    with runtime_role(), fixed_otp_time():
        sign_in_page = client.get("/auth/login/")
        signed_in = login(
            client, username, next_url="/workspace/", password=RBAC_RAW_CREDENTIAL
        )
        challenged = client.get(signed_in.headers["Location"])
        code_page = client.get(challenged.headers["Location"])
        verified = client.post(
            "/auth/verify/",
            {
                "otp_device": device.persistent_id,
                "otp_token": token_for(device),
                "next": "/workspace/",
            },
        )
        opened = client.get(verified.headers["Location"])
        day = client.get(opened.headers["Location"])

    # The password alone opens nothing: /workspace/ still asks for the code.
    assert b'name="next" value="/workspace/"' in sign_in_page.content
    assert signed_in.headers["Location"] == "/workspace/"
    assert challenged.status_code == 302
    assert challenged.headers["Location"] == "/auth/verify/?next=%2Fworkspace%2F"
    assert b'name="next" value="/workspace/"' in code_page.content
    assert verified.headers["Location"] == "/workspace/"
    assert opened.status_code == 302
    assert opened.headers["Location"] == f"/clinics/{rbac_graph.clinic_a}/today/"
    assert day.status_code == 200
