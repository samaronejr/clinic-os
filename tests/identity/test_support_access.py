"""Customer-approved support never borrows a clinical staff context."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from apps.identity import enterprise_authority as clock
from apps.identity.enterprise_access import (
    GovernanceDeniedError,
    approve_support_access,
    support_diagnostics,
)
from apps.identity.models import SupportAccessGrant
from apps.providers import lifecycle
from django.test import override_settings
from django.utils import timezone

from identity.enterprise_support import enterprise_setup
from identity.permission_support import permission_context
from patient_service_support import runtime_role

if TYPE_CHECKING:
    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


@override_settings(CLINIC_ENTERPRISE_SYNTHETIC=True)
def test_support_is_masked_and_purpose_bound(rbac_graph: RbacGraph) -> None:
    # Given an explicit customer-admin approval under actual recent TOTP.
    setup = enterprise_setup(rbac_graph)
    for key, clinic in (
        ("synthetic_support_local", rbac_graph.clinic_a),
        ("synthetic_support_foreign", rbac_graph.clinic_b),
    ):
        lifecycle.propose_version(
            key,
            clinic_id=clinic,
            version_input=lifecycle.VersionInput(provider="synthetic-not-a-status"),
        )
    with permission_context(rbac_graph, rbac_graph.clinic_admin):
        grant = approve_support_access(
            clinic_id=rbac_graph.clinic_a,
            support_user_id=rbac_graph.clinic_admin,
            purpose="Synthetic integration diagnosis",
            expires_at=timezone.now() + timedelta(minutes=30),
            session_key=setup.session_key,
        )
    # When the named support user opens the allowlisted diagnostic projection.
    with runtime_role():
        result = support_diagnostics(
            clinic_id=rbac_graph.clinic_a,
            grant_id=grant.pk,
            session_key=setup.session_key,
        )
    # Then no identity, patient record or clinical write capability is exposed.
    assert result.masked is True
    assert result.clinical_write is False
    assert result.providers
    assert all(set(row) == {"capability", "state"} for row in result.providers)
    assert {"capability": "synthetic_support_local", "state": "researched"} in (
        result.providers
    )
    assert all(
        row["capability"] != "synthetic_support_foreign" for row in result.providers
    )


@override_settings(CLINIC_ENTERPRISE_SYNTHETIC=True)
def test_jit_expiry_uses_a_clock_not_a_wait(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a short-lived approved grant.
    setup = enterprise_setup(rbac_graph)
    expires = timezone.now() + timedelta(minutes=10)
    with permission_context(rbac_graph, rbac_graph.clinic_admin):
        grant = approve_support_access(
            clinic_id=rbac_graph.clinic_a,
            support_user_id=rbac_graph.clinic_admin,
            purpose="Synthetic diagnostic",
            expires_at=expires,
            session_key=setup.session_key,
        )
    # The same session reads while the grant is current, so only expiry can
    # refuse the read below.
    with runtime_role():
        assert support_diagnostics(
            clinic_id=rbac_graph.clinic_a,
            grant_id=grant.pk,
            session_key=setup.session_key,
        ).masked
    # When the clock reaches the exclusive upper bound.
    monkeypatch.setattr(clock, "utc_now", lambda: expires)
    # Then the same still-valid browser session cannot read through the grant.
    with runtime_role(), pytest.raises(GovernanceDeniedError):
        support_diagnostics(
            clinic_id=rbac_graph.clinic_a,
            grant_id=grant.pk,
            session_key=setup.session_key,
        )


@override_settings(CLINIC_ENTERPRISE_SYNTHETIC=True)
def test_support_grant_requires_a_purpose_and_at_most_four_hours(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a customer admin with real recent TOTP and a frozen service clock,
    # so only the purpose or the expiry can refuse.
    setup = enterprise_setup(rbac_graph)
    now = timezone.now()
    monkeypatch.setattr(clock, "utc_now", lambda: now)

    def approve(purpose: str, expires_at: datetime) -> SupportAccessGrant:
        return approve_support_access(
            clinic_id=rbac_graph.clinic_a,
            support_user_id=rbac_graph.clinic_admin,
            purpose=purpose,
            expires_at=expires_at,
            session_key=setup.session_key,
        )

    with permission_context(rbac_graph, rbac_graph.clinic_admin):
        # When the purpose is blank, or the expiry is past four hours or now,
        # the grant is refused and nothing persists ...
        for purpose, expires_at in (
            ("   ", now + timedelta(hours=1)),
            ("Synthetic diagnostic", now + timedelta(hours=4, microseconds=1)),
            ("Synthetic diagnostic", now),
        ):
            with pytest.raises(GovernanceDeniedError):
                approve(purpose, expires_at)
            assert not SupportAccessGrant.objects.exists()
        # ... while the same approval for exactly four hours is granted.
        granted = approve("Synthetic diagnostic", now + timedelta(hours=4))
    assert granted.expires_at == now + timedelta(hours=4)
