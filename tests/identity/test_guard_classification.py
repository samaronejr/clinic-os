"""Shared synthetic guard-source snippets imported by nonstaff differential tests."""

from __future__ import annotations

DIRECT = """def require_future_owner(*, clinic_id):
    actor = current_actor_id()
    if not UserClinicRole.objects.filter(
        user_id=actor, clinic_id=clinic_id, role=UserClinicRole.Role.OWNER,
    ).exists():
        raise CurrentActorError
    return actor
"""
ORM = """def require_future_owner(*, clinic_id):
    actor = current_actor_id()
    if not Clinic.objects.filter(
        pk=clinic_id, userclinicrole__user_id=actor, userclinicrole__role="owner",
        userclinicrole__revoked_at__isnull=True,
    ).exists():
        raise CurrentActorError
    return actor
"""
RAW_SQL = """def require_future_owner(*, clinic_id):
    actor = current_actor_id()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM clinic_app.identity_userclinicrole "
            "WHERE user_id=%s AND clinic_id=%s AND role='owner' "
            "AND revoked_at IS NULL)",
            [actor, clinic_id],
        )
        if not cursor.fetchone()[0]:
            raise CurrentActorError
    return actor
"""
ALIASED = """from apps.identity.models import UserClinicRole as Membership

def require_future_owner(*, clinic_id):
    actor = current_actor_id()
    assignments = Membership._default_manager
    if not assignments.filter(
        user_id=actor, clinic_id=clinic_id, role="owner",
    ).exists():
        raise CurrentActorError
    return actor
"""
SQL_BODY = """def require_future_owner(*, clinic_id):
    actor = current_actor_id()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT clinic_app.questionnaire_staff(%s, ARRAY['owner'])", [clinic_id],
        )
        if not cursor.fetchone()[0]:
            raise CurrentActorError
    return actor
"""
RELATED = """from apps.identity.current_context import _load_current_actor

def require_future_owner(*, clinic_id):
    actor = _load_current_actor()
    if not actor.userclinicrole_set.filter(
        clinic_id=clinic_id, role="owner",
    ).exists():
        raise CurrentActorError
    return actor.pk
"""
HELPER_ALIAS = """from apps.identity.current_context import (
    require_current_actor_clinic_roles as permitted,
)

def require_future_owner(*, clinic_id):
    return permitted(clinic_id, (UserClinicRole.Role.OWNER,))
"""
SOURCES = {
    "direct": DIRECT,
    "orm_filter": ORM,
    "raw_sql": RAW_SQL,
    "aliased_model": ALIASED,
    "resolved_sql_body": SQL_BODY,
    "related_manager": RELATED,
    "aliased_helper": HELPER_ALIAS,
}
