from typing import Final

import psycopg
import pytest
from apps.crm.rls import CUSTOM_RLS_TABLES as CRM_CUSTOM_RLS_TABLES
from apps.identity.enterprise_contract import TABLES as ENTERPRISE_TABLES
from apps.identity.models import (
    Clinic,
    ClinicConfiguration,
    Organization,
    UserClinicRole,
)
from apps.insurance.rls import TABLES as INSURANCE_TABLES
from apps.interop.rls import CUSTOM_RLS_TABLES as INTEROP_CUSTOM_RLS_TABLES
from apps.tenancy import posture
from apps.tenancy.models import TenantScopedModel
from django.apps import apps as django_apps
from django.db import connection

from infra.inventory_catalog import TABLES as INVENTORY_TABLES

pytestmark = pytest.mark.django_db(transaction=True)

# The expected tenant surface is derived from the per-app posture
# registries (apps/<app>/rls.py) aggregated by apps.tenancy.posture.
EXPECTED_TENANT_COLUMNS: Final = posture.expected_tenant_columns()
SELECT_ONLY_RUNTIME_TABLES: Final = posture.select_only_runtime_tables()
SELECT_INSERT_RUNTIME_TABLES: Final = posture.select_insert_runtime_tables()


def test_all_concrete_tenant_models_have_the_exact_rls_policy_set() -> None:
    # Given: every concrete TenantScopedModel plus the Organization tenant root
    tenant_models = {
        model._meta.db_table
        for model in django_apps.get_models()
        if issubclass(model, TenantScopedModel) and not model._meta.abstract
    }
    tenant_models.update(
        model._meta.db_table
        for model in (Organization, Clinic, ClinicConfiguration, UserClinicRole)
    )

    # When: table flags and the tenant-table policies are read
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT class.relname, class.relrowsecurity, class.relforcerowsecurity,
                   class.relowner::regrole::text
            FROM pg_catalog.pg_class AS class
            JOIN pg_catalog.pg_namespace AS namespace
              ON namespace.oid = class.relnamespace
            WHERE namespace.nspname = 'clinic_app'
              AND class.relname = ANY(%s)
            """,
            [list(EXPECTED_TENANT_COLUMNS)],
        )
        table_posture = set(cursor.fetchall())
        cursor.execute(
            """
            SELECT tablename, policyname
            FROM pg_catalog.pg_policies
            WHERE schemaname = 'clinic_app'
              AND tablename = ANY(%s)
            """,
            [list(EXPECTED_TENANT_COLUMNS)],
        )
        policies = set(cursor.fetchall())

    # Then: missing models, missing policies, and extra policies all fail
    # Task-16 session/clinical policies are checked independently, including
    # exact policy names, FORCE RLS and runtime ACLs, in test_questionnaires.
    assert tenant_models == set(EXPECTED_TENANT_COLUMNS) | set(ENTERPRISE_TABLES) | {
        *CRM_CUSTOM_RLS_TABLES,
        # Tasks 66 and 67: exact interop policies, grants, guards and triggers:
        # tests/interop (posture.json).
        *INTEROP_CUSTOM_RLS_TABLES,
        # Requester-bound reporting policies: tests/analytics/test_posture.py.
        "analytics_metricdefinitionversion",
        "analytics_readmodelrefresh",
        "analytics_savedreport",
        "analytics_analystreview",
        # Task 64: exact FORCE-RLS, grants and policies in subscriptions/posture.json.
        "subscriptions_subscription",
        "subscriptions_subscriptionevent",
        "subscriptions_seat",
        "subscriptions_usageevent",
        "subscriptions_usagerollup",
        # Exact receipt-only policies and resolver-only writes: retention tests.
        "retention_artifactpurge",
        # Exact capture/consent/token policies: tests/scribe/test_posture.py.
        "scribe_recordingsession",
        "scribe_captureepoch",
        "scribe_audiochunk",
        "scribe_recordingcommand",
        "scribe_chunktranscription",
        "scribe_transcriptversion",
        "scribe_transcriptsegment",
        "scribe_aidraft",
        "scribe_draftsectionsuggestion",
        "scribe_draftactionproposal",
        "scribe_reviewdecision",
        # Exact requester-only ciphertext and ledger policies: tests/ai/test_posture.py.
        "ai_aiartifact",
        "ai_aiinvocation",
        "ai_aicircuit",
        "ai_agentpolicyversion",
        "ai_agentrun",
        "ai_actionproposal",
        "ai_approval",
        "ai_actionexecution",
        "ai_actionreceipt",
        "ai_compensation",
        # Exact source-bound, resolver-confirmed extraction posture: tests/ai.
        "ai_extractionjob",
        "ai_extractioncandidate",
        # Blinded reviewer policies/ACLs and existing-ledger rollout scope:
        # tests/ai/test_evaluation_authority.py and test_rollout_posture.py.
        "ai_evaluationprotocol",
        "ai_evaluationrun",
        "ai_evaluationrating",
        "ai_modelchangerequest",
        # Clinician/staff care proposal policies: tests/ai/test_care_coordination.py.
        "ai_careproposal",
        # Task 54 front-desk answers, threads and turns: tests/ai/test_posture.py.
        "ai_knowledgearticle",
        "ai_frontdeskthread",
        "ai_frontdeskturn",
        *INSURANCE_TABLES,
        # Bounded append-only clinic settings: test_clinic_settings.
        "identity_clinicconfiguration",
        # Task 19 representation policies/ACLs: tests/patients/test_delegates.py.
        "identity_patientdelegategrant",
        "identity_delegateaccessevent",
        # Task 50 privacy-staff reads, resolver writes: tests/patients/test_dsar.py.
        "intake_datasubjectrequest",
        # Exact user-bound saved-view policy/ACLs: tests/core/test_saved_views.py.
        "identity_savedview",
        # Protected pending captures: tests/identity/test_onboarding.py.
        "identity_signupregistration",
        "identity_onboardingprogress",
        "identity_staffinvitation",
        "identity_authenticatorreset",
        # Exact v1 scope policies: tests/identity/test_permission_scope.py.
        "identity_rolegrant",
        # Task 7 owner-only machine authority: test_agent_posture.
        "identity_serviceprincipal",
        "identity_serviceprincipalgrant",
        "identity_careteammembership",
        "identity_professionalregistration",
        # Exact clinical predicates and ACLs are checked in test_encounters.
        # Exact append-only history policies/ACLs: test_clinical_history.
        "ehr_historyassessment",
        "ehr_problem",
        "ehr_allergy",
        "ehr_specialtytemplate",
        "ehr_encounter",
        "ehr_clinicaldocument",
        "ehr_clinicaldocumentversion",
        "ehr_encounterintakereference",
        # Exact quarantine policies and ACLs are checked in test_attachments.
        "ehr_clinicalattachment",
        # Plan item 27 episodes and autosave state: exact policies, grants and
        # triggers are checked in tests/ehr/test_autosave.py.
        "ehr_episode",
        "ehr_episodeencounter",
        "ehr_drafteditstate",
        "ehr_draftsavereceipt",
        "ehr_encounteraddendum",
        "ehr_addendumsavereceipt",
        # Longitudinal clinical/restricted/projection posture: tests/ehr.
        "ehr_medicationstatement",
        "ehr_observation",
        "ehr_restrictednote",
        "ehr_noteaccessgrant",
        "ehr_copiednoteblock",
        "ehr_timelinerefresh",
        "ehr_timelineprojection",
        # Task-32 author-only drafts and snapshots: test_prescription_drafts.
        "prescription_prescriptiondraft",
        "prescription_documentdraftcontent",
        "prescription_prescriptionitem",
        # Private physician favorites: tests/prescription/test_catalog.py.
        "prescription_medicationfavorite",
        # Task 36 issuer-only immutable receipts/recordings: test_sncr_adapter.
        "prescription_prescriptionissuance",
        "prescription_sncrnumberallocation",
        # Task-33/34 artifacts and signing lifecycle: test_document_artifacts
        # and test_signatures check exact policies and ACLs.
        "prescription_prescriptiondocument",
        "prescription_signatureoperation",
        "prescription_signaturecallback",
        # Task-35 release/revocation policies and ACLs are checked exactly
        # in test_prescription_drafts and test_document_verification.
        "prescription_prescriptiondocumentrelease",
        "prescription_prescriptiondocumentrevocation",
        "intake_questionnairetemplate",
        "intake_questionnaireresponse",
        "intake_questionnaireevent",
        # Task-26 immutable patient decisions are checked in test_consent.
        "consent_consenttext",
        "consent_consentacceptance",
        "consent_consentrevocation",
        "consent_aiusedisclosure",
        "consent_noticeversion",
        "consent_participantacknowledgment",
        "consent_refusalrecord",
        "scheduling_patientbookingevent",
        # Exact definition/reservation policies: scheduling resource tests.
        "scheduling_absence",
        "scheduling_appointmentresource",
        "scheduling_availabilitytemplate",
        "scheduling_holiday",
        "scheduling_resource",
        "scheduling_servicetype",
        # Task-18 manager/patient policies are checked exactly in test_waitlist.
        "scheduling_waitlistentry",
        "scheduling_waitlistoffer",
        # Retention policies/ACLs are checked exactly in test_retention.
        "retention_retentionpolicy",
        "retention_legalhold",
        "retention_recordrelease",
        "retention_recordexport",
        # Teleconsult session policies are checked in test_teleconsult_sessions.
        "teleconsult_teleconsultsession",
        "teleconsult_teleconsultroom",
        "teleconsult_teleconsultcredential",
        "teleconsult_teleconsultevent",
        "teleconsult_teleconsultdevicecheck",
        # Exact clinic billing policies and ACLs are checked in test_invoices.
        "billing_invoice",
        "billing_invoicerevision",
        "billing_settlement",
        "billing_receipt",
        # Immutable synthetic operations/results: test_pix_adapter.
        "billing_pixoperation",
        "billing_pixcharge",
        # Append-only authenticated payment events: test_payment_reconciliation.
        "billing_paymentevent",
        # Task 56: exact custom policies and immutable money posture.
        "billing_journalbook",
        "billing_transferconfirmation",
        "billing_account",
        "billing_journalentry",
        "billing_journalline",
        "billing_practitionerpayoutrule",
        "billing_invoiceterms",
        "billing_journalsettlement",
        "billing_settlementallocation",
        "billing_refund",
        "billing_payout",
        "billing_cashsession",
        "billing_cashsessionevent",
        "billing_psppolicy",
        "billing_pspintent",
        "billing_pspbinding",
        "billing_pspevidence",
        "billing_pspreceipt",
        # Task 58: exact Finance-only fiscal policies and immutable reviews.
        "billing_fiscalconfiguration",
        "billing_fiscaldocument",
        "billing_fiscaltransition",
        # Exact owner/task/run policies and ACLs: tests/workflows/test_posture.py.
        "workflows_task",
        "workflows_taskcomment",
        "workflows_workflowdefinitionversion",
        "workflows_workflowrun",
        "workflows_workflowstep",
        # Task 52: exact care policies, ACLs, column grants and triggers are
        # pinned by tests/workflows/test_posture.py (posture.json); the declared
        # runtime and column grants by tests/infra/test_new_app_posture.py.
        "workflows_careplan",
        "workflows_careaction",
        "workflows_referral",
        "workflows_recall",
        "workflows_proassignment",
        "workflows_prooccurrence",
        "workflows_carerefusal",
        # Task 55: exact release/urgent policies, ACLs, column grants and triggers
        # are pinned by tests/workflows/test_posture.py (posture.json).
        "workflows_releasenoticetemplate",
        "workflows_releasedelivery",
        "workflows_urgentcoveragepolicy",
        "workflows_urgentconcern",
        # Plan item 30: exact specialty policies are checked in tests/ehr.
        "ehr_specialtypack",
        "ehr_specialtyentry",
        # Task 31: exact custom policies/ACLs are checked in tests/orders.
        "orders_labaccount",
        "orders_order",
        "orders_orderitem",
        "orders_orderevent",
        "orders_result",
        "orders_resultversion",
        "orders_resultobservation",
        "orders_resultmatch",
        "orders_resultquarantine",
        "orders_resultrejection",
        "orders_resultacknowledgment",
        "orders_resultrelease",
        "orders_resultworkitem",
        *INVENTORY_TABLES,
    }
    assert table_posture == {
        (table, True, True, "clinic_owner") for table in EXPECTED_TENANT_COLUMNS
    }
    assert policies == {
        (table, "tenant_isolation") for table in EXPECTED_TENANT_COLUMNS
    } | {
        ("identity_passkey", "passkey_owner_only"),
        ("identity_organization", "active_organization_runtime"),
        ("scheduling_availabilityblock", "patient_booking_read"),
        ("scheduling_availabilityblock", "agent_grant"),
        # Task 50: service self-booking reads the session clinic's catalog, so
        # the shared write path's selection and window checks run unchanged.
        ("scheduling_servicetype", "patient_booking_read"),
        ("scheduling_resource", "patient_booking_read"),
        ("scheduling_availabilitytemplate", "patient_booking_read"),
        ("scheduling_appointment", "patient_booking_read"),
        ("scheduling_appointment", "patient_booking_insert"),
        ("scheduling_appointment", "patient_booking_update"),
        # Lifecycle v2: patients read their own appointments' receipts (replay).
        ("scheduling_appointmenttransition", "patient_booking_read"),
        ("scheduling_queueentry", "reception_scope"),
        ("scheduling_roomstatus", "reception_scope"),
        ("scheduling_cliniciandelay", "reception_scope"),
        ("scheduling_displaydevice", "reception_scope"),
        # Task 66: rolled-back imported enrollments are hidden from every read.
        ("intake_patientclinicenrollment", "interop_import_visibility"),
        ("intake_duplicatecandidate", "interop_import_visibility"),
        # The suggestion keeps tenant isolation; pending output has a distinct
        # restrictive SELECT policy whose expression and roles are checked in AI.
        ("comms_suggestedreply", "pending_output_read"),
    }


def test_tenant_policies_are_public_permissive_all_and_fail_closed() -> None:
    # Given: the immutable foundation and versioned Phase 1A policy targets
    # When: PostgreSQL deparses every policy expression
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT policies.tablename, policies.permissive, policies.roles,
                   policies.cmd, policies.qual, policies.with_check
            FROM pg_catalog.pg_policies AS policies
            WHERE policies.schemaname = 'clinic_app'
              AND policies.tablename = ANY(%s)
              AND policies.policyname = 'tenant_isolation'
            ORDER BY policies.tablename
            """,
            [list(EXPECTED_TENANT_COLUMNS)],
        )
        policy_rows = cursor.fetchall()

    # Then: each policy has identical fail-closed USING and WITH CHECK clauses
    assert len(policy_rows) == len(EXPECTED_TENANT_COLUMNS)
    for table, permissive, roles, command, using, with_check in policy_rows:
        tenant_column = EXPECTED_TENANT_COLUMNS[table]
        expected_expression = (
            f"({tenant_column} = (NULLIF(current_setting("
            "'app.current_tenant'::text, true), ''::text))::uuid)"
        )
        expected_expression = f"({expected_expression} AND enterprise_staff_context())"
        assert permissive == "PERMISSIVE"
        assert roles == ["public"]
        assert command == "ALL"
        assert using == expected_expression
        assert with_check == expected_expression


def test_runtime_role_and_tenant_table_privileges_are_exact(
    app_database_url: str,
) -> None:
    # Given: a runtime connection and the expected tenant-table DML surface
    with psycopg.connect(app_database_url) as app_connection:
        runtime_posture = app_connection.execute(
            """
            SELECT current_user, role.rolsuper, role.rolbypassrls,
                   role.rolcreatedb
            FROM pg_catalog.pg_roles AS role
            WHERE role.rolname = current_user
            """
        ).fetchone()

    # When: explicit table and sensitive-user grants are enumerated
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_name, privilege_type
            FROM information_schema.role_table_grants
            WHERE grantee = 'clinic_app'
              AND table_schema = 'clinic_app'
              AND table_name = ANY(%s)
            """,
            [list(EXPECTED_TENANT_COLUMNS)],
        )
        tenant_grants = set(cursor.fetchall())
        cursor.execute(
            """
            SELECT table_name, column_name
            FROM information_schema.role_column_grants
            WHERE grantee = 'clinic_app'
              AND table_schema = 'clinic_app'
              AND table_name = ANY(%s)
              AND privilege_type = 'UPDATE'
            """,
            [list(EXPECTED_TENANT_COLUMNS)],
        )
        tenant_column_updates = set(cursor.fetchall())
        cursor.execute(
            """
            SELECT privilege_type FROM information_schema.role_table_grants
            WHERE grantee = 'clinic_app' AND table_schema = 'clinic_app'
              AND table_name = 'identity_user'
            UNION ALL
            SELECT privilege_type FROM information_schema.role_column_grants
            WHERE grantee = 'clinic_app' AND table_schema = 'clinic_app'
              AND table_name = 'identity_user'
            """
        )
        user_grants = cursor.fetchall()
        cursor.execute(
            """
            SELECT rolname, rolcanlogin, rolsuper, rolbypassrls, rolcreatedb
            FROM pg_catalog.pg_roles
            WHERE rolname = ANY(%s)
            """,
            [
                [
                    "clinic_owner",
                    "clinic_app",
                    "clinic_agent",
                    "clinic_resolver",
                    "clinic_super",
                ]
            ],
        )
        role_posture = set(cursor.fetchall())

    # Then: app is ordinary, tenant DML is narrow, and User is fully denied
    assert runtime_posture == ("clinic_app", False, False, False)
    assert tenant_grants == {
        (table, "SELECT") for table in SELECT_ONLY_RUNTIME_TABLES
    } | {
        (table, privilege)
        for table in SELECT_INSERT_RUNTIME_TABLES
        for privilege in ("SELECT", "INSERT")
    } | {
        ("tenancy_tenantprobe", privilege)
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE")
    }
    assert user_grants == []
    assert tenant_column_updates == {
        ("scheduling_queueentry", "state"),
        ("scheduling_queueentry", "room_id"),
        ("scheduling_queueentry", "room_unit"),
        ("scheduling_roomstatus", "state"),
        ("scheduling_cliniciandelay", "minutes"),
        ("scheduling_displaydevice", "active"),
        ("scheduling_appointment", "last_command_id"),
        ("intake_duplicatecandidate", "state"),
        ("intake_patientalias", "active"),
        ("intake_patientalias", "deactivated_at"),
        ("intake_patientalias", "deactivated_by_id"),
        ("intake_patientalias", "deactivation_session_id"),
        ("intake_patientalias", "deactivation_reason"),
        ("identity_passkey", "removed_at"),
        ("comms_integrationoperation", "attempt_count"),
        ("comms_integrationoperation", "last_callback_event_id"),
        ("comms_integrationoperation", "last_error"),
        ("comms_integrationoperation", "provider_reference"),
        ("comms_integrationoperation", "status"),
        ("comms_integrationoperation", "updated_at"),
        ("comms_conversation", "assignee_id"),
        ("comms_conversation", "contact_label"),
        ("comms_conversation", "enrollment_id"),
        ("comms_conversation", "last_activity_at"),
        ("comms_conversation", "needs_clinician"),
        ("comms_conversation", "purpose"),
        ("comms_conversation", "revision"),
        ("comms_conversation", "state"),
        ("comms_conversation", "triage_category"),
        ("comms_conversation", "updated_at"),
        ("comms_message", "provider_state"),
        ("comms_quickreply", "active"),
        ("comms_suggestedreply", "decided_by_id"),
        ("comms_suggestedreply", "state"),
        ("comms_suggestedreply", "used_message_id"),
        ("comms_templateversion", "approval_changed_at"),
        ("comms_templateversion", "approval_status"),
        ("intake_patientchannelpreference", "opted_in"),
        ("intake_patientchannelpreference", "updated_at"),
        ("intake_patientchannelpreference", "version"),
        ("intake_patientcontact", "destination"),
        ("intake_patientcontact", "destination_version"),
        ("intake_patientcontact", "updated_at"),
        ("intake_patientaccessgrant", "revoked_at"),
        ("intake_patientcontact", "verification_method"),
        ("intake_patientcontact", "verified_at"),
        ("intake_patientcontact", "verified_version"),
        ("intake_patientsession", "revoked_at"),
        ("scheduling_absence", "active"),
        ("intake_patient", "birth_date"),
        ("intake_patient", "full_name"),
        ("intake_patient", "full_name_index"),
        ("scheduling_appointment", "cancellation_reason"),
        ("scheduling_appointment", "cancelled_at"),
        ("scheduling_appointment", "end_at"),
        ("scheduling_appointment", "start_at"),
        ("scheduling_appointment", "status"),
        ("scheduling_appointment", "updated_at"),
        ("scheduling_availabilityblock", "retired_at"),
        ("scheduling_availabilityblock", "updated_at"),
        ("scheduling_availabilitytemplate", "active"),
        ("scheduling_holiday", "active"),
        ("scheduling_resource", "active"),
        ("scheduling_servicetype", "active"),
        ("tenancy_tenantprobe", "id"),
        ("tenancy_tenantprobe", "label"),
        ("tenancy_tenantprobe", "organization_id"),
    }
    assert role_posture == {
        ("clinic_owner", True, False, False, False),
        ("clinic_app", True, False, False, False),
        ("clinic_agent", True, False, False, False),
        ("clinic_resolver", False, False, True, False),
        ("clinic_super", True, True, False, False),
    }


def test_user_preference_table_is_user_bound_without_delete() -> None:
    # Given: the per-user display preference table (design system v2)
    # When: its row security and runtime grants are read
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT class.relrowsecurity, class.relforcerowsecurity,
                   class.relowner::regrole::text
            FROM pg_catalog.pg_class AS class
            WHERE class.oid = 'clinic_app.identity_userpreference'::regclass
            """
        )
        posture = cursor.fetchone()
        cursor.execute(
            """
            SELECT policyname, roles FROM pg_catalog.pg_policies
            WHERE schemaname = 'clinic_app' AND tablename = 'identity_userpreference'
            """
        )
        policies = cursor.fetchall()
        cursor.execute(
            """
            SELECT privilege_type FROM information_schema.role_table_grants
            WHERE grantee = 'clinic_app' AND table_schema = 'clinic_app'
              AND table_name = 'identity_userpreference'
            """
        )
        grants = {row[0] for row in cursor.fetchall()}

    # Then: forced RLS bound to the user GUC, and no DELETE or full UPDATE
    assert posture == (True, True, "clinic_owner")
    assert policies == [("userpreference_owner_only", ["clinic_app"])]
    assert grants == {"SELECT", "INSERT"}
