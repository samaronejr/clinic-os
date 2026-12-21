"""Todo 16: real-role WebAuthn registration, assertion and policy boundaries."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from apps.identity.migrations._passkey_registration_totp_sql import REVERSE_SQL, SQL
from apps.identity.models import Organization, User
from apps.identity.session_inventory import session_hash
from apps.tenancy.db import tenant_context
from django.db import connection, transaction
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

    from django.db.backends.utils import CursorWrapper

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

_GATE = "clinic_app.identity_passkey_registration_allowed(bytea)"
# The reviewed 0037 definition, as ops/db/routine-exceptions.tsv recorded it
# before 0061 replaced the function.
_RELEASED_0037_SHA256 = (
    "b67c6a430bb69509fc9abe618412a355ca1ffac24e1b3bebf87697ac878a6b86"
)
_GATE_CATALOG = (
    "SELECT encode(sha256(convert_to(pg_get_functiondef(p.oid), 'UTF8')), 'hex'), "
    "p.oid, pg_get_userbyid(p.proowner), p.prosecdef, p.proconfig, "
    "ARRAY(SELECT unnest(p.proacl::text[]) ORDER BY 1) "
    "FROM pg_catalog.pg_proc AS p WHERE p.oid = %s::regprocedure"
)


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


def _gate_catalog(cursor: CursorWrapper) -> tuple[object, ...]:
    cursor.execute(_GATE_CATALOG, [_GATE])
    row: tuple[object, ...] | None = cursor.fetchone()
    assert row is not None
    return row


def _enable_passkey_step_up(graph: RbacGraph) -> None:
    with owner_context(graph.organization_a):
        Organization.objects.filter(pk=graph.organization_a).update(
            passkey_step_up_enabled=True
        )


def _password_only_client(
    graph: RbacGraph, user_id: UUID, password: str = RBAC_RAW_CREDENTIAL
) -> Client:
    """Sign in through the real password form only, with no TOTP step."""
    _enable_passkey_step_up(graph)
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


@override_settings(
    WEBAUTHN_RP_ID="testserver",
    WEBAUTHN_ORIGIN="http://testserver",
)
def test_fresh_totp_still_registers_for_privileged_staff_under_passkey_policy(
    rbac_graph: RbacGraph,
) -> None:
    # Given passkey step-up enabled and a privileged session with current TOTP.
    _enable_passkey_step_up(rbac_graph)
    client = verified_client(rbac_graph)
    # When that session starts passkey registration.
    allowed = _registration_allowed(rbac_graph, rbac_graph.clinic_admin, client)
    with runtime_role():
        response = client.post(
            "/auth/passkey/register/begin/",
            {"clinic_id": str(rbac_graph.clinic_b)},
        )
    # Then the actual factor, not the organization policy, admits it.
    assert allowed is True
    assert response.status_code == 200


def test_reverse_restores_the_0037_gate_that_admitted_the_password_only_session(
    rbac_graph: RbacGraph,
) -> None:
    # Given the privileged password-only session 0061 was written to refuse.
    create_totp_device(rbac_graph.clinic_admin, confirmed=True)
    client = _password_only_client(rbac_graph, rbac_graph.clinic_admin)
    digest = session_hash(session_key(client))
    decisions: list[tuple[object, ...] | None] = []
    with transaction.atomic(), connection.cursor() as cursor:
        catalog = [_gate_catalog(cursor)]
        # When the migration's reverse and then its forward SQL are replayed.
        for definition in (REVERSE_SQL, SQL):
            cursor.execute(definition)
            catalog.append(_gate_catalog(cursor))
            cursor.execute("SET LOCAL ROLE clinic_app")
            cursor.execute(
                "SELECT set_config('app.current_user_id', %s, true), "
                "set_config('app.current_tenant', %s, true)",
                [str(rbac_graph.clinic_admin), str(rbac_graph.organization_a)],
            )
            cursor.execute(
                "SELECT clinic_app.identity_passkey_registration_allowed(%s)",
                [digest],
            )
            decisions.append(cursor.fetchone())
            cursor.execute("RESET ROLE")
        transaction.set_rollback(True)
    installed, reversed_, reapplied = catalog
    # Then only the released 0037 text admitted it, and 0061 refuses it again.
    assert decisions == [(True,), (False,)]
    assert reversed_[0] == _RELEASED_0037_SHA256
    assert reapplied == installed
    # The OID, owner, definer, search_path and grants survive both directions.
    assert reversed_[1:] == installed[1:]
    assert installed[2:] == (
        "clinic_resolver",
        True,
        ["search_path=pg_catalog, pg_temp"],
        ["clinic_app=X/clinic_resolver", "clinic_resolver=X/clinic_resolver"],
    )
