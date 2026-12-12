"""Every SQL authority clause on ``is_active`` refuses an inactive actor itself.

Python (``current_context``) and tenant entry (``user_has_org`` through
``tenant_context``) also refuse inactive actors, so a probe that goes through
either never reaches the SQL clause. These probes bind the actor and tenant
GUCs directly as ``clinic_app`` and flip only ``identity_user.is_active``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import psycopg
import pytest
from apps.billing.services import create_invoice, issue_invoice
from apps.ehr.history import HistoryChange, save_history
from apps.ehr.models import SpecialtyTemplate
from apps.ehr.services import create_draft
from apps.identity.models import User, UserClinicRole
from apps.intake.services import create_patient
from apps.scheduling.resource_services import ServiceInput, create_service_type
from apps.tenancy.db import tenant_context
from apps.tenancy.envelope import _kek
from django.db import DatabaseError, ProgrammingError, connection, transaction
from psycopg.errors import InsufficientPrivilege
from sqlparse import tokens

from ai.care_oracles import (
    ACTOR_PROTOCOL_ORACLES as CARE_ACTOR_PROTOCOL_ORACLES,
)
from ai.evaluation_oracles import (
    ACTOR_PROTOCOL_ORACLES as EVALUATION_ACTOR_PROTOCOL_ORACLES,
)
from ai.extraction_oracles import (
    ACTOR_PROTOCOL_ORACLES as EXTRACTION_ACTOR_PROTOCOL_ORACLES,
)
from ai.front_desk_oracles import (
    ACTOR_PROTOCOL_ORACLES as FRONT_DESK_ACTOR_PROTOCOL_ORACLES,
)
from analytics.sql_oracles import (
    ACTOR_PROTOCOL_ORACLES as ANALYTICS_ACTOR_PROTOCOL_ORACLES,
)
from billing.fiscal_oracles import (
    ACTOR_PROTOCOL_ORACLES as FISCAL_ACTOR_PROTOCOL_ORACLES,
)
from billing.journal_oracles import (
    ACTOR_PROTOCOL_ORACLES as BILLING_ACTOR_PROTOCOL_ORACLES,
)
from billing.psp_oracles import ACTOR_PROTOCOL_ORACLES as PSP_ACTOR_PROTOCOL_ORACLES
from consent.test_purposes import register_physician
from crm.sql_oracles import ACTOR_PROTOCOL_ORACLES as CRM_ACTOR_PROTOCOL_ORACLES
from identity.authority_sql import _tokenize, references
from identity.enterprise_sql_oracles import (
    ACTOR_PROTOCOL_ORACLES as ENTERPRISE_ACTOR_PROTOCOL_ORACLES,
)
from identity.lifecycle_actor_probes import LIFECYCLE_DELEGATE_PROBES, LIFECYCLE_PROBES
from identity.permission_support import owner_context
from identity.test_lifecycle_sql_readers import (
    ACTOR_PROTOCOL_ORACLES,
    assert_lifecycle_oracles,
)
from insurance.test_sql_inactive_actor import (
    ACTOR_PROTOCOL_ORACLES as INSURANCE_ACTOR_PROTOCOL_ORACLES,
)
from orders.sql_oracles import (
    ACTOR_PROTOCOL_ORACLES as ORDERS_ACTOR_PROTOCOL_ORACLES,
)
from patient_service_support import runtime_role
from patients.dsar_oracles import (
    ACTOR_PROTOCOL_ORACLES as DATA_REQUEST_ACTOR_PROTOCOL_ORACLES,
)
from patients.duplicate_authority_cases import (
    ACTOR_PROTOCOL_ORACLES as MERGE_ACTOR_PROTOCOL_ORACLES,
)
from renewal.test_teleconsult_sessions import _create as teleconsult_create
from renewal.test_teleconsult_sessions import seed as teleconsult_seed
from renewal.test_teleconsult_sessions import synthetic_provider
from retention.sql_oracles import ACTOR_PROTOCOL_ORACLES as RETENTION_ACTOR_PROTOCOLS

if TYPE_CHECKING:
    from collections.abc import Mapping

    from rbac_fixtures import RbacGraph

__all__ = ("synthetic_provider",)
pytestmark = pytest.mark.django_db(transaction=True)

ACTOR_SETTING = "app.current_user_id"
# The lexer reports PostgreSQL's DO keyword as dynamic SQL; in these bodies it
# is ON CONFLICT ... DO. A DO block cannot run inside a function body without
# EXECUTE, and EXECUTE (like a computed setting name) still fails closed here.
PARSEABLE_OPAQUE = frozenset({"do"})
_ATTRIBUTION = "attribution: stamps the actor id on the written row; decides nothing"
_PATIENT_ONLY = "patient-only: requires the actor setting to be absent"
_DELEGATE_AUTHORITY = (
    "dual authority: delegate_staff checks has_permission; the patient branch "
    "requires no staff actor; executed by the delegate inactive-actor probe"
)
# Executed for an inactive staff actor on the agent login in
# test_service_principals (the forged-actor-with-domain-history test).
_MACHINE_ONLY = "machine-only: refuses any non-empty actor setting"
_INGEST_ONLY = (
    "machine-only: requires the actor setting to be empty and the provider "
    "principal or proof; no staff actor reaches it"
)
# Actor readers that neither carry an is_active clause nor delegate to a
# checked helper. Every other actor reader must do one of the two.
JUSTIFIED = {
    "clinic_app.audit_append_system_unchecked_v1(text,text,inet,text,text,"
    "timestamp with time zone,jsonb,bytea)": _ATTRIBUTION,
    "clinic_app.audit_append_system_unchecked_v2(text,text,inet,text,text,"
    "timestamp with time zone,jsonb,bytea)": _ATTRIBUTION,
    "clinic_app.audit_append_unchecked_v1(text,text,inet,text,text,"
    "timestamp with time zone,jsonb,bytea)": _ATTRIBUTION,
    "clinic_app.audit_append_unchecked_v2(text,text,inet,text,text,"
    "timestamp with time zone,jsonb,bytea)": _ATTRIBUTION,
    "clinic_app.billing_revision_snapshot()": _ATTRIBUTION,
    "clinic_app.ehr_note_revocation_audit()": _ATTRIBUTION,
    "clinic_app.questionnaire_receipt()": _ATTRIBUTION,
    # Consent and teleconsult now call this patient-only boundary instead of
    # reading the actor setting themselves.
    "clinic_app.current_patient_authority(text)": _PATIENT_ONLY,
    "clinic_app.delegate_audit_scope(uuid,text)": _PATIENT_ONLY,
    "clinic_app.delegate_grantor(uuid,uuid)": _PATIENT_ONLY,
    "clinic_app.delegate_recovery_identity()": _PATIENT_ONLY,
    "clinic_app.renew_delegate_grant(uuid,uuid,timestamp with time zone)": (
        _PATIENT_ONLY
    ),
    "clinic_app.switch_patient_delegate(uuid,uuid)": _PATIENT_ONLY,
    # Task 50: the portal home lists the original identity's grants.
    "clinic_app.patient_delegate_options(text)": _PATIENT_ONLY,
    "clinic_app.delegate_guard()": _DELEGATE_AUTHORITY,
    "clinic_app.request_delegate_grant(uuid,uuid,uuid,text,uuid,text[],text[],"
    "timestamp with time zone,uuid)": _DELEGATE_AUTHORITY,
    "clinic_app.transition_delegate_grant(uuid,uuid,integer,text)": (
        _DELEGATE_AUTHORITY
    ),
    "clinic_app.principal_scope(uuid,uuid)": _MACHINE_ONLY,
    "clinic_app.comms_audit_scope(uuid,text)": _INGEST_ONLY,
    "clinic_app.comms_ingest_account(uuid,text)": _INGEST_ONLY,
    "clinic_app.comms_resolve_inbound(uuid,text)": _INGEST_ONLY,
    "clinic_app.comms_message_guard_v1()": (
        "dual boundary: an inbound row requires the provider account, or on a "
        "portal thread the live patient session of its enrollment, and refuses "
        "any actor; an outbound row binds sent_by_id to the signed-in actor, or, "
        "with no actor at all, is the front-desk agent's reply that only its "
        "finish bridge admits for its own finishing turn (task 54). "
        "The role and the active check run first, in the service's _actor"
    ),
    "clinic_app.comms_template_guard_v1()": (
        "requires some signed-in actor to approve an email or SMS template and the "
        "provider account for WhatsApp; the manager role and the active check run "
        "first, in set_template_approval's _actor"
    ),
    "clinic_app.load_current_user()": (
        "loader: returns is_active and every caller refuses an inactive row"
    ),
    "clinic_app.billing_payment_event_recorder(uuid)": (
        "recorded-actor binding for authenticated reconciliation; see billing README"
    ),
    "clinic_app.user_organizations()": (
        "post-login lookup, not a gate; user_has_org rechecks is_active"
    ),
}


@dataclass(frozen=True)
class Probe:
    statement: str
    # Boolean gates answer false; the registry resolvers raise 42501 instead.
    raises: bool = False


# clinic_admin holds every permission probed here, so one real staff role
# satisfies each gate and the only change between calls is is_active.
PROBES = {
    "clinic_app.agent_snapshot(uuid,text)": Probe(
        "SELECT clinic_app.agent_snapshot(%(clinic)s, 'tasks.assign') IS NOT NULL"
    ),
    "clinic_app.has_permission(text,uuid,uuid)": Probe(
        "SELECT clinic_app.has_permission('staff.clinic', %(clinic)s, NULL)"
    ),
    "clinic_app.providers_clinic_member(uuid)": Probe(
        "SELECT clinic_app.providers_clinic_member(%(clinic)s)"
    ),
    "clinic_app.user_has_org(uuid)": Probe(
        "SELECT clinic_app.user_has_org(%(organization)s)"
    ),
    "clinic_app.questionnaire_staff(uuid,text[])": Probe(
        "SELECT clinic_app.questionnaire_staff(%(clinic)s, ARRAY['clinic_admin'])"
    ),
    "clinic_app.waitlist_staff(uuid)": Probe(
        "SELECT clinic_app.waitlist_staff(%(clinic)s)"
    ),
    "clinic_app.list_active_clinic_physicians(uuid)": Probe(
        "SELECT %(physician)s IN (SELECT user_id FROM "
        "clinic_app.list_active_clinic_physicians(%(clinic)s))"
    ),
    "clinic_app.scheduling_service_practitioners(uuid)": Probe(
        "SELECT %(physician)s IN (SELECT user_id FROM "
        "clinic_app.scheduling_service_practitioners(%(clinic)s))"
    ),
    "clinic_app.patient_registry_count(text,uuid,text,date)": Probe(
        "SELECT clinic_app.patient_registry_count("
        "%(kek)s, %(clinic)s, 'SINTETICO', NULL) = 0",
        raises=True,
    ),
    "clinic_app.patient_registry_page(text,uuid,text,date,integer,integer)": Probe(
        "SELECT NOT EXISTS (SELECT 1 FROM clinic_app.patient_registry_page("
        "%(kek)s, %(clinic)s, 'SINTETICO', NULL, 0, 10))",
        raises=True,
    ),
    "clinic_app.patient_alias_set(uuid)": Probe(
        "SELECT EXISTS (SELECT 1 FROM clinic_app.patient_alias_set(%(patient)s))"
    ),
}


@dataclass(frozen=True)
class Reader:
    own_clause: bool
    language: str
    source: str
    # Called clinic_app function name -> the signatures of all its overloads.
    callees: dict[str, frozenset[str]]


def _actor_readers() -> dict[str, Reader]:
    """Map each clinic_app actor-setting reader to its clause and callees."""
    with transaction.atomic(), connection.cursor() as cursor:
        # regprocedure text is schema-qualified only off the search_path.
        cursor.execute("SET LOCAL search_path = pg_catalog")
        cursor.execute("""
            SELECT p.oid::regprocedure::text, p.proname, l.lanname, p.prosrc,
                   e.extname
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            JOIN pg_language l ON l.oid = p.prolang
            LEFT JOIN pg_depend d ON d.classid = 'pg_proc'::regclass
                AND d.objid = p.oid AND d.deptype = 'e'
            LEFT JOIN pg_extension e ON e.oid = d.refobjid
            WHERE n.nspname = 'clinic_app'
        """)
        rows = cursor.fetchall()
    overloads: dict[str, set[str]] = {}
    for signature, name, *_rest in rows:
        overloads.setdefault(name, set()).add(signature)
    readers = {}
    for signature, _name, language, source, extension in rows:
        if language not in {"sql", "plpgsql"}:
            # Native code is uninspectable; only extension members are accepted.
            assert extension is not None, (signature, language)
            continue
        parsed = references(source)
        assert parsed.opaque <= PARSEABLE_OPAQUE, (signature, parsed.opaque)
        if ACTOR_SETTING in parsed.settings:
            names = {name[-1] for name in parsed.names}
            callees = {
                call[-1]: frozenset(overloads[call[-1]])
                for call in parsed.calls
                if call[:-1] in {(), ("clinic_app",)} and call[-1] in overloads
            }
            readers[signature] = Reader(
                own_clause={"identity_user", "is_active"} <= names,
                language=language,
                source=source,
                callees=callees,
            )
    return readers


# (identifier or literal, lower-cased text) for one lexical SQL token.
type Tok = tuple[bool, str]

# Clause keywords that end a WHERE or ON condition inside one query level.
_CLAUSE_END = frozenset({"where", "group by", "order by", "having", "limit", "window"})
_SET_OPERATORS = frozenset({"union", "union all", "intersect", "except"})
# The only non-identifier tokens a condition level may hold, besides the type
# after a :: cast. Anything else there (CASE/WHEN/END, BETWEEN, ARRAY[...],
# IS DISTINCT FROM, <, a comma...) can hide AND/OR that are not conjunctions of
# this level, so the whole level counts as unchecked.
_CONDITION_WORDS = frozenset(
    {"and", "or", "not", "exists", "is", "null", "not null", "true", "false"}
    | {"=", ".", "::"}
)


def _sql_tokens(source: str) -> list[Tok]:
    return [
        (kind is tokens.Name or kind in tokens.Literal, " ".join(value.lower().split()))
        for kind, value in _tokenize(source)
        if kind not in tokens.Whitespace and kind not in tokens.Comment
        if value != ";"
    ]


def _close(items: list[Tok], start: int) -> int:
    depth = 0
    for index in range(start, len(items)):
        depth += {"(": 1, ")": -1}.get(items[index][1], 0)
        if depth == 0:
            return index
    return -1


def _top(items: list[Tok]) -> list[tuple[int, Tok]]:
    """Tokens outside every parenthesis, with their positions."""
    depth, result = 0, []
    for index, item in enumerate(items):
        if item[1] == ")":
            depth -= 1
        elif item[1] == "(":
            depth += 1
        elif depth == 0:
            result.append((index, item))
    return result


def _understood(items: list[Tok]) -> bool:
    previous = ""
    for _index, (plain, value) in _top(items):
        if not (plain or value in _CONDITION_WORDS or previous == "::"):
            return False
        previous = value
    return True


def _split(items: list[Tok], word: str) -> list[list[Tok]]:
    parts, start = [], 0
    for index, (_plain, value) in _top(items):
        if value == word:
            parts.append(items[start:index])
            start = index + 1
    return [*parts, items[start:]]


def _requires(items: list[Tok], checked: set[str]) -> bool:
    """Whether the condition can hold only when a checked call holds.

    Every OR branch must require one, and one AND operand suffices. The rule is
    an allowlist: a level holding any token outside the understood grammar
    (identifiers, literals, calls, AND, OR, NOT, EXISTS, parenthesised groups,
    = and IS comparisons, :: casts) requires nothing, so an unrecognised shape
    fails the census rather than passing it.
    """
    if not _understood(items):
        return False
    disjuncts = _split(items, "or")
    if len(disjuncts) > 1:
        return all(_requires(branch, checked) for branch in disjuncts)
    conjuncts = _split(items, "and")
    if len(conjuncts) > 1:
        return any(_requires(operand, checked) for operand in conjuncts)
    return _atom_requires(items, checked)


def _atom_requires(items: list[Tok], checked: set[str]) -> bool:
    values = [value for _plain, value in items]
    if not items:
        return False
    if values[0] == "(" and _close(items, 0) == len(items) - 1:
        return _requires(items[1:-1], checked)
    if values[:2] == ["exists", "("] and _close(items, 1) == len(items) - 1:
        return _query_requires(items[2:-1], checked)
    call = items[2:] if values[:2] == ["clinic_app", "."] else items
    return (
        len(call) > 2
        and call[0][0]
        and call[0][1] in checked
        and call[1][1] == "("
        and _close(call, 1) == len(call) - 1
    )


def _query_requires(items: list[Tok], checked: set[str]) -> bool:
    """A subquery requires a check through its WHERE or inner-join ON condition."""
    top = [(index, value) for index, (_plain, value) in _top(items)]
    words = {value for _index, value in top}
    if items[:1] != [(False, "select")] or words & _SET_OPERATORS:
        return False
    inner = all(value in {"join", "inner join"} for value in words if "join" in value)
    conditions = []
    for index, value in top:
        if value == "where" or (value == "on" and inner):
            end = next(
                (
                    later
                    for later, word in top
                    if later > index
                    and (word in _CLAUSE_END or word == "on" or "join" in word)
                ),
                len(items),
            )
            conditions.append(items[index + 1 : end])
    return any(_requires(condition, checked) for condition in conditions)


def _delegates(reader: Reader, checked: set[str]) -> bool:
    """SQL bodies must require a checked call on every branch; plpgsql, a call.

    plpgsql control flow is not analysed here: every plpgsql delegator's own
    refusal is executed by GUARD_PROBES or an actor protocol oracle.
    """
    names = {name for name, edge in reader.callees.items() if edge <= checked}
    if reader.language != "sql":
        return bool(names)
    items = _sql_tokens(reader.source)
    if items[:1] != [(False, "select")] or any(
        value == "from" for _index, (_plain, value) in _top(items)
    ):
        return False
    return _requires(items[1:], names)


def _checked(readers: dict[str, Reader]) -> tuple[set[str], set[str]]:
    """Derive own-clause readers and delegators to proven active boundaries."""
    own = {name for name, reader in readers.items() if reader.own_clause}
    # Bound-actor evaluators have no actor GUC and are outside this reader graph.
    # A protocol seeds propagation only with its retained direct inactive probe.
    checked = own | (set(readers) & set(PROBES) & set(ACTOR_PROTOCOL_ORACLES))
    grew = True
    while grew:
        grew = False
        for name, reader in readers.items():
            # An edge counts only when every overload of the name is checked.
            if name not in checked and _delegates(reader, checked):
                checked.add(name)
                grew = True
    return own, checked - own


# Catalog read only: a rollback test avoids a transactional flush.
@pytest.mark.django_db
def test_every_actor_reader_checks_is_active_or_is_justified() -> None:
    readers = _actor_readers()
    own, delegating = _checked(readers)
    protocol_oracles = (
        ACTOR_PROTOCOL_ORACLES
        | MERGE_ACTOR_PROTOCOL_ORACLES
        | ORDERS_ACTOR_PROTOCOL_ORACLES
        | RETENTION_ACTOR_PROTOCOLS
        | DATA_REQUEST_ACTOR_PROTOCOL_ORACLES
        | EXTRACTION_ACTOR_PROTOCOL_ORACLES
        | EVALUATION_ACTOR_PROTOCOL_ORACLES
        | CARE_ACTOR_PROTOCOL_ORACLES
        | FRONT_DESK_ACTOR_PROTOCOL_ORACLES
        | CRM_ACTOR_PROTOCOL_ORACLES
        | BILLING_ACTOR_PROTOCOL_ORACLES
        | PSP_ACTOR_PROTOCOL_ORACLES
        | FISCAL_ACTOR_PROTOCOL_ORACLES
        | INSURANCE_ACTOR_PROTOCOL_ORACLES
        | ANALYTICS_ACTOR_PROTOCOL_ORACLES
        | ENTERPRISE_ACTOR_PROTOCOL_ORACLES
        | {
            "clinic_app.ai_guide_consent(uuid,uuid,uuid,uuid,text)": (
                "ai.test_inactive_pending_readers."
                "test_finance_guide_and_pending_output_refuse_the_inactive_sql_actor",
            ),
            "clinic_app.ai_pending_visible(text,uuid)": (
                "ai.test_inactive_pending_readers."
                "test_finance_guide_and_pending_output_refuse_the_inactive_sql_actor",
            ),
            "clinic_app.ai_pending_refusal(uuid,uuid,text,uuid,uuid,uuid,text,text)": (
                "ai.test_inactive_pending_readers."
                "test_content_free_withdrawal_notice_refuses_the_inactive_sql_actor",
            ),
        }
    )
    protocols = set(protocol_oracles)
    # A lexical is_active occurrence may be a pending-account predicate or an
    # INSERT of an inactive account. It is not an active-caller proof. Those
    # readers need executable capability/creation/cleanup contracts instead.
    assert protocols <= set(readers)
    assert own - protocols == (set(PROBES) | set(OWN_GUARD_PROBES)) - protocols
    assert set(readers) - own - delegating - protocols == set(JUSTIFIED) | set(
        LIFECYCLE_PROBES
    )
    # Every derived delegator is executed below; a new one needs a probe.
    assert (
        set(DELEGATE_PROBES) | set(GUARD_PROBES) | set(LIFECYCLE_DELEGATE_PROBES)
    ) - protocols == delegating - protocols
    assert_lifecycle_oracles(protocol_oracles.values())


def _staff_actor(
    graph: RbacGraph,
    role: UserClinicRole.Role = UserClinicRole.Role.CLINIC_ADMIN,
) -> UUID:
    actor = User.objects.create(username=f"sintetico-sql-inactive-{uuid4().hex}")
    with owner_context(graph.organization_a):
        UserClinicRole.objects.create(
            organization_id=graph.organization_a,
            clinic_id=graph.clinic_a,
            user=actor,
            role=role,
            workflow_bundle_version=2,
        )
    return actor.pk


def _decide(
    graph: RbacGraph,
    actor: UUID,
    statement: str,
    params: Mapping[str, UUID | int | str],
    *,
    raises: bool = False,
) -> bool:
    with runtime_role(), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('app.current_tenant', %s, true), "
            "set_config('app.current_user_id', %s, true)",
            [str(graph.organization_a), str(actor)],
        )
        try:
            with transaction.atomic():
                cursor.execute(statement, params)
                (row,) = cursor.fetchall()
        except ProgrammingError as error:
            if raises and type(error.__cause__) is InsufficientPrivilege:
                return False
            raise
        (decision,) = row
        assert type(decision) is bool
        return decision


def _set_active(actor: UUID, *, active: bool) -> None:
    # Raw SQL as the owner: no model hook or Python actor check is involved.
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE clinic_app.identity_user SET is_active = %s WHERE id = %s",
            [active, actor],
        )
        assert cursor.rowcount == 1


def test_sql_clause_refuses_inactive_actor(rbac_graph: RbacGraph) -> None:
    # One graph and one flush for all gates; a fresh actor per gate. The exact
    # map names every gate whose decision does not follow is_active alone.
    with (
        runtime_role(),
        tenant_context(rbac_graph.shared_user, rbac_graph.organization_a),
    ):
        patient = create_patient(
            clinic_id=rbac_graph.clinic_a,
            full_name="Synthetic alias actor probe",
            birth_date=date(1990, 1, 2),
            idempotency_key=uuid4(),
        ).patient
    params: dict[str, UUID | str] = {
        "kek": _kek(),
        "clinic": rbac_graph.clinic_a,
        "organization": rbac_graph.organization_a,
        "physician": rbac_graph.physician,
        "patient": patient.pk,
    }
    decisions = {}
    for function, probe in PROBES.items():
        actor = _staff_actor(rbac_graph)
        phases = []
        for active in (True, False, True):
            _set_active(actor, active=active)
            phases.append(
                _decide(rbac_graph, actor, probe.statement, params, raises=probe.raises)
            )
        decisions[function] = tuple(phases)
    assert decisions == dict.fromkeys(PROBES, (True, False, True))


# Boolean delegators, executed as the assigned physician of one seeded
# appointment, encounter, enrollment and teleconsult session.
DELEGATE_PROBES = {
    "clinic_app.ehr_assigned(uuid)": "SELECT clinic_app.ehr_assigned(%(encounter)s)",
    "clinic_app.ehr_care(uuid)": "SELECT clinic_app.ehr_care(%(encounter)s)",
    "clinic_app.ehr_history_care(uuid)": (
        "SELECT clinic_app.ehr_history_care(%(encounter)s)"
    ),
    "clinic_app.retention_care(uuid,uuid)": (
        "SELECT clinic_app.retention_care(%(clinic)s, %(patient)s)"
    ),
    "clinic_app.teleconsult_assigned(uuid)": (
        "SELECT clinic_app.teleconsult_assigned(%(session)s)"
    ),
    "clinic_app.teleconsult_clinician(uuid)": (
        "SELECT clinic_app.teleconsult_clinician(%(session)s)"
    ),
    "clinic_app.workflows_owned(uuid,uuid,text)": (
        "SELECT clinic_app.workflows_owned(%(clinic)s, %(physician)s, '')"
    ),
}


@dataclass(frozen=True)
class GuardProbe:
    insert: str
    # The guard's own RAISE message; RLS or another trigger raises differently.
    refusal: str
    # Owner query for the latest version the insert must follow, if versioned.
    latest: str | None = None
    # (sqlstate, message) an inactive actor raises when the guard checks staff
    # authority before validating the record; None means the validation
    # refusal ("23514", refusal) is raised first.
    inactive_denial: tuple[str, str] | None = None


GUARD_PROBES = {
    "clinic_app.configuration_guard()": GuardProbe(
        "INSERT INTO clinic_app.identity_clinicconfiguration (id, version, "
        "display_name, contact_email, contact_phone, brand_token, reminder_hours, "
        "logo_png, created_at, clinic_id, organization_id, published_by_id, "
        "queue_quotas) VALUES (%(id)s, %(version)s, 'Sintetico', '', '', 'navy', "
        "24, ''::bytea, now(), %(clinic)s, %(organization)s, %(actor)s, "
        "'{}'::jsonb)",
        "invalid configuration",
        "SELECT coalesce(max(version), 0) FROM clinic_app.identity_clinicconfiguration"
        " WHERE clinic_id = %(clinic)s",
    ),
    "clinic_app.consent_guard()": GuardProbe(
        "INSERT INTO clinic_app.consent_consenttext (id, purpose, version, "
        "language, digest, created_at, clinic_id, organization_id, "
        "published_by_id, text) VALUES (%(id)s, 'teleconsultation', %(version)s, "
        "'pt-BR', repeat('0', 64), now(), %(clinic)s, %(organization)s, "
        "%(actor)s, convert_to('Sintetico', 'UTF8'))",
        "invalid consent publication",
        "SELECT coalesce(max(version), 0) FROM clinic_app.consent_consenttext"
        " WHERE clinic_id = %(clinic)s AND purpose = 'teleconsultation'",
        # consent_guard checks configuration authority before validating the
        # publication, so an inactive actor is denied 42501 first.
        inactive_denial=("42501", "consent staff authority required"),
    ),
    "clinic_app.retention_guard()": GuardProbe(
        "INSERT INTO clinic_app.retention_retentionpolicy (id, record_class, "
        "version, state, retention_days, created_at, clinic_id, organization_id, "
        "proposed_by_id) VALUES (%(id)s, 'ehr.encounter', %(version)s, "
        "'proposed', 365, now(), %(clinic)s, %(organization)s, %(actor)s)",
        "invalid policy binding",
        "SELECT coalesce(max(version), 0) FROM clinic_app.retention_retentionpolicy"
        " WHERE clinic_id = %(clinic)s AND record_class = 'ehr.encounter'",
    ),
    "clinic_app.billing_settlement_guard()": GuardProbe(
        "INSERT INTO clinic_app.billing_settlement (id, confirmation_reference, "
        "amount_minor, currency, confirmed_by_id, confirmed_at, invoice_id, "
        "organization_id) VALUES (%(id)s, %(id)s, %(amount)s, 'BRL', %(actor)s, "
        "now(), %(invoice)s, %(organization)s)",
        "invalid confirmed settlement",
    ),
    "clinic_app.workflows_guard()": GuardProbe(
        "INSERT INTO clinic_app.workflows_task (id, organization_id, clinic_id, "
        "kind, subject_ref, created_by_id, owner_user_id, owner_role, due_at, "
        "priority, state, escalation_policy_version, escalated_at, depends_on_id, "
        "completion_evidence, revision, idempotency_key, fingerprint, "
        "last_command_key, last_command_digest, created_at, updated_at) VALUES "
        "(%(id)s, %(organization)s, %(clinic)s, 'checklist', "
        "jsonb_build_object('kind', 'clinic', 'id', %(clinic)s::text), %(actor)s, "
        "NULL, '', now() + interval '1 hour', 'normal', 'open', 1, NULL, NULL, "
        "'{}'::jsonb, 1, %(id)s, repeat('0', 64), NULL, '', now(), now())",
        "invalid task",
    ),
    "clinic_app.identity_reset_guard()": GuardProbe(
        "INSERT INTO clinic_app.identity_authenticatorreset "
        "(id, organization_id, clinic_id, user_id, requested_by_id, created_at, "
        "notification_operation_id, notified_at, available_at, executed_at) "
        "VALUES (%(id)s, %(organization)s, %(clinic)s, %(reset_user)s, "
        "%(actor)s, now(), NULL, NULL, NULL, NULL)",
        "reset starts without notification or execution",
    ),
}
# These guards contain their own is_active query (including professional
# eligibility), rather than being classified solely through a delegated gate.
# Their native INSERT still has to prove the current actor's refusal.
OWN_GUARD_PROBES = {
    "clinic_app.inventory_guard()": GuardProbe(
        "INSERT INTO clinic_app.inventory_item "
        "(id, organization_id, clinic_id, created_at, name, unit) "
        "VALUES (%(id)s, %(organization)s, %(clinic)s, now(), "
        "'Synthetic inactive actor material', 'each')",
        "inventory_denied",
        inactive_denial=("42501", "inventory_denied"),
    ),
    "clinic_app.reception_guard()": GuardProbe(
        "INSERT INTO clinic_app.scheduling_displaydevice "
        "(id, organization_id, clinic_id, token_hash, active, created_at) "
        "VALUES (%(id)s, %(organization)s, %(clinic)s, "
        "md5(%(id)s::text)||md5(%(id)s::text), true, now())",
        "reception access denied",
        inactive_denial=("42501", "reception access denied"),
    ),
    "clinic_app.scheduling_capacity_guard()": GuardProbe(
        "INSERT INTO clinic_app.scheduling_appointment (id, organization_id, "
        "clinic_id, patient_id, practitioner_id, service_type_id, resource_ids, "
        "buffer_before, buffer_after, start_at, end_at, idempotency_key, "
        "create_fingerprint, status, cancellation_reason, cancelled_at, "
        "created_at, updated_at) VALUES (%(id)s, %(organization)s, %(clinic)s, "
        "%(patient)s, %(physician)s, %(service)s, '{}'::uuid[], 0, 0, "
        "'2035-06-03 10:00:00+00', '2035-06-03 11:00:00+00', %(id)s, "
        "decode(repeat('00',32),'hex'), 'cancelled', 'clinic_request', now(), "
        "now(), now())",
        "scheduling access denied",
        inactive_denial=("42501", "scheduling access denied"),
    ),
}
GUARD_RAISE = re.compile(
    r"PL/pgSQL function (?:clinic_app\.)?(\w+)\(\) line \d+ at RAISE"
)
AMOUNT = 12345

type Outcome = str | tuple[str | None, str | None, str | None]


def _insert(
    graph: RbacGraph, actor: UUID, probe: GuardProbe, params: Mapping[str, UUID | int]
) -> Outcome:
    """Return "inserted" or the refusal's sqlstate, message and raising guard."""
    with runtime_role(), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT set_config('app.current_tenant', %s, true), "
            "set_config('app.current_user_id', %s, true)",
            [str(graph.organization_a), str(actor)],
        )
        try:
            with transaction.atomic():
                cursor.execute(probe.insert, params)
                assert cursor.rowcount == 1
        except DatabaseError as error:
            cause = error.__cause__
            if not isinstance(cause, psycopg.Error):
                raise
            raised = GUARD_RAISE.search(cause.diag.context or "")
            return (
                cause.sqlstate,
                cause.diag.message_primary,
                f"clinic_app.{raised.group(1)}()" if raised else None,
            )
    return "inserted"


def _open_invoices(graph: RbacGraph, patient: UUID) -> list[UUID]:
    invoices = []
    with runtime_role(), tenant_context(graph.shared_user, graph.organization_a):
        for _ in range(2):
            invoice = create_invoice(
                clinic_id=graph.clinic_a,
                patient_id=patient,
                amount_minor=AMOUNT,
                idempotency_key=uuid4(),
            )
            issue_invoice(
                clinic_id=graph.clinic_a, invoice_id=invoice.pk, expected_revision=1
            )
            invoices.append(invoice.pk)
    return invoices


def test_delegating_gates_refuse_inactive_actor(
    rbac_graph: RbacGraph, synthetic_provider: object
) -> None:
    graph = rbac_graph
    appointment, encounter, _consent, _patient, _manager = teleconsult_seed(graph)
    register_physician(graph)
    session = teleconsult_create(graph, encounter)
    with owner_context(graph.organization_a):
        assert (
            UserClinicRole.objects.filter(
                user_id=graph.physician, clinic_id=graph.clinic_a
            ).update(workflow_bundle_version=2)
            == 1
        )
    with runtime_role(), tenant_context(graph.shared_user, graph.organization_a):
        service = create_service_type(
            clinic_id=graph.clinic_a,
            content=ServiceInput(name="Sintetico inactive actor", duration_min=60),
        )
    # A history author reaches ehr_history_care's second branch, whose own
    # questionnaire_staff call is the only refusal once ehr_care is false.
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        save_history(
            clinic_id=graph.clinic_a,
            encounter_id=encounter.pk,
            change=HistoryChange(
                kind="problem",
                expected_revision=0,
                state="documented",
                description="Problema sintetico",
                status="active",
                reason="Registro inicial",
            ),
        )
    # An authored draft reaches the authored-version branch of ehr_care and
    # retention_care, which the appointment branch would otherwise satisfy.
    with owner_context(graph.organization_a):
        template = SpecialtyTemplate.objects.get(clinic_id=graph.clinic_a)
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        create_draft(
            clinic_id=graph.clinic_a, encounter_id=encounter.pk, template_id=template.pk
        )
    scope: dict[str, UUID] = {
        "clinic": graph.clinic_a,
        "organization": graph.organization_a,
        "encounter": encounter.pk,
        "patient": appointment.patient_id,
        "session": session.pk,
        "physician": graph.physician,
        "service": service.pk,
        "reset_user": graph.shared_user,
    }
    invoices = _open_invoices(graph, appointment.patient_id)
    guards = {**GUARD_PROBES, **OWN_GUARD_PROBES}
    with owner_context(graph.organization_a), connection.cursor() as cursor:
        latest = {}
        for function, probe in guards.items():
            if probe.latest is not None:
                cursor.execute(probe.latest, scope)
                ((latest[function],),) = cursor.fetchall()
    manager = _staff_actor(graph)
    reception_actor = _staff_actor(graph, UserClinicRole.Role.RECEPTIONIST)
    rows: dict[str, list[bool | Outcome]] = {
        name: [] for name in [*DELEGATE_PROBES, *guards]
    }
    # The inactive and reactivated attempts differ only in the new row id.
    for phase, active in enumerate((True, False, True)):
        _set_active(graph.physician, active=active)
        _set_active(manager, active=active)
        _set_active(reception_actor, active=active)
        for function, statement in DELEGATE_PROBES.items():
            rows[function].append(_decide(graph, graph.physician, statement, scope))
        for function, probe in guards.items():
            actor = (
                reception_actor
                if function == "clinic_app.reception_guard()"
                else manager
            )
            params = {
                **scope,
                "id": uuid4(),
                "actor": actor,
                "amount": AMOUNT,
                "invoice": invoices[min(phase, 1)],
                "version": latest.get(function, 0) + min(phase, 1) + 1,
            }
            rows[function].append(_insert(graph, actor, probe, params))
    # One exact map, so every gate that does not follow is_active is named.
    assert {name: tuple(row) for name, row in rows.items()} == {
        **dict.fromkeys(DELEGATE_PROBES, (True, False, True)),
        **{
            name: (
                "inserted",
                (probe.inactive_denial or ("23514", probe.refusal)) + (name,),
                "inserted",
            )
            for name, probe in guards.items()
        },
    }
