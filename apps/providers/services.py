"""Runtime read surface of the provider capability registry.

``is_live`` is the single gate every provider-backed code path must ask
before treating a capability as real. It returns True only when ALL THREE
conditions hold:

(i)   the capability's current ``CapabilityVersion`` is in state
      ``activated``;
(ii)  the resolved process data mode equals ``LIVE_DATA_MODE`` — for an
      injected ``environment`` the mapping's value alone, otherwise both
      the ``os.environ`` snapshot and ``settings.CLINIC_DATA_MODE`` must
      agree (``require_data_mode`` validated them at startup);
(iii) ``ops.release.activation.require_live_runtime`` does not raise for
      the SAME immutable environment snapshot that supplied the mode —
      the injected mapping is copied once, so mutating the caller's dict
      mid-call cannot turn the runtime check into its non-live no-op.

Condition (ii) is mandatory and is NOT implied by (iii):
``require_live_runtime`` is a documented no-op outside live mode, so an
``activated`` registry row alone must never report live under the
synthetic suite. The mode check runs first so the gate never touches the
database outside live mode.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from uuid import UUID

from config.settings.contracts import LIVE_DATA_MODE, resolved_data_mode
from django.db import connection
from django.db.models import BooleanField, F, Q
from django.db.models.expressions import RawSQL
from ops.release import profiles
from ops.release.activation import LiveModeHaltedError, require_live_runtime

from apps.providers.models import CapabilityVersion, ProviderCapability

__all__ = ("current_version", "is_live", "patient_capability_status")


def _capability_for(key: str, clinic_id: UUID | None) -> ProviderCapability | None:
    """Select a clinic override or an authorized platform fallback."""
    capabilities = ProviderCapability.objects.select_related("current_version").filter(
        key=key
    )
    if clinic_id is None:
        return capabilities.filter(clinic_id__isnull=True).first()
    if type(clinic_id) is not UUID:
        return None
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        role = cursor.fetchone()
    if role == ("clinic_app",):
        # Check membership in the same snapshot as selection. A hidden
        # override must not be mistaken for absence and enable a default.
        capabilities = capabilities.filter(
            RawSQL(
                "clinic_app.providers_clinic_member(%s)",
                (clinic_id,),
                output_field=BooleanField(),
            )
        )
    elif role != ("clinic_owner",):
        return None
    return (
        capabilities.filter(Q(clinic_id=clinic_id) | Q(clinic_id__isnull=True))
        .order_by(F("clinic_id").asc(nulls_last=True))
        .first()
    )


def current_version(
    key: str, *, clinic_id: UUID | None = None
) -> CapabilityVersion | None:
    """Resolve the current version without granting authority from shared data."""
    capability = _capability_for(key, clinic_id)
    if capability is None:
        return None
    return capability.current_version


def _live_environment(environment: Mapping[str, str] | None) -> dict[str, str] | None:
    if environment is not None and not isinstance(environment, Mapping):
        return None
    # Snapshot the runtime environment ONCE so a caller mutating the
    # injected mapping between the registry read and the runtime check
    # cannot degrade ``require_live_runtime`` into its non-live no-op.
    # Both conditions are evaluated against this same frozen copy.
    runtime_environment = dict(os.environ) if environment is None else dict(environment)
    mode = runtime_environment.get("CLINIC_DATA_MODE")
    # Without injection the process mode comes from settings (validated
    # by require_data_mode at startup); it must agree with the snapshot.
    # ``resolved_data_mode`` fails closed to None when the setting is
    # absent or invalid instead of leaking AttributeError.
    settings_mode = resolved_data_mode() if environment is None else mode
    if mode != LIVE_DATA_MODE or settings_mode != LIVE_DATA_MODE:
        return None
    return runtime_environment


def _state_is_live(
    key: str, state: str | None, runtime_environment: Mapping[str, str]
) -> bool:
    if state != CapabilityVersion.State.ACTIVATED:
        return False
    try:
        require_live_runtime(runtime_environment)
    except LiveModeHaltedError:
        return False
    profile = profiles.PROFILES.get(
        runtime_environment.get(profiles.PROFILE_ENV, profiles.DEFAULT_LIVE_PROFILE)
    )
    return profile is not None and key in profile.providers


def is_live(
    key: str,
    *,
    clinic_id: UUID | None,
    environment: Mapping[str, str] | None = None,
) -> bool:
    """Return True only when the capability may serve real traffic now.

    Fails closed on unknown keys, malformed arguments, non-activated states,
    non-live or absent data modes and halted live runtimes. ``clinic_id``
    requires clinic authority to select an override or fall back to the
    platform row. ``None`` evaluates the platform row directly.
    """
    runtime_environment = _live_environment(environment)
    if runtime_environment is None or (
        clinic_id is not None and type(clinic_id) is not UUID
    ):
        return False
    version = current_version(key, clinic_id=clinic_id)
    return version is not None and _state_is_live(
        key, version.state, runtime_environment
    )


def patient_capability_status() -> tuple[tuple[str, str, bool], ...]:
    """Project only key, state and live status for the current patient session."""
    runtime_environment = _live_environment(None)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT capability_key, state FROM clinic_app.providers_patient_status() "
            "ORDER BY capability_key"
        )
        return tuple(
            (
                key,
                state or "unregistered",
                runtime_environment is not None
                and _state_is_live(key, state, runtime_environment),
            )
            for key, state in cursor.fetchall()
        )
