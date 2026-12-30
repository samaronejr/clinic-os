"""Exact live posture for the new clinical tables and restricted source overlay."""

from __future__ import annotations

import pytest
from django.db import connection, transaction

from enterprise_fence_support import fenced

pytestmark = pytest.mark.django_db(transaction=True)

POLICIES = {
    "ehr_medicationstatement": {
        ("setup_tenant", "ALL", "clinic_owner"),
        ("longitudinal_read", "SELECT", "clinic_app"),
        ("longitudinal_insert", "INSERT", "clinic_app"),
        ("longitudinal_confirm", "UPDATE", "clinic_app"),
    },
    "ehr_observation": {
        ("setup_tenant", "ALL", "clinic_owner"),
        ("longitudinal_read", "SELECT", "clinic_app"),
        ("longitudinal_insert", "INSERT", "clinic_app"),
        ("observation_nursing_insert", "INSERT", "clinic_app"),
        ("longitudinal_confirm", "UPDATE", "clinic_app"),
    },
    "ehr_restrictednote": {
        ("setup_tenant", "ALL", "clinic_owner"),
        ("note_restriction_read", "SELECT", "clinic_app"),
        ("note_restriction_insert", "INSERT", "clinic_app"),
    },
    "ehr_noteaccessgrant": {
        ("setup_tenant", "ALL", "clinic_owner"),
        ("note_grant_read", "SELECT", "clinic_app"),
        ("note_grant_insert", "INSERT", "clinic_app"),
        ("note_grant_revoke", "UPDATE", "clinic_app"),
    },
    "ehr_copiednoteblock": {
        ("setup_tenant", "ALL", "clinic_owner"),
        ("copy_read", "SELECT", "clinic_app"),
        ("copy_insert", "INSERT", "clinic_app"),
        ("copy_review", "UPDATE", "clinic_app"),
    },
    "ehr_timelinerefresh": {("setup_tenant", "ALL", "clinic_owner")},
    "ehr_timelineprojection": {
        ("setup_tenant", "ALL", "clinic_owner"),
        ("timeline_read", "SELECT", "clinic_app"),
    },
}


@pytest.mark.parametrize("table", POLICIES)
def test_exact_clinical_policy_and_force_rls(table: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relrowsecurity,relforcerowsecurity FROM pg_class "
            "WHERE oid=('clinic_app.'||%s)::regclass",
            [table],
        )
        assert cursor.fetchone() == (True, True)
        cursor.execute(
            "SELECT policyname,cmd,roles,permissive FROM pg_policies "
            "WHERE schemaname='clinic_app' AND tablename=%s",
            [table],
        )
        rows = cursor.fetchall()
        assert {
            (name, command, roles[0]) for name, command, roles, _mode in rows
        } == POLICIES[table]
        assert all(
            len(roles) == 1 and mode == "PERMISSIVE"
            for _name, _command, roles, mode in rows
        )
        cursor.execute(
            "SELECT has_table_privilege('clinic_app',"
            "('clinic_app.'||%s)::regclass,'DELETE'),"
            "has_table_privilege('clinic_agent',"
            "('clinic_app.'||%s)::regclass,'SELECT,INSERT,UPDATE,DELETE')",
            [table, table],
        )
        assert cursor.fetchone() == (False, False)


def test_restriction_applies_to_source_rows_before_any_count() -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL search_path=pg_catalog")
        cursor.execute(
            "SELECT permissive,roles,cmd,qual,with_check FROM pg_policies "
            "WHERE schemaname='clinic_app' AND tablename='ehr_clinicaldocumentversion' "
            "AND policyname='restricted_note_visibility'"
        )
        # Identity 0051 adds only its staff-context fence to the restriction.
        restriction = fenced("clinic_app.ehr_note_visible(document_id)", qualified=True)
        assert cursor.fetchone() == (
            "RESTRICTIVE",
            ["clinic_app"],
            "ALL",
            restriction,
            restriction,
        )


def test_enveloped_columns_have_no_plaintext_shadows() -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT table_name,column_name,data_type FROM information_schema.columns "
            "WHERE table_schema='clinic_app' AND table_name IN "
            "('ehr_medicationstatement','ehr_observation') "
            "AND column_name IN ('details','value','details_legacy','value_legacy')"
        )
        assert set(cursor.fetchall()) == {
            ("ehr_medicationstatement", "details", "bytea"),
            ("ehr_observation", "value", "bytea"),
        }
