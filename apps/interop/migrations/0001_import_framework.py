"""Publish the governed import schema, guards, visibility policies and grants."""

from typing import ClassVar

from django.conf import settings
from django.db import migrations

from apps.interop.migrations._import_sql import SQL
from apps.interop.migrations._schema import MODELS, ProtectedSchema
from apps.tenancy.migrations._resumable_schema import GuardedMigration


class Migration(GuardedMigration):
    """Irreversible protected schema; rollback requires a restore."""

    initial = True
    # Dependencies are what this migration touches when it runs: the user,
    # clinic and patient tables and has_permission (identity), intake's latest
    # node (its enrollment and duplicate-candidate tables get the restrictive
    # visibility policies and its contact tables resolver grants) and comms
    # participants (resolver grant). The rollback activity check is plpgsql and
    # reads every activity relation when it runs (the PATIENT_ACTIVITY and
    # ENROLLMENT_ACTIVITY tables and three intake tables), so the creators of
    # those tables that nothing else orders first are named too (ai 0007 care
    # and front desk, crm 0001, workflows 0008): the resolver is callable in
    # this migration's own state, whatever order the rest of the graph takes.
    # Add no other later node of another app: this migration can never be
    # unapplied, so each dependency's own reverse is lost. The ai and workflows
    # nodes were already held by irreversible ai 0022; crm 0001's tables are
    # read by this resolver and so must outlive it.
    dependencies: ClassVar = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("ai", "0007_care_coordination"),
        ("ai", "0007_front_desk"),
        ("comms", "0008_omnichannel_inbox"),
        ("crm", "0001_initial"),
        ("identity", "0047_insurance_approval_permission"),
        ("intake", "0029_membership_payer"),
        ("workflows", "0008_release_and_urgent"),
    ]
    operations: ClassVar = [
        ProtectedSchema(
            database_operations=[*MODELS, migrations.RunSQL(SQL)],
            state_operations=MODELS,
        ),
    ]
