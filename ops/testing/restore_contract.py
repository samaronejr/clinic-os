"""Define the closed logical-recovery archive and source-scope contract.

Every relation in the ``clinic_app`` schema has exactly one classification:

- ``DOMAIN_RELATIONS``: data restored through the fixed archive manifest;
- ``SEQUENCE_TARGETS``: sequences restored and advanced past their table;
- ``REQUIRED_EMPTY``: must hold zero source rows, so nothing is lost;
- ``TARGET_OWNED_RELATIONS``: excluded, each with its written reason.

Every exclusion names one relation; there are no prefix exclusions, so a
new relation can never inherit a classification silently.
``tests/infra/test_recovery_manifest.py`` derives the relation set from the
live migrated catalog and fails on any relation left unclassified.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Never

DOMAIN_RELATIONS: Final = (
    "analytics_analystreview",
    "analytics_metricdefinitionversion",
    "analytics_readmodelrefresh",
    "analytics_savedreport",
    "subscriptions_plan",
    "subscriptions_entitlement",
    "subscriptions_subscription",
    "subscriptions_subscriptionevent",
    "subscriptions_seat",
    "subscriptions_usageevent",
    "subscriptions_usagerollup",
    "ai_evaluationprotocol",
    "ai_evaluationrun",
    "ai_evaluationrating",
    "ai_modelchangerequest",
    "ai_actionexecution",
    "ai_actionproposal",
    "ai_actionreceipt",
    "ai_agentpolicyversion",
    "ai_agentrun",
    "ai_aiartifact",
    "ai_aicircuit",
    "ai_aiinvocation",
    "ai_approval",
    # Task 53 care proposals: plain-text-free review history of model items.
    "ai_careproposal",
    "ai_compensation",
    "ai_extractioncandidate",
    "ai_extractionjob",
    # Task 54 front desk: reviewed answers, agent threads and turns (no text).
    "ai_frontdeskthread",
    "ai_frontdeskturn",
    "ai_knowledgearticle",
    "ai_gatewayswitch",
    "ai_modelconfiguration",
    "audit_event",
    "billing_invoice",
    "billing_invoicerevision",
    "billing_paymentevent",
    "billing_pixcharge",
    "billing_pixoperation",
    "billing_receipt",
    "billing_settlement",
    # Task 56: every operational fact, reservation and counted close is durable.
    "billing_journalbook",
    "billing_account",
    "billing_journalentry",
    "billing_journalline",
    "billing_practitionerpayoutrule",
    "billing_invoiceterms",
    "billing_journalsettlement",
    "billing_settlementallocation",
    "billing_refund",
    "billing_payout",
    "billing_transferconfirmation",
    "billing_cashsession",
    "billing_cashsessionevent",
    "billing_pspbinding",
    "billing_pspevidence",
    "billing_pspintent",
    "billing_psppolicy",
    "billing_pspreceipt",
    "billing_fiscalconfiguration",
    "billing_fiscaldocument",
    "billing_fiscaltransition",
    "comms_appointmentreminder",
    # Task 51 inbox: threads, messages, notes, templates and provider accounts
    # are durable conversation history; keys are secret files, never rows.
    "comms_conversation",
    "comms_inboundevent",
    "comms_integrationoperation",
    "comms_internalnote",
    "comms_message",
    "comms_messagemeter",
    "comms_participant",
    "comms_provideraccount",
    "comms_providermacsecret",
    "comms_quickreply",
    "comms_suggestedreply",
    "comms_templateversion",
    "consent_aiusedisclosure",
    "consent_consentacceptance",
    "consent_consentrevocation",
    "consent_consenttext",
    "consent_noticeversion",
    "consent_participantacknowledgment",
    "consent_refusalrecord",
    "ehr_addendumsavereceipt",
    "ehr_allergy",
    "ehr_clinicalattachment",
    "ehr_clinicaldocument",
    "ehr_clinicaldocumentversion",
    "ehr_copiednoteblock",
    "ehr_discarded_content",
    "ehr_drafteditstate",
    "ehr_draftsavereceipt",
    "ehr_encounter",
    "ehr_encounteraddendum",
    "ehr_encounterintakereference",
    "ehr_episode",
    "ehr_episodeencounter",
    "ehr_historyassessment",
    "ehr_medicationstatement",
    "ehr_noteaccessgrant",
    "ehr_observation",
    "ehr_problem",
    "ehr_restrictednote",
    "ehr_specialtytemplate",
    "ehr_timelineprojection",
    "ehr_timelinerefresh",
    # Task-15 protected captures, recovery hashes and retained lifecycle history.
    "identity_authenticatorreset",
    "identity_authenticatorretirement",
    # Tenant authority/history is recovery data, never a framework exclusion.
    "identity_careteammembership",
    "identity_clinic",
    "identity_clinicconfiguration",
    "identity_onboardingprogress",
    "identity_organization",
    "identity_passkey",
    # Verified representation and revoked history are durable authority data.
    "identity_patientdelegategrant",
    "identity_physicianevidence",
    "identity_physicianprofile",
    "identity_professionalregistration",
    "identity_recoverybatch",
    "identity_recoverycode",
    "identity_rolegrant",
    # User-owned view preferences, including terminal archival, are durable data.
    "identity_savedview",
    # Machine principals and grants, revoked history included (todo 7).
    "identity_serviceprincipal",
    "identity_serviceprincipalgrant",
    "identity_sessionrecord",
    "identity_signupregistration",
    "identity_staffinvitation",
    # Resolver-owned TOTP secret store (0050); durable, restored with its device.
    "identity_totpsecret",
    "identity_user",
    "identity_userclinicrole",
    "identity_userpreference",
    "intake_clinicintakepolicy",
    # LGPD data-subject requests and their SLA task links (todo 50).
    "intake_datasubjectrequest",
    "intake_demographicscorrection",
    "intake_duplicatecandidate",
    "intake_emergencycontact",
    "intake_insurancemembership",
    "intake_mergedecision",
    "intake_patient",
    "intake_patientaccessgrant",
    "intake_patientaddress",
    "intake_patientalias",
    "intake_patientchannelpreference",
    "intake_patientclinicenrollment",
    "intake_patientcontact",
    "intake_patientcontactevent",
    "intake_patientdemographics",
    "intake_patientduplicateindex",
    "intake_patientidentifier",
    "intake_patientmergetransfer",
    "intake_patientsession",
    "intake_questionnaireevent",
    "intake_questionnaireresponse",
    "intake_questionnairetemplate",
    "otp_static_staticdevice",
    "otp_totp_totpdevice",
    "prescription_prescriptiondocument",
    "prescription_documentdraftcontent",
    "prescription_prescriptiondocumentrelease",
    "prescription_prescriptiondocumentrevocation",
    "prescription_prescriptiondraft",
    "prescription_prescriptionissuance",
    "prescription_prescriptionitem",
    "prescription_sncrnumberallocation",
    "prescription_signaturecallback",
    "prescription_signatureoperation",
    "prescription_verificationprobe",
    "prescription_medicationcatalogimport",
    "prescription_medicationcatalogentry",
    "prescription_medicationfavorite",
    "retention_legalhold",
    "retention_artifactpurge",
    "retention_recordexport",
    "retention_recordrelease",
    "retention_retentionpolicy",
    "scheduling_absence",
    "scheduling_appointment",
    "scheduling_appointmentresource",
    "scheduling_appointmentseries",
    "scheduling_appointmenttransition",
    "scheduling_availabilityblock",
    "scheduling_availabilitytemplate",
    "scheduling_cliniciandelay",
    "scheduling_displaydevice",
    "scheduling_holiday",
    "scheduling_patientbookingevent",
    "scheduling_queueentry",
    "scheduling_resource",
    "scheduling_roomstatus",
    "scheduling_seriesexception",
    "scheduling_servicetype",
    "scheduling_waitlistentry",
    "scheduling_waitlistoffer",
    "scribe_audiochunk",
    "scribe_aidraft",
    "scribe_captureepoch",
    "scribe_chunktranscription",
    "scribe_draftactionproposal",
    "scribe_draftsectionsuggestion",
    "scribe_recordingcommand",
    "scribe_recordingsession",
    "scribe_reviewdecision",
    "scribe_transcriptsegment",
    "scribe_transcriptversion",
    "teleconsult_teleconsultcredential",
    "teleconsult_teleconsultdevicecheck",
    "teleconsult_teleconsultevent",
    "teleconsult_teleconsultroom",
    "teleconsult_teleconsultsession",
    "tenancy_tenantdatakey",
    "workflows_task",
    "workflows_taskcomment",
    "workflows_workflowdefinitionversion",
    "workflows_workflowrun",
    "workflows_workflowstep",
    # Task 52: care plans and their coordination history are durable tenant data.
    "workflows_careplan",
    "workflows_careaction",
    "workflows_referral",
    "workflows_recall",
    "workflows_proassignment",
    "workflows_prooccurrence",
    # The care scanner's refusal evidence is tenant data too.
    "workflows_carerefusal",
    # Task 55: approved release wording, delivery provenance, coverage policy
    # versions and urgent-concern accountability are durable tenant data.
    "workflows_releasenoticetemplate",
    "workflows_releasedelivery",
    "workflows_urgentcoveragepolicy",
    "workflows_urgentconcern",
    # Plan item 30: live-catalog durable relations, retained on uninstall.
    "ehr_specialtyentry",
    "ehr_specialtypack",
    # Task 31: sources, exact matches, exceptions and audience history are durable.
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
    # Inventory (plan 61): retained source relations; live census is pending.
    "inventory_supplier",
    "inventory_item",
    "inventory_batch",
    "inventory_location",
    "inventory_minimumstock",
    "inventory_purchasebudget",
    "inventory_purchaserequest",
    "inventory_stockmovement",
    "inventory_equipment",
    "inventory_calibration",
    "inventory_maintenance",
    "inventory_commandreceipt",
    # CRM (plan 62): tenant prospects, consent choices, campaigns and receipts;
    # populated rollback is restore (apps/crm/README.md).
    "crm_referralsource",
    "crm_lead",
    "crm_marketingpreference",
    "crm_campaign",
    "crm_campaignsend",
    "crm_satisfactionsurvey",
    "crm_publicbookingprofile",
    "insurance_payer",
    "insurance_payercontract",
    "insurance_tussterm",
    "insurance_pricetable",
    "insurance_insurancemembership",
    "insurance_guide",
    "insurance_batch",
    "insurance_batchguide",
    "insurance_submission",
    "insurance_return",
    "insurance_glosa",
    "insurance_appeal",
    "insurance_clinicalapproval",
    "insurance_paymentmatch",
    "insurance_payerrequest",
    "insurance_commandreceipt",
    # Governed import (plan 66): immutable sources, append-only states, batch
    # plans, provenance and rollback hide markers; nothing is ever deleted.
    "interop_importmapping",
    "interop_importjob",
    "interop_importfile",
    "interop_importtransition",
    "interop_importbatch",
    "interop_importedrecord",
    "interop_hiddenenrollment",
    # Partner API, webhooks and organization export (plan 67): retained receipts,
    # digests and archive parts; credentials and parts are excluded from export.
    "interop_apiclient",
    "interop_apiclientsecret",
    "interop_apiaccesstoken",
    "interop_apiwritereceipt",
    "interop_webhooksubscription",
    "interop_webhookdelivery",
    "interop_webhookattempt",
    "interop_organizationexport",
    "interop_organizationexportpart",
    # RNDS laboratory-result submissions (plan 68): the retained submission log;
    # populated rollback is restore.
    "interop_rndssubmission",
    # Enterprise identity (plan 65): directory, federation, grants and governance
    # history; additive, populated rollback is restore.
    "identity_ssoconnection",
    "identity_scimtoken",
    "identity_scimresource",
    "identity_scimrolemapping",
    "identity_scimmembership",
    "identity_scimrolebinding",
    "identity_breakglassgrant",
    "identity_supportaccessgrant",
    "identity_governancenotice",
    "identity_unitgovernancechange",
    # DG-R1 (todo 73): delegate reads shown in the patient access log.
    "identity_delegateaccessevent",
)
TABLE_DATA: Final = tuple(f"clinic_app.{relation}" for relation in DOMAIN_RELATIONS)
# Catalog-derived platform domain data has no tenant discriminator. Its archive
# rows are still restored; runtime access must remain SELECT-only, not exempt
# from the recovery ACL proof.
PLATFORM_READ_ONLY_RELATIONS: Final = {
    "ai_gatewayswitch": (
        "owner-written global kill switch and region approvals; "
        "runtime reads the same disabled-by-default controls for every tenant"
    ),
    "ai_modelconfiguration": (
        "owner-written global model/price/terms registry; "
        "runtime selects approved versions without obtaining write authority"
    ),
}
# The synthetic logical archive still refuses non-seed registry data. These
# mixed-scope tables must nevertheless retain FORCE RLS and SELECT-only runtime
# grants on the freshly migrated source and target.
SCOPED_PROVIDER_RELATIONS: Final = (
    "providers_activationrecord",
    "providers_capabilityapproval",
    "providers_capabilityversion",
    "providers_healthevent",
    "providers_providercapability",
)
SEQUENCE_TARGETS: Final = {
    "audit_event_seq_seq": ("audit_event", "seq"),
    "otp_static_staticdevice_id_seq": ("otp_static_staticdevice", "id"),
    "otp_totp_totpdevice_id_seq": ("otp_totp_totpdevice", "id"),
    "scheduling_waitlistentry_id_seq": ("scheduling_waitlistentry", "id"),
    "teleconsult_teleconsultevent_id_seq": ("teleconsult_teleconsultevent", "id"),
}
SEQUENCE_SET: Final = tuple(f"clinic_app.{name}" for name in sorted(SEQUENCE_TARGETS))
REQUIRED_EMPTY: Final = (
    "identity_user_groups",
    "identity_user_user_permissions",
    "otp_static_statictoken",
    # Owner-CLI provider decisions: the fixed manifest does not carry them, so
    # a source holding any is refused before dump instead of losing them.
    "providers_activationrecord",
    "providers_capabilityapproval",
    "providers_healthevent",
    "tenancy_tenantprobe",
)
# Only platform seed rows are recreated under fresh surrogate keys. The
# rehearsal compares the full source registry to that seed, so overrides and
# post-seed versions fail the source gate rather than silently being dropped.
TARGET_SEEDED_RELATIONS: Final = (
    "prescription_prescriptionclasspolicy",
    "providers_capabilityversion",
    "providers_providercapability",
)
# The clean target generates its own receipts under the administrator bootstrap.
# Restoring another database's progress would not prove a committed local step.
TARGET_MIGRATION_JOURNAL: Final = ("clinic_migration", "progress")
TARGET_OWNED_RELATIONS: Final[dict[str, str]] = {
    "analytics_metricfact": (
        "rebuildable authorized view; target migrations recreate it"
    ),
    "analytics_usagefact": (
        "rebuildable authorized view; target migrations recreate it"
    ),
    "prescription_prescriptionclasspolicy": (
        "immutable D-21 migration seed; exact source/target equality required"
    ),
    "audit_event_tenant": "view over audit_event; holds no rows of its own",
    "auth_group": "framework auth groups; UserClinicRole is the only RBAC authority",
    "auth_group_permissions": (
        "framework auth group links; UserClinicRole is the only RBAC authority"
    ),
    "auth_permission": "framework auth permissions recreated by target migrations",
    "django_admin_log": "framework admin log; never recovery scope",
    "django_content_type": "framework state recreated by target migrations",
    "django_migrations": "target migration leaf set must equal the source",
    "django_session": "sessions are never restored; users sign in again",
    "providers_capabilityversion": "target migration seed; exact equality required",
    "providers_providercapability": "target migration seed; overrides are refused",
}
EXCLUDED_RELATIONS: Final = (
    *TARGET_OWNED_RELATIONS,
    *REQUIRED_EMPTY,
)
POSTGRES_VERSION: Final = "16.14"
POSTGRES_IDENTIFIER_MAX_LENGTH: Final = 63


class RestoreContractError(RuntimeError):
    """Reject recovery input before any target mutation."""


@dataclass(frozen=True, slots=True)
class SourceScope:
    """Carry only aggregate pre-dump observations, never restored data."""

    active_writer_count: int
    empty_relation_counts: dict[str, int]
    foreign_audit_organization_count: int
    identity_user_count: int
    organization_count: int
    tenant_data_key_count: int
    totp_without_identity_count: int
    unexpected_domain_relations: tuple[str, ...]
    users_without_role_count: int
    directory_users_without_role_count: int = 0


def dump_argv(database: str) -> tuple[str, ...]:
    """Build the exact container-resident custom archive command."""
    _database_name(database)
    selectors = tuple(
        item
        for relation in (*TABLE_DATA, *SEQUENCE_SET)
        for item in ("--table", relation)
    )
    return (
        "pg_dump",
        "--data-only",
        "--format=custom",
        "--column-inserts",
        "--strict-names",
        *selectors,
        "--host=127.0.0.1",
        "--username=clinic_super",
        database,
    )


def restore_argv(database: str) -> tuple[str, ...]:
    """Build the exact target-container strict data-only restore command."""
    _database_name(database)
    selectors = tuple(
        f"--table={relation.removeprefix('clinic_app.')}"
        for relation in (*TABLE_DATA, *SEQUENCE_SET)
    )
    return (
        "pg_restore",
        "--schema=clinic_app",
        "--strict-names",
        "--data-only",
        "--no-owner",
        "--no-acl",
        "--single-transaction",
        "--exit-on-error",
        # Guards and binding triggers enforce write-time invariants; during a
        # data-only restore the rows are already valid and load order is not
        # dependency order, so the superuser session disables them. Posture,
        # fingerprint, chain and RLS proofs run after the load completes.
        "--disable-triggers",
        f"--dbname={database}",
        "--host=127.0.0.1",
        "--username=clinic_super",
        *selectors,
    )


def normalize_toc(raw: str) -> tuple[str, ...]:
    """Normalize only TABLE DATA and SEQUENCE SET archive-list records."""
    records: list[str] = []
    for line in raw.splitlines():
        if not line or line.startswith(";"):
            continue
        _, separator, payload = line.partition(";")
        if not separator:
            _fail("archive table of contents is malformed")
        fields = payload.split()
        for kind in (("TABLE", "DATA"), ("SEQUENCE", "SET")):
            try:
                index = next(
                    position
                    for position in range(len(fields) - 1)
                    if tuple(fields[position : position + 2]) == kind
                )
            except StopIteration:
                continue
            if len(fields) <= index + 3:
                _fail("archive table of contents is malformed")
            records.append(f"{' '.join(kind)} {fields[index + 2]}.{fields[index + 3]}")
            break
    if len(records) != len(set(records)):
        _fail("archive table of contents contains duplicate manifest entries")
    return tuple(sorted(records))


def expected_toc() -> tuple[str, ...]:
    """Return the byte-order canonical fixed archive manifest."""
    return tuple(
        sorted(
            [
                *(f"TABLE DATA {relation}" for relation in TABLE_DATA),
                *(f"SEQUENCE SET {relation}" for relation in SEQUENCE_SET),
            ]
        )
    )


def require_exact_toc(raw: str) -> None:
    """Reject missing, extra, reordered-normalization, or wrong-scope entries."""
    if normalize_toc(raw) != expected_toc():
        _fail("archive manifest does not equal the fixed recovery manifest")


def require_source_scope(scope: SourceScope) -> None:
    """Reject any source that is not the exact stopped synthetic tenant."""
    if scope.active_writer_count != 0:
        _fail("source has an active writer")
    if scope.organization_count != 1:
        _fail("source must contain exactly one synthetic organization")
    if (
        scope.identity_user_count < 1
        or not 0
        <= scope.directory_users_without_role_count
        <= scope.identity_user_count
        or scope.users_without_role_count != scope.directory_users_without_role_count
    ):
        _fail("every source identity requires a role or directory ownership")
    if scope.totp_without_identity_count != 0:
        _fail("source TOTP scope is not identity-bound")
    if scope.foreign_audit_organization_count != 0:
        _fail("source audit organization scope is not closed")
    if scope.tenant_data_key_count < 1:
        _fail("source has no tenant data key to prove restorable")
    if set(scope.empty_relation_counts) != set(REQUIRED_EMPTY) or any(
        count != 0 for count in scope.empty_relation_counts.values()
    ):
        _fail("required-empty source relations are not empty")
    if scope.unexpected_domain_relations:
        _fail("source contains an unexpected domain relation")


def _database_name(value: str) -> None:
    if (
        not value
        or len(value) > POSTGRES_IDENTIFIER_MAX_LENGTH
        or not value.replace("_", "a").isalnum()
    ):
        _fail("database name is invalid")


def _fail(message: str) -> Never:
    raise RestoreContractError(message)
