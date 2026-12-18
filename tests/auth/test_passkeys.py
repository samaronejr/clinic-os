"""Todo 16: real-role WebAuthn registration, assertion and policy boundaries."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from apps.identity.models import Organization, User
from apps.identity.session_inventory import session_hash
from apps.tenancy.db import tenant_context
from django.db import connection
from django.test import Client, override_settings

from auth.passkey_test_support import SoftwareAuthenticator
from identity.lifecycle_test_support import session_key, verified_client
from identity.permission_support import owner_context
from otp_test_support import (
    OTP_RAW_CREDENTIAL,
    create_receptionist,
    create_totp_device,
    login,
    runtime_role,
)
from rbac_fixtures import RBAC_RAW_CREDENTIAL

if TYPE_CHECKING:
    from uuid import UUID

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


@override_settings(
    WEBAUTHN_RP_ID="testserver",
    WEBAUTHN_ORIGIN="http://testserver",
)
def test_registration_requests_verified_platform_passkey(
    rbac_graph: RbacGraph,
) -> None:
    # Given a staff session with actual, current TOTP verification.
    client = verified_client(rbac_graph)
    # When that user starts registration in their own clinic.
    with runtime_role():
        response = client.post(
            "/auth/passkey/register/begin/",
            {"clinic_id": str(rbac_graph.clinic_b)},
        )
    # Then the ceremony requires user verification, without attestation.
    assert response.status_code == 200
    options = response.json()
    assert options["rp"]["id"] == "testserver"
    assert options["attestation"] == "none"
    assert options["authenticatorSelection"] == {
        "authenticatorAttachment": "platform",
        "residentKey": "required",
        "requireResidentKey": True,
        "userVerification": "required",
    }
    assert "challenge" in options
    assert "no-store" in response.headers["Cache-Control"]


@override_settings(
    WEBAUTHN_RP_ID="testserver",
    WEBAUTHN_ORIGIN="http://testserver",
)
def test_verified_registration_retains_only_public_material_and_encrypted_name(
    rbac_graph: RbacGraph,
) -> None:
    # Given an actual verified staff session and software platform authenticator.
    client = verified_client(rbac_graph)
    authenticator = SoftwareAuthenticator.create()
    with runtime_role():
        begin = client.post(
            "/auth/passkey/register/begin/",
            {"clinic_id": str(rbac_graph.clinic_b)},
        )
        options = begin.json()
        # When the real attestation is submitted through the finish endpoint.
        finish = client.post(
            "/auth/passkey/register/finish/",
            {
                "credential": authenticator.registration(
                    challenge=options["challenge"], rp_id="testserver"
                ),
                "nickname": "Synthetic platform device",
            },
        )
    # Then the stored key is public, scoped and the nickname is not plaintext.
    assert finish.status_code == 201
    with (
        runtime_role(),
        tenant_context(rbac_graph.clinic_admin, rbac_graph.organization_a),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT credential_id, public_key, sign_count, nickname "
            "FROM clinic_app.identity_passkey WHERE user_id = %s",
            [rbac_graph.clinic_admin],
        )
        row = cursor.fetchone()
    assert row is not None
    assert bytes(row[0]) == authenticator.credential_id
    assert len(bytes(row[1])) > 32
    assert row[2] == 0
    assert b"Synthetic platform device" not in bytes(row[3])


def _password_only_client(
    graph: RbacGraph, user_id: UUID, password: str = RBAC_RAW_CREDENTIAL
) -> Client:
    """Sign in through the real password form only, with no TOTP step."""
    with owner_context(graph.organization_a):
        Organization.objects.filter(pk=graph.organization_a).update(
            passkey_step_up_enabled=True
        )
    client = Client()
    username = User.objects.get(pk=user_id).username
    with runtime_role():
        response = login(client, username, password=password)
    assert response.status_code == 302
    assert "active_org_id" in client.session
    return client


def _registration_allowed(graph: RbacGraph, user_id: UUID, client: Client) -> bool:
    with (
        runtime_role(),
        tenant_context(user_id, graph.organization_a),
        connection.cursor() as cursor,
    ):
        cursor.execute(
            "SELECT clinic_app.identity_passkey_registration_allowed(%s)",
            [session_hash(session_key(client))],
        )
        row = cursor.fetchone()
    assert row is not None
    (allowed,) = row
    assert type(allowed) is bool
    return allowed


@override_settings(
    WEBAUTHN_RP_ID="testserver",
    WEBAUTHN_ORIGIN="http://testserver",
)
def test_password_only_privileged_session_cannot_register_under_passkey_policy(
    rbac_graph: RbacGraph,
) -> None:
    # Given a privileged user with confirmed TOTP, passkey step-up enabled,
    # and a fresh session created by the password form alone.
    create_totp_device(rbac_graph.clinic_admin, confirmed=True)
    client = _password_only_client(rbac_graph, rbac_graph.clinic_admin)
    # When that session starts passkey registration.
    allowed = _registration_allowed(rbac_graph, rbac_graph.clinic_admin, client)
    with runtime_role():
        response = client.post(
            "/auth/passkey/register/begin/",
            {"clinic_id": str(rbac_graph.clinic_b)},
        )
    # Then the policy still demands a fresh actual factor first.
    assert allowed is False
    assert response.status_code == 403
    assert response.json() == {"code": "passkey_denied"}


@override_settings(
    WEBAUTHN_RP_ID="testserver",
    WEBAUTHN_ORIGIN="http://testserver",
)
def test_fresh_password_session_still_registers_for_nonprivileged_staff(
    rbac_graph: RbacGraph,
) -> None:
    # Given a nonprivileged receptionist's fresh password-only session.
    receptionist = create_receptionist(rbac_graph)
    client = _password_only_client(rbac_graph, receptionist.pk, OTP_RAW_CREDENTIAL)
    # When that session starts passkey registration in its own clinic.
    allowed = _registration_allowed(rbac_graph, receptionist.pk, client)
    with runtime_role():
        response = client.post(
            "/auth/passkey/register/begin/",
            {"clinic_id": str(rbac_graph.clinic_a)},
        )
    # Then recent primary authentication remains sufficient for that role.
    assert allowed is True
    assert response.status_code == 200
