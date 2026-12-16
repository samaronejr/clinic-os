from collections.abc import Callable
from inspect import Parameter, signature
from typing import Final

import pytest
from apps.ai import (
    care_coordination,
    front_desk,
    front_desk_kb,
    front_desk_staff,
    revenue_cycle,
    revenue_sources,
)
from apps.ai.artifacts import create_input, read_artifact
from apps.ai.controls import current_policy, set_organization_policy
from apps.ai.evaluation import services as evaluation_services
from apps.ai.extraction import collect_extraction, review_extraction, start_extraction
from apps.ai.owner import reset_circuit
from apps.ai.services import invoke
from apps.analytics import analyst as analytics_analyst
from apps.analytics import services as analytics_services
from apps.billing import fiscal
from apps.billing.journal import post_entry
from apps.billing.psp_gate import require_psp_sandbox
from apps.billing.psp_posting import apply_psp_evidence
from apps.billing.psp_presentation import patient_psp_payment
from apps.billing.psp_reconciliation import (
    receive_psp_event,
    reconcile_psp_intent,
    reconcile_psp_statement,
)
from apps.billing.psp_services import (
    prepare_psp_charge,
    prepare_psp_outgoing,
    set_psp_policy,
)
from apps.billing.services import create_invoice
from apps.comms import inbox_services, portal_messages, suggestions
from apps.comms.services import reminder_send_eligible
from apps.consent.services import record_consent
from apps.core.integration import (
    ActionOperationRequest,
    OperationRequest,
    enqueue_operation,
)
from apps.crm import campaigns as crm_campaigns
from apps.crm import patient as crm_patient
from apps.crm import services as crm_services
from apps.ehr.services import record_clinical_note
from apps.identity import (
    delegates,
    passkey_authentication,
    passkey_controls,
    passkeys,
    scope_provisioning,
    service_principals,
)
from apps.identity.current_context import require_permission
from apps.insurance import services as insurance_services
from apps.insurance.appointment_coverage import record_booking_coverage
from apps.intake import data_requests
from apps.intake.questionnaires import assign_questionnaire
from apps.intake.services import create_patient, search_patients, submit_intake
from apps.interop import services as interop_services
from apps.interop.rnds_gate import require_rnds_homologation
from apps.interop.services import exchange_clinical_record
from apps.inventory import services as inventory_services
from apps.orders import services as order_services
from apps.orders.patient_results import patient_result_file
from apps.prescription.services import create_document_draft, issue_prescription
from apps.prescription.services import create_draft as create_prescription_draft
from apps.prescription.verification import release_document
from apps.providers.services import current_version, is_live, patient_capability_status
from apps.realtime import authorization, scopes, tickets, transport
from apps.retention.services import apply_retention_policy, release_version
from apps.scheduling import services as scheduling_services
from apps.scribe import services as scribe_services
from apps.subscriptions import services as subscription_services
from apps.teleconsult.services import create_session
from apps.tenancy.db import service_principal_context
from apps.workflows import release as release_services
from apps.workflows import urgent as urgent_services
from apps.workflows.care import services as care_services
from django.apps import apps as django_apps

FOUNDATION_APP_NAMES: Final = frozenset(
    {
        "django.contrib.admin",
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.messages",
        "django.contrib.sessions",
        "django.contrib.staticfiles",
        "django_otp",
        "django_otp.plugins.otp_static",
        "django_otp.plugins.otp_totp",
        "rest_framework",
    }
)


def test_journal_posting_keeps_the_exact_book_and_source_fact_contract() -> None:
    parameters = signature(post_entry).parameters
    assert list(parameters) == ["book_id", "source_fact", "lines"]
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY for parameter in parameters.values()
    )


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (prepare_psp_charge, ["clinic_id", "invoice_id", "method", "installments"]),
        (prepare_psp_outgoing, ["clinic_id", "kind", "target_id"]),
        (set_psp_policy, ["clinic_id", "max_installments", "command_id"]),
        (apply_psp_evidence, ["clinic_id", "evidence_id"]),
        (
            require_psp_sandbox,
            ["clinic_id", "method", "version_id", "lookup_only"],
        ),
        (patient_psp_payment, ["invoice_id"]),
        (receive_psp_event, ["provider", "headers", "body"]),
        (reconcile_psp_intent, ["intent_id"]),
        (reconcile_psp_statement, ["intent_id"]),
    ],
)
def test_psp_human_boundaries_derive_authority_from_current_context(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (revenue_cycle.request_revenue_cycle, ["clinic_id", "guide_id"]),
        (revenue_cycle.collect_revenue_cycle, ["clinic_id", "invocation_id"]),
        (revenue_cycle.propose_revenue_action, ["clinic_id", "output_id", "position"]),
        (revenue_cycle.check_revenue_sources, ["clinic_id", "data"]),
        (revenue_cycle.execute_revenue_draft, ["clinic_id", "payload"]),
        (revenue_sources.require_finance, ["clinic_id"]),
        (revenue_sources.retrieve_context, ["clinic_id", "guide_id"]),
        (revenue_sources.recheck_context, ["clinic_id", "content"]),
    ],
)
def test_revenue_assistant_keeps_explicit_scope_and_no_caller_authority(
    entrypoint: Callable[..., object],
    names: list[str],
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


@pytest.mark.parametrize(
    ("service", "names"),
    [
        (
            fiscal.prepare_fiscal_document,
            ["clinic_id", "invoice_id", "configuration_id", "command_id"],
        ),
        (fiscal.submit_fiscal_document, ["clinic_id", "document_id", "command_id"]),
        (fiscal.submit_fiscal_rehearsal, ["clinic_id", "document_id", "command_id"]),
        (fiscal.cancel_fiscal_rehearsal, ["clinic_id", "document_id", "command_id"]),
    ],
)
def test_fiscal_services_keep_exact_scope_and_command_contract(
    service: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(service).parameters
    assert list(parameters) == names
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY for parameter in parameters.values()
    )


DOMAIN_APP_CONFIG_PATHS: Final = frozenset(
    {
        "apps.analytics.apps.AnalyticsConfig",
        "apps.ai.apps.AiConfig",
        "apps.scribe.apps.ScribeConfig",
        "apps.subscriptions.apps.SubscriptionsConfig",
        "apps.audit.apps.AuditConfig",
        "apps.billing.apps.BillingConfig",
        "apps.comms.apps.CommsConfig",
        "apps.crm.apps.CrmConfig",
        "apps.consent.apps.ConsentConfig",
        "apps.core.apps.CoreConfig",
        "apps.ehr.apps.EhrConfig",
        "apps.identity.apps.IdentityConfig",
        "apps.intake.apps.IntakeConfig",
        "apps.interop.apps.InteropConfig",
        "apps.prescription.apps.PrescriptionConfig",
        "apps.providers.apps.ProvidersConfig",
        "apps.realtime.apps.RealtimeConfig",
        "apps.retention.apps.RetentionConfig",
        "apps.scheduling.apps.SchedulingConfig",
        "apps.teleconsult.apps.TeleconsultConfig",
        "apps.tenancy.apps.TenancyConfig",
        "apps.workflows.apps.WorkflowsConfig",
        "apps.orders.apps.OrdersConfig",
        "apps.inventory.apps.InventoryConfig",
        "apps.insurance.apps.InsuranceConfig",
        "apps.website.apps.WebsiteConfig",
    }
)


@pytest.mark.parametrize(
    ("entrypoint", "names", "defaults"),
    [
        (
            inventory_services.receive,
            ["clinic_id", "batch_id", "location_id", "quantity", "command_id"],
            {},
        ),
        (
            inventory_services.use,
            [
                "clinic_id",
                "batch_id",
                "location_id",
                "quantity",
                "command_id",
                "procedure_entry_id",
            ],
            {"procedure_entry_id": None},
        ),
        (
            inventory_services.return_stock,
            ["clinic_id", "use_movement_id", "quantity", "command_id"],
            {},
        ),
        (
            inventory_services.write_off,
            [
                "clinic_id",
                "batch_id",
                "location_id",
                "quantity",
                "reason",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.transfer,
            [
                "clinic_id",
                "batch_id",
                "source_location_id",
                "destination_location_id",
                "quantity",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.balance,
            ["clinic_id", "batch_id", "location_id"],
            {},
        ),
        (inventory_services.stock_alerts, ["clinic_id"], {}),
        (
            inventory_services.create_purchase_request,
            [
                "clinic_id",
                "item_id",
                "supplier_id",
                "quantity",
                "amount_minor",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.propose_replenishment,
            [
                "clinic_id",
                "budget_id",
                "item_id",
                "supplier_id",
                "quantity",
                "amount_minor",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.approve_budget,
            ["clinic_id", "amount_minor", "command_id"],
            {},
        ),
        (
            inventory_services.approve_purchase,
            ["clinic_id", "purchase_request_id", "command_id"],
            {},
        ),
        (
            inventory_services.receive_purchase,
            [
                "clinic_id",
                "purchase_request_id",
                "batch_id",
                "location_id",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.register_equipment,
            [
                "clinic_id",
                "supplier_id",
                "location_id",
                "name",
                "serial",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.record_calibration,
            [
                "clinic_id",
                "equipment_id",
                "performed_on",
                "due_on",
                "outcome",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.record_maintenance,
            [
                "clinic_id",
                "equipment_id",
                "performed_on",
                "due_on",
                "outcome",
                "command_id",
            ],
            {},
        ),
        (
            inventory_services.equipment_status,
            ["clinic_id", "equipment_id"],
            {},
        ),
        (
            inventory_services.create_item,
            ["clinic_id", "name", "unit", "command_id"],
            {},
        ),
        (
            inventory_services.create_location,
            ["clinic_id", "name", "command_id"],
            {},
        ),
        (
            inventory_services.create_batch,
            ["clinic_id", "item_id", "lot", "expires_on", "command_id"],
            {},
        ),
        (
            inventory_services.create_supplier,
            ["clinic_id", "name", "contact", "command_id"],
            {},
        ),
        (
            inventory_services.set_minimum_stock,
            ["clinic_id", "item_id", "location_id", "quantity", "command_id"],
            {},
        ),
    ],
)
def test_inventory_services_keep_exact_scoped_keyword_only_boundaries(
    entrypoint: Callable[..., object],
    names: list[str],
    defaults: dict[str, object],
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert {
        name: p.default
        for name, p in parameters.items()
        if p.default is not Parameter.empty
    } == defaults
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


@pytest.mark.parametrize(
    ("entrypoint", "names", "defaults"),
    [
        (
            interop_services.upload_import,
            ["clinic_id", "source_kind", "data", "declared_sha256", "idempotency_key"],
            {},
        ),
        (
            interop_services.upload_v5_import,
            ["clinic_id", "data", "declared_sha256", "relations", "idempotency_key"],
            {},
        ),
        (
            interop_services.profile_import,
            ["clinic_id", "job_id", "expected_sequence"],
            {},
        ),
        (interop_services.suggest_mapping, ["clinic_id", "job_id"], {}),
        (
            interop_services.save_mapping,
            ["clinic_id", "code", "document", "suggested"],
            {"suggested": False},
        ),
        (
            interop_services.apply_mapping,
            ["clinic_id", "job_id", "mapping_id", "expected_sequence"],
            {},
        ),
        (
            interop_services.dry_run_import,
            ["clinic_id", "job_id", "expected_sequence"],
            {},
        ),
        (interop_services.dry_run_report, ["clinic_id", "job_id"], {}),
        (interop_services.export_import_report, ["clinic_id", "job_id"], {}),
        (
            interop_services.approve_import,
            ["clinic_id", "job_id", "expected_sequence", "plan"],
            {},
        ),
        (
            interop_services.commit_import,
            ["clinic_id", "job_id", "expected_sequence", "session_key"],
            {},
        ),
        (interop_services.run_batch, ["clinic_id", "batch_id"], {}),
        (interop_services.reconciliation_report, ["clinic_id", "job_id"], {}),
        (
            interop_services.rollback_import,
            ["clinic_id", "job_id", "expected_sequence", "reason", "session_key"],
            {},
        ),
        (interop_services.import_job, ["clinic_id", "job_id"], {}),
        (interop_services.import_jobs, ["clinic_id"], {}),
        (interop_services.imported_history, ["clinic_id", "enrollment_id"], {}),
        (interop_services.imported_attachment, ["clinic_id", "record_id"], {}),
    ],
)
def test_import_services_keep_exact_scoped_keyword_only_boundaries(
    entrypoint: Callable[..., object],
    names: list[str],
    defaults: dict[str, object],
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert {
        name: p.default
        for name, p in parameters.items()
        if p.default is not Parameter.empty
    } == defaults
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


@pytest.mark.parametrize(
    ("entrypoint", "names", "defaults"),
    [
        (
            crm_services.create_lead,
            ["clinic_id", "name", "email", "source_id"],
            {"source_id": None},
        ),
        (
            crm_campaigns.create_campaign,
            ["clinic_id", "title", "template_version_id", "targeting"],
            {"targeting": None},
        ),
        (
            crm_campaigns.approve_campaign,
            ["clinic_id", "campaign_id", "expected_revision"],
            {},
        ),
        (
            crm_campaigns.send_campaign,
            ["clinic_id", "campaign_id", "expected_revision"],
            {},
        ),
        (crm_campaigns.campaign_audience, ["clinic_id", "campaign_id"], {}),
        (crm_campaigns.refresh_campaign, ["clinic_id", "campaign_id"], {}),
        (crm_services.create_source, ["clinic_id", "code", "name"], {}),
        (crm_services.convert_lead, ["clinic_id", "lead_id", "enrollment_id"], {}),
        (crm_services.redact_expired_leads, ["clinic_id"], {}),
        (crm_services.conversion_report, ["clinic_id"], {}),
        (
            crm_services.publish_booking_profile,
            ["clinic_id", "code", "description"],
            {},
        ),
        (crm_patient.set_marketing_preference, ["channel", "opted_in"], {}),
        (crm_patient.record_satisfaction, ["appointment_id", "score"], {}),
    ],
)
def test_crm_entrypoints_are_keyword_only(
    entrypoint: Callable[..., object],
    names: list[str],
    defaults: dict[str, object],
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY for parameter in parameters.values()
    )
    assert {
        name: parameter.default
        for name, parameter in parameters.items()
        if parameter.default is not Parameter.empty
    } == defaults


def test_crm_marketing_callback_preserves_the_inbox_contract() -> None:
    parameters = signature(crm_campaigns.marketing_opted_in).parameters
    assert list(parameters) == ["enrollment_id", "channel"]
    assert all(
        parameter.kind is Parameter.POSITIONAL_OR_KEYWORD
        and parameter.default is Parameter.empty
        for parameter in parameters.values()
    )


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (subscription_services.subscription_snapshot, ["clinic_id"]),
        (subscription_services.usage_report, ["clinic_id"]),
        (subscription_services.entitlement_status, ["clinic_id", "meter", "quantity"]),
        (
            subscription_services.change_plan,
            ["clinic_id", "plan_code", "expected_revision", "command_id"],
        ),
        (
            subscription_services.cancel_subscription,
            ["clinic_id", "expected_revision", "command_id"],
        ),
        (
            subscription_services.receive_synthetic_event,
            ["clinic_id", "subscription_id", "event_id", "action"],
        ),
    ],
)
def test_subscription_services_keep_explicit_scope_and_keyword_only_authority(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY for parameter in parameters.values()
    )


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (analytics_services.authorize, ["clinic_id", "metric_id"]),
        (analytics_services.definitions, ["clinic_id"]),
        (analytics_services.query_metric, ["clinic_id", "query"]),
        (analytics_services.refresh_metric, ["clinic_id", "query", "command_id"]),
        (analytics_services.drill_down, ["clinic_id", "query"]),
        (analytics_services.save_report, ["clinic_id", "query"]),
        (analytics_services.load_report, ["clinic_id", "report_id"]),
        (
            analytics_services.require_snapshot,
            ["clinic_id", "query", "authorization_version"],
        ),
        (analytics_analyst.request_analyst, ["clinic_id", "question", "query"]),
        (analytics_analyst.display_proposal, ["clinic_id", "invocation_id"]),
        (
            analytics_analyst.review_proposal,
            [
                "clinic_id",
                "invocation_id",
                "query_digest",
                "authorization_version",
                "decision",
            ],
        ),
        (
            evaluation_services.register_protocol,
            [
                "clinic_id",
                "capability",
                "corpus_version",
                "thresholds",
                "clinical_owner_ref",
            ],
        ),
        (
            evaluation_services.start_run,
            ["clinic_id", "protocol_id", "configuration_id", "reviewers"],
        ),
        (
            evaluation_services.start_stage_run,
            ["clinic_id", "change_id", "reviewers"],
        ),
        (evaluation_services.rollout_status, ["clinic_id", "change_id"]),
        (evaluation_services.autonomy_allowed, ["clinic_id", "configuration_id"]),
        (evaluation_services.stop_rollout, ["clinic_id", "change_id", "state"]),
        (
            evaluation_services.store_results,
            ["clinic_id", "run_id", "results"],
        ),
        (
            evaluation_services.rate_case,
            ["clinic_id", "run_id", "case_id", "labels", "review_source"],
        ),
        (evaluation_services.finish_run, ["clinic_id", "run_id"]),
        (evaluation_services.request_change, ["clinic_id", "run_id"]),
        (
            evaluation_services.decide_change,
            ["clinic_id", "change_id", "decision", "approval_ref"],
        ),
    ],
)
def test_evaluation_commands_derive_human_authority_from_current_scope(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_issuance_command_keeps_explicit_scope_and_idempotency() -> None:
    parameters = signature(issue_prescription).parameters
    assert list(parameters) == ["clinic_id", "document_id", "command_id"]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            passkeys.register_passkey,
            ["clinic_id", "credential", "challenge", "nickname", "session_key"],
        ),
        (passkey_authentication.lookup_credential, ["credential_id"]),
        (
            passkey_authentication.verify_assertion,
            ["credential", "challenge", "clinic_id"],
        ),
        (
            passkey_controls.remove_passkey,
            ["clinic_id", "passkey_id", "session_key"],
        ),
        (
            passkey_controls.set_passkey_policy,
            ["clinic_id", "enabled", "session_key"],
        ),
    ],
)
def test_passkey_boundaries_are_exact_and_derive_current_authority(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


@pytest.mark.parametrize(
    ("entrypoint", "names", "defaults"),
    [
        (
            scribe_services.issue_encounter_token,
            ["clinic_id", "encounter_id", "browser_binding"],
            {},
        ),
        (
            scribe_services.create_recording,
            ["clinic_id", "encounter_token", "command_id"],
            {},
        ),
        (
            scribe_services.control_recording,
            [
                "clinic_id",
                "session_id",
                "encounter_token",
                "command_id",
                "action",
                "expected_epoch",
                "last_seq",
                "reason",
            ],
            {"last_seq": -1, "reason": "user"},
        ),
        (
            scribe_services.ingest_chunk,
            ["clinic_id", "encounter_token", "chunk"],
            {},
        ),
        (
            scribe_services.read_transcript,
            ["clinic_id", "session_id"],
            {},
        ),
        (
            scribe_services.finalize_transcript,
            ["clinic_id", "session_id", "expected_revision", "acknowledge_incomplete"],
            {},
        ),
        (
            scribe_services.review_segment,
            ["clinic_id", "session_id", "expected_revision", "review"],
            {},
        ),
        (
            scribe_services.request_draft,
            ["clinic_id", "version_id", "transcript_id", "request_key", "request"],
            {},
        ),
        (scribe_services.read_review, ["clinic_id", "version_id"], {}),
        (
            scribe_services.review_suggestion,
            [
                "clinic_id",
                "version_id",
                "review",
            ],
            {},
        ),
        (invoke, ["clinic_id", "purpose", "principal", "inputs_ref", "budget"], {}),
        (
            create_input,
            ["clinic_id", "purpose", "content", "patient_enrollment_id", "method"],
            {"patient_enrollment_id": None, "method": "complete"},
        ),
        (read_artifact, ["clinic_id", "artifact_id"], {}),
        (apply_retention_policy, ["clinic_id", "record_class"], {}),
        (
            start_extraction,
            ["clinic_id", "budget", "result_version_id", "attachment_id"],
            {"result_version_id": None, "attachment_id": None},
        ),
        (collect_extraction, ["clinic_id", "job_id"], {}),
        (
            review_extraction,
            [
                "clinic_id",
                "candidate_id",
                "decision",
                "result_version_id",
                "manual_unit",
            ],
            {"result_version_id": None, "manual_unit": None},
        ),
        (current_policy, ["clinic_id"], {}),
        (reset_circuit, ["clinic_id", "configuration_id"], {}),
        (
            set_organization_policy,
            ["clinic_id", "expected_version", "policy"],
            {},
        ),
        (authorization.authorize_topics_sync, ["session_key", "topics"], {}),
        (authorization.authorize_topics, ["session_key", "topics"], {}),
        (tickets.issue_ticket, ["session_key", "topics"], {}),
        (tickets.consume_ticket, ["ticket", "session_key"], {}),
        (transport.publish, ["topic", "kind", "version"], {}),
        (transport.publish_on_commit, ["topic", "kind", "version"], {}),
        (scopes.grant_clinic_topic, ["clinic_id", "user_id", "kind", "permission"], {}),
        (scopes.revoke_clinic_topic, ["clinic_id", "user_id", "kind"], {}),
        (
            scopes.register_job_topic,
            ["clinic_id", "permission", "patient_enrollment_id"],
            {"patient_enrollment_id": None},
        ),
        (scopes.authorize_scope, ["topic"], {}),
    ],
)
def test_realtime_public_services_have_exact_keyword_only_boundaries(
    entrypoint: Callable[..., object],
    names: list[str],
    defaults: dict[str, object],
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY for parameter in parameters.values()
    )
    assert {
        name: parameter.default
        for name, parameter in parameters.items()
        if parameter.default is not Parameter.empty
    } == defaults


def test_machine_context_never_accepts_a_user_or_tenant_claim() -> None:
    parameters = signature(service_principal_context).parameters
    assert list(parameters) == ["principal_id", "clinic_id"]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert list(signature(enqueue_operation).parameters) == ["request"]
    assert set(signature(OperationRequest).parameters) == {
        "channel",
        "provider",
        "clinic_id",
        "subject_type",
        "subject_id",
        "idempotency_key",
        "max_attempts",
    }
    assert set(signature(ActionOperationRequest).parameters) == {
        "provider",
        "clinic_id",
        "subject_type",
        "subject_id",
        "idempotency_key",
        "max_attempts",
        "payload_digest",
    }


@pytest.mark.parametrize(
    ("entrypoint", "names", "defaults"),
    [
        (delegates.request_delegate_grant, ["clinic_id", "grant"], {}),
        (
            delegates.verify_delegate_grant,
            ["clinic_id", "grant_id", "expected_revision", "verified"],
            {},
        ),
        (delegates.activate, ["clinic_id", "grant_id", "expected_revision"], {}),
        (delegates.revoke, ["clinic_id", "grant_id", "expected_revision"], {}),
        (delegates.switch_delegate, ["clinic_id", "grant_id"], {}),
        (delegates.request_renewal, ["clinic_id", "idempotency_key", "expires_at"], {}),
        (
            release_document,
            ["clinic_id", "document_id", "restricted_from_delegates"],
            {"restricted_from_delegates": True},
        ),
        (
            release_version,
            ["clinic_id", "version_id", "restricted_from_delegates"],
            {"restricted_from_delegates": True},
        ),
        (
            assign_questionnaire,
            [
                "clinic_id",
                "enrollment_id",
                "template_id",
                "appointment_id",
                "restricted_from_delegates",
            ],
            {"appointment_id": None, "restricted_from_delegates": True},
        ),
    ],
)
def test_delegate_services_derive_actor_and_keep_confidentiality_explicit(
    entrypoint: Callable[..., object],
    names: list[str],
    defaults: dict[str, object],
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert {
        name: p.default
        for name, p in parameters.items()
        if p.default is not Parameter.empty
    } == defaults


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("register_principal", ["clinic_id", "name", "db_identity", "purpose"]),
        (
            "grant_principal",
            ["clinic_id", "principal_id", "permission", "subject_scope"],
        ),
        ("revoke_principal", ["clinic_id", "principal_id"]),
        ("revoke_principal_grant", ["clinic_id", "grant_id"]),
    ],
)
def test_machine_provisioning_derives_operator(name: str, expected: list[str]) -> None:
    parameters = signature(getattr(service_principals, name)).parameters
    assert list(parameters) == expected
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


LIFECYCLE_TRANSITIONS = (
    "hold",
    "book",
    "arrive",
    "start",
    "complete",
    "cancel",
    "expire",
    "mark_no_show",
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (name, ["clinic_id", "appointment_id", "expected_revision", "command_id"])
        for name in LIFECYCLE_TRANSITIONS
    ]
    + [
        (
            "create_hold",
            [
                "clinic_id",
                "enrollment_id",
                "practitioner_id",
                "local_range",
                "idempotency_key",
            ],
        ),
        (
            "create_series",
            [
                "clinic_id",
                "enrollment_id",
                "practitioner_id",
                "booking",
                "idempotency_key",
            ],
        ),
        (
            "create_service_hold",
            [
                "clinic_id",
                "enrollment_id",
                "practitioner_id",
                "booking",
                "idempotency_key",
            ],
        ),
        ("edit_series", ["clinic_id", "series_id", "edit", "command_id"]),
        (
            "mark_arrived",
            [
                "clinic_id",
                "appointment_id",
                "location_id",
                "expected_revision",
                "command_id",
            ],
        ),
        (
            "call_to_room",
            [
                "clinic_id",
                "queue_entry_id",
                "room_id",
                "room_unit",
                "expected_revision",
            ],
        ),
        (
            "update_room_status",
            ["clinic_id", "room_id", "unit", "state", "expected_revision"],
        ),
        (
            "broadcast_clinician_delay",
            ["clinic_id", "practitioner_id", "minutes", "expected_revision"],
        ),
        ("issue_display_device", ["clinic_id"]),
        ("revoke_display_device", ["clinic_id", "device_id"]),
    ],
)
def test_lifecycle_services_are_keyword_scoped(name: str, expected: list[str]) -> None:
    # Plan item 22 contract: keyword-only, explicit clinic scope, never an actor.
    parameters = signature(getattr(scheduling_services, name)).parameters
    assert list(parameters) == expected
    assert all(value.kind is Parameter.KEYWORD_ONLY for value in parameters.values())


def test_permission_boundary_derives_actor_and_requires_clinic_scope() -> None:
    parameters = signature(require_permission).parameters
    assert list(parameters) == ["permission", "clinic_id", "patient_enrollment_id"]
    assert parameters["permission"].kind is Parameter.POSITIONAL_OR_KEYWORD
    assert parameters["clinic_id"].kind is Parameter.KEYWORD_ONLY
    assert parameters["patient_enrollment_id"].kind is Parameter.KEYWORD_ONLY
    assert parameters["patient_enrollment_id"].default is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("narrow_role", ["clinic_id", "role", "permission", "valid_from", "valid_to"]),
        (
            "assign_care_team",
            ["clinic_id", "assignment", "valid_from", "valid_to"],
        ),
        (
            "register_professional",
            ["clinic_id", "identity", "valid_from", "valid_to"],
        ),
        ("revoke_care_team", ["clinic_id", "membership_id"]),
        ("revoke_professional", ["clinic_id", "registration_id"]),
    ],
)
def test_scope_provisioning_requires_clinic_and_never_accepts_actor(
    name: str,
    expected: list[str],
) -> None:
    parameters = signature(getattr(scope_provisioning, name)).parameters
    assert list(parameters) == expected
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_existing_foundation_apps_remain_registered() -> None:
    # Given: Django has loaded the existing Phase 0 application registry
    # When: registered application names are collected
    registered_app_names = {
        app_config.name for app_config in django_apps.get_app_configs()
    }

    # Then: every required Django, DRF, and OTP application remains registered
    assert registered_app_names >= FOUNDATION_APP_NAMES


def test_domain_app_configs_are_registered() -> None:
    # Given: the 14 planned domain application configuration paths
    expected_configs_by_name = {
        config_path.rsplit(".apps.", maxsplit=1)[0]: config_path
        for config_path in DOMAIN_APP_CONFIG_PATHS
    }

    # When: the live Django application registry is inspected
    registered_configs_by_name = {
        app_config.name: (f"{type(app_config).__module__}.{type(app_config).__name__}")
        for app_config in django_apps.get_app_configs()
        if app_config.name.startswith("apps.")
    }

    # Then: every planned domain resolves through its explicit AppConfig class
    assert registered_configs_by_name == expected_configs_by_name


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            exchange_clinical_record,
            ["clinic_id", "result_version_id", "exam", "command_id"],
        ),
        (require_rnds_homologation, ["clinic_id"]),
    ],
)
def test_rnds_exchange_keeps_explicit_clinic_scope_and_no_caller_authority(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    # No deferred stub remains: the last one, RNDS exchange, is implemented.
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_prescription_draft_requires_explicit_encounter_patient_issuer_category() -> (
    None
):
    parameters = signature(create_prescription_draft).parameters
    assert list(parameters) == [
        "clinic_id",
        "encounter_id",
        "patient_id",
        "issuer_id",
        "category",
    ]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert parameters["category"].default is None


def test_clinical_document_draft_requires_explicit_scope_and_kind() -> None:
    parameters = signature(create_document_draft).parameters
    assert list(parameters) == ["clinic_id", "encounter_id", "kind"]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_invoice_requires_explicit_scope_and_exact_minor_units() -> None:
    parameters = signature(create_invoice).parameters
    assert list(parameters) == [
        "clinic_id",
        "patient_id",
        "amount_minor",
        "idempotency_key",
        "appointment_id",
        "encounter_id",
    ]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_consent_requires_exact_offer_purpose_and_explicit_action() -> None:
    parameters = signature(record_consent).parameters
    assert list(parameters) == ["offer", "purpose", "accepted"]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_clinical_note_requires_exact_version_and_expected_revision() -> None:
    parameters = signature(record_clinical_note).parameters
    assert list(parameters) == [
        "clinic_id",
        "version_id",
        "expected_revision",
        "content",
    ]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_reminder_eligibility_requires_stored_operation_scope() -> None:
    assert list(signature(reminder_send_eligible).parameters) == ["scope"]


def test_teleconsult_session_requires_exact_clinic_and_encounter() -> None:
    parameters = signature(create_session).parameters
    assert list(parameters) == ["clinic_id", "encounter_id"]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            record_booking_coverage,
            ["clinic_id", "appointment"],
        ),
        (
            insurance_services.approve_appeal,
            ["clinic_id", "appeal_id", "command_id"],
        ),
        (
            insurance_services.approve_appeal_assertions,
            ["clinic_id", "appeal_id", "command_id"],
        ),
        (
            insurance_services.create_batch,
            ["clinic_id", "contract_id", "guide_ids", "command_id"],
        ),
        (
            insurance_services.create_contract,
            ["clinic_id", "payer_id", "terms", "command_id"],
        ),
        (
            insurance_services.create_payer,
            ["clinic_id", "ans_registry", "name", "command_id"],
        ),
        (
            insurance_services.create_price_table,
            ["clinic_id", "contract_id", "version", "prices", "command_id"],
        ),
        (
            insurance_services.draft_appeal,
            ["clinic_id", "glosa_id", "body", "clinical_assertions", "command_id"],
        ),
        (
            insurance_services.export_submission,
            ["clinic_id", "submission_id"],
        ),
        (
            insurance_services.import_tuss,
            ["clinic_id", "component_version", "source_date", "source", "command_id"],
        ),
        (
            insurance_services.ingest_return,
            ["clinic_id", "batch_id", "xml", "command_id"],
        ),
        (
            insurance_services.prepare_submission,
            ["clinic_id", "batch_id", "channel", "command_id"],
        ),
        (
            insurance_services.reconcile_payment,
            ["clinic_id", "guide_id", "settlement_id", "amount_minor", "command_id"],
        ),
        (
            insurance_services.draft_guide,
            ["clinic_id", "selection", "command_id"],
        ),
        (
            insurance_services.backfill_membership_payers,
            ["clinic_id"],
        ),
        (
            insurance_services.register_membership,
            ["clinic_id", "payer_id", "enrollment_id", "terms", "command_id"],
        ),
        (
            insurance_services.request_payer_check,
            ["clinic_id", "membership_id", "contract_id", "check", "command_id"],
        ),
        (
            insurance_services.resubmit_guide,
            ["clinic_id", "guide_id", "command_id"],
        ),
        (
            insurance_services.seal_batch,
            ["clinic_id", "batch_id", "command_id"],
        ),
        (
            insurance_services.submission_outcome,
            ["clinic_id", "batch_id", "outcome", "command_id"],
        ),
        (
            insurance_services.submit_appeal,
            ["clinic_id", "appeal_id", "command_id"],
        ),
        (
            insurance_services.validate_batch,
            ["clinic_id", "batch_id", "command_id"],
        ),
        (
            insurance_services.validate_guide,
            ["clinic_id", "guide_id", "command_id"],
        ),
    ],
)
def test_insurance_commands_keep_exact_clinic_scoped_authority(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


def test_intake_submission_requires_explicit_response_and_revision() -> None:
    parameters = signature(submit_intake).parameters
    assert list(parameters) == ["response_id", "answers", "expected_revision"]
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


def test_provider_gate_is_keyword_scoped_and_environment_injectable() -> None:
    is_live_parameters = signature(is_live).parameters
    version_parameters = signature(current_version).parameters

    assert list(is_live_parameters) == ["key", "clinic_id", "environment"]
    assert list(version_parameters) == ["key", "clinic_id"]
    assert not signature(patient_capability_status).parameters
    assert is_live_parameters["key"].kind is Parameter.POSITIONAL_OR_KEYWORD
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY
        for parameter in (
            is_live_parameters["clinic_id"],
            is_live_parameters["environment"],
            version_parameters["clinic_id"],
        )
    )


def test_intake_service_boundaries_derive_context_and_keep_search_body_only() -> None:
    create_parameters = signature(create_patient).parameters
    search_parameters = signature(search_patients).parameters

    assert list(create_parameters) == [
        "clinic_id",
        "full_name",
        "birth_date",
        "idempotency_key",
    ]
    assert list(search_parameters) == ["clinic_id", "query", "page", "birth_date"]
    assert all(
        parameter.kind is Parameter.KEYWORD_ONLY
        for parameter in (*create_parameters.values(), *search_parameters.values())
    )
    assert not {
        "actor",
        "actor_id",
        "organization",
        "organization_id",
        "request",
        "url",
        "patient_id",
        "enrollment_id",
    }.intersection(set(create_parameters) | set(search_parameters))


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            order_services.place_order,
            [
                "clinic_id",
                "enrollment_id",
                "exam_codes",
                "command_id",
                "lab_account_id",
            ],
        ),
        (
            order_services.progress_order,
            ["clinic_id", "order_id", "expected_sequence", "state", "command_id"],
        ),
        (order_services.ingest_result, ["clinic_id", "submission"]),
        (order_services.match_result, ["clinic_id", "version_id", "order_id"]),
        (order_services.reject_result, ["clinic_id", "version_id", "evidence_code"]),
        (
            order_services.acknowledge_result,
            ["clinic_id", "version_id", "disposition"],
        ),
        (
            order_services.release_result,
            ["clinic_id", "version_id", "audience", "delegate_grant_id"],
        ),
    ],
)
def test_order_services_keep_exact_scoped_keyword_only_boundaries(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            data_requests.submit_data_subject_request,
            ["clinic_id", "kind", "details", "purpose", "idempotency_key"],
        ),
        (data_requests.export_data_subject_copy, ["clinic_id", "request_id"]),
        (data_requests.staff_data_subject_requests, ["clinic_id"]),
        (
            data_requests.start_data_subject_request,
            ["clinic_id", "request_id", "expected_revision"],
        ),
        (
            data_requests.fulfill_data_subject_request,
            ["clinic_id", "request_id", "expected_revision"],
        ),
        (
            data_requests.reject_data_subject_request,
            ["clinic_id", "request_id", "expected_revision", "reason_code"],
        ),
        (patient_result_file, ["version_id"]),
        (portal_messages.portal_thread, ["clinic_id", "conversation_id"]),
        (
            portal_messages.reply_to_portal_conversation,
            ["clinic_id", "conversation_id", "body", "idempotency_key"],
        ),
    ],
)
def test_portal_services_keep_explicit_scope_and_keyword_only_boundaries(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            care_services.create_care_plan_from_version,
            ["clinic_id", "version_id", "actions", "idempotency_key"],
        ),
        (
            care_services.add_care_action,
            ["clinic_id", "plan_id", "spec", "idempotency_key"],
        ),
        (
            care_services.assign_care_action,
            ["clinic_id", "action_id", "owner", "expected_revision"],
        ),
        (
            care_services.complete_care_action,
            ["clinic_id", "action_id", "outcome", "expected_revision"],
        ),
        (
            care_services.cancel_care_action,
            ["clinic_id", "action_id", "expected_revision"],
        ),
        (
            care_services.review_care_action,
            ["clinic_id", "action_id", "decision", "expected_revision"],
        ),
        (
            care_services.link_referral_document,
            ["clinic_id", "referral_id", "draft_id", "expected_revision"],
        ),
        (
            care_services.advance_referral,
            ["clinic_id", "referral_id", "status", "expected_revision"],
        ),
        (
            care_services.schedule_recall,
            [
                "clinic_id",
                "enrollment_id",
                "reason",
                "interval_days",
                "owner_role",
                "idempotency_key",
            ],
        ),
        (
            care_services.assign_pro,
            ["clinic_id", "enrollment_id", "spec", "idempotency_key"],
        ),
        (
            care_services.record_pro_response,
            ["clinic_id", "occurrence_id", "answers", "expected_revision"],
        ),
    ],
)
def test_care_boundaries_take_scope_not_actor(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())


@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            inbox_services.send_message,
            [
                "clinic_id",
                "conversation_id",
                "command_id",
                "template_version_id",
                "body",
                "parameters",
            ],
        ),
        (
            inbox_services.retry_message,
            ["clinic_id", "message_id", "command_id"],
        ),
        (
            inbox_services.open_conversation,
            ["clinic_id", "enrollment_id", "channel", "purpose"],
        ),
        (
            inbox_services.link_conversation_to_patient,
            [
                "clinic_id",
                "conversation_id",
                "enrollment_id",
                "expected_revision",
                "promote_to_care",
            ],
        ),
        (
            inbox_services.assign_conversation,
            ["clinic_id", "conversation_id", "assignee_id", "expected_revision"],
        ),
        (
            inbox_services.set_conversation_state,
            ["clinic_id", "conversation_id", "state", "expected_revision"],
        ),
        (
            inbox_services.add_internal_note,
            ["clinic_id", "conversation_id", "body"],
        ),
        (
            suggestions.use_suggestion,
            ["clinic_id", "suggestion_id", "command_id", "body"],
        ),
    ],
)
def test_inbox_services_keep_exact_scoped_keyword_only_boundaries(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


# Task 53: care-coordination proposals, appended as their own block.
@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (care_coordination.request_care_coordination, ["clinic_id", "plan_id"]),
        (
            care_coordination.collect_care_coordination,
            ["clinic_id", "invocation_id"],
        ),
        (care_coordination.care_bundle, ["clinic_id", "invocation_id"]),
        (care_coordination.pending_bundle, ["clinic_id", "invocation_id"]),
        (
            care_coordination.bundle_digest,
            ["clinic_id", "invocation_id", "items"],
        ),
        (
            care_coordination.approve_care_bundle,
            ["clinic_id", "invocation_id", "digest", "step_up"],
        ),
        (
            care_coordination.decide_care_item,
            ["clinic_id", "item_id", "decision", "expected_revision"],
        ),
    ],
)
def test_care_coordination_services_take_scope_not_actor(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


# Task 54: the front-desk agent's staff services, appended as their own block.
@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            front_desk_kb.draft_article,
            ["clinic_id", "key", "topic", "title", "body", "keywords", "link"],
        ),
        (
            front_desk_kb.approve_article,
            ["clinic_id", "article_id", "expected_revision"],
        ),
        (
            front_desk_kb.retire_article,
            ["clinic_id", "article_id", "expected_revision"],
        ),
        (front_desk_kb.knowledge_articles, ["clinic_id"]),
        (front_desk_staff.handoff_threads, ["clinic_id"]),
        (front_desk.run_portal_turn, ["clinic_id", "message_id"]),
        (
            front_desk_staff.resolve_handoff,
            ["clinic_id", "thread_id", "expected_revision"],
        ),
    ],
)
def test_front_desk_services_take_scope_not_actor(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)


# Task 55: result release coordination and the urgent-concern queue.
@pytest.mark.parametrize(
    ("entrypoint", "names"),
    [
        (
            release_services.release_result_to_patient,
            [
                "clinic_id",
                "result_version_id",
                "template_version",
                "audience",
                "delegate_grant_id",
            ],
        ),
        (release_services.publish_release_notice, ["clinic_id", "body"]),
        (release_services.current_notice, ["clinic_id"]),
        (
            release_services.release_deliveries,
            ["clinic_id", "result_version_id"],
        ),
        (
            urgent_services.set_urgent_coverage,
            [
                "clinic_id",
                "expected_version",
                "weekdays",
                "opens_at",
                "closes_at",
                "response_hours",
                "responsible_roles",
            ],
        ),
        (urgent_services.current_coverage, ["clinic_id"]),
        (urgent_services.coverage_settings, ["clinic_id"]),
        (urgent_services.urgent_concerns, ["clinic_id"]),
        (
            urgent_services.acknowledge_urgent_concern,
            ["clinic_id", "concern_id", "expected_revision"],
        ),
        (
            urgent_services.resolve_urgent_concern,
            ["clinic_id", "concern_id", "expected_revision"],
        ),
    ],
)
def test_release_and_urgent_services_take_scope_not_actor(
    entrypoint: Callable[..., object], names: list[str]
) -> None:
    parameters = signature(entrypoint).parameters
    assert list(parameters) == names
    assert all(p.kind is Parameter.KEYWORD_ONLY for p in parameters.values())
    assert not {"actor", "request", "organization_id"}.intersection(parameters)
