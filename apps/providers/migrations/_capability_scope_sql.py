"""Fence runtime registry reads while keeping owner writes and masked readers."""

from typing import Final

from apps.identity.enterprise_contract import TABLES as ENTERPRISE_TABLES
from apps.providers.migrations._lifecycle_sql import PROVIDER_TABLES

_READERS: Final = """
SET LOCAL ROLE clinic_resolver;
CREATE FUNCTION clinic_app.providers_clinic_member(requested_clinic uuid)
RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = pg_catalog, clinic_app, pg_temp
AS $function$
DECLARE actor uuid; tenant uuid;
BEGIN
    IF NULLIF(current_setting('app.current_patient_session', true), '') IS NOT NULL
       OR NULLIF(current_setting('app.current_principal', true), '') IS NOT NULL
       OR NULLIF(current_setting('app.current_scim_token', true), '') IS NOT NULL
       OR NULLIF(current_setting('app.current_sso_connection', true), '') IS NOT NULL
       OR NULLIF(current_setting('app.current_support_grant', true), '') IS NOT NULL
    THEN RETURN false; END IF;

    BEGIN
        actor := NULLIF(current_setting('app.current_user_id', true), '')::uuid;
        tenant := NULLIF(current_setting('app.current_tenant', true), '')::uuid;
    EXCEPTION WHEN invalid_text_representation THEN RETURN false;
    END;

    RETURN EXISTS (
        SELECT 1 FROM clinic_app.identity_userclinicrole AS membership
        JOIN clinic_app.identity_clinic AS clinic ON clinic.id = membership.clinic_id
            AND clinic.organization_id = membership.organization_id
        JOIN clinic_app.identity_user AS staff ON staff.id = membership.user_id
            AND staff.is_active
        WHERE membership.clinic_id = requested_clinic
          AND membership.organization_id = tenant
          AND membership.user_id = actor
          AND membership.revoked_at IS NULL
    );
END;
$function$;

CREATE FUNCTION clinic_app.providers_patient_status()
RETURNS TABLE(capability_key text, state text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, clinic_app, pg_temp
AS $function$
    SELECT DISTINCT ON (capability.key) capability.key::text, version.state::text
    FROM clinic_app.current_patient_authority('enrollment_view') AS scope
    JOIN clinic_app.providers_providercapability AS capability
        ON capability.clinic_id = scope.clinic_id OR capability.clinic_id IS NULL
    LEFT JOIN clinic_app.providers_capabilityversion AS version
        ON version.id = capability.current_version_id
    WHERE NULLIF(current_setting('app.current_principal', true), '') IS NULL
      AND NULLIF(current_setting('app.current_scim_token', true), '') IS NULL
      AND NULLIF(current_setting('app.current_sso_connection', true), '') IS NULL
      AND NULLIF(current_setting('app.current_support_grant', true), '') IS NULL
    ORDER BY capability.key, capability.clinic_id NULLS LAST
$function$;

CREATE FUNCTION clinic_app.providers_support_status(
    requested_grant uuid, requested_clinic uuid, requested_session bytea)
RETURNS TABLE(capability_key text, state text)
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, clinic_app, pg_temp
AS $function$
    SELECT capability.key::text, version.state::text
    FROM clinic_app.enterprise_support_scope(
        requested_grant, requested_clinic, requested_session) AS scope
    JOIN clinic_app.providers_providercapability AS capability
        ON capability.clinic_id = requested_clinic OR capability.clinic_id IS NULL
    LEFT JOIN clinic_app.providers_capabilityversion AS version
        ON version.id = capability.current_version_id
    WHERE current_setting('app.current_support_grant', true) = requested_grant::text
      AND current_setting('app.current_tenant', true) = scope.organization_id::text
    ORDER BY capability.key, capability.id
$function$;

REVOKE ALL ON FUNCTION clinic_app.providers_clinic_member(uuid),
    clinic_app.providers_patient_status(),
    clinic_app.providers_support_status(uuid, uuid, bytea)
    FROM PUBLIC, clinic_agent;
GRANT EXECUTE ON FUNCTION clinic_app.providers_clinic_member(uuid),
    clinic_app.providers_patient_status(),
    clinic_app.providers_support_status(uuid, uuid, bytea) TO clinic_app;
RESET ROLE;
"""

_ROOT_READ: Final = (
    "(clinic_id IS NULL OR clinic_app.providers_clinic_member(clinic_id))"
)
# The subquery runs as the reader, not as the resolver. Existing lifecycle
# triggers make all history links agree with this immutable capability binding.
_DEPENDENT_READ: Final = """
EXISTS (
    SELECT 1 FROM clinic_app.providers_providercapability AS capability
    WHERE capability.id = {table}.capability_id
)
"""

SQL: Final = _READERS + "".join(
    f"""
ALTER TABLE clinic_app.{table} ENABLE ROW LEVEL SECURITY;
ALTER TABLE clinic_app.{table} FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_setup ON clinic_app.{table}
    FOR ALL TO clinic_owner USING (true) WITH CHECK (true);
CREATE POLICY provider_read ON clinic_app.{table} FOR SELECT TO clinic_app
    USING ({
        _ROOT_READ
        if table == "providers_providercapability"
        else _DEPENDENT_READ.format(table=table)
    }
             AND clinic_app.enterprise_staff_context());
"""
    for table in PROVIDER_TABLES
)

# This leaf reverses before the existing export and identity rollback guards.
# Do not weaken the installed schema if one of those guards would refuse.
_POPULATED: Final = "\n        OR ".join(
    "EXISTS (SELECT 1 FROM clinic_app.__TABLE__)".replace("__TABLE__", table)
    for table in (*ENTERPRISE_TABLES, "interop_organizationexport")
)
_REVERSE_GUARD: Final = """
LOCK TABLE clinic_app.providers_providercapability IN ACCESS EXCLUSIVE MODE;
SET LOCAL ROLE clinic_resolver;
DO $populated$
DECLARE delegated_reads boolean := false;
BEGIN
    IF to_regclass('clinic_app.identity_delegateaccessevent') IS NOT NULL THEN
        delegated_reads := EXISTS (
            SELECT 1 FROM clinic_app.identity_delegateaccessevent
        );
    END IF;
    IF delegated_reads OR __POPULATED__ OR EXISTS (
        SELECT 1 FROM clinic_app.providers_providercapability
        WHERE clinic_id IS NOT NULL
    ) THEN
        RAISE EXCEPTION
            'populated provider, export or identity rolls back only by restore'
            USING ERRCODE = '55000';
    END IF;
END
$populated$;
RESET ROLE;
""".replace("__POPULATED__", _POPULATED)

REVERSE_SQL: Final = (
    _REVERSE_GUARD
    + "".join(
        f"""
DROP POLICY provider_read ON clinic_app.{table};
DROP POLICY owner_setup ON clinic_app.{table};
ALTER TABLE clinic_app.{table} NO FORCE ROW LEVEL SECURITY;
ALTER TABLE clinic_app.{table} DISABLE ROW LEVEL SECURITY;
"""
        for table in PROVIDER_TABLES
    )
    + """
SET LOCAL ROLE clinic_resolver;
DROP FUNCTION clinic_app.providers_support_status(uuid, uuid, bytea);
DROP FUNCTION clinic_app.providers_patient_status();
DROP FUNCTION clinic_app.providers_clinic_member(uuid);
RESET ROLE;
"""
)
