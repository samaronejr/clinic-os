from typing import Final

import pytest
from django.db import connection

from infra import (
    analytics_catalog,
    comms_inbox_catalog,
    coordination_catalog,
    crm_catalog,
    duplicate_catalog,
    enterprise_catalog,
    fiscal_catalog,
    front_desk_catalog,
    identity_lifecycle_catalog,
    insurance_catalog,
    interop_catalog,
    inventory_catalog,
    journal_catalog,
    longitudinal_catalog,
    orders_catalog,
    portal_catalog,
    portal_messages_catalog,
    psp_catalog,
    retention_catalog,
    subscriptions_catalog,
)

pytestmark = pytest.mark.django_db(transaction=True)

RECORD_APPROVAL_ARGUMENTS: Final = (
    "requested uuid, approval_id uuid, approval_digest text, snapshot jsonb, "
    "evidence_ref uuid, evidence jsonb, attestation text, session_digest bytea"
)
RESOLVER_TABLE_GRANTS: Final = {
    *crm_catalog.TABLE_GRANTS,
    *interop_catalog.TABLE_GRANTS,
    *analytics_catalog.TABLE_GRANTS,
    *subscriptions_catalog.TABLE_GRANTS,
    *retention_catalog.TABLE_GRANTS,
    *fiscal_catalog.TABLE_GRANTS,
    *insurance_catalog.TABLE_GRANTS,
    *journal_catalog.TABLE_GRANTS,
    *psp_catalog.TABLE_GRANTS,
    *duplicate_catalog.TABLE_GRANTS,
    *enterprise_catalog.TABLE_GRANTS,
    ("intake_patientidentifier", "SELECT"),
    ("scheduling_cliniciandelay", "SELECT"),
    ("scheduling_displaydevice", "SELECT"),
    ("scheduling_queueentry", "SELECT"),
    ("scheduling_roomstatus", "SELECT"),
    ("identity_passkey", "SELECT"),
    *longitudinal_catalog.TABLE_GRANTS,
    ("ai_agentpolicyversion", "SELECT"),
    ("ai_agentrun", "SELECT"),
    ("ai_actionproposal", "SELECT"),
    ("ai_approval", "SELECT"),
    # ai.0012: agent_record_approval is the only vote writer.
    ("ai_approval", "INSERT"),
    ("ai_actionexecution", "SELECT"),
    ("ai_actionreceipt", "SELECT"),
    ("ai_compensation", "SELECT"),
    ("ai_extractionjob", "SELECT"),
    ("ai_extractioncandidate", "SELECT"),
    ("ai_careproposal", "SELECT"),
    ("orders_resultobservation", "INSERT"),
    ("providers_providercapability", "SELECT"),
    ("providers_capabilityversion", "SELECT"),
    ("ai_aiartifact", "SELECT"),
    ("ai_aicircuit", "SELECT"),
    ("ai_aiinvocation", "SELECT"),
    ("ai_gatewayswitch", "SELECT"),
    ("ai_modelconfiguration", "SELECT"),
    ("ai_evaluationprotocol", "SELECT"),
    ("ai_evaluationrun", "SELECT"),
    ("ai_evaluationrating", "SELECT"),
    ("ai_modelchangerequest", "SELECT"),
    *identity_lifecycle_catalog.TABLE_GRANTS,
    ("identity_patientdelegategrant", "SELECT"),
    ("identity_patientdelegategrant", "INSERT"),
    ("billing_invoice", "SELECT"),
    ("billing_invoicerevision", "INSERT"),
    ("billing_invoicerevision", "SELECT"),
    ("billing_paymentevent", "SELECT"),
    ("billing_pixcharge", "SELECT"),
    ("billing_pixoperation", "SELECT"),
    ("billing_receipt", "INSERT"),
    ("billing_receipt", "SELECT"),
    ("billing_settlement", "SELECT"),
    ("comms_appointmentreminder", "INSERT"),
    ("comms_appointmentreminder", "SELECT"),
    ("comms_integrationoperation", "INSERT"),
    ("comms_integrationoperation", "SELECT"),
    ("comms_providermacsecret", "INSERT"),
    ("comms_providermacsecret", "SELECT"),
    ("consent_consentacceptance", "SELECT"),
    ("consent_consentrevocation", "SELECT"),
    ("consent_consenttext", "SELECT"),
    ("consent_noticeversion", "SELECT"),
    ("consent_refusalrecord", "SELECT"),
    ("ehr_allergy", "SELECT"),
    ("ehr_clinicalattachment", "SELECT"),
    ("ehr_clinicaldocument", "SELECT"),
    ("ehr_clinicaldocumentversion", "SELECT"),
    ("ehr_discarded_content", "INSERT"),
    ("ehr_encounter", "SELECT"),
    ("ehr_encounterintakereference", "SELECT"),
    ("ehr_encounteraddendum", "SELECT"),
    ("ehr_episode", "SELECT"),
    ("ehr_historyassessment", "SELECT"),
    ("ehr_problem", "SELECT"),
    ("ehr_specialtytemplate", "SELECT"),
    ("identity_careteammembership", "SELECT"),
    ("identity_professionalregistration", "SELECT"),
    ("identity_physicianprofile", "SELECT"),
    ("identity_rolegrant", "SELECT"),
    ("identity_serviceprincipal", "SELECT"),
    ("identity_serviceprincipalgrant", "SELECT"),
    ("identity_clinic", "SELECT"),
    ("identity_clinicconfiguration", "SELECT"),
    ("identity_organization", "SELECT"),
    ("identity_user", "SELECT"),
    ("identity_userclinicrole", "SELECT"),
    ("intake_patient", "SELECT"),
    ("intake_patientaccessgrant", "SELECT"),
    ("intake_patientchannelpreference", "SELECT"),
    ("intake_patientclinicenrollment", "SELECT"),
    ("intake_patientcontact", "SELECT"),
    ("intake_patientdemographics", "SELECT"),
    ("intake_patientsession", "INSERT"),
    ("intake_patientsession", "SELECT"),
    ("intake_questionnaireevent", "INSERT"),
    ("intake_questionnaireevent", "SELECT"),
    ("intake_questionnaireresponse", "SELECT"),
    ("intake_questionnairetemplate", "SELECT"),
    ("prescription_prescriptiondocument", "SELECT"),
    ("prescription_prescriptiondocumentrelease", "SELECT"),
    ("prescription_prescriptiondocumentrevocation", "SELECT"),
    ("prescription_prescriptiondraft", "SELECT"),
    ("prescription_signaturecallback", "SELECT"),
    ("prescription_signatureoperation", "SELECT"),
    ("prescription_verificationprobe", "DELETE"),
    ("prescription_verificationprobe", "INSERT"),
    ("prescription_verificationprobe", "SELECT"),
    ("prescription_verificationprobe", "UPDATE"),
    ("retention_legalhold", "SELECT"),
    ("retention_recordexport", "SELECT"),
    ("retention_recordrelease", "SELECT"),
    ("retention_retentionpolicy", "SELECT"),
    ("scheduling_absence", "SELECT"),
    ("scheduling_appointment", "SELECT"),
    ("scheduling_appointmentresource", "INSERT"),
    ("scheduling_appointmentresource", "SELECT"),
    ("scheduling_availabilityblock", "SELECT"),
    ("scheduling_availabilitytemplate", "SELECT"),
    ("scheduling_holiday", "SELECT"),
    # Lifecycle v2 (D-9): series reads and DB-owned transition receipts.
    ("scheduling_appointmentseries", "SELECT"),
    ("scheduling_seriesexception", "SELECT"),
    ("scheduling_appointmenttransition", "SELECT"),
    ("scheduling_appointmenttransition", "INSERT"),
    ("scheduling_patientbookingevent", "INSERT"),
    ("scheduling_resource", "SELECT"),
    ("scheduling_servicetype", "SELECT"),
    ("scheduling_waitlistentry", "SELECT"),
    ("scheduling_waitlistoffer", "SELECT"),
    ("providers_capabilityversion", "SELECT"),
    ("scribe_recordingsession", "SELECT"),
    ("scribe_captureepoch", "SELECT"),
    ("scribe_audiochunk", "SELECT"),
    ("scribe_recordingcommand", "SELECT"),
    ("scribe_chunktranscription", "SELECT"),
    ("scribe_transcriptversion", "SELECT"),
    ("scribe_transcriptsegment", "SELECT"),
    ("scribe_aidraft", "SELECT"),
    ("scribe_draftsectionsuggestion", "SELECT"),
    ("scribe_draftactionproposal", "SELECT"),
    ("scribe_reviewdecision", "SELECT"),
    ("providers_providercapability", "SELECT"),
    ("teleconsult_teleconsultcredential", "SELECT"),
    ("teleconsult_teleconsultevent", "INSERT"),
    ("teleconsult_teleconsultevent", "SELECT"),
    ("teleconsult_teleconsultroom", "SELECT"),
    ("teleconsult_teleconsultsession", "SELECT"),
    ("workflows_task", "SELECT"),
    ("workflows_workflowdefinitionversion", "SELECT"),
    ("workflows_workflowrun", "SELECT"),
    ("workflows_workflowstep", "SELECT"),
    # Plan item 52.
    ("workflows_careplan", "SELECT"),
    ("workflows_careaction", "SELECT"),
    ("workflows_referral", "SELECT"),
    ("workflows_recall", "SELECT"),
    ("workflows_proassignment", "SELECT"),
    ("workflows_prooccurrence", "SELECT"),
    ("workflows_carerefusal", "SELECT"),
    ("workflows_carerefusal", "INSERT"),
    # Plan item 30.
    ("ehr_specialtypack", "SELECT"),
    ("ehr_specialtyentry", "SELECT"),
    *orders_catalog.TABLE_GRANTS,
    *portal_catalog.TABLE_GRANTS,
    *comms_inbox_catalog.TABLE_GRANTS,
    *portal_messages_catalog.TABLE_GRANTS,
    *front_desk_catalog.TABLE_GRANTS,
    *coordination_catalog.TABLE_GRANTS,
    *inventory_catalog.TABLE_GRANTS,
}
RESOLVER_COLUMN_GRANTS: Final = {
    ("ai_aiinvocation", "effect_xid", "UPDATE"),
    ("ai_actionproposal", "source_xid", "UPDATE"),
    *analytics_catalog.COLUMN_GRANTS,
    *subscriptions_catalog.COLUMN_GRANTS,
    ("ai_evaluationrun", "status", "UPDATE"),
    ("ai_evaluationrun", "finished_at", "UPDATE"),
    ("ai_evaluationrun", "sample_results", "UPDATE"),
    ("ai_evaluationrun", "automatic_failures", "UPDATE"),
    ("ai_evaluationrun", "scored_at", "UPDATE"),
    *retention_catalog.COLUMN_GRANTS,
    *portal_catalog.COLUMN_GRANTS,
    ("ai_extractioncandidate", "status", "UPDATE"),
    ("ai_extractioncandidate", "observation_id", "UPDATE"),
    ("ai_extractioncandidate", "reviewed_by_id", "UPDATE"),
    ("ai_extractioncandidate", "reviewed_at", "UPDATE"),
    *inventory_catalog.COLUMN_GRANTS,
    *interop_catalog.COLUMN_GRANTS,
    *insurance_catalog.COLUMN_GRANTS,
    *journal_catalog.COLUMN_GRANTS,
    *duplicate_catalog.COLUMN_GRANTS,
    ("ehr_drafteditstate", "version_id", "SELECT"),
    ("ehr_drafteditstate", "section_edit_epochs", "SELECT"),
    ("consent_aiusedisclosure", "encounter_id", "SELECT"),
    ("consent_aiusedisclosure", "clinic_id", "SELECT"),
    ("consent_aiusedisclosure", "organization_id", "SELECT"),
    ("consent_aiusedisclosure", "patient_id", "SELECT"),
    ("consent_aiusedisclosure", "informed", "SELECT"),
    ("consent_aiusedisclosure", "refused", "SELECT"),
    *enterprise_catalog.COLUMN_GRANTS,
    ("identity_organization", "passkey_step_up_enabled", "UPDATE"),
    ("identity_passkey", "last_used", "UPDATE"),
    ("identity_passkey", "removed_at", "UPDATE"),
    ("identity_passkey", "sign_count", "UPDATE"),
    *longitudinal_catalog.COLUMN_GRANTS,
    ("teleconsult_teleconsultroom", "recording_enabled", "UPDATE"),
    ("teleconsult_teleconsultroom", "transcription_enabled", "UPDATE"),
    *identity_lifecycle_catalog.COLUMN_GRANTS,
    ("identity_patientdelegategrant", "state", "UPDATE"),
    ("identity_patientdelegategrant", "revision", "UPDATE"),
    ("identity_patientdelegategrant", "verified_by_id", "UPDATE"),
    ("identity_patientdelegategrant", "verified_at", "UPDATE"),
    ("identity_patientdelegategrant", "activated_at", "UPDATE"),
    ("identity_patientdelegategrant", "revoked_at", "UPDATE"),
    ("intake_patientsession", "acting_for_enrollment_id", "UPDATE"),
    ("intake_patientsession", "delegate_grant_id", "UPDATE"),
    ("billing_invoice", "state", "UPDATE"),
    ("comms_inboundevent", "delivery_state", "SELECT"),
    ("comms_provideraccount", "id", "SELECT"),
    ("comms_inboundevent", "operation_id", "SELECT"),
    ("comms_integrationoperation", "attempt_sequence", "UPDATE"),
    ("comms_integrationoperation", "last_error", "UPDATE"),
    ("comms_integrationoperation", "provider_reference", "UPDATE"),
    ("comms_integrationoperation", "send_permit", "UPDATE"),
    ("comms_integrationoperation", "send_permit_claim", "UPDATE"),
    ("comms_integrationoperation", "status", "UPDATE"),
    ("comms_integrationoperation", "updated_at", "UPDATE"),
    ("identity_user", "id", "SELECT"),
    ("identity_user", "username", "SELECT"),
    ("identity_clinic", "id", "UPDATE"),
    ("intake_patientaccessgrant", "consumed_at", "UPDATE"),
    ("intake_patientsession", "idle_expires_at", "UPDATE"),
    ("intake_patientsession", "revoked_at", "UPDATE"),
    ("scheduling_appointmentresource", "end_at", "UPDATE"),
    ("scheduling_appointmentresource", "occupied", "UPDATE"),
    ("scheduling_appointmentresource", "start_at", "UPDATE"),
    ("scheduling_appointmentresource", "unit", "UPDATE"),
    ("scheduling_availabilityblock", "id", "UPDATE"),
    ("scheduling_availabilityblock", "retired_at", "UPDATE"),
    ("scheduling_availabilityblock", "updated_at", "UPDATE"),
    ("scheduling_resource", "id", "UPDATE"),
    # Lifecycle v2: machine hold expiry (status + command id) as the resolver.
    ("scheduling_appointment", "status", "UPDATE"),
    ("scheduling_appointment", "last_command_id", "UPDATE"),
    ("teleconsult_teleconsultsession", "ended_at", "UPDATE"),
    ("teleconsult_teleconsultsession", "failure_reason", "UPDATE"),
    ("teleconsult_teleconsultsession", "revision", "UPDATE"),
    ("teleconsult_teleconsultsession", "started_at", "UPDATE"),
    ("teleconsult_teleconsultsession", "state", "UPDATE"),
    # Plan item 52: the care scanner's refusal evidence, written by its resolver.
    ("workflows_carerefusal", "actor_id", "UPDATE"),
    ("workflows_carerefusal", "attempts", "UPDATE"),
    ("workflows_carerefusal", "refused_at", "UPDATE"),
    ("workflows_carerefusal", "retry_at", "UPDATE"),
    *comms_inbox_catalog.COLUMN_GRANTS,
    *portal_messages_catalog.COLUMN_GRANTS,
    *coordination_catalog.COLUMN_GRANTS,
}
POSTURE_OVERRIDES: Final = {
    **crm_catalog.POSTURE,
    **analytics_catalog.POSTURE,
    **subscriptions_catalog.POSTURE,
    **retention_catalog.POSTURE,
    **fiscal_catalog.POSTURE,
    **journal_catalog.POSTURE,
    **psp_catalog.POSTURE,
    **enterprise_catalog.POSTURE,
    "reception_guard": ("v", False, ["clinic_resolver"]),
    "reception_display": ("s", True, ["clinic_app", "clinic_resolver"]),
    "reception_readiness": ("s", True, ["clinic_app", "clinic_resolver"]),
    "reception_practitioners": ("s", True, ["clinic_app", "clinic_resolver"]),
    **longitudinal_catalog.POSTURE,
    "agent_staff": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "agent_snapshot": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "agent_bound_snapshot": ("v", False, ["clinic_resolver"]),
    "identity_actor_permission": ("v", False, ["clinic_resolver"]),
    "agent_action_payload": ("v", False, ["clinic_agent", "clinic_resolver"]),
    "agent_proposal_scope": ("v", False, ["clinic_agent", "clinic_resolver"]),
    "agent_source": ("v", False, ["clinic_agent", "clinic_resolver"]),
    "agent_approval_current": (
        "v",
        True,
        ["clinic_agent", "clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "agent_controls": (
        "v",
        True,
        ["clinic_agent", "clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "agent_record_approval": ("v", True, ["clinic_app", "clinic_resolver"]),
    "agent_audit_scope": (
        "v",
        False,
        ["clinic_agent", "clinic_owner", "clinic_resolver"],
    ),
    "scribe_room_capture_allowed": ("v", False, ["clinic_resolver"]),
    "scribe_room_guard": ("v", False, ["clinic_resolver"]),
    "scribe_room_cleanup": ("v", False, ["clinic_resolver"]),
    "scribe_assigned": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "scribe_consent": ("v", False, ["clinic_resolver"]),
    "scribe_gaps": ("s", False, ["clinic_resolver"]),
    "scribe_guard": ("v", False, ["clinic_resolver"]),
    "scribe_consent_fence": ("v", False, ["clinic_resolver"]),
    "scribe_asr_allowed": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "scribe_transcript_coverage": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "scribe_transcript_guard": ("v", False, ["clinic_resolver"]),
    "scribe_asr_consent_fence": ("v", False, ["clinic_resolver"]),
    "scribe_note_author": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "scribe_note_visible": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "scribe_citation_allowed": ("v", False, ["clinic_resolver"]),
    "scribe_draft_guard": ("v", False, ["clinic_resolver"]),
    "ai_staff": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_guide_consent": ("v", True, ["clinic_app", "clinic_resolver"]),
    "ai_archive_current": ("s", True, ["clinic_app", "clinic_resolver"]),
    "ai_pending_refusal": ("s", True, ["clinic_app", "clinic_resolver"]),
    "ai_pending_choice": ("s", False, ["clinic_resolver"]),
    "ai_pending_subject": ("s", False, ["clinic_resolver"]),
    "ai_pending_visible": (
        "s",
        True,
        ["clinic_agent", "clinic_app", "clinic_resolver"],
    ),
    "insurance_guide_read_scope": ("v", True, ["clinic_app", "clinic_resolver"]),
    "ai_revenue_ancestry": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_revenue_row": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_organization_policy": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_budget_usage": ("s", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_policy_valid": ("i", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_ledger_guard": ("v", False, ["clinic_resolver"]),
    "ai_extraction_source_allowed": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_extraction_job_allowed": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_imported_observation": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_extraction_guard": ("v", False, ["clinic_resolver"]),
    "ai_care_staff": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_care_visible": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_care_plan_current": ("v", False, ["clinic_resolver"]),
    "ai_care_guard": ("v", False, ["clinic_resolver"]),
    "ai_review_extraction": ("v", True, ["clinic_app", "clinic_resolver"]),
    "ai_platform_guard": ("v", False, ["clinic_resolver"]),
    "ai_eval_staff": ("s", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_eval_run_visible": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_eval_rating_visible": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_eval_verdict": ("s", False, ["clinic_resolver"]),
    "ai_eval_activation_allowed": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_eval_finalize": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_eval_store": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_eval_model_gate": ("v", False, ["clinic_resolver"]),
    "ai_eval_record_guard": ("v", False, ["clinic_resolver"]),
    "ai_rollout_authority": ("s", False, ["clinic_resolver"]),
    "ai_rollout_status": ("s", False, ["clinic_resolver"]),
    "ai_rollout_status_for": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_rollout_bound": ("s", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ai_rollout_admission": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "ai_rollout_agent_allowed": (
        "s",
        True,
        ["clinic_agent", "clinic_app", "clinic_resolver"],
    ),
    "ai_rollout_guard": ("v", False, ["clinic_resolver"]),
    "ai_evaluation_rollout_guard": ("v", False, ["clinic_resolver"]),
    "ai_effect_source": ("v", True, ["clinic_app", "clinic_resolver"]),
    "ai_effect_allowed": ("v", False, ["clinic_resolver"]),
    "ai_effect_current": ("v", False, ["clinic_resolver"]),
    "ai_authorize_effect": ("v", True, ["clinic_app", "clinic_resolver"]),
    "ai_authorize_retained_proposal": ("v", True, ["clinic_app", "clinic_resolver"]),
    "ai_retained_proposal_guard": ("v", False, ["clinic_resolver"]),
    "delegate_now": ("s", False, ["clinic_resolver"]),
    "patient_identity": ("s", False, ["clinic_resolver"]),
    "delegate_staff": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "delegate_grantor": ("s", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "delegate_guard": ("v", False, ["clinic_resolver"]),
    "request_delegate_grant": ("v", True, ["clinic_app", "clinic_resolver"]),
    "transition_delegate_grant": ("v", True, ["clinic_app", "clinic_resolver"]),
    "patient_authority": ("s", False, ["clinic_resolver"]),
    "current_patient_authority": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "switch_patient_delegate": ("v", True, ["clinic_app", "clinic_resolver"]),
    "renew_delegate_grant": ("v", True, ["clinic_app", "clinic_resolver"]),
    "delegate_session_guard": ("v", False, ["clinic_resolver"]),
    "delegate_confidentiality_guard": ("v", False, ["clinic_resolver"]),
    "consent_delegate_guard": ("v", False, ["clinic_resolver"]),
    "delegate_purpose_allowed": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "patient_is_delegate": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "delegate_audit_scope": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    **duplicate_catalog.POSTURE,
    "scheduling_capacity_guard": ("v", False, ["clinic_resolver"]),
    "scheduling_definition_guard": ("v", False, ["clinic_resolver"]),
    "scheduling_generated_block_guard": ("v", False, ["clinic_resolver"]),
    **identity_lifecycle_catalog.POSTURE,
    "principal_scope": ("v", False, ["clinic_agent", "clinic_resolver"]),
    "principal_has": ("v", False, ["clinic_agent", "clinic_resolver"]),
    "scheduling_lifecycle_guard": ("v", False, ["clinic_resolver"]),
    "scheduling_lifecycle_receipt": ("v", False, ["clinic_resolver"]),
    "scheduling_history_immutable": ("v", False, ["clinic_resolver"]),
    "scheduling_release_due_holds": ("v", False, ["clinic_resolver"]),
    "scheduling_expire_hold": ("v", True, ["clinic_app", "clinic_resolver"]),
    "billing_immutable": ("v", False, ["clinic_resolver"]),
    "billing_invoice_guard": ("v", False, ["clinic_resolver"]),
    "billing_payment_event_guard": ("v", False, ["clinic_resolver"]),
    "billing_revision_snapshot": ("v", False, ["clinic_resolver"]),
    "billing_settlement_guard": ("v", False, ["clinic_resolver"]),
    "billing_settlement_receipt": ("v", False, ["clinic_resolver"]),
    "comms_adopt_late_reference": ("v", True, ["clinic_app", "clinic_resolver"]),
    "comms_attempt_scope": ("s", False, ["clinic_lock", "clinic_resolver"]),
    "comms_claim_send_permit": ("v", False, ["clinic_lock", "clinic_resolver"]),
    "comms_close_unsent_attempt": ("v", False, ["clinic_lock", "clinic_resolver"]),
    "comms_record_send_outcome": ("v", False, ["clinic_lock", "clinic_resolver"]),
    "comms_reconcile_attempts": ("v", True, ["clinic_app", "clinic_resolver"]),
    "comms_schedule_reminders_v1": ("v", False, ["clinic_resolver"]),
    "configuration_guard": ("v", False, ["clinic_resolver"]),
    "consent_audit_scope": ("s", False, ["clinic_owner", "clinic_resolver"]),
    "consent_guard": ("v", False, ["clinic_resolver"]),
    "consent_immutable": ("v", False, ["clinic_resolver"]),
    "consent_session": ("s", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "ehr_addendum_guard": ("v", False, ["clinic_resolver"]),
    "ehr_attachment_guard": ("v", False, ["clinic_resolver"]),
    "ehr_autosave_guard": ("v", False, ["clinic_resolver"]),
    "ehr_binding_guard": ("v", False, ["clinic_resolver"]),
    "ehr_template_guard": ("v", False, ["clinic_resolver"]),
    "questionnaire_template_state_guard": ("v", False, ["clinic_resolver"]),
    "ehr_encounter_close_guard": ("v", False, ["clinic_resolver"]),
    "ehr_history_guard": ("v", False, ["clinic_resolver"]),
    "end_patient_session": ("v", True, ["clinic_app", "clinic_resolver"]),
    "has_permission": ("v", True, ["clinic_app", "clinic_owner", "clinic_resolver"]),
    "identity_scope_guard": ("v", False, ["clinic_resolver"]),
    "overlay_plain_text_guard": ("v", False, ["clinic_resolver"]),
    "patient_booking_event_immutable": ("v", False, ["clinic_resolver"]),
    "patient_booking_guard": ("v", False, ["clinic_resolver"]),
    "patient_booking_lock_availability": (
        "v",
        True,
        ["clinic_app", "clinic_resolver"],
    ),
    "patient_booking_receipt": ("v", False, ["clinic_resolver"]),
    "prescription_close_guard": ("v", False, ["clinic_resolver"]),
    "prescription_content_guard": ("v", False, ["clinic_resolver"]),
    "prescription_current_document_guard": ("v", False, ["clinic_resolver"]),
    "prescription_document_guard": ("v", False, ["clinic_resolver"]),
    "prescription_issuance_guard": ("v", False, ["clinic_resolver"]),
    "prescription_document_open": ("s", False, ["clinic_resolver"]),
    "prescription_draft_guard": ("v", False, ["clinic_resolver"]),
    "prescription_item_guard": ("v", False, ["clinic_resolver"]),
    "prescription_favorite_guard": ("v", False, ["clinic_resolver"]),
    "prescription_signature_class_guard": ("v", False, ["clinic_resolver"]),
    "prescription_patient_document_bytes": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "prescription_patient_documents": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "prescription_release_guard": ("v", False, ["clinic_resolver"]),
    "prescription_revocation_guard": ("v", False, ["clinic_resolver"]),
    "prescription_signature_callback_guard": ("v", False, ["clinic_resolver"]),
    "prescription_signature_guard": ("v", False, ["clinic_resolver"]),
    "prescription_signature_sequence": ("v", False, ["clinic_resolver"]),
    "prescription_verify_allowance": ("v", True, ["clinic_app", "clinic_resolver"]),
    "prescription_verify_synthetic": ("s", False, ["clinic_resolver"]),
    "protected_tenant": ("s", False, ["clinic_owner", "clinic_resolver"]),
    "providers_support_status": ("v", True, ["clinic_app", "clinic_resolver"]),
    "questionnaire_immutable": ("v", False, ["clinic_resolver"]),
    "questionnaire_receipt": ("v", False, ["clinic_resolver"]),
    "questionnaire_response_guard": ("v", False, ["clinic_resolver"]),
    "questionnaire_staff": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "redeem_patient_invitation": ("v", True, ["clinic_app", "clinic_resolver"]),
    "retention_guard": ("v", False, ["clinic_resolver"]),
    "retention_immutable": ("v", False, ["clinic_resolver"]),
    "retention_patient_releases": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "retention_records_session": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_assigned": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_binding_guard": ("v", False, ["clinic_resolver"]),
    "teleconsult_clinician": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_credential_guard": ("v", False, ["clinic_resolver"]),
    "teleconsult_fail": (
        "v",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_immutable": ("v", False, ["clinic_resolver"]),
    "teleconsult_mode_transition_scope": (
        "v",
        False,
        ["clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_patient_match": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_room_state": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "teleconsult_session_guard": ("v", False, ["clinic_resolver"]),
    "teleconsult_session_scope": (
        "s",
        True,
        ["clinic_app", "clinic_owner", "clinic_resolver"],
    ),
    "touch_patient_session": ("v", True, ["clinic_app", "clinic_resolver"]),
    "waitlist_binding": ("v", False, ["clinic_resolver"]),
    "workflows_bundle_selection_guard": ("v", False, ["clinic_resolver"]),
    "workflows_care_guard": ("v", False, ["clinic_resolver"]),
    "workflows_care_items": ("s", False, ["clinic_resolver"]),
    "workflows_care_park": ("v", True, ["clinic_app", "clinic_resolver"]),
    "workflows_care_system_task_valid": ("s", False, ["clinic_resolver"]),
    "workflows_guard": ("v", False, ["clinic_resolver"]),
    "workflows_owner_valid": ("v", True, ["clinic_app", "clinic_resolver"]),
    "workflows_predecessor_ready": ("v", True, ["clinic_app", "clinic_resolver"]),
    "workflows_reference_valid": ("s", False, ["clinic_resolver"]),
    "workflows_staff_catalog": ("v", True, ["clinic_app", "clinic_resolver"]),
    "workflows_steps_valid": ("i", False, ["clinic_resolver"]),
    # Plan item 30.
    "ehr_pack_guard": ("v", False, ["clinic_resolver"]),
    "ehr_pack_use_guard": ("v", False, ["clinic_resolver"]),
    **orders_catalog.POSTURE,
    **portal_catalog.POSTURE,
    **comms_inbox_catalog.POSTURE,
    **portal_messages_catalog.POSTURE,
    **front_desk_catalog.POSTURE,
    **coordination_catalog.POSTURE,
    **inventory_catalog.POSTURE,
    **interop_catalog.POSTURE,
    **insurance_catalog.POSTURE,
}
FUNCTION_SIGNATURES: Final = {
    *crm_catalog.RESULTS,
    *analytics_catalog.RESULTS,
    *subscriptions_catalog.RESULTS,
    *retention_catalog.RESULTS,
    *fiscal_catalog.RESULTS,
    *enterprise_catalog.RESULTS,
    ("reception_guard", ""),
    ("reception_display", "token_digest text"),
    ("reception_readiness", "requested_clinic uuid, requested_appointment uuid"),
    ("reception_practitioners", "requested_clinic uuid"),
    *longitudinal_catalog.RESULTS,
    ("agent_staff", "clinic uuid"),
    ("agent_snapshot", "clinic uuid, perm text"),
    ("agent_bound_snapshot", "clinic uuid, actor uuid, perm text, tenant uuid"),
    (
        "identity_actor_permission",
        "perm text, clinic uuid, enrollment uuid, actor uuid, tenant uuid",
    ),
    ("agent_action_payload", "requested uuid, kek text"),
    ("agent_proposal_scope", "requested uuid"),
    ("agent_source", "requested uuid, source_id uuid"),
    ("agent_approval_current", "requested uuid, approval_id uuid"),
    ("agent_controls", "requested uuid"),
    ("agent_record_approval", RECORD_APPROVAL_ARGUMENTS),
    ("agent_audit_scope", "record_id uuid, event_name text"),
    ("scribe_room_capture_allowed", "requested_session uuid"),
    ("scribe_room_guard", ""),
    ("scribe_room_cleanup", ""),
    ("scribe_assigned", "requested_session uuid"),
    ("scribe_consent", "acceptance uuid, clinic uuid, enrollment uuid"),
    (
        "scribe_consent",
        "acceptance uuid, clinic uuid, enrollment uuid, requested_encounter uuid",
    ),
    ("scribe_gaps", "requested_epoch uuid, requested_track text, high integer"),
    ("scribe_guard", ""),
    ("scribe_consent_fence", ""),
    ("scribe_asr_allowed", "requested_session uuid, acceptance uuid"),
    ("scribe_transcript_coverage", "requested_session uuid"),
    ("scribe_transcript_guard", ""),
    ("scribe_asr_consent_fence", ""),
    ("scribe_note_author", "requested_version uuid"),
    ("scribe_note_visible", "requested_version uuid"),
    (
        "scribe_citation_allowed",
        "requested_version uuid, requested_transcript uuid, reference jsonb",
    ),
    ("scribe_draft_guard", ""),
    ("ai_eval_staff", "clinic uuid, mode text"),
    ("ai_eval_run_visible", "subject uuid"),
    ("ai_eval_rating_visible", "subject uuid, case_key text, human uuid"),
    ("ai_eval_verdict", "subject uuid"),
    ("ai_eval_activation_allowed", "candidate uuid, clinic uuid"),
    ("ai_eval_finalize", "clinic uuid, subject uuid"),
    ("ai_eval_store", "clinic uuid, subject uuid, samples bytea, kek text"),
    ("ai_eval_model_gate", ""),
    ("ai_eval_record_guard", ""),
    ("ai_rollout_authority", "subject uuid, requester uuid, approver uuid"),
    ("ai_rollout_status", "subject uuid"),
    ("ai_rollout_status_for", "clinic uuid, subject uuid"),
    ("ai_rollout_bound", "subject uuid, clinic uuid, autonomy boolean"),
    ("ai_rollout_admission", "candidate uuid, clinic uuid, autonomy boolean"),
    ("ai_rollout_agent_allowed", "subject uuid"),
    ("ai_rollout_guard", ""),
    ("ai_evaluation_rollout_guard", ""),
    ("ai_effect_source", "requested uuid, clinic uuid"),
    ("ai_effect_allowed", "requested uuid, clinic uuid, observed jsonb"),
    ("ai_effect_current", "requested uuid, clinic uuid"),
    ("ai_authorize_retained_proposal", "requested uuid, clinic uuid, kek text"),
    ("ai_retained_proposal_guard", ""),
    (
        "ai_authorize_effect",
        "requested uuid, clinic uuid, receipt bytea, kek text",
    ),
    ("ai_staff", "clinic uuid, purpose text, enrollment uuid"),
    ("ai_revenue_ancestry", "clinic uuid, kind text, requested uuid"),
    ("insurance_guide_read_scope", "org uuid, clinic uuid"),
    ("ai_archive_current", "requested uuid"),
    ("ai_pending_choice", "relation_name text, requested uuid"),
    ("ai_pending_visible", "relation_name text, requested uuid"),
    (
        "ai_pending_subject",
        "org uuid, clinic uuid, enrolled uuid, visit uuid, pinned uuid, "
        "issued timestamp with time zone, required boolean, scope_purpose text",
    ),
    (
        "ai_pending_refusal",
        "clinic uuid, requested uuid, purpose_name text, enrolled uuid, "
        "visit uuid, appointment uuid, session_binding text, kek text",
    ),
    (
        "ai_guide_consent",
        "requested_clinic uuid, requested_guide uuid, requested_encounter uuid, "
        "retained_input uuid, kek text",
    ),
    ("ai_revenue_row", "clinic uuid, kind text, requested uuid"),
    ("ai_organization_policy", ""),
    ("ai_budget_usage", "requested_purpose text"),
    ("ai_policy_valid", "policy jsonb"),
    ("ai_ledger_guard", ""),
    (
        "ai_extraction_source_allowed",
        "clinic uuid, enrollment uuid, version uuid, attachment uuid, digest text",
    ),
    ("ai_extraction_job_allowed", "job uuid"),
    ("ai_imported_observation", "observation uuid, version uuid, clinic uuid"),
    ("ai_extraction_guard", ""),
    ("ai_care_staff", "clinic uuid"),
    (
        "ai_care_visible",
        "clinic uuid, enrollment uuid, audience text, state text",
    ),
    ("ai_care_plan_current", "requested_plan uuid, requested_revision integer"),
    ("ai_care_guard", ""),
    (
        "ai_review_extraction",
        "requested uuid, target uuid, decision text, source bytea, kek text",
    ),
    ("ai_platform_guard", ""),
    ("delegate_now", ""),
    ("patient_identity", "requested_session uuid"),
    ("delegate_staff", "requested_clinic uuid"),
    ("delegate_grantor", "requested_clinic uuid, requested_enrollment uuid"),
    ("delegate_guard", ""),
    (
        "request_delegate_grant",
        "requested_clinic uuid, represented uuid, recipient uuid, kind text, "
        "evidence uuid, requested_purposes text[], requested_operations "
        "text[], deadline timestamp with time zone, request_key uuid",
    ),
    (
        "transition_delegate_grant",
        "requested_clinic uuid, requested_grant uuid, expected_revision "
        "integer, next_state text",
    ),
    ("patient_authority", "requested_session uuid, requested_operation text"),
    ("current_patient_authority", "requested_operation text"),
    ("switch_patient_delegate", "requested_clinic uuid, requested_grant uuid"),
    ("delegate_session_status", "requested_session uuid"),
    ("delegate_recovery_identity", ""),
    (
        "renew_delegate_grant",
        "requested_clinic uuid, request_key uuid, deadline timestamp with time zone",
    ),
    ("delegate_session_guard", ""),
    ("delegate_confidentiality_guard", ""),
    ("consent_delegate_guard", ""),
    ("delegate_purpose_allowed", "requested_purpose text"),
    ("patient_is_delegate", ""),
    ("delegate_audit_scope", "record_id uuid, event_name text"),
    *duplicate_catalog.RESULTS,
    ("scheduling_capacity_guard", ""),
    ("scheduling_definition_guard", ""),
    ("scheduling_generated_block_guard", ""),
    ("scheduling_service_practitioners", "requested_clinic uuid"),
    *identity_lifecycle_catalog.RESULTS,
    ("patient_booking_requires_approval", ""),
    ("scheduling_due_holds", "batch integer"),
    (
        "scheduling_expire_hold",
        "requested_clinic uuid, requested_appointment uuid, "
        "expected_revision integer, command uuid",
    ),
    ("scheduling_history_immutable", ""),
    ("scheduling_lifecycle_guard", ""),
    ("scheduling_lifecycle_receipt", ""),
    (
        "scheduling_release_due_holds",
        "booking uuid, org uuid, practitioner uuid, patient uuid, "
        "resources uuid[], starts timestamp with time zone, "
        "ends timestamp with time zone",
    ),
    ("auth_lookup", "requested_username text"),
    ("billing_immutable", ""),
    ("billing_invoice_guard", ""),
    ("billing_patient_charge", "requested_invoice uuid"),
    ("billing_patient_charges", ""),
    ("billing_payment_event_guard", ""),
    ("billing_payment_event_recorder", "requested_operation uuid"),
    (
        "billing_payment_event_recovered",
        "requested_provider text, requested_operation uuid, "
        "requested_event_id text, observed_status text, observed_amount bigint, "
        "observed_currency character varying",
    ),
    (
        "billing_payment_event_scope",
        "requested_provider text, requested_reference text",
    ),
    ("billing_payment_event_seen", "requested_provider text, requested_event_id text"),
    (
        "billing_payment_event_superseded",
        "requested_operation uuid, observed_at timestamp with time zone, "
        "observed_status text, observed_amount bigint, "
        "observed_currency character varying",
    ),
    ("billing_revision_snapshot", ""),
    ("billing_settlement_guard", ""),
    ("billing_settlement_receipt", ""),
    ("billing_staff_invoice", "requested_invoice uuid"),
    ("comms_due_reminders_v1", ""),
    (
        "comms_operation_callback_scope",
        "requested_provider text, requested_reference text",
    ),
    ("comms_operation_scope", "requested_operation uuid"),
    ("comms_adopt_late_reference", "reference text"),
    ("comms_attempt_scope", "requested uuid, OUT status text, OUT account uuid"),
    ("comms_claim_send_permit", "requested uuid"),
    ("comms_close_unsent_attempt", "requested uuid, outcome text, reason text"),
    (
        "comms_record_send_outcome",
        "requested uuid, outcome text, reference text, proof text",
    ),
    ("comms_reconcile_attempts", "requested_message uuid, requested_current uuid"),
    ("comms_operation_state_counts_v1", ""),
    ("comms_recover_pending_v1", ""),
    ("comms_schedule_reminders_v1", ""),
    ("configuration_guard", ""),
    ("consent_audit_scope", "record_id uuid, event_name text"),
    ("consent_guard", ""),
    ("consent_immutable", ""),
    ("consent_session", ""),
    ("ehr_assigned", "requested_encounter uuid"),
    ("ehr_addendum_guard", ""),
    ("ehr_attachment_guard", ""),
    ("ehr_autosave_guard", ""),
    ("ehr_binding_guard", ""),
    ("ehr_template_guard", ""),
    ("questionnaire_template_state_guard", ""),
    ("ehr_care", "requested_encounter uuid"),
    ("ehr_encounter_close_guard", ""),
    ("ehr_history_care", "requested_encounter uuid"),
    ("ehr_history_guard", ""),
    ("ehr_next_version", "requested_document uuid"),
    ("ehr_version_scope", "requested_clinic uuid, requested_version uuid"),
    ("end_patient_session", "requested_session uuid"),
    ("has_permission", "perm text, clinic uuid, enrollment uuid"),
    ("principal_scope", "requested_principal uuid, requested_clinic uuid"),
    ("principal_has", "perm text, clinic uuid"),
    ("identity_queue_quotas", "requested_org uuid"),
    ("identity_scope_guard", ""),
    ("list_active_clinic_physicians", "requested_clinic uuid"),
    ("load_current_user", ""),
    ("overlay_plain_text_guard", ""),
    ("patient_booking_event_immutable", ""),
    ("patient_booking_guard", ""),
    (
        "patient_booking_lock_availability",
        "practitioners uuid[], starts timestamp with time zone[], "
        "ends timestamp with time zone[]",
    ),
    ("patient_booking_practitioner", "requested_practitioner uuid"),
    ("patient_booking_receipt", ""),
    ("patient_booking_scope", ""),
    ("patient_booking_slots", "requested_day date, ignored_appointment uuid"),
    ("patient_service_slots", "requested_day date, requested_service uuid"),
    ("patient_session_overview", "kek text"),
    ("prescription_close_guard", ""),
    ("prescription_document_guard", ""),
    ("prescription_issuance_guard", ""),
    (
        "prescription_document_open",
        "kek text, organization_id uuid, purpose text, envelope bytea",
    ),
    ("prescription_draft_guard", ""),
    ("prescription_content_guard", ""),
    ("prescription_current_document_guard", ""),
    ("prescription_item_guard", ""),
    ("prescription_favorite_guard", ""),
    ("prescription_signature_class_guard", ""),
    ("prescription_patient_document_bytes", "kek text, requested_document uuid"),
    ("prescription_patient_documents", ""),
    ("prescription_patient_documents", "kek text"),
    ("prescription_release_guard", ""),
    ("prescription_revocation_guard", ""),
    ("prescription_signature_callback_guard", ""),
    (
        "prescription_signature_callback_scope",
        "requested_provider text, requested_reference text",
    ),
    ("prescription_signature_guard", ""),
    ("prescription_signature_sequence", ""),
    ("prescription_signature_scope", "requested_operation uuid"),
    (
        "prescription_verify",
        "kek text, requested_handle text, allow_synthetic boolean",
    ),
    (
        "prescription_verify_allowance",
        "requested_probe bytea, max_lookups integer, window_seconds integer",
    ),
    (
        "prescription_verify_synthetic",
        "signed_bytes bytea, content_digest text, signer_subject text, "
        "operation_ref text, not_before timestamp with time zone",
    ),
    ("protected_tenant", ""),
    ("providers_clinic_member", "requested_clinic uuid"),
    ("providers_patient_status", ""),
    (
        "providers_support_status",
        "requested_grant uuid, requested_clinic uuid, requested_session bytea",
    ),
    (
        "questionnaire_completion",
        "requested_clinic uuid, requested_enrollment uuid",
    ),
    ("questionnaire_immutable", ""),
    ("questionnaire_patient_enrollment", ""),
    ("questionnaire_receipt", ""),
    ("questionnaire_response_guard", ""),
    ("questionnaire_staff", "requested_clinic uuid, roles text[]"),
    ("redeem_patient_invitation", "requested_clinic uuid, requested_hash bytea"),
    ("retention_author_label", "requested_user uuid"),
    ("retention_care", "requested_clinic uuid, requested_patient uuid"),
    ("retention_care_patients", "requested_clinic uuid"),
    ("retention_guard", ""),
    ("retention_immutable", ""),
    ("retention_patient_releases", ""),
    ("retention_record_scope", "requested_class text, requested_record uuid"),
    ("retention_records_session", ""),
    ("teleconsult_assigned", "requested_session uuid"),
    ("teleconsult_binding_guard", ""),
    ("teleconsult_clinician", "requested_session uuid"),
    ("teleconsult_credential_guard", ""),
    ("teleconsult_fail", "requested_session uuid, reason text"),
    ("teleconsult_immutable", ""),
    (
        "teleconsult_mode_transition_scope",
        "requested_session uuid, requested_role text",
    ),
    ("teleconsult_patient_match", "requested_session uuid"),
    ("teleconsult_room_state", "requested_session uuid"),
    ("teleconsult_session_guard", ""),
    ("teleconsult_session_scope", "requested_session uuid"),
    ("touch_patient_session", "requested_session uuid"),
    ("user_has_org", "requested_org uuid"),
    ("user_organizations", ""),
    ("waitlist_binding", ""),
    ("waitlist_staff", "requested_clinic uuid"),
    ("workflows_bundle_selection_guard", ""),
    ("workflows_care_due", "due_by timestamp with time zone"),
    ("workflows_care_guard", ""),
    ("workflows_care_items", "due_by timestamp with time zone, requested uuid"),
    ("workflows_care_park", "requested_kind text, requested uuid"),
    ("workflows_care_scope", "requested_kind text, requested uuid"),
    ("workflows_care_occurrence_scope", "clinic uuid, requested_occurrence uuid"),
    ("workflows_care_source_current", "requested_action uuid"),
    ("workflows_care_system_task_valid", "row_data jsonb"),
    ("workflows_care_version_scope", "clinic uuid, requested_version uuid"),
    ("workflows_due_steps", "due_at timestamp with time zone"),
    ("workflows_due_tasks", "due_at timestamp with time zone"),
    ("workflows_guard", ""),
    ("workflows_now", ""),
    ("workflows_owned", "clinic uuid, owner_user uuid, owner_role text"),
    ("workflows_owner_valid", "clinic uuid, owner_user uuid, owner_role text"),
    ("workflows_predecessor_ready", "clinic uuid, requested_task uuid"),
    ("workflows_reference_valid", "ref jsonb, tenant uuid, clinic uuid"),
    ("workflows_staff_catalog", "clinic uuid"),
    ("workflows_step_scope", "requested_step uuid"),
    ("workflows_steps_valid", "steps jsonb"),
    ("workflows_task_scope", "requested_task uuid"),
    # Plan item 30.
    ("ehr_pack_guard", ""),
    ("ehr_pack_use_guard", ""),
    *orders_catalog.RESULTS,
    *portal_catalog.RESULTS,
    *comms_inbox_catalog.RESULTS,
    *portal_messages_catalog.RESULTS,
    *front_desk_catalog.RESULTS,
    *coordination_catalog.RESULTS,
    *inventory_catalog.RESULTS,
    *interop_catalog.RESULTS,
    *insurance_catalog.RESULTS,
    *journal_catalog.RESULTS,
    *psp_catalog.RESULTS,
}
FUNCTION_RESULTS: Final = {
    **crm_catalog.RESULTS,
    **fiscal_catalog.RESULTS,
    **analytics_catalog.RESULTS,
    **subscriptions_catalog.RESULTS,
    ("ai_eval_staff", "clinic uuid, mode text"): "boolean",
    ("ai_eval_run_visible", "subject uuid"): "boolean",
    ("ai_eval_rating_visible", "subject uuid, case_key text, human uuid"): "boolean",
    ("ai_eval_verdict", "subject uuid"): "text",
    ("ai_eval_activation_allowed", "candidate uuid, clinic uuid"): "boolean",
    ("ai_eval_finalize", "clinic uuid, subject uuid"): "text",
    ("ai_eval_store", "clinic uuid, subject uuid, samples bytea, kek text"): "void",
    ("ai_eval_model_gate", ""): "trigger",
    ("ai_eval_record_guard", ""): "trigger",
    ("ai_rollout_authority", "subject uuid, requester uuid, approver uuid"): "text",
    ("ai_rollout_status", "subject uuid"): "text",
    ("ai_rollout_status_for", "clinic uuid, subject uuid"): "text",
    ("ai_rollout_bound", "subject uuid, clinic uuid, autonomy boolean"): "boolean",
    ("ai_rollout_admission", "candidate uuid, clinic uuid, autonomy boolean"): "uuid",
    ("ai_rollout_agent_allowed", "subject uuid"): "boolean",
    ("ai_rollout_guard", ""): "trigger",
    ("ai_evaluation_rollout_guard", ""): "trigger",
    (
        "ai_effect_source",
        "requested uuid, clinic uuid",
    ): "TABLE(configuration_id uuid, purpose text, approval_id uuid)",
    ("ai_effect_allowed", "requested uuid, clinic uuid, observed jsonb"): "boolean",
    ("ai_effect_current", "requested uuid, clinic uuid"): "boolean",
    (
        "ai_authorize_retained_proposal",
        "requested uuid, clinic uuid, kek text",
    ): "boolean",
    ("ai_retained_proposal_guard", ""): "trigger",
    (
        "ai_authorize_effect",
        "requested uuid, clinic uuid, receipt bytea, kek text",
    ): "boolean",
    **retention_catalog.RESULTS,
    **journal_catalog.RESULTS,
    **psp_catalog.RESULTS,
    **enterprise_catalog.RESULTS,
    ("reception_guard", ""): "trigger",
    ("reception_display", "token_digest text"): "jsonb",
    (
        "reception_practitioners",
        "requested_clinic uuid",
    ): "TABLE(user_id uuid, display_label text)",
    (
        "reception_readiness",
        "requested_clinic uuid, requested_appointment uuid",
    ): (
        "TABLE(forms_pending bigint, consents_pending bigint, "
        "payment_pending boolean, identity_document_recorded boolean)"
    ),
    **longitudinal_catalog.RESULTS,
    ("agent_staff", "clinic uuid"): "boolean",
    ("agent_snapshot", "clinic uuid, perm text"): "jsonb",
    (
        "agent_bound_snapshot",
        "clinic uuid, actor uuid, perm text, tenant uuid",
    ): "jsonb",
    (
        "identity_actor_permission",
        "perm text, clinic uuid, enrollment uuid, actor uuid, tenant uuid",
    ): "boolean",
    ("agent_action_payload", "requested uuid, kek text"): "text",
    ("agent_proposal_scope", "requested uuid"): (
        "TABLE(organization_id uuid, clinic_id uuid, principal_id uuid)"
    ),
    ("agent_source", "requested uuid, source_id uuid"): "jsonb",
    ("agent_approval_current", "requested uuid, approval_id uuid"): "boolean",
    ("agent_controls", "requested uuid"): "jsonb",
    ("agent_record_approval", RECORD_APPROVAL_ARGUMENTS): "boolean",
    ("agent_audit_scope", "record_id uuid, event_name text"): (
        "TABLE(organization_id uuid, clinic_id uuid, "
        "principal_id uuid, record_type text)"
    ),
    ("scribe_room_capture_allowed", "requested_session uuid"): "boolean",
    ("scribe_room_guard", ""): "trigger",
    ("scribe_room_cleanup", ""): "trigger",
    ("scribe_assigned", "requested_session uuid"): "boolean",
    ("scribe_consent", "acceptance uuid, clinic uuid, enrollment uuid"): "boolean",
    (
        "scribe_consent",
        "acceptance uuid, clinic uuid, enrollment uuid, requested_encounter uuid",
    ): "boolean",
    (
        "scribe_gaps",
        "requested_epoch uuid, requested_track text, high integer",
    ): "jsonb",
    ("scribe_guard", ""): "trigger",
    ("scribe_consent_fence", ""): "trigger",
    ("scribe_asr_allowed", "requested_session uuid, acceptance uuid"): "boolean",
    ("scribe_transcript_coverage", "requested_session uuid"): "jsonb",
    ("scribe_transcript_guard", ""): "trigger",
    ("scribe_asr_consent_fence", ""): "trigger",
    ("scribe_note_author", "requested_version uuid"): "boolean",
    ("scribe_note_visible", "requested_version uuid"): "boolean",
    (
        "scribe_citation_allowed",
        "requested_version uuid, requested_transcript uuid, reference jsonb",
    ): "boolean",
    ("scribe_draft_guard", ""): "trigger",
    ("ai_staff", "clinic uuid, purpose text, enrollment uuid"): "boolean",
    ("ai_revenue_ancestry", "clinic uuid, kind text, requested uuid"): "boolean",
    ("insurance_guide_read_scope", "org uuid, clinic uuid"): "boolean",
    ("ai_archive_current", "requested uuid"): "boolean",
    ("ai_pending_choice", "relation_name text, requested uuid"): "boolean",
    ("ai_pending_visible", "relation_name text, requested uuid"): "boolean",
    (
        "ai_pending_subject",
        "org uuid, clinic uuid, enrolled uuid, visit uuid, pinned uuid, "
        "issued timestamp with time zone, required boolean, scope_purpose text",
    ): "boolean",
    (
        "ai_pending_refusal",
        "clinic uuid, requested uuid, purpose_name text, enrolled uuid, "
        "visit uuid, appointment uuid, session_binding text, kek text",
    ): "boolean",
    (
        "ai_guide_consent",
        "requested_clinic uuid, requested_guide uuid, requested_encounter uuid, "
        "retained_input uuid, kek text",
    ): "boolean",
    ("ai_revenue_row", "clinic uuid, kind text, requested uuid"): "boolean",
    ("ai_organization_policy", ""): "jsonb",
    ("ai_budget_usage", "requested_purpose text"): (
        "TABLE(total_micros numeric, purpose_micros numeric)"
    ),
    ("ai_policy_valid", "policy jsonb"): "boolean",
    ("ai_ledger_guard", ""): "trigger",
    (
        "ai_extraction_source_allowed",
        "clinic uuid, enrollment uuid, version uuid, attachment uuid, digest text",
    ): "boolean",
    ("ai_extraction_job_allowed", "job uuid"): "boolean",
    (
        "ai_imported_observation",
        "observation uuid, version uuid, clinic uuid",
    ): "boolean",
    ("ai_extraction_guard", ""): "trigger",
    ("ai_care_staff", "clinic uuid"): "boolean",
    (
        "ai_care_visible",
        "clinic uuid, enrollment uuid, audience text, state text",
    ): "boolean",
    (
        "ai_care_plan_current",
        "requested_plan uuid, requested_revision integer",
    ): "boolean",
    ("ai_care_guard", ""): "trigger",
    (
        "ai_review_extraction",
        "requested uuid, target uuid, decision text, source bytea, kek text",
    ): "TABLE(observation_id uuid, created boolean)",
    ("ai_platform_guard", ""): "trigger",
    ("delegate_now", ""): "timestamp with time zone",
    (
        "patient_identity",
        "requested_session uuid",
    ): "SETOF intake_patientsession",
    ("delegate_staff", "requested_clinic uuid"): "boolean",
    ("delegate_grantor", "requested_clinic uuid, requested_enrollment uuid"): "boolean",
    ("delegate_guard", ""): "trigger",
    (
        "request_delegate_grant",
        "requested_clinic uuid, represented uuid, recipient uuid, kind text, "
        "evidence uuid, requested_purposes text[], requested_operations "
        "text[], deadline timestamp with time zone, request_key uuid",
    ): "TABLE(grant_id uuid, revision integer, state text, changed boolean)",
    (
        "transition_delegate_grant",
        "requested_clinic uuid, requested_grant uuid, expected_revision "
        "integer, next_state text",
    ): "TABLE(grant_id uuid, revision integer, state text, changed boolean)",
    (
        "patient_authority",
        "requested_session uuid, requested_operation text",
    ): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid, "
        "patient_id uuid, enrollment_id uuid, operations text[], expires_at "
        "timestamp with time zone, idle_expires_at timestamp with time zone, "
        "acting_for_enrollment_id uuid, delegate_grant_id uuid)"
    ),
    (
        "current_patient_authority",
        "requested_operation text",
    ): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid, "
        "patient_id uuid, enrollment_id uuid, operations text[], expires_at "
        "timestamp with time zone, idle_expires_at timestamp with time zone, "
        "acting_for_enrollment_id uuid, delegate_grant_id uuid)"
    ),
    (
        "switch_patient_delegate",
        "requested_clinic uuid, requested_grant uuid",
    ): "boolean",
    ("delegate_session_status", "requested_session uuid"): "text",
    ("delegate_recovery_identity", ""): "TABLE(session_id uuid, clinic_id uuid)",
    (
        "renew_delegate_grant",
        "requested_clinic uuid, request_key uuid, deadline timestamp with time zone",
    ): "TABLE(grant_id uuid, revision integer, state text, changed boolean)",
    ("delegate_session_guard", ""): "trigger",
    ("delegate_confidentiality_guard", ""): "trigger",
    ("consent_delegate_guard", ""): "trigger",
    ("delegate_purpose_allowed", "requested_purpose text"): "boolean",
    ("patient_is_delegate", ""): "boolean",
    (
        "delegate_audit_scope",
        "record_id uuid, event_name text",
    ): "TABLE(session_id uuid, organization_id uuid, clinic_id uuid)",
    **duplicate_catalog.RESULTS,
    ("scheduling_capacity_guard", ""): "trigger",
    ("scheduling_definition_guard", ""): "trigger",
    ("scheduling_generated_block_guard", ""): "trigger",
    ("scheduling_service_practitioners", "requested_clinic uuid"): (
        "TABLE(user_id uuid, display_label text)"
    ),
    **identity_lifecycle_catalog.RESULTS,
    ("patient_booking_requires_approval", ""): "boolean",
    ("scheduling_due_holds", "batch integer"): (
        "TABLE(clinic_id uuid, appointment_id uuid, revision integer)"
    ),
    (
        "scheduling_expire_hold",
        "requested_clinic uuid, requested_appointment uuid, "
        "expected_revision integer, command uuid",
    ): "integer",
    ("scheduling_history_immutable", ""): "trigger",
    ("scheduling_lifecycle_guard", ""): "trigger",
    ("scheduling_lifecycle_receipt", ""): "trigger",
    (
        "scheduling_release_due_holds",
        "booking uuid, org uuid, practitioner uuid, patient uuid, "
        "resources uuid[], starts timestamp with time zone, "
        "ends timestamp with time zone",
    ): "void",
    ("auth_lookup", "requested_username text"): (
        "TABLE(id uuid, username character varying, "
        "password character varying, is_active boolean)"
    ),
    ("billing_immutable", ""): "trigger",
    ("billing_invoice_guard", ""): "trigger",
    ("billing_patient_charge", "requested_invoice uuid"): (
        "TABLE(invoice_id uuid, reference uuid, amount_minor bigint, "
        "currency character varying, state character varying, "
        "issued_at timestamp with time zone, receipt_reference uuid, "
        "receipt_issued_at timestamp with time zone, copy_code bytea, "
        "qr_base64 bytea, expires_at timestamp with time zone, "
        "flagged boolean, clinic_timezone character varying)"
    ),
    ("billing_patient_charges", ""): (
        "TABLE(invoice_id uuid, reference uuid, amount_minor bigint, "
        "currency character varying, state character varying, "
        "issued_at timestamp with time zone, receipt_reference uuid, "
        "receipt_issued_at timestamp with time zone)"
    ),
    ("billing_payment_event_guard", ""): "trigger",
    ("billing_payment_event_recorder", "requested_operation uuid"): "boolean",
    (
        "billing_payment_event_recovered",
        "requested_provider text, requested_operation uuid, "
        "requested_event_id text, observed_status text, observed_amount bigint, "
        "observed_currency character varying",
    ): "boolean",
    (
        "billing_payment_event_scope",
        "requested_provider text, requested_reference text",
    ): (
        "TABLE(operation_id uuid, invoice_id uuid, organization_id uuid, "
        "clinic_id uuid, actor_id uuid, invoice_state character varying, "
        "invoice_amount_minor bigint, invoice_currency character varying, "
        "operation_amount_minor bigint, operation_currency character varying, "
        "invoice_reference uuid, expires_at timestamp with time zone, "
        "settled_amount_minor bigint, settled_currency character varying)"
    ),
    (
        "billing_payment_event_seen",
        "requested_provider text, requested_event_id text",
    ): "boolean",
    (
        "billing_payment_event_superseded",
        "requested_operation uuid, observed_at timestamp with time zone, "
        "observed_status text, observed_amount bigint, "
        "observed_currency character varying",
    ): "boolean",
    ("billing_revision_snapshot", ""): "trigger",
    ("billing_settlement_guard", ""): "trigger",
    ("billing_settlement_receipt", ""): "trigger",
    ("billing_staff_invoice", "requested_invoice uuid"): "boolean",
    ("comms_due_reminders_v1", ""): "SETOF uuid",
    (
        "comms_operation_callback_scope",
        "requested_provider text, requested_reference text",
    ): "TABLE(operation_id uuid, organization_id uuid, clinic_id uuid, actor_id uuid)",
    ("comms_operation_scope", "requested_operation uuid"): (
        "TABLE(organization_id uuid, clinic_id uuid, actor_id uuid)"
    ),
    ("comms_operation_state_counts_v1", ""): (
        "TABLE(status text, operation_count bigint, "
        "oldest_created_at timestamp with time zone)"
    ),
    ("comms_adopt_late_reference", "reference text"): "uuid",
    ("comms_attempt_scope", "requested uuid, OUT status text, OUT account uuid"): (
        "record"
    ),
    ("comms_claim_send_permit", "requested uuid"): "text",
    ("comms_close_unsent_attempt", "requested uuid, outcome text, reason text"): (
        "boolean"
    ),
    (
        "comms_record_send_outcome",
        "requested uuid, outcome text, reference text, proof text",
    ): "boolean",
    ("comms_reconcile_attempts", "requested_message uuid, requested_current uuid"): (
        "void"
    ),
    ("comms_recover_pending_v1", ""): "SETOF uuid",
    ("comms_schedule_reminders_v1", ""): "trigger",
    ("configuration_guard", ""): "trigger",
    ("consent_audit_scope", "record_id uuid, event_name text"): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid)"
    ),
    ("consent_guard", ""): "trigger",
    ("consent_immutable", ""): "trigger",
    ("consent_session", ""): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid, "
        "patient_id uuid, enrollment_id uuid)"
    ),
    ("ehr_assigned", "requested_encounter uuid"): "boolean",
    ("ehr_addendum_guard", ""): "trigger",
    ("ehr_attachment_guard", ""): "trigger",
    ("ehr_autosave_guard", ""): "trigger",
    ("ehr_binding_guard", ""): "trigger",
    ("ehr_template_guard", ""): "trigger",
    ("questionnaire_template_state_guard", ""): "trigger",
    ("ehr_care", "requested_encounter uuid"): "boolean",
    ("ehr_encounter_close_guard", ""): "trigger",
    ("ehr_history_care", "requested_encounter uuid"): "boolean",
    ("ehr_history_guard", ""): "trigger",
    ("ehr_next_version", "requested_document uuid"): "integer",
    ("ehr_version_scope", "requested_clinic uuid, requested_version uuid"): "uuid",
    ("end_patient_session", "requested_session uuid"): "void",
    ("has_permission", "perm text, clinic uuid, enrollment uuid"): "boolean",
    ("principal_scope", "requested_principal uuid, requested_clinic uuid"): "uuid",
    ("principal_has", "perm text, clinic uuid"): "boolean",
    ("identity_queue_quotas", "requested_org uuid"): "jsonb",
    ("identity_scope_guard", ""): "trigger",
    ("list_active_clinic_physicians", "requested_clinic uuid"): (
        "TABLE(user_id uuid, display_label text)"
    ),
    ("load_current_user", ""): "SETOF identity_user",
    ("overlay_plain_text_guard", ""): "trigger",
    ("patient_booking_event_immutable", ""): "trigger",
    ("patient_booking_guard", ""): "trigger",
    (
        "patient_booking_lock_availability",
        "practitioners uuid[], starts timestamp with time zone[], "
        "ends timestamp with time zone[]",
    ): "SETOF uuid",
    ("patient_booking_practitioner", "requested_practitioner uuid"): "boolean",
    ("patient_booking_receipt", ""): "trigger",
    ("patient_booking_scope", ""): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid, "
        "patient_id uuid, enrollment_id uuid, clinic_name character varying, "
        "timezone character varying)"
    ),
    ("patient_booking_slots", "requested_day date, ignored_appointment uuid"): (
        "TABLE(practitioner_id uuid, display_label text, "
        "start_at timestamp with time zone, end_at timestamp with time zone)"
    ),
    ("patient_service_slots", "requested_day date, requested_service uuid"): (
        "TABLE(practitioner_id uuid, display_label text, "
        "start_at timestamp with time zone, end_at timestamp with time zone, "
        "resource_ids uuid[])"
    ),
    ("patient_session_overview", "kek text"): (
        "TABLE(session_id uuid, patient_name character varying, "
        "clinic_name character varying, enrolled_at timestamp with time zone, "
        "operations text[], expires_at timestamp with time zone, "
        "idle_expires_at timestamp with time zone)"
    ),
    ("prescription_close_guard", ""): "trigger",
    ("prescription_document_guard", ""): "trigger",
    ("prescription_issuance_guard", ""): "trigger",
    (
        "prescription_document_open",
        "kek text, organization_id uuid, purpose text, envelope bytea",
    ): "bytea",
    ("prescription_draft_guard", ""): "trigger",
    ("prescription_content_guard", ""): "trigger",
    ("prescription_current_document_guard", ""): "trigger",
    ("prescription_item_guard", ""): "trigger",
    ("prescription_favorite_guard", ""): "trigger",
    ("prescription_signature_class_guard", ""): "trigger",
    ("prescription_patient_document_bytes", "kek text, requested_document uuid"): (
        "bytea"
    ),
    ("prescription_patient_documents", ""): (
        "TABLE(document_id uuid, document_version integer, state text, "
        "issued_at timestamp with time zone)"
    ),
    ("prescription_patient_documents", "kek text"): (
        "TABLE(document_id uuid, document_version integer, state text, "
        "issued_at timestamp with time zone, verification_url text)"
    ),
    ("prescription_release_guard", ""): "trigger",
    ("prescription_revocation_guard", ""): "trigger",
    ("prescription_signature_callback_guard", ""): "trigger",
    (
        "prescription_signature_callback_scope",
        "requested_provider text, requested_reference text",
    ): (
        "TABLE(operation_id uuid, organization_id uuid, clinic_id uuid, "
        "actor_id uuid, provider text)"
    ),
    ("prescription_signature_guard", ""): "trigger",
    ("prescription_signature_sequence", ""): "trigger",
    ("prescription_signature_scope", "requested_operation uuid"): (
        "TABLE(organization_id uuid, clinic_id uuid, actor_id uuid, provider text)"
    ),
    (
        "prescription_verify",
        "kek text, requested_handle text, allow_synthetic boolean",
    ): (
        "TABLE(status text, document_version integer, "
        "issued_at timestamp with time zone, content_digest text, "
        "signed_digest text, issuer_label text, clinic_label text)"
    ),
    (
        "prescription_verify_allowance",
        "requested_probe bytea, max_lookups integer, window_seconds integer",
    ): "boolean",
    (
        "prescription_verify_synthetic",
        "signed_bytes bytea, content_digest text, signer_subject text, "
        "operation_ref text, not_before timestamp with time zone",
    ): "boolean",
    ("protected_tenant", ""): "uuid",
    ("providers_clinic_member", "requested_clinic uuid"): "boolean",
    ("providers_patient_status", ""): "TABLE(capability_key text, state text)",
    (
        "providers_support_status",
        "requested_grant uuid, requested_clinic uuid, requested_session bytea",
    ): "TABLE(capability_key text, state text)",
    (
        "questionnaire_completion",
        "requested_clinic uuid, requested_enrollment uuid",
    ): "TABLE(response_id uuid, state character varying, revision integer)",
    ("questionnaire_immutable", ""): "trigger",
    ("questionnaire_patient_enrollment", ""): "uuid",
    ("questionnaire_receipt", ""): "trigger",
    ("questionnaire_response_guard", ""): "trigger",
    ("questionnaire_staff", "requested_clinic uuid, roles text[]"): "boolean",
    ("redeem_patient_invitation", "requested_clinic uuid, requested_hash bytea"): (
        "TABLE(session_id uuid)"
    ),
    ("retention_author_label", "requested_user uuid"): "text",
    ("retention_care", "requested_clinic uuid, requested_patient uuid"): "boolean",
    ("retention_care_patients", "requested_clinic uuid"): "TABLE(patient_id uuid)",
    ("retention_guard", ""): "trigger",
    ("retention_immutable", ""): "trigger",
    ("retention_patient_releases", ""): (
        "TABLE(release_id uuid, version_id uuid, document_id uuid, "
        "encounter_id uuid, version_number integer, state text, "
        "content_digest text, finalized_at timestamp with time zone, "
        "amendment_of_version integer, author_label text, content bytea, "
        "released_at timestamp with time zone)"
    ),
    ("retention_record_scope", "requested_class text, requested_record uuid"): (
        "TABLE(record_clinic uuid, record_organization uuid, "
        "record_created timestamp with time zone)"
    ),
    ("retention_records_session", ""): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid, patient_id uuid)"
    ),
    ("teleconsult_assigned", "requested_session uuid"): "boolean",
    ("teleconsult_binding_guard", ""): "trigger",
    ("teleconsult_clinician", "requested_session uuid"): "boolean",
    ("teleconsult_credential_guard", ""): "trigger",
    ("teleconsult_fail", "requested_session uuid, reason text"): "boolean",
    ("teleconsult_immutable", ""): "trigger",
    (
        "teleconsult_mode_transition_scope",
        "requested_session uuid, requested_role text",
    ): ("TABLE(actor_id uuid, organization_id uuid, clinic_id uuid, latest_kind text)"),
    ("teleconsult_patient_match", "requested_session uuid"): "boolean",
    ("teleconsult_room_state", "requested_session uuid"): "text",
    ("teleconsult_session_guard", ""): "trigger",
    ("teleconsult_session_scope", "requested_session uuid"): (
        "TABLE(clinic_id uuid, patient_id uuid, physician_id uuid, "
        "state character varying, encounter_state character varying, "
        "consent_id uuid)"
    ),
    ("touch_patient_session", "requested_session uuid"): (
        "TABLE(session_id uuid, organization_id uuid, clinic_id uuid, "
        "patient_id uuid, enrollment_id uuid, operations text[], "
        "expires_at timestamp with time zone, "
        "idle_expires_at timestamp with time zone)"
    ),
    ("user_has_org", "requested_org uuid"): "boolean",
    ("user_organizations", ""): "SETOF uuid",
    ("waitlist_binding", ""): "trigger",
    ("waitlist_staff", "requested_clinic uuid"): "boolean",
    ("workflows_bundle_selection_guard", ""): "trigger",
    ("workflows_care_due", "due_by timestamp with time zone"): (
        "TABLE(kind text, record_id uuid)"
    ),
    ("workflows_care_guard", ""): "trigger",
    ("workflows_care_items", "due_by timestamp with time zone, requested uuid"): (
        "TABLE(kind text, record_id uuid, organization_id uuid, clinic_id uuid, "
        "actor_id uuid, due timestamp with time zone)"
    ),
    ("workflows_care_park", "requested_kind text, requested uuid"): "boolean",
    ("workflows_care_scope", "requested_kind text, requested uuid"): (
        "TABLE(organization_id uuid, clinic_id uuid, actor_id uuid)"
    ),
    ("workflows_care_occurrence_scope", "clinic uuid, requested_occurrence uuid"): (
        "uuid"
    ),
    ("workflows_care_source_current", "requested_action uuid"): "boolean",
    ("workflows_care_system_task_valid", "row_data jsonb"): "boolean",
    ("workflows_care_version_scope", "clinic uuid, requested_version uuid"): (
        "TABLE(encounter_id uuid, enrollment_id uuid, state text)"
    ),
    ("workflows_due_steps", "due_at timestamp with time zone"): "TABLE(step_id uuid)",
    ("workflows_due_tasks", "due_at timestamp with time zone"): "TABLE(task_id uuid)",
    ("workflows_guard", ""): "trigger",
    ("workflows_now", ""): "timestamp with time zone",
    ("workflows_owned", "clinic uuid, owner_user uuid, owner_role text"): "boolean",
    ("workflows_owner_valid", "clinic uuid, owner_user uuid, owner_role text"): (
        "boolean"
    ),
    ("workflows_predecessor_ready", "clinic uuid, requested_task uuid"): "boolean",
    ("workflows_reference_valid", "ref jsonb, tenant uuid, clinic uuid"): "boolean",
    (
        "workflows_staff_catalog",
        "clinic uuid",
    ): "TABLE(user_id uuid, display_label text)",
    ("workflows_step_scope", "requested_step uuid"): (
        "TABLE(organization_id uuid, clinic_id uuid, actor_id uuid)"
    ),
    ("workflows_steps_valid", "steps jsonb"): "boolean",
    ("workflows_task_scope", "requested_task uuid"): (
        "TABLE(organization_id uuid, clinic_id uuid, actor_id uuid)"
    ),
    # Plan item 30.
    ("ehr_pack_guard", ""): "trigger",
    ("ehr_pack_use_guard", ""): "trigger",
    **orders_catalog.RESULTS,
    **portal_catalog.RESULTS,
    **comms_inbox_catalog.RESULTS,
    **portal_messages_catalog.RESULTS,
    **front_desk_catalog.RESULTS,
    **coordination_catalog.RESULTS,
    **inventory_catalog.RESULTS,
    **interop_catalog.RESULTS,
    **insurance_catalog.RESULTS,
}


def test_resolver_table_privileges_are_an_exact_allowlist() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_name, privilege_type
            FROM information_schema.role_table_grants
            WHERE grantee = 'clinic_resolver' AND table_schema = 'clinic_app'
            UNION ALL
            SELECT '<default-table>', acl.privilege_type
            FROM pg_catalog.pg_default_acl AS defaults
            CROSS JOIN LATERAL pg_catalog.aclexplode(defaults.defaclacl) AS acl
            JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
            WHERE defaults.defaclobjtype = 'r'
              AND grantee.rolname = 'clinic_resolver'
            """
        )
        table_grants = set(cursor.fetchall())
        cursor.execute(
            """
            SELECT class.relname, attribute.attname, acl.privilege_type
            FROM pg_catalog.pg_attribute AS attribute
            JOIN pg_catalog.pg_class AS class ON class.oid = attribute.attrelid
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = class.relnamespace
            CROSS JOIN LATERAL pg_catalog.aclexplode(attribute.attacl) AS acl
            JOIN pg_catalog.pg_roles AS grantee ON grantee.oid = acl.grantee
            WHERE namespace.nspname = 'clinic_app'
              AND grantee.rolname = 'clinic_resolver'
            """
        )
        column_grants = cursor.fetchall()

    assert table_grants == RESOLVER_TABLE_GRANTS
    assert set(column_grants) == RESOLVER_COLUMN_GRANTS


def test_resolver_functions_have_exact_hardened_catalog_posture() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT procedure.proname,
                   pg_catalog.pg_get_function_identity_arguments(procedure.oid),
                   procedure.proowner::regrole::text,
                   procedure.prosecdef, procedure.provolatile,
                   procedure.proparallel, procedure.proconfig,
                   NOT EXISTS (
                       SELECT 1
                       FROM pg_catalog.aclexplode(COALESCE(
                           procedure.proacl,
                           pg_catalog.acldefault('f', procedure.proowner)
                       )) AS acl
                       WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
                   ),
                   pg_catalog.has_function_privilege(
                       'clinic_app', procedure.oid, 'EXECUTE'
                   ),
                   ARRAY(
                       SELECT COALESCE(grantee.rolname, 'PUBLIC')
                       FROM pg_catalog.aclexplode(COALESCE(
                           procedure.proacl,
                           pg_catalog.acldefault('f', procedure.proowner)
                       )) AS acl
                       LEFT JOIN pg_catalog.pg_roles AS grantee
                         ON grantee.oid = acl.grantee
                       WHERE acl.privilege_type = 'EXECUTE'
                       ORDER BY 1
                   ),
                   procedure.prorows,
                   pg_catalog.pg_get_function_result(procedure.oid),
                   pg_catalog.pg_get_functiondef(procedure.oid)
            FROM pg_catalog.pg_proc AS procedure
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = procedure.pronamespace
            WHERE namespace.nspname = 'clinic_app'
              AND procedure.proowner = 'clinic_resolver'::pg_catalog.regrole
            ORDER BY procedure.proname
            """
        )
        functions = cursor.fetchall()

    assert {(row[0], row[1]) for row in functions} == FUNCTION_SIGNATURES
    assert len(functions) == len(FUNCTION_SIGNATURES)
    for function in functions:
        name = function[0]
        volatility, app_execute, executors = POSTURE_OVERRIDES.get(
            name, ("s", True, ["clinic_app", "clinic_resolver"])
        )
        assert function[2:9] == (
            "clinic_resolver",
            name
            not in journal_catalog.INVOKERS
            | subscriptions_catalog.INVOKERS
            | interop_catalog.INVOKERS
            | {"insurance_guide_read_scope"},
            volatility,
            "u",
            [
                "search_path=pg_catalog, pg_temp"
                if name in identity_lifecycle_catalog.POSTURE
                or name in duplicate_catalog.POSTURE
                or name in journal_catalog.PG_ONLY
                or name in enterprise_catalog.POSTURE
                else "search_path=pg_catalog, clinic_app, pg_temp"
            ],
            True,
            app_execute,
        )
        assert function[9] == executors
        if name == "load_current_user":
            assert function[10] == 1.0
        assert "EXECUTE " not in function[12].upper()

    results = {(row[0], row[1]): row[11] for row in functions}
    assert results == FUNCTION_RESULTS
