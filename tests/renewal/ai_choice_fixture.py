"""The patient's own AI-assistance acceptance in browser fixtures (F5-consent).

Once a clinic has published AI-assistance terms, pending AI output and document
extraction need the patient's acceptance of the current version
(``apps.ai.pending_choice.pending_choice_allows``). Accepting publishes nothing,
so other patients' acceptances stay current, and a clinic that has published no
terms needs none. A served-browser run shares one clinic, so whether terms
exist depends on the flows that ran before.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from apps.consent.models import ConsentPurpose, ConsentText
from apps.consent.services import prepare_acceptance, record_consent
from apps.intake.patient_access import (
    issue_invitation,
    patient_session_context,
    redeem_invitation,
)
from apps.tenancy.db import tenant_context

from identity.permission_support import owner_context
from patient_service_support import runtime_role

if TYPE_CHECKING:
    from uuid import UUID


def accept_current_ai(
    *, organization: UUID, clinic: UUID, inviter: UUID, enrollment: UUID
) -> bool:
    """Accept the clinic's current AI-assistance text as the patient, if any."""
    with owner_context(organization):
        current = (
            ConsentText.objects.filter(
                clinic_id=clinic, purpose=ConsentPurpose.AI_ASSISTANCE
            )
            .order_by("-version")
            .first()
        )
    if current is None:
        return False
    with runtime_role(), tenant_context(inviter, organization):
        invitation = issue_invitation(clinic_id=clinic, enrollment_id=enrollment)
    with runtime_role():
        session = redeem_invitation(clinic, invitation.secret)
    assert session is not None
    with runtime_role(), patient_session_context(session):
        _, offer = prepare_acceptance(text_id=current.pk)
        record_consent(offer=offer, purpose=ConsentPurpose.AI_ASSISTANCE, accepted=True)
    return True
