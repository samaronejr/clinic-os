"""Every new form needs browser protection or a reason to permit restoration.

Numbers are one-based form openings in source order (zero for loose fields).
The three alternative portal day forms share one closing tag. A field with an
explicit form owner can also occur outside its form, so check it independently.
"""

from __future__ import annotations

import re
from pathlib import Path

from apps.core.forms import PatientBoundField
from apps.ehr.calculators.catalog import DEFINITIONS
from apps.ehr.forms import AmendmentForm, DraftForm
from apps.ehr.models import ClinicalDocumentVersion, SpecialtyTemplate
from apps.ehr.pack_forms import calculator_form
from apps.scheduling.appointment_forms import (
    AppointmentCancelForm,
    AppointmentRescheduleForm,
)
from apps.scribe.review_forms import ReviewCommand
from django import forms
from django.utils.module_loading import import_string

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
TAG = re.compile(r"<(form|input|select|textarea)\b[^>]*>", re.IGNORECASE)
OFF = ' autocomplete="off"'

# No user input: server selectors and command buttons only. Adding a visible
# control to one of these still requires protecting both it and its owner.
COMMANDS = {
    "ai/brief.html": {1},
    "ai/brief_panel.html": {1, 2, 3},
    "ai/care_coordination.html": {1, 2, 3, 4, 5, 6},
    "ai/decision_fragment.html": {1, 2},
    "ai/front_desk_handoffs.html": {1, 2},
    "ai/revenue_cycle.html": {2, 3, 4},
    "analytics/partials/reports.html": {2, 3, 4},
    "billing/invoice.html": {1, 3},
    "billing/partials/staff_status.html": {1, 2, 3},
    "comms/conversation.html": {1, 3, 4, 5, 6, 8, 9, 14},
    "comms/inbox.html": {1},
    "comms/patient_messages.html": {1},
    "consent/patient.html": {1},
    "consent/receipts.html": {1},
    "core/context_switch.html": {1},
    "crm/manager.html": {1},
    "crm/public.html": {4, 5},
    "ehr/attachments.html": {2, 3, 4},
    "ehr/encounter.html": {1, 6, 7, 9, 10, 11, 12, 13, 14},
    "ehr/history.html": {2, 3},
    "ehr/partials/episodes.html": {1},
    "ehr/specialty_packs.html": {1, 2},
    "ehr/workspace/documents.html": {1},
    "ehr/workspace/forms.html": {1},
    "ehr/workspace/messages.html": {1},
    "ehr/workspace/notes.html": {1, 2, 3, 6},
    "ehr/workspace/specialty.html": {3, 4},
    "ehr/workspace/tab.html": {1},
    "ehr/workspace/timeline.html": {2, 3, 4},
    "identity/emergency.html": {2},
    "identity/patient_access_log.html": {1, 2},
    "includes/components/patient_banner.html": {1},
    "intake/data_requests.html": {2},
    "intake/partials/patient_book_form.html": {1},
    "intake/partials/patient_results.html": {1, 2, 3, 4, 5, 6, 8, 9},
    "intake/patient_access_manage.html": {1, 2},
    "intake/patient_contact_edit.html": {2},
    "intake/patient_contacts.html": {1, 2},
    "intake/patient_demographics.html": {3},
    "intake/patient_duplicates.html": {2, 4},
    "intake/patient_gate.html": {1},
    "intake/patient_home.html": {1},
    "intake/patient_home_v1.html": {1},
    "intake/questionnaire_staff.html": {1},
    "intake/questionnaires.html": {3},
    "orders/patient_results.html": {1},
    "orders/results.html": {1, 2, 4, 7},
    "prescription/clinical_documents.html": {2, 3, 4},
    "prescription/draft.html": {1, 3, 4, 5, 6, 7, 8},
    "prescription/patient_documents.html": {1},
    "prescription/review.html": {1, 2, 3},
    "prescription/signing.html": {1, 2, 3, 4, 5},
    "retention/patient_records.html": {1},
    "retention/status.html": {1, 2, 7, 8, 9},
    "scheduling/agenda.html": {2, 3, 4},
    "scheduling/agenda_grid.html": {1, 3, 4},
    "scheduling/partials/agenda_board_list.html": {1, 2},
    "scheduling/partials/agenda_board_slot.html": {1},
    "scheduling/partials/agenda_grid.html": {1},
    "scheduling/partials/agenda_holds.html": {1},
    "scheduling/partials/patient_times.html": {4},
    "scheduling/partials/patient_visit.html": {1},
    "scheduling/partials/reception_board.html": {4, 8, 9},
    "scheduling/patient_offers.html": {1},
    "scheduling/resource_settings.html": {2},  # Retire a definition.
    "scribe/capture.html": {2},
    "scribe/provenance.html": {1},
    "scribe/transcript.html": {1},
    "teleconsult/clinician.html": {1, 2},
    "teleconsult/partials/clinician_notes.html": {5},
    "teleconsult/partials/clinician_session.html": {1, 2, 3},
    "teleconsult/patient.html": {1},
    "teleconsult/patient_room.html": {1},
    "teleconsult/staff.html": {1, 2},
    "workflows/partials/inbox_board.html": {1, 3, 4, 7, 8},
    "workflows/partials/queue.html": {1, 4, 5, 7},
    "workflows/partials/today_board.html": {1, 2},
    "workflows/runs.html": {2, 3},
    "workflows/urgent_concerns.html": {1, 2},
}
EXCEPTIONS = {
    # Clinic configuration, staff administration, aggregate exports and list filters.
    "ai/agent_settings.html": {1},
    "ai/automations.html": {1},
    "ai/evaluation.html": {1, 2, 3, 4},
    "ai/front_desk_knowledge.html": {1, 2},
    "ai/settings.html": {1},
    "billing/partials/finance_content.html": {2},
    "consent/staff.html": {1, 2},
    "crm/manager.html": {2, 5, 6},
    # Brand, specialty template, consent text and questionnaire definition.
    "identity/clinic_settings.html": {1, 2, 3, 4},
    "identity/governance.html": {1, 2},
    "identity/includes/emergency_reviews.html": {1},
    "identity/onboarding.html": {1, 2},  # Provider review and progress refresh.
    "identity/staff.html": {1, 2, 3, 4, 5},
    "identity/support_diagnostics.html": {1},
    "retention/status.html": {3},
    "scheduling/agenda_grid.html": {2},
    "scheduling/availability_list.html": {1},
    "scheduling/partials/availability_blocks.html": {1},
    "scheduling/partials/reception_board.html": {1},
    "scheduling/resource_settings.html": {3},  # Publish a definition, not booking.
    "workflows/designer.html": {1, 2, 3, 4, 5, 6},
    "workflows/partials/inbox_board.html": {2},
    "workflows/partials/queue.html": {2},
    "workflows/urgent_coverage.html": {1},
    # Authentication, enrollment and the account holder's own preferences.
    "identity/enroll.html": {1, 2},
    "identity/invitation.html": {1},
    "identity/login.html": {1},
    "identity/logout.html": {1},
    "identity/passkeys.html": {1, 2},
    "identity/preferences.html": {1},
    "identity/recovery.html": {1, 2},
    "identity/sessions.html": {1},
    "identity/signup.html": {1},
    "identity/step_up.html": {1},
    "identity/verify.html": {1},
    "includes/passkey.html": {1},
    # Component examples only.
    "identity/showcase.html": {0, 1},
    "identity/showcase/page_parts.html": {0},
    "identity/showcase/primitive_extra.html": {0},
    "includes/components/dialog.html": {1},
    "includes/components/editor.html": {1},
}

# Scripts can change even hidden controls before navigating away.
SCRIPT_VALUES = {
    "core/command.html": {"unsaved"},
    "includes/components/patient_banner.html": {"unsaved"},
    "includes/components/combobox.html": {"{{ name }}_choice"},
    "scheduling/partials/agenda_book_dialog.html": {"day", "idempotency_key"},
    "scheduling/partials/agenda_move_dialog.html": {
        "appointment_id",
        "expected_revision",
        "command_id",
        "duration",
        "day",
        "start",
    },
    "scribe/capture.html": {"command_id", "expected_epoch", "session_id"},
}

PATIENT_FORMS = (
    "apps.analytics.forms.ReportForm",
    "apps.billing.finance_forms.FinanceForm",
    "apps.billing.forms.ChargeForm",
    "apps.billing.forms.SettlementForm",
    "apps.consent.forms.AcceptanceForm",
    "apps.consent.forms.DisclosureForm",
    "apps.consent.forms.ParticipantForm",
    "apps.ehr.attachment_forms.AttachmentUploadForm",
    "apps.ehr.history_forms.HistoryForm",
    "apps.ehr.specialty_forms.ImmunizationForm",
    "apps.ehr.specialty_forms.ProcedureForm",
    "apps.ehr.workspace_forms.MedicationForm",
    "apps.ehr.workspace_forms.ObservationForm",
    "apps.ehr.workspace_forms.VitalsForm",
    "apps.identity.enterprise_forms.EmergencyAccessForm",
    "apps.intake.duplicate_forms.DuplicateReviewForm",
    "apps.intake.duplicate_forms.DuplicateSelectionForm",
    "apps.intake.forms.AddressForm",
    "apps.intake.forms.ContactDestinationForm",
    "apps.intake.forms.DemographicFieldsMixin",
    "apps.intake.forms.DemographicsForm",
    "apps.intake.forms.EmergencyContactForm",
    "apps.intake.forms.EnrollmentForm",
    "apps.intake.forms.IdentifierAddForm",
    "apps.intake.forms.MembershipForm",
    "apps.intake.forms.PatientCreateForm",
    "apps.intake.forms.PatientSearchForm",
    "apps.intake.questionnaire_views.ResponseForm",
    "apps.orders.forms.OrderForm",
    "apps.orders.forms.UploadForm",
    "apps.prescription.document_forms.DocumentContentForm",
    "apps.prescription.forms.PrescriptionDraftForm",
    "apps.prescription.forms.PrescriptionItemForm",
    "apps.retention.forms.DisposalForm",
    "apps.retention.forms.HoldForm",
    "apps.retention.forms.HoldReleaseForm",
    "apps.scheduling.appointment_forms.AppointmentCreateForm",
    "apps.scheduling.waitlist_views.OpeningForm",
    "apps.scheduling.waitlist_views.RequestForm",
    "apps.workflows.designer_forms.RunForm",
    "apps.workflows.forms.CreateTaskForm",
)


def _unprotected(path: Path) -> list[str]:
    name = path.relative_to(TEMPLATES).as_posix()
    text = path.read_text(encoding="utf-8")
    missing = []
    index = 0
    for match in TAG.finditer(text):
        tag = match[0]
        form = match[1].lower() == "form"
        if form:
            index += 1
        if OFF in tag or index in EXCEPTIONS.get(name, set()):
            continue
        if index in COMMANDS.get(name, set()) and (form or 'type="hidden"' in tag):
            continue
        if 'type="hidden"' in tag and not any(
            f'name="{key}"' in tag for key in SCRIPT_VALUES.get(name, set())
        ):
            continue
        missing.append(f"{name}: form {index}, {match[1]}")
    return missing


def test_patient_forms_and_fields_do_not_restore_another_patients_input() -> None:
    missing = [
        item for path in TEMPLATES.rglob("*.html") for item in _unprotected(path)
    ]
    assert not missing, missing
    for dotted in PATIENT_FORMS:
        assert import_string(dotted).bound_field_class is PatientBoundField, dotted

    # Both paths matter: rendering a widget directly and iterating its options.
    form = forms.Form(bound_field_class=PatientBoundField)
    form.fields["answers"] = forms.MultipleChoiceField(
        choices=[("yes", "Yes")], widget=forms.CheckboxSelectMultiple
    )
    assert OFF in str(form["answers"])
    assert OFF in str(form["answers"][0])
    version = ClinicalDocumentVersion(template=SpecialtyTemplate(), content={})
    for example in (
        DraftForm(version),
        AmendmentForm(),
        AppointmentCancelForm(),
        AppointmentRescheduleForm(),
        ReviewCommand(),
        *(calculator_form(definition) for definition in DEFINITIONS.values()),
    ):
        for field in example.visible_fields():
            if isinstance(example, ReviewCommand) and field.name in {
                "action",
                "decision",
            }:
                continue  # The template renders these as submit buttons.
            assert OFF in str(field), field.name
